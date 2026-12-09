import json as jsonlib
import math
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Annotated

import dateutil.parser
import girder_client
import requests
import typer
from rich.columns import Columns
from rich.console import Console
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from tzlocal import get_localzone

from .lib import (
    _get_submission_collection,
    _search_user,
    client,
    image_summary,
)

app = typer.Typer()
console = Console()


def cat_file(gc, file_id: str):
    response = gc.sendRestRequest(
        "GET", f"file/{file_id}/download", stream=True, jsonResp=False
    )
    response.raise_for_status()
    for chunk in response.iter_content(chunk_size=65536):
        print(chunk.decode("utf-8"), end="")


def duration(start: datetime, end: datetime) -> str:
    delta = end - start
    days, seconds = delta.days, delta.seconds
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    seconds = seconds % 60
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if seconds > 0 or not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts)


def container_memory_limit(performance: dict) -> int | None:
    """The cap one stage's container was given, in bytes.

    Read out of ``DockerRunArgs`` because that is the only place it exists in a
    performance-data file: the backend dumps ``container_kwargs`` there verbatim,
    and the top-level keys carry what the *machine* had (``MemTotal``), never
    what the container was allowed. Deliberately not added as a field of its own
    server-side -- the file is hashed into a signed TRO, and two spellings of one
    figure inside a certified artifact is a divergence waiting to happen.

    ``None`` when Docker reported no ``MemTotal``, in which case the analysis
    genuinely ran uncapped and there is no ratio to report.
    """
    raw = performance.get("DockerRunArgs")
    if not isinstance(raw, str):
        return None
    try:
        limit = jsonlib.loads(raw).get("mem_limit")
    except (ValueError, AttributeError):
        return None
    return limit if isinstance(limit, int) and limit > 0 else None


def memory_utilisation(performance: dict) -> tuple[int, int, str] | None:
    """``(peak, limit, "42%")`` for one stage, or ``None`` if either is missing.

    The percentage is a string so the sub-1% case can say ``<1%`` rather than
    rounding a real measurement to a flat zero -- which is the common case for a
    small analysis on a large worker, i.e. exactly the case this figure exists to
    make visible.
    """
    peak = performance.get("MaxMemoryUsage")
    limit = container_memory_limit(performance)
    if not isinstance(peak, int) or limit is None:
        return None
    percent = peak / limit * 100
    return peak, limit, "<1%" if percent < 1 else f"{round(percent)}%"


def convert_size(size_bytes, binary=True):
    if size_bytes <= 0:
        return "0B"
    if binary:
        suffix = "i"
        base = 1024
    else:
        suffix = ""
        base = 1000
    size_name = (
        "B",
        f"K{suffix}B",
        f"M{suffix}B",
        f"G{suffix}B",
        f"T{suffix}B",
        f"P{suffix}B",
    )
    i = math.floor(math.log(size_bytes, base))
    p = math.pow(base, i)
    s = round(size_bytes / p, 2)
    return f"{s} {size_name[i]}"


@dataclass(frozen=True)
class FileSpec:
    """Specification for a submission file type, consolidating all naming variants."""

    cli_name: str  # Used in CLI enum (e.g., "ReplPack")
    display_name: str  # Human-readable name (e.g., "Replicated Package")
    field_name: str  # Database field name (e.g., "replpack_file_id")
    api_type: str  # API metadata type (e.g., "replicated_package")

    @property
    def enum_value(self) -> str:
        """Return the CLI enum value."""
        return self.cli_name


# Define all submission file specifications
class SubmissionFiles:
    """Registry of all submission file types."""

    REPLPACK = FileSpec(
        cli_name="ReplPack",
        display_name="Replicated Package",
        field_name="replpack_file_id",
        api_type="replicated_package",
    )
    STDOUT = FileSpec(
        cli_name="stdout",
        display_name="Run output log",
        field_name="stdout_file_id",
        api_type="stdout",
    )
    STDERR = FileSpec(
        cli_name="stderr",
        display_name="Run error log",
        field_name="stderr_file_id",
        api_type="stderr",
    )
    TRO = FileSpec(
        cli_name="tro",
        display_name="TRO Declaration",
        field_name="tro_file_id",
        api_type="tro_declaration",
    )
    TSR = FileSpec(
        cli_name="tsr",
        display_name="Trusted Timestamp",
        field_name="tsr_file_id",
        api_type="tro_timestamp",
    )
    SIG = FileSpec(
        cli_name="sig",
        display_name="TRS Signature",
        field_name="sig_file_id",
        api_type="tro_signature",
    )
    KEY = FileSpec(
        cli_name="key",
        display_name="TRO HMAC Key",
        field_name="hmac_key_file_id",
        api_type="tro_hmac_key",
    )

    @classmethod
    def all(cls) -> list[FileSpec]:
        """Return all file specifications."""
        return [
            cls.REPLPACK,
            cls.STDOUT,
            cls.STDERR,
            cls.TRO,
            cls.TSR,
            cls.SIG,
            cls.KEY,
        ]

    @classmethod
    def by_cli_name(cls) -> dict[str, FileSpec]:
        """Return mapping from CLI name to FileSpec."""
        return {spec.cli_name: spec for spec in cls.all()}

    @classmethod
    def by_api_type(cls) -> dict[str, FileSpec]:
        """Return mapping from API type to FileSpec."""
        return {spec.api_type: spec for spec in cls.all()}

    @classmethod
    def by_display_name(cls) -> dict[str, FileSpec]:
        """Return mapping from display name to FileSpec."""
        return {spec.display_name: spec for spec in cls.all()}


class SubmissionFile(str, Enum):
    """CLI Enum for submission file types."""

    ALL = "all"
    REPLPACK = "ReplPack"
    STDOUT = "stdout"
    STDERR = "stderr"
    TRO = "tro"
    TSR = "tsr"
    SIG = "sig"
    KEY = "key"


def status_icon(status: str) -> str:
    status_map = {
        "submitted": "⏳",
        "processing": "🔄",
        # Transitional: the cancel has been accepted and the worker is still
        # writing the run's output back. Distinct from "failed" because the
        # server will refuse to delete a submission in this state -- see
        # development_notes/incidents/2026-09-03-cancel-delete-race.md.
        "canceling": "🛑",
        "completed": "✅",
        "failed": "❌",
    }
    return status_map.get(status.lower(), "❓")


@app.command("list", help="List all submissions")
def list_submissions(
    user: Annotated[
        str | None, typer.Option(help="Only print submissions created by this user")
    ] = None,
    sort: Annotated[
        str,
        typer.Option(
            help="Field to sort submissions by, e.g. 'created' or 'name'",
            show_default=True,
        ),
    ] = "created",
    sortDir: Annotated[
        int,
        typer.Option(
            help="Direction to sort submissions (1: ascending, -1: descending)",
            show_default=True,
        ),
    ] = -1,
    json: Annotated[
        bool,
        typer.Option(help="Output submission list in JSON format", show_default=True),
    ] = False,
    since: Annotated[
        datetime | None,
        typer.Option(
            help="Filter submissions created since this date", show_default=True
        ),
    ] = None,
    head: Annotated[
        int | None,
        typer.Option(help="Only show the first N submissions", show_default=False),
    ] = None,
) -> None:
    # Dummy implementation for demonstration purposes
    gc = client()
    if user:
        user_info = _search_user(gc, user)
        console.print(f"[yellow]Filtering by user ID: {user_info['_id']}[/yellow]")
    if since:
        since = since.replace(tzinfo=get_localzone(), microsecond=0)

    if not json:
        console.print("[bold cyan]🚀 Listing Submissions[/bold cyan]")
    table = Table(
        title="Submission Folders", show_header=True, header_style="bold magenta"
    )
    table.add_column("Submission Name", style="bold green", min_width=20)
    table.add_column("Job ID", style="dim", min_width=24)
    # Abbreviated (see lib.abbreviate_image): the full repo:tag is an order
    # of magnitude wider than the information it carries here, and `--json`
    # and `submission get` both still report it verbatim.
    table.add_column("Image", justify="left")
    # The rung the researcher asked for. Folder-level, not per-stage: one
    # submission runs on one machine. "-" rather than "N/A" for a submission
    # made before the size was recorded at all -- those are simply older, not
    # missing something, and this column is scanned down rather than read.
    table.add_column("RAM", justify="right")
    # Scratch Cinder volume, if one was requested. The folder only carries the
    # key when it was -- the worker writes None, which Girder's metadata PUT
    # treats as a delete -- so a blank here means "root disk only".
    table.add_column("Volume", justify="right")
    table.add_column("Creator", justify="left")
    table.add_column("Created Date", justify="right", style="cyan")
    table.add_column("Duration", justify="right", style="cyan")
    table.add_column("Status", justify="center")

    users = {
        _["_id"]: f"{_['firstName']} {_['lastName']} ({_['login']})"
        for _ in gc.listResource("user")
    }

    root_collection = _get_submission_collection(gc)
    params = {
        "sort": sort,
        "sortdir": sortDir,
        "parentType": "collection",
        "parentId": root_collection["_id"],
    }
    folders = []
    for folder in gc.listResource("folder", params, limit=head):
        created = dateutil.parser.parse(folder["created"]).astimezone(get_localzone())
        if since and created < since:
            continue
        # Nested deliberately: the inner test only means anything once --user
        # was given, and flattening hides that.
        if user:  # noqa: SIM102
            if folder["meta"].get("creator_id", "") != user_info["_id"]:
                continue
        # "canceling" counts as in-flight: the worker is still uploading.
        if folder["meta"].get("status", "").lower() in (
            "submitted",
            "processing",
            "canceling",
        ):
            updated = datetime.now(get_localzone())
        else:
            updated = dateutil.parser.parse(folder["updated"]).astimezone(
                get_localzone()
            )
        folders.append(folder)
        stages = folder["meta"].get("stages", [])
        image = image_summary(stages)
        requested_gb = folder["meta"].get("requested_memory_gb")
        volume_gb = folder["meta"].get("requested_disk_gb")
        table.add_row(
            folder["name"],
            folder["meta"].get("job_id", "N/A"),
            image,
            f"{requested_gb} GB" if requested_gb else "-",
            f"{volume_gb} GB" if volume_gb else "-",
            users.get(folder["meta"].get("creator_id", ""), "Unknown"),
            created.strftime("%Y-%m-%d %H:%M:%S %Z"),
            duration(
                created,
                updated,
            ),
            status_icon(folder["meta"].get("status", "unknown")),
        )

    if json:
        console.print(jsonlib.dumps(folders, indent=2))
    else:
        console.print(table)


@app.command(
    "get", help="Get details about a specific submission and/or download its files"
)
def get_submission(
    submission: Annotated[
        str, typer.Argument(help="The Job ID or name of the submission to retrieve")
    ],
    download: Annotated[
        list[SubmissionFile] | None,
        typer.Option(
            help="Optionally download a specific file associated with the submission",
            show_default=False,
        ),
    ] = None,
    json: Annotated[
        bool,
        typer.Option(
            help="Output submission details in JSON format", show_default=True
        ),
    ] = False,
    stdout: Annotated[
        bool,
        typer.Option(
            help="Print the stdout log to the console",
            show_default=True,
        ),
    ] = False,
    stderr: Annotated[
        bool,
        typer.Option(
            help="Print the stderr log to the console",
            show_default=True,
        ),
    ] = False,
) -> None:
    # Dummy implementation for demonstration purposes
    if not json:
        typer.echo("Getting a specific submission...")
    gc = client()
    root_collection = _get_submission_collection(gc)
    params = {
        "parentType": "collection",
        "parentId": root_collection["_id"],
    }
    if "-" in submission:
        params["name"] = submission
    else:
        params["jobId"] = submission

    folders = gc.get("/folder", parameters=params)
    folder = folders[0] if folders else None
    job = gc.get(f"/job/{folder['meta']['job_id']}") if folder else None

    if not folder:
        console.print(
            f"[bold red]❌ Error:[/bold red] Submission '{submission}' not found."
        )
        raise typer.Exit(code=1)

    if json:
        console.print(jsonlib.dumps(folder, indent=2))
        return

    # Build mapping from display name to file ID from submission metadata
    meta = folder.get("meta", {})
    file_id_map = {}
    for spec in SubmissionFiles.all():
        file_id = meta.get(spec.field_name)
        if file_id:
            file_id_map[spec.display_name] = file_id

    # Build mapping from API type to FileSpec for easy lookup
    api_type_to_spec = SubmissionFiles.by_api_type()

    if stdout:
        stdout_id = file_id_map.get("Run output log")
        if stdout_id:
            console.print("[bold]📄 Standard Output (stdout):[/bold]")
            cat_file(gc, stdout_id)
        else:
            console.print(
                "[bold yellow]⚠️  Warning:[/bold yellow] No stdout log available for this submission."
            )
        return

    if stderr:
        stderr_id = file_id_map.get("Run error log")
        if stderr_id:
            console.print("[bold]📄 Standard Error (stderr):[/bold]")
            cat_file(gc, stderr_id)
        else:
            console.print(
                "[bold yellow]⚠️  Warning:[/bold yellow] No stderr log available for this submission."
            )
        return

    items = gc.get("/item", parameters={"folderId": folder["_id"]})
    performances = {}
    for item in items:
        if item.get("meta", {}).get("type") != "performance_data":
            continue
        # Extract stage from "performance_data_stage_1.json"
        stage_num = item["name"].split("_")[-1].split(".")[0]
        try:
            performances[stage_num] = jsonlib.loads(
                gc.sendRestRequest(
                    "GET", f"item/{item['_id']}/download", jsonResp=False, stream=True
                ).content
            )
        # A missing or unreadable performance file degrades to "no data" rather
        # than sinking the whole submission view.
        except (
            girder_client.HttpError,
            requests.RequestException,
            jsonlib.JSONDecodeError,
        ):
            performances[stage_num] = None

    # 2. Display Core Summary
    summary_content = Text()
    summary_content.append("Status: ", style="bold")
    summary_content.append(f"{meta.get('status', 'N/A')}\n", style="yellow")
    if requested_gb := meta.get("requested_memory_gb"):
        summary_content.append("Requested size: ", style="bold")
        # What was asked for, which is not necessarily what the box had: a
        # deployment whose default flavour disagrees with the catalogue runs a
        # submission on hardware it did not request. The per-stage memory line
        # below reports what it actually got, so the two can be compared.
        summary_content.append(f"{requested_gb} GB\n", style="yellow")
    summary_content.append("Stages:\n", style="bold")
    stages = meta.get("stages", [])
    for i, stage in enumerate(stages):
        summary_content.append(f" {i+1}. ", style="bold")
        summary_content.append("Image: ", style="dim")
        summary_content.append(
            f"{stage.get('image_name', 'N/A')}:{stage.get('image_tag')}\n",
            style="magenta",
        )
        summary_content.append("    Main File: ", style="dim")
        summary_content.append(f"{stage.get('main_file', 'N/A')}\n", style="magenta")
        if performance := performances.get(str(i + 1)):
            # Derived and shown first, because it is the question an editor
            # actually has: did this run need the machine it was given? The two
            # halves are far apart in the raw dump below -- MaxMemoryUsage is a
            # top-level key, while the cap is buried inside the DockerRunArgs
            # JSON string -- so nobody reads them as a ratio unless it is
            # computed for them.
            if (used := memory_utilisation(performance)) is not None:
                peak, limit, percent = used
                summary_content.append("    Memory: ", style="dim")
                summary_content.append(
                    f"{convert_size(peak)} peak of {convert_size(limit)} allowed "
                    f"({percent})\n",
                    style="magenta",
                )
            summary_content.append("    Performance Metrics:\n", style="dim")
            for metric, value in performance.items():
                if metric.startswith("ImageRepo"):
                    continue
                if metric in ("MemTotal", "MaxMemoryUsage"):
                    try:
                        value = convert_size(value)
                    except ValueError:
                        value = "unknown"
                elif metric in ("StartedAt", "FinishedAt"):
                    value = (
                        dateutil.parser.parse(value)
                        .astimezone(get_localzone())
                        .strftime("%Y-%m-%d %H:%M:%S %Z")
                    )
                summary_content.append(f"      - {metric}: {value}\n", style="cyan")
    summary_content.append("Created: ", style="bold")
    created = dateutil.parser.parse(folder["created"]).astimezone(get_localzone())
    summary_content.append(
        f"{created.strftime('%Y-%m-%d %H:%M:%S %Z')}\n",
        style="cyan",
    )
    summary_content.append("Updated: ", style="bold")
    updated = dateutil.parser.parse(folder["updated"]).astimezone(get_localzone())
    summary_content.append(
        f"{updated.strftime('%Y-%m-%d %H:%M:%S %Z')}\n", style="cyan"
    )
    if creator_id := meta.get("creator_id"):
        creator = gc.get(f"/user/{creator_id}")
        summary_content.append("\nSubmitted by: ", style="bold")
        summary_content.append(
            f"{creator.get('firstName')} {creator.get('lastName')}", style="green"
        )

    summary_panel = Panel(
        summary_content,
        title="[bold white]📝 Submission Summary[/bold white]",
        border_style="blue",
    )
    console.print(summary_panel)

    if job:
        console.print("\n[bold]🔍 Main workflow job logs:[/bold]")
        for line in job.get("log", []):
            console.print(f"[dim]{line.strip()}[/dim]")

    # 3. Display File Downloads
    console.print(Padding("\n[bold]📦 Files Available for Download:[/bold]", (1, 0)))

    # Create rich Text objects for the file list
    file_list = []
    for item in items:
        api_type = item.get("meta", {}).get("type")
        spec = api_type_to_spec.get(api_type)

        if not spec:
            continue

        display_name = spec.display_name
        line = (
            f"[bold white] - {display_name}:[/bold white] [dim]{item['name']}[/dim] "
            f"(size: [dim]{convert_size(item['size'])}[/dim]) "
            f"(Girder Item ID: [dim]{item['_id']}[/dim])"
        )
        file_list.append(Text.from_markup(line))

    console.print(Columns(file_list, expand=True, equal=True))

    download = download or []
    cli_name_to_spec = SubmissionFiles.by_cli_name()

    # If 'all' is specified, download all available files
    if any(fetch.value == "all" for fetch in download):
        download_specs = [
            cli_name_to_spec[spec.cli_name] for spec in SubmissionFiles.all()
        ]
    else:
        download_specs = []
        for fetch in download:
            spec = cli_name_to_spec.get(fetch.value)
            if not spec:
                console.print(
                    f"[bold red]Unknown file type: '{fetch.value}'[/bold red]"
                )
                continue
            download_specs.append(spec)

    for spec in download_specs:
        file_id = file_id_map.get(spec.display_name)
        if not file_id:
            console.print(
                f"[bold red]File '{spec.display_name}' not available for download.[/bold red]"
            )
            continue

        console.print(f"Downloading [bold]{spec.display_name}[/bold]...")
        fobj = gc.get(f"/file/{file_id}")
        gc.downloadFile(file_id, fobj["name"])
