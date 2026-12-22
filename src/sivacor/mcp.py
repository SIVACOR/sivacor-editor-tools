"""SIVACOR as an MCP server: find images and limits, submit, watch, cancel, read results.

Every tool calls Girder's REST API as the connected user, with the OAuth token
girder-mcp-auth issued them; nothing here holds a credential of its own, so a
tool can never do what the user could not do in the web UI (12-D2 in
development_notes/12_mcp_server_plan.md). Configured by environment::

    GIRDER_URL      the Girder's public URL, which is the OAuth issuer
    MCP_URL         this server's URL, exactly as listed in mcp_auth.resource_servers
    GIRDER_API_URL  optional: reach Girder's API elsewhere (http://girder:8080/api/v1)
    HOST            optional: address to listen on (default 127.0.0.1)
    SIVACOR_MCP_SUBMITS_PER_HOUR  optional: per-user submit limit (default 10)

What is deliberately missing: a delete tool (12-D4), any way to pass a secret
(12-D5), and the TRO HMAC key in any form (12-D13). Each is a thing that, once
in a tool's arguments or output, is in the LLM provider's transcript.
"""

import contextlib
import json
import os
import threading
import time
from collections import defaultdict, deque
from typing import Literal
from urllib.parse import urlsplit

from girder_client import HttpError
from girder_mcp_auth.resource import GirderMCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .submission import SubmissionFiles

MCP_URL = os.environ["MCP_URL"]

#: 12-D9. The server's one-active-submission rule caps concurrency; this caps
#: churn, which MCP makes trivial (an agent "fixing" a package and resubmitting
#: in a loop). Counted per user, over the last hour, successful submits only.
SUBMITS_PER_HOUR = int(os.environ.get("SIVACOR_MCP_SUBMITS_PER_HOUR", "10"))

#: Largest text file whose content a tool returns. A TRO declaration lists
#: every artifact, so a big package makes a big one; past this it is a download.
MAX_TEXT_BYTES = 1024 * 1024

#: girder_jobs' statuses plus girder_worker's (82x).
JOB_STATUS = {
    0: "inactive",
    1: "queued",
    2: "running",
    3: "success",
    4: "error",
    5: "canceled",
    820: "fetching_input",
    821: "converting_input",
    822: "converting_output",
    823: "pushing_output",
    824: "canceling",
}
ACTIVE = {0, 1, 2}

WEB_UI = "the SIVACOR web interface"

mcp = GirderMCPServer(
    "SIVACOR",
    girder_url=os.environ["GIRDER_URL"],
    resource_url=MCP_URL,
    # 12-D8: one scope, asked for at sign-in, so no tool ever needs a second
    # consent screen.
    scopes=["sivacor"],
    api_url=os.environ.get("GIRDER_API_URL"),
    instructions=(
        "SIVACOR runs a researcher's replication package (code + data) in a "
        "curated Docker image and returns a signed TRO (Transparent Research "
        "Object) certifying the run. Typical flow: list_images and "
        "get_my_limits to choose a workflow; list_uploads to find the package "
        "the user uploaded in the web interface; submit; then get_status until "
        "it finishes, and get_artifacts. A submission often waits several "
        "minutes for a worker machine to start: that is normal, so keep "
        "polling get_status rather than cancelling. Secrets and deletion are "
        "only available in the web interface."
    ),
)

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@contextlib.contextmanager
def girder_errors(by_status=None):
    """Turn Girder's refusals into errors the agent can read.

    The SDK hides an unexpected exception's text from the client, which would
    leave an agent with "Error executing tool" for what is usually a precise
    Girder message ("You already have a submission in progress ..."). A status
    in ``by_status`` gets the text it maps to instead of Girder's.
    """
    by_status = by_status or {}
    try:
        yield
    except HttpError as exc:
        if exc.status in by_status:
            raise ToolError(by_status[exc.status]) from exc
        try:
            message = json.loads(exc.responseText)["message"]
        except (ValueError, TypeError, KeyError):
            message = exc.responseText or str(exc)
        raise ToolError(f"SIVACOR refused this (HTTP {exc.status}): {message}") from exc


def _submissions_collection_id(gc):
    found = gc.get("collection", parameters={"name": "Submissions"})
    for collection in found:
        if collection["name"] == "Submissions":
            return collection["_id"]
    raise ToolError("This SIVACOR has no Submissions collection.")


def _submission_folder(gc, job_id):
    """The job's submission folder, or None before a worker has created it."""
    found = gc.get(
        "folder",
        parameters={
            "parentType": "collection",
            "parentId": _submissions_collection_id(gc),
            "jobId": job_id,
        },
    )
    return found[0] if found else None


def _job_summary(job):
    return {
        "job_id": job["_id"],
        "title": job.get("title"),
        "status": JOB_STATUS.get(job.get("status"), str(job.get("status"))),
        "created": job.get("created"),
        "updated": job.get("updated"),
    }


def _log_lines(job):
    # Each entry is one write to the log, which may hold several lines.
    return "".join(job.get("log") or []).splitlines()


def _read_text(gc, file_id, limit=MAX_TEXT_BYTES, offset=0):
    """A text file's content from ``offset``, or None if more than ``limit`` bytes."""
    resp = gc.sendRestRequest(
        "GET",
        f"file/{file_id}/download",
        parameters={"offset": offset},
        stream=True,
        jsonResp=False,
    )
    data = b""
    for chunk in resp.iter_content(chunk_size=65536):
        data += chunk
        if len(data) > limit:
            resp.close()
            return None
    return data.decode("utf-8", errors="replace")


@mcp.tool(annotations=READ_ONLY)
def list_images() -> list[dict]:
    """The Docker images and tags a submission stage may run on.

    Each image lists the software inside it (e.g. stata, r, matlab, julia).
    A stage names one image_name and one of its tags.
    """
    gc = mcp.girder()
    with girder_errors():
        tags = gc.get("sivacor/image_tags")
        catalog = gc.get("sivacor/image_catalog")
    return [
        {
            "image_name": name,
            "software": catalog.get(name, {}).get("software", []),
            "tags": image_tags,
        }
        for name, image_tags in tags.items()
    ]


@mcp.tool(annotations=READ_ONLY)
def get_workflow_schema() -> dict:
    """The JSON schema SIVACOR validates a workflow against.

    The same schema the web interface's workflow export/import uses, without
    env_secrets: secrets can only be set in the web interface, so a workflow
    that needs them must be submitted from there.
    """
    gc = mcp.girder()
    with girder_errors():
        schema = gc.get("sivacor/workflow_schema")
    # 12-D5: offering the field would invite an agent to ask the user for a
    # secret, which then sits in the transcript before Girder refuses it.
    schema.get("properties", {}).pop("env_secrets", None)
    return schema


@mcp.tool(annotations=READ_ONLY)
def get_my_limits() -> dict:
    """How much memory and scratch disk this user's submissions may ask for.

    worker_sizes: the memory sizes (GB) on offer; only those with
    selectable=true may be requested, and "default" is what a submission gets
    if it asks for none. volumes: whether a scratch disk (for packages too
    large for the worker's own disk) may be requested, up to max_gb, rounded up
    to granularity_gb; max_gb 0 means this account is not approved for one.
    """
    gc = mcp.girder()
    with girder_errors():
        sizes = gc.get("sivacor/worker_sizes")
        volumes = gc.get("sivacor/volume_quota")
    return {"worker_sizes": sizes, "volumes": volumes}


@mcp.tool(annotations=READ_ONLY)
def list_uploads() -> list[dict]:
    """The replication packages this user has uploaded and not yet submitted.

    Packages are uploaded in the SIVACOR web interface. Submitting one moves it
    out of this list, so a package that has been submitted before must be
    uploaded again to run again. Pass a file_id from here to submit.
    """
    gc = mcp.girder()
    user_id = get_access_token().subject
    with girder_errors():
        name = gc.get("system/public_settings").get(
            "sivacor.uploads_folder_name", "Uploads"
        )
        folders = gc.get(
            "folder",
            parameters={"parentType": "user", "parentId": user_id, "name": name},
        )
        if not folders:
            return []
        uploads = []
        for item in gc.listItem(folders[0]["_id"]):
            # submit_job takes a file id, not an item id.
            for f in gc.get(f"item/{item['_id']}/files"):
                uploads.append(
                    {
                        "file_id": f["_id"],
                        "name": f["name"],
                        "size_bytes": f["size"],
                        "uploaded": f.get("created"),
                    }
                )
    return uploads


# Mirrors girder-sivacor's stage_schema (rest.py) minus env_secrets, with
# extra="forbid" throughout: the SDK otherwise drops an argument it does not
# know, and a workflow silently stripped of a field runs as something the user
# did not ask for.
class Stage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_name: str = Field(description="An image_name from list_images.")
    image_tag: str = Field(description="One of that image's tags.")
    main_file: str = Field(
        description="Path, within the package, of the script this stage runs "
        "(e.g. 'code/main.do', 'main.R')."
    )
    network_isolation: bool = Field(
        default=False,
        description="Run with no network access. Certified in the TRO when true.",
    )


class Resources(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory_gb: int | None = Field(
        default=None,
        ge=1,
        description="A selectable worker size from get_my_limits; omit for the default.",
    )
    disk_gb: int | None = Field(
        default=None,
        ge=1,
        description="Scratch disk, only if get_my_limits allows one; omit for none.",
    )


class Workflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stages: list[Stage] = Field(
        min_length=1,
        description="Run in order, in one workspace, on one machine.",
    )
    resources: Resources | None = None
    keyed_hashing: bool | None = Field(
        default=None,
        description="Make the TRO's file hashes keyed (HMAC), so hashes of "
        "confidential files reveal nothing without the key. The user downloads "
        "the key from the web interface.",
    )

    @model_validator(mode="before")
    @classmethod
    def _no_secrets(cls, data):
        # 12-D5. Girder refuses these from an MCP token too; refusing here says
        # why before anything is sent, instead of "extra inputs not permitted".
        if isinstance(data, dict) and "env_secrets" in data:
            raise ValueError(
                "Secrets cannot be submitted through an AI assistant, because "
                "what it sends is seen by its language model. Submit this "
                f"workflow from {WEB_UI} instead."
            )
        return data


_recent_submits: dict[str, deque] = defaultdict(deque)
_submits_lock = threading.Lock()


def _check_rate(user_id):
    now = time.monotonic()
    with _submits_lock:
        recent = _recent_submits[user_id]
        while recent and now - recent[0] > 3600:
            recent.popleft()
        if len(recent) >= SUBMITS_PER_HOUR:
            wait = int(3600 - (now - recent[0])) // 60 + 1
            raise ToolError(
                f"Submission limit reached: at most {SUBMITS_PER_HOUR} submissions "
                f"an hour through an AI assistant. Try again in about {wait} "
                f"minutes, or submit from {WEB_UI}."
            )


def _record_submit(user_id):
    with _submits_lock:
        _recent_submits[user_id].append(time.monotonic())


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def submit(file_id: str, workflow: Workflow) -> dict:
    """Submit an uploaded replication package to run.

    file_id comes from list_uploads. workflow follows get_workflow_schema, so
    a workflow exported from the web interface can be passed as it is, as long
    as it sets no secrets: a workflow needing secrets (environment variables
    such as API keys) must be submitted from the web interface.

    A user may have one submission in progress at a time. Returns the job_id
    that get_status takes.
    """
    user_id = get_access_token().subject
    _check_rate(user_id)

    gc = mcp.girder()
    # Open item 4: submitting moves the file out of Uploads, after which the
    # same id is refused with a bare 403 an agent would otherwise retry.
    with girder_errors(
        {
            403: (
                "This file cannot be submitted: it is no longer among the "
                "user's uploads, usually because it was already submitted. "
                f"Upload the package again in {WEB_UI}, then use list_uploads."
            )
        }
    ):
        job = gc.post(
            "sivacor/submit_job",
            parameters={"id": file_id},
            json=workflow.model_dump(exclude_none=True),
        )
    _record_submit(user_id)
    return {
        **_job_summary(job),
        "next": "Call get_status with this job_id. Waiting several minutes "
        "for a worker machine before the run starts is normal.",
    }


@mcp.tool(annotations=READ_ONLY)
def get_status(job_id: str) -> dict:
    """Where a submission is: waiting, running (and which step), or finished.

    waiting_for_worker=true means SIVACOR is starting a machine for it, which
    routinely takes several minutes: keep polling (every minute or so), do not
    cancel. On failure, failed_step and log_tail say what went wrong;
    get_logs has more.
    """
    gc = mcp.girder()
    with girder_errors():
        job = gc.get(f"job/{job_id}")
        if job.get("type") != "sivacor_submission":
            raise ToolError(f"{job_id} is not a SIVACOR submission.")
        folder = _submission_folder(gc, job_id)
        steps = gc.get(f"job/{job_id}/children")
    active = job.get("status") in ACTIVE
    status = {
        **_job_summary(job),
        # The worker creates the folder in prepare_submission, its first step,
        # so an active job without one has not reached a worker yet
        # (JobMonitor.svelte's isAwaitingWorker).
        "waiting_for_worker": active and folder is None,
        # Title, status and times only: a child job's args carry the
        # submission's internals, none of which an agent needs (12-P4 check 1).
        "steps": [
            {
                "title": step.get("title"),
                "status": JOB_STATUS.get(step.get("status"), str(step.get("status"))),
                "updated": step.get("updated"),
            }
            for step in steps
        ],
    }
    if folder is not None:
        meta = folder.get("meta", {})
        # processing / canceling / completed / failed. "canceling" means the
        # cancel was accepted and the worker is still saving the run's output.
        status["submission_status"] = meta.get("status")
        status["submission_name"] = folder["name"]
        status["requested_memory_gb"] = meta.get("requested_memory_gb")
        if meta.get("requested_disk_gb"):
            status["requested_disk_gb"] = meta["requested_disk_gb"]
    if status["waiting_for_worker"]:
        status["note"] = (
            "Waiting for a worker machine to start. This normally takes "
            "minutes; the submission is not stuck. Poll again later."
        )
    if job.get("status") == 4:
        status["failed_step"] = job.get("meta", {}).get("sivacorFailedStep")
        status["log_tail"] = _log_lines(job)[-20:]
    return status


@mcp.tool(annotations=READ_ONLY)
def get_logs(
    job_id: str,
    source: Literal["job", "stdout", "stderr"] = "job",
    lines: int = 100,
) -> dict:
    """The last lines of a submission's log.

    source="job" is SIVACOR's own narration (steps, and why a run failed),
    available at any time. "stdout"/"stderr" are the analysis's own output,
    available once the run has finished.
    """
    lines = max(1, min(lines, 2000))
    gc = mcp.girder()
    with girder_errors():
        job = gc.get(f"job/{job_id}")
        if source == "job":
            text = _log_lines(job)
        else:
            folder = _submission_folder(gc, job_id)
            file_id = (folder or {}).get("meta", {}).get(f"{source}_file_id")
            if not file_id:
                note = (
                    f"No {source} yet: it is saved when the run finishes."
                    if job.get("status") in ACTIVE
                    else f"This run saved no {source}, usually because it failed "
                    "before the analysis started; source='job' says why."
                )
                return {
                    "job_id": job_id,
                    "source": source,
                    "available": False,
                    "note": note,
                }
            # Only the end of a big log is read: that is where a failure is.
            size = gc.get(f"file/{file_id}")["size"]
            offset = max(0, size - MAX_TEXT_BYTES)
            content = _read_text(gc, file_id, offset=offset)
            text = content.splitlines()
            if offset:
                text = text[1:]  # the first line is cut mid-way
    return {
        "job_id": job_id,
        "source": source,
        "total_lines": len(text),
        "lines": text[-lines:],
    }


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=False))
def cancel(job_id: str) -> dict:
    """Cancel a submission that is waiting or running.

    Only when the user asks for it: waiting for a worker is normal and is not
    a reason to cancel. The submission and its partial output are kept;
    get_status shows submission_status "canceling" for a few seconds while the
    worker saves it, then "failed".
    """
    gc = mcp.girder()
    with girder_errors():
        # SIVACOR's own route: core's PUT /job/:id/cancel refuses MCP tokens
        # (12-D11).
        job = gc.put(f"sivacor/job/{job_id}/cancel")
    return _job_summary(job)


@mcp.tool(annotations=READ_ONLY)
def list_submissions(limit: int = 20) -> list[dict]:
    """This user's submissions, newest first."""
    gc = mcp.girder()
    with girder_errors():
        jobs = gc.get(
            "job",
            parameters={
                "types": json.dumps(["sivacor_submission"]),
                "sort": "created",
                "sortdir": -1,
                "limit": max(1, min(limit, 100)),
            },
        )
    return [_job_summary(job) for job in jobs]


#: What get_artifacts reports. The HMAC key is not among them (12-D13).
ARTIFACTS = [spec for spec in SubmissionFiles.all() if spec is not SubmissionFiles.KEY]
#: Returned whole when asked for: the rest are binary or a whole package.
TEXT_ARTIFACTS = {SubmissionFiles.TRO.field_name}


@mcp.tool(annotations=READ_ONLY)
def get_artifacts(job_id: str, include_tro: bool = True) -> dict:
    """The results of a finished submission.

    Lists the files SIVACOR produced (the replicated package, the TRO
    declaration, its signature and timestamp, the run's output logs) and, with
    include_tro, returns the TRO declaration itself (JSON-LD). Files download
    from the web interface; logs read through get_logs.
    """
    gc = mcp.girder()
    with girder_errors():
        folder = _submission_folder(gc, job_id)
        if folder is None:
            raise ToolError(
                "This submission has no results yet: a worker has not started it."
            )
        meta = folder.get("meta", {})
        files = []
        declaration = None
        for spec in ARTIFACTS:
            if not (file_id := meta.get(spec.field_name)):
                continue
            fobj = gc.get(f"file/{file_id}")
            files.append(
                {
                    "kind": spec.display_name,
                    "name": fobj["name"],
                    "size_bytes": fobj["size"],
                }
            )
            if include_tro and spec.field_name in TEXT_ARTIFACTS:
                declaration = _read_text(gc, file_id)
    result = {
        "job_id": job_id,
        "submission_name": folder["name"],
        "submission_status": meta.get("status"),
        "files": files,
        # No download links: a link carrying the token would put a live
        # credential in the transcript, and tickets are 12-P3.
        "download": f"Download files from {WEB_UI}.",
    }
    if include_tro and meta.get(SubmissionFiles.TRO.field_name):
        result["tro_declaration"] = (
            json.loads(declaration)
            if declaration is not None
            else "Too large to return here; download it from the web interface."
        )
    # 12-D13: that the key exists is useful to say; nothing that reaches it is.
    if meta.get(SubmissionFiles.KEY.field_name):
        result["hmac_key"] = (
            "This TRO uses keyed hashes. Its key is private and downloads only "
            f"from {WEB_UI}."
        )
    return result


def main():
    url = urlsplit(MCP_URL)
    mcp.run(
        "streamable-http",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=url.port or 8000,
        streamable_http_path=url.path or "/",
    )


if __name__ == "__main__":
    main()
