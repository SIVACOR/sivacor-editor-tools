"""SIVACOR as an MCP server: find images and limits, upload, submit, watch, cancel, read results.

Every tool calls Girder's REST API as the connected user, with the OAuth token
girder-mcp-auth issued them; nothing here holds a credential of its own, so a
tool can never do what the user could not do in the web UI (12-D2 in
development_notes/12_mcp_server_plan.md). Configured by environment::

    GIRDER_URL      the Girder's public URL, which is the OAuth issuer
    MCP_URL         this server's URL, exactly as listed in mcp_auth.resource_servers
    GIRDER_API_URL  optional: reach Girder's API elsewhere (http://girder:8080/api/v1)
    HOST            optional: address to listen on (default 127.0.0.1)
    PORT            optional: port to listen on (default 8000). Not MCP_URL's
                    port, which is the public one a proxy answers on.

What is deliberately missing: a delete tool (12-D4), any way to pass a secret
(12-D5), and the TRO HMAC key in any form (12-D13). Each is a thing that, once
in a tool's arguments or output, is in the LLM provider's transcript.
"""

import asyncio
import contextlib
import json
import os
import secrets
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlsplit

import httpx
from girder_client import HttpError
from girder_mcp_auth.resource import GirderMCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .lib import JOB_STATUS, find_submission_folder, get_submission_collection
from .submission import SubmissionFiles

MCP_URL = os.environ["MCP_URL"]

#: How much of the end of a stdout/stderr get_logs reads. Only the last
#: ``lines`` of it are returned; this bounds what the server downloads.
MAX_LOG_BYTES = 1024 * 1024

#: Largest TRO declaration get_artifacts returns. It lists every artifact, so a
#: big package makes a big one, and a tool result is read whole into the
#: client's context: 64 KiB is already ~20k tokens. Past this it is a download.
MAX_TRO_BYTES = 64 * 1024

#: Statuses of a job that has not finished: girder_jobs' inactive, queued and
#: running, and girder_worker's 82x, which a job passes through mid-run --
#: 824 (canceling) included, since the worker is still saving the run then.
ACTIVE = {0, 1, 2, 820, 821, 822, 823, 824}

WEB_UI = "the SIVACOR web interface"

#: Bytes per PUT of a ticket upload. Each piece is its own request because
#: Traefik v3 cuts any request it has been reading for 60 s (the entrypoint's
#: respondingTimeouts.readTimeout default), and one multi-GB PUT takes minutes.
#: 16 MiB fits in that window down to ~2.3 Mbit/s of upload bandwidth.
UPLOAD_PIECE = 16 * 1024 * 1024

#: How long a download link works. The token behind it may end it sooner.
DOWNLOAD_SECONDS = 15 * 60

#: How long an expired ticket is remembered, only so that using it says how to
#: continue rather than a bare "unknown ticket".
TICKET_GRACE = 24 * 3600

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
        "the user uploaded in the web interface, or create_upload to upload one "
        "from a shell; submit; then get_status until it finishes, and "
        "get_artifacts. A submission often waits several "
        "minutes for a worker machine to start: that is normal, so keep "
        "polling get_status rather than cancelling. Secrets and deletion are "
        "only available in the web interface."
    ),
)

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@contextlib.contextmanager
def girder_errors(hints=None):
    """Turn Girder's refusals into errors the agent can read.

    The SDK hides an unexpected exception's text from the client, which would
    leave an agent with "Error executing tool" for what is usually a precise
    Girder message ("You already have a submission in progress ..."). A status
    in ``hints`` gets that text appended to Girder's, never in place of it: one
    status can mean several things, and only Girder's message says which.
    """
    hints = hints or {}
    try:
        yield
    except HttpError as exc:
        try:
            message = json.loads(exc.responseText)["message"]
        except (ValueError, TypeError, KeyError):
            message = exc.responseText or str(exc)
        text = f"SIVACOR refused this (HTTP {exc.status}): {message}"
        if exc.status in hints:
            text += f" {hints[exc.status]}"
        raise ToolError(text) from exc


@contextlib.contextmanager
def girder(hints=None):
    """A Girder client acting as the caller, on one connection for the whole tool.

    Without the session every request opens its own connection, and most tools
    make several in a row.
    """
    gc = mcp.girder()
    with gc.session(), girder_errors(hints):
        yield gc


def _get_each(gc, paths):
    """GET each path, concurrently, and return the answers in order.

    For a tool's per-item lookups, which in sequence cost one round trip each.
    The threads share gc's session: requests' connection pool is thread-safe
    and holds ten connections, more than this ever uses.
    """
    if not paths:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(paths))) as pool:
        return list(pool.map(gc.get, paths))


_collection_id = None


def _resolve_collection_id(gc):
    try:
        return get_submission_collection(gc)["_id"]
    except LookupError as exc:
        raise ToolError(f"This SIVACOR has no submissions collection: {exc}") from None


def _submission_folder(gc, job_id):
    """The job's submission folder, or None before a worker has created it.

    The collection id is cached, so get_status polls cost one request. It is
    re-resolved on a miss, because a stale id -- a reset database, a recreated
    collection -- misses too, and would otherwise read as "waiting for a
    worker" forever, which the agent is told to wait out rather than cancel.
    A miss before the worker starts thus costs two more requests.
    """
    global _collection_id
    if _collection_id is None:
        _collection_id = _resolve_collection_id(gc)
    folder = find_submission_folder(gc, _collection_id, job_id=job_id)
    if folder is None:
        fresh = _resolve_collection_id(gc)
        if fresh != _collection_id:
            _collection_id = fresh
            folder = find_submission_folder(gc, fresh, job_id=job_id)
    return folder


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


def _read_bytes(gc, file_id, limit, offset=0):
    """A file's bytes from ``offset``, or None if more than ``limit`` of them.

    Callers check the file's size first, so the limit is a backstop for a file
    that grew between the two requests, not the usual way out.
    """
    resp = gc.sendRestRequest(
        "GET",
        f"file/{file_id}/download",
        parameters={"offset": offset},
        stream=True,
        jsonResp=False,
    )
    data = bytearray()
    for chunk in resp.iter_content(chunk_size=65536):
        data += chunk
        if len(data) > limit:
            resp.close()
            return None
    return bytes(data)


def _tail_lines(data, cut):
    """``data``'s lines, given that it starts one byte before a cut mid-file.

    That extra byte says whether the cut fell on a line boundary. If not, the
    first line is a fragment and is dropped -- unless it is all there is, as
    with a log ending in one very long line (a progress bar, say), where a
    fragment beats returning nothing.
    """
    if not cut:
        return data.decode("utf-8", errors="replace").splitlines()
    before, data = data[:1], data[1:]
    if before != b"\n":
        _, newline, rest = data.partition(b"\n")
        if newline and rest:
            data = rest
    return data.decode("utf-8", errors="replace").splitlines()


@mcp.tool(annotations=READ_ONLY)
def list_images() -> list[dict]:
    """The Docker images and tags a submission stage may run on.

    Each image lists the software inside it (e.g. stata, r, matlab, julia).
    A stage names one image_name and one of its tags.
    """
    with girder() as gc:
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
    with girder() as gc:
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
    with girder() as gc:
        sizes = gc.get("sivacor/worker_sizes")
        volumes = gc.get("sivacor/volume_quota")
    return {"worker_sizes": sizes, "volumes": volumes}


def _uploads_folder_id(gc):
    """The caller's Uploads folder, which the plugin creates with the account."""
    name = gc.get("system/public_settings").get(
        "sivacor.uploads_folder_name", "Uploads"
    )
    folders = gc.get(
        "folder",
        parameters={
            "parentType": "user",
            "parentId": get_access_token().subject,
            "name": name,
        },
    )
    return folders[0]["_id"] if folders else None


@mcp.tool(annotations=READ_ONLY)
def list_uploads() -> list[dict]:
    """The replication packages this user has uploaded and not yet submitted.

    Packages are uploaded in the SIVACOR web interface, or with create_upload.
    Submitting one moves it out of this list, so a package that has been
    submitted before must be uploaded again to run again. Pass a file_id from
    here to submit.
    """
    with girder() as gc:
        folder_id = _uploads_folder_id(gc)
        if folder_id is None:
            return []
        items = list(gc.listItem(folder_id))
        # submit_job takes a file id, not an item id.
        files = _get_each(gc, [f"item/{item['_id']}/files" for item in items])
    return [
        {
            "file_id": f["_id"],
            "name": f["name"],
            "size_bytes": f["size"],
            "uploaded": f.get("created"),
        }
        for item_files in files
        for f in item_files
    ]


# The fields of girder-sivacor's stage_schema (rest.py) an agent most needs
# described, minus env_secrets. Not the authority on what a workflow may hold:
# extra="allow" passes any other field through, and submit checks every field
# against the live schema (_unknown_fields). So a field the backend adds works
# without a release here, and one it does not know is refused by name rather
# than dropped -- the SDK's default, which would run a workflow stripped of
# something the user asked for.
class Stage(BaseModel):
    model_config = ConfigDict(extra="allow")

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
    model_config = ConfigDict(extra="allow")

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
    model_config = ConfigDict(extra="allow")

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
        # why before anything is sent. An empty list sets no secrets, and the
        # web UI writes one into every workflow it exports, so it is dropped.
        if isinstance(data, dict) and "env_secrets" in data:
            if data["env_secrets"]:
                raise ValueError(
                    "Secrets cannot be submitted through an AI assistant, because "
                    "what it sends is seen by its language model. Submit this "
                    f"workflow from {WEB_UI} instead."
                )
            data = {k: v for k, v in data.items() if k != "env_secrets"}
        return data


def _unknown_fields(value, schema, path="workflow"):
    """Where ``value`` has a field ``schema`` does not define, as paths.

    Walks only the object/array structure. Types and values are Girder's to
    check, and it does, but it ignores an unknown top-level field rather than
    refusing it, so an unknown field has to be caught here.
    """
    if isinstance(value, dict) and "properties" in schema:
        props = schema["properties"]
        found = []
        for key, sub in value.items():
            if key not in props:
                found.append(f"{path}.{key}")
            else:
                found += _unknown_fields(sub, props[key], f"{path}.{key}")
        return found
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [
            field
            for i, sub in enumerate(value)
            for field in _unknown_fields(sub, schema["items"], f"{path}[{i}]")
        ]
    return []


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def submit(file_id: str, workflow: Workflow) -> dict:
    """Submit an uploaded replication package to run.

    file_id comes from list_uploads. workflow follows get_workflow_schema, so
    a workflow exported from the web interface can be passed as it is, as long
    as it sets no secrets: a workflow needing secrets (environment variables
    such as API keys) must be submitted from the web interface.

    A user may have one submission in progress at a time, and a limited
    number an hour through an AI assistant. Returns the job_id that
    get_status takes.
    """
    # The hourly limit (12-D9) is Girder's, not this server's: an MCP token
    # can call submit_job directly, and a count kept here would reset on every
    # restart. Its 429 says when to try again and reaches the agent as is.
    # Open item 4: submitting moves the file out of Uploads, after which the
    # same id is refused with a bare 403 an agent would otherwise retry. The
    # same 403 ("Admin access denied") also answers a file the user can read
    # but did not upload, so the hint names both rather than guessing.
    hints = {
        403: (
            "A file can be submitted only while it is in the user's own "
            "uploads: one already submitted has moved out of them, and one "
            "someone else uploaded never was. Use a file_id from list_uploads; "
            f"to run a package again, upload it again in {WEB_UI}."
        )
    }
    body = workflow.model_dump(exclude_none=True)
    with girder(hints) as gc:
        if unknown := _unknown_fields(body, gc.get("sivacor/workflow_schema")):
            raise ToolError(
                f"SIVACOR does not know {', '.join(unknown)}; nothing was "
                "submitted. get_workflow_schema lists the fields a workflow may have."
            )
        job = gc.post("sivacor/submit_job", parameters={"id": file_id}, json=body)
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
    cancel. On failure or cancellation, log_tail (and on failure usually
    failed_step) says why it stopped; get_logs has more.
    """
    with girder() as gc:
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
    # Failed or canceled: either way the agent needs to be told why it stopped,
    # and the job log is where SIVACOR says so.
    if job.get("status") in (4, 5):
        if failed_step := job.get("meta", {}).get("sivacorFailedStep"):
            status["failed_step"] = failed_step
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
    with girder() as gc:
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
            # One byte more than the window, to see whether the cut falls on a
            # line boundary (_tail_lines).
            size = gc.get(f"file/{file_id}")["size"]
            # A file of exactly MAX_LOG_BYTES + 1 is read whole: there is no
            # byte before the window to read, so it is not cut.
            cut = size > MAX_LOG_BYTES + 1
            offset = size - MAX_LOG_BYTES - 1 if cut else 0
            data = _read_bytes(gc, file_id, limit=MAX_LOG_BYTES + 1, offset=offset)
            if data is None:
                raise ToolError(f"The {source} grew while it was read; try again.")
            text = _tail_lines(data, cut)
            if cut:
                return {
                    "job_id": job_id,
                    "source": source,
                    "truncated": True,
                    "note": f"The {source} is {size} bytes; only its last "
                    f"{MAX_LOG_BYTES} were read, so earlier lines are not counted.",
                    "lines": text[-lines:],
                }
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
    with girder() as gc:
        # SIVACOR's own route: core's PUT /job/:id/cancel refuses MCP tokens
        # (12-D11).
        job = gc.put(f"sivacor/job/{job_id}/cancel")
    return _job_summary(job)


@mcp.tool(annotations=READ_ONLY)
def list_submissions(limit: int = 20) -> list[dict]:
    """This user's submissions, newest first."""
    with girder() as gc:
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


@mcp.tool(annotations=READ_ONLY)
def get_artifacts(job_id: str, include_tro: bool = False) -> dict:
    """The results of a finished submission.

    Lists the files SIVACOR produced (the replicated package, the TRO
    declaration, its signature and timestamp, the run's output logs). With
    include_tro=true it also returns the TRO declaration itself (JSON-LD), if
    it is small enough; it lists every file in the package, so it is often
    large. Ask for it only when its contents are needed. Files download from
    the web interface; logs read through get_logs.
    """
    with girder() as gc:
        folder = _submission_folder(gc, job_id)
        if folder is None:
            raise ToolError(
                "This submission has no results yet: a worker has not started it."
            )
        meta = folder.get("meta", {})
        present = [spec for spec in ARTIFACTS if meta.get(spec.field_name)]
        fobjs = _get_each(gc, [f"file/{meta[spec.field_name]}" for spec in present])
        files = [
            {"kind": spec.display_name, "name": f["name"], "size_bytes": f["size"]}
            for spec, f in zip(present, fobjs)
        ]
        declaration = None
        tro = next(
            (f for spec, f in zip(present, fobjs) if spec is SubmissionFiles.TRO), None
        )
        # Its size is known already, so one too big is never downloaded.
        if include_tro and tro is not None and tro["size"] <= MAX_TRO_BYTES:
            declaration = _read_bytes(gc, tro["_id"], limit=MAX_TRO_BYTES)
    result = {
        "job_id": job_id,
        "submission_name": folder["name"],
        "submission_status": meta.get("status"),
        "files": files,
        # No links here: each is a credential for a while, so one is made only
        # for a file someone asked for (get_download_link).
        "download": "get_download_link gives a short-lived link to any of these "
        f"files; they also download from {WEB_UI}.",
    }
    if include_tro and meta.get(SubmissionFiles.TRO.field_name):
        result["tro_declaration"] = (
            json.loads(declaration)
            if declaration is not None
            else f"Larger than {MAX_TRO_BYTES} bytes, too large to return "
            f"here; download it from {WEB_UI}."
        )
    # 12-D13: that the key exists is useful to say; nothing that reaches it is.
    if meta.get(SubmissionFiles.KEY.field_name):
        result["hmac_key"] = (
            "This TRO uses keyed hashes. Its key is private and downloads only "
            f"from {WEB_UI}."
        )
    return result


# Tickets (12-D6, 12-P3): files never travel through tool arguments, so a tool
# hands out a URL on this server and the bytes go there instead, relayed to
# Girder as the user with the token of the tool call that made the ticket. The
# URL is therefore a credential, and it lands in the transcript: each is
# unguessable, does one thing (append to one upload, or read one file), and
# ends with that token or sooner. They live in this process's memory, which is
# why the service runs one replica anyway; a restart forgets them, and an upload
# then resumes from a new ticket.


@dataclass
class Ticket:
    token: str
    expires: float
    #: An upload's: the Girder upload it appends to, how big it will be, and
    #: how much of it Girder holds.
    upload_id: str | None = None
    name: str | None = None
    size: int = 0
    received: int = 0
    #: A download's: the file it reads.
    file_id: str | None = None
    #: Why it stopped working before it expired, if it did.
    ended: str | None = None


_tickets: dict[str, Ticket] = {}
#: One piece at a time per upload, across all its tickets: Girder appends at
#: whatever its temp file holds, so two pieces at once would both land.
_upload_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_http = None


def _client():
    # Created on first use, inside the server's event loop.
    global _http
    if _http is None:
        # No read timeout: a download is streamed for as long as it takes, and
        # Girder answers a final upload piece only once the file is stored.
        _http = httpx.AsyncClient(
            base_url=mcp.api_url, timeout=httpx.Timeout(60, read=None)
        )
    return _http


def _issue(ticket):
    now = time.time()
    # Tools may run in worker threads, so iterate over copies and tolerate a
    # key another thread removed first.
    for key, old in list(_tickets.items()):
        if old.expires + TICKET_GRACE < now:
            _tickets.pop(key, None)
            lock = _upload_locks.get(old.upload_id)
            if lock is not None and not lock.locked():
                _upload_locks.pop(old.upload_id, None)
    if ticket.upload_id:
        _end_upload_tickets(
            ticket.upload_id,
            "A newer create_upload replaced this link; run the command it gave.",
        )
    key = secrets.token_urlsafe(32)
    _tickets[key] = ticket
    return key


def _end_upload_tickets(upload_id, why):
    """End every ticket for this upload: one at a time appends to it, and the
    newest is the one whose idea of the offset is right."""
    for old in list(_tickets.values()):
        if old.upload_id == upload_id and not old.ended:
            old.ended = why


def _ticket_url(kind, key):
    parts = urlsplit(MCP_URL)
    return f"{parts.scheme}://{parts.netloc}/{kind}/{key}"


def _token_expiry(seconds=None):
    """When a ticket made now must end: with the caller's token, or sooner."""
    token = get_access_token()
    end = token.expires_at or time.time() + 3600
    if seconds is not None:
        end = min(end, time.time() + seconds)
    return token.token, end


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _upload_command(url, name, size, offset):
    """A bash loop PUTting the file to ``url`` in UPLOAD_PIECE pieces from ``offset``.

    tail, head and curl, because they are on every machine an agent has a
    shell on (Git Bash included). tail -c +N seeks to any byte, which matters:
    a resumed upload continues from wherever an interrupted piece stopped,
    not from a piece boundary. --data-binary @- reads each piece whole, so
    curl sends a Content-Length, which the ticket requires.
    """
    shown = "".join(c for c in name if c.isprintable() and c != "'")
    return (
        f"f='<local path to {shown}>'; u='{url}'; s={size}; o={offset}\n"
        'if [ "$(wc -c < "$f")" -ne "$s" ]; then echo "size differs from $s"; else\n'
        '  while [ "$o" -lt "$s" ]; do\n'
        f'    tail -c +$((o + 1)) "$f" | head -c {UPLOAD_PIECE} |\n'
        "      curl -sS --fail-with-body -X PUT -H 'Content-Type: application/octet-stream' "
        '--data-binary @- "$u?offset=$o" || break\n'
        f"    o=$((o + {UPLOAD_PIECE})); echo\n"
        "  done\n"
        "fi"
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
def create_upload(name: str, size_bytes: int, upload_id: str | None = None) -> dict:
    """Upload a replication package from the user's machine, with a shell command.

    For a client that can run shell commands (bash, with curl), such as
    Claude Code; without one, the user uploads in the SIVACOR web interface
    and list_uploads finds it. name is the file name to store it under,
    size_bytes its exact size. Returns a command: put the file's local path in
    its first line and run it. The file goes in pieces, so it can take as long
    as it needs; the last piece's answer gives the file_id to submit, once
    SIVACOR has checked it stored every byte.

    The command works until expires_at. If it stops early -- expired, or
    interrupted -- call this again with the same name and size_bytes and the
    upload_id from before, and run the new command: it continues where the
    upload stopped.
    """
    if size_bytes < 1:
        raise ToolError("size_bytes must be the file's size, at least 1 byte.")
    with girder() as gc:
        if upload_id is None:
            folder_id = _uploads_folder_id(gc)
            if folder_id is None:
                raise ToolError(
                    f"This account has no uploads folder; sign in to {WEB_UI} once."
                )
            upload = gc.post(
                "file",
                parameters={
                    "parentType": "folder",
                    "parentId": folder_id,
                    "name": name,
                    "size": size_bytes,
                    "mimeType": "application/octet-stream",
                },
            )
            upload_id, received = upload["_id"], 0
        else:
            # Girder answers only the user who started the upload.
            with girder_errors(
                {
                    400: "That upload has finished (list_uploads has the file), "
                    "or was never started by this user. Call create_upload "
                    "without upload_id to start a new one."
                }
            ):
                held = gc.get("file/offset", parameters={"uploadId": upload_id})
            received = held["offset"]
            if received >= size_bytes:
                raise ToolError(
                    f"Upload {upload_id} already holds {received} bytes; size_bytes "
                    "must be the size it was started with."
                )
    token, expires = _token_expiry()
    key = _issue(
        Ticket(
            token=token,
            expires=expires,
            upload_id=upload_id,
            name=name,
            size=size_bytes,
            received=received,
        )
    )
    return {
        "upload_id": upload_id,
        "starts_at_byte": received,
        "expires_at": _iso(expires),
        "command": _upload_command(
            _ticket_url("upload", key), name, size_bytes, received
        ),
        "note": "Each piece prints a line of progress; the last prints file_id "
        "and whether the upload is complete. The URL in the command lets anyone "
        "holding it add to this upload until it expires, and nothing else.",
    }


#: What get_download_link may link to. The HMAC key is not among them (12-D13).
DOWNLOADABLE = {spec.cli_name: spec for spec in ARTIFACTS}


@mcp.tool(annotations=READ_ONLY)
def get_download_link(
    job_id: str,
    file: Literal["ReplPack", "tro", "sig", "tsr", "stdout", "stderr"],
) -> dict:
    """A short-lived link to download one of a submission's result files.

    file: ReplPack (the replicated package), tro (TRO declaration), sig (its
    signature), tsr (its trusted timestamp), stdout or stderr (the run's
    output). The link works in a browser or with curl -OJ, without signing in,
    for about 15 minutes; give it only to the user. The TRO's HMAC key, if
    there is one, downloads only from the web interface.
    """
    spec = DOWNLOADABLE[file]
    with girder() as gc:
        # Says "no such submission" for one that is not, rather than "no such
        # file", which is all the folder lookup alone could tell.
        if gc.get(f"job/{job_id}").get("type") != "sivacor_submission":
            raise ToolError(f"{job_id} is not a SIVACOR submission.")
        folder = _submission_folder(gc, job_id)
        file_id = ((folder or {}).get("meta") or {}).get(spec.field_name)
        if not file_id:
            raise ToolError(f"This submission has no {spec.display_name} (yet).")
        # Checks the caller may read it now, rather than when the link is used.
        fobj = gc.get(f"file/{file_id}")
    token, expires = _token_expiry(DOWNLOAD_SECONDS)
    key = _issue(Ticket(token=token, expires=expires, file_id=file_id))
    return {
        "name": fobj["name"],
        "size_bytes": fobj["size"],
        "url": _ticket_url("download", key),
        "expires_at": _iso(expires),
    }


def _refusal(status, message, **extra):
    return JSONResponse({"error": message, **extra}, status_code=status)


def _girder_message(resp):
    try:
        return resp.json()["message"]
    except (ValueError, TypeError, KeyError):
        return resp.text or f"HTTP {resp.status_code}"


def _live_ticket(key):
    """The ticket ``key`` names, or the response refusing it."""
    ticket = _tickets.get(key)
    if ticket is None:
        return None, _refusal(
            404, "Unknown link: it may have expired, or the server restarted."
        )
    if ticket.ended:
        return None, _refusal(410, ticket.ended)
    if ticket.expires < time.time():
        if ticket.upload_id:
            return None, _refusal(
                410,
                "This upload link has expired. Call create_upload again with "
                f"upload_id={ticket.upload_id} and the same name and size to "
                "continue where it stopped.",
                upload_id=ticket.upload_id,
            )
        return None, _refusal(410, "This download link has expired; ask for a new one.")
    return ticket, None


@mcp.custom_route("/upload/{key}", methods=["PUT"])
async def upload_piece(request: Request) -> Response:
    ticket, refused = _live_ticket(request.path_params["key"])
    if refused:
        return refused
    if ticket.upload_id is None:
        return _refusal(404, "Unknown link.")
    try:
        offset = int(request.query_params["offset"])
        length = int(request.headers["content-length"])
    except (KeyError, ValueError):
        return _refusal(
            400,
            "Each piece needs an ?offset= and a Content-Length; run the command as given.",
        )
    if not 0 < length <= UPLOAD_PIECE or offset + length > ticket.size:
        return _refusal(
            400,
            f"A piece must be 1 to {UPLOAD_PIECE} bytes and end within the "
            f"{ticket.size} bytes the upload was started with.",
        )
    lock = _upload_locks[ticket.upload_id]
    if lock.locked():
        return _refusal(409, "Another piece of this upload is still being sent.")
    async with lock:
        if offset != ticket.received:
            return _refusal(
                409,
                f"The upload holds {ticket.received} bytes, but this piece starts "
                f"at {offset}. Call create_upload with upload_id={ticket.upload_id} "
                "for a command that continues from there.",
                upload_id=ticket.upload_id,
            )
        try:
            # Streamed straight through: this process never holds a piece.
            resp = await _client().post(
                "file/chunk",
                params={"uploadId": ticket.upload_id, "offset": offset},
                headers={
                    "Girder-Token": ticket.token,
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(length),
                },
                content=request.stream(),
            )
        except (ClientDisconnect, httpx.HTTPError):
            resp = None
        if resp is None or resp.status_code != 200:
            # Girder may have kept part of the piece; ask what it holds, so
            # the next attempt is told where to start.
            with contextlib.suppress(httpx.HTTPError, ValueError, KeyError):
                held = await _client().get(
                    "file/offset",
                    params={"uploadId": ticket.upload_id},
                    headers={"Girder-Token": ticket.token},
                )
                ticket.received = held.json()["offset"]
        if resp is None:
            return _refusal(
                400,
                "The piece did not reach SIVACOR whole. Call create_upload with "
                f"upload_id={ticket.upload_id} for a command that continues.",
                upload_id=ticket.upload_id,
            )
        if resp.status_code == 401:
            return _refusal(
                401,
                "The sign-in behind this upload has ended. Call create_upload "
                f"again with upload_id={ticket.upload_id} and the same name and "
                "size to continue.",
                upload_id=ticket.upload_id,
            )
        if resp.status_code != 200:
            return _refusal(
                resp.status_code,
                f"SIVACOR refused this piece: {_girder_message(resp)}",
                upload_id=ticket.upload_id,
            )
        doc = resp.json()
        if doc.get("_modelType") != "file":
            ticket.received = doc.get("received", offset + length)
            return JSONResponse({"received": ticket.received, "size": ticket.size})
        # The last piece: Girder answers with the file. Its size is the one
        # the upload declared, so only the server can say whether every byte
        # reached the disk (08_girder_upload_race_plan.md).
        _end_upload_tickets(
            ticket.upload_id,
            "This upload has finished; list_uploads has the file.",
        )
        integrity = await _client().get(
            "sivacor/upload_integrity",
            params={"id": doc["_id"]},
            headers={"Girder-Token": ticket.token},
        )
        complete = integrity.status_code != 200 or integrity.json().get(
            "complete", True
        )
        result = {"file_id": doc["_id"], "name": doc["name"], "size": doc["size"]}
        if complete:
            result["next"] = "Uploaded. Pass file_id to submit."
        else:
            result["error"] = (
                "SIVACOR did not store exactly the bytes that were sent, so this "
                "file cannot run. Upload it again with a new create_upload."
            )
        return JSONResponse(result)


@mcp.custom_route("/download/{key}", methods=["GET"])
async def download(request: Request) -> Response:
    ticket, refused = _live_ticket(request.path_params["key"])
    if refused:
        return refused
    if ticket.file_id is None:
        return _refusal(404, "Unknown link.")
    req = _client().build_request(
        "GET",
        f"file/{ticket.file_id}/download",
        headers={"Girder-Token": ticket.token},
    )
    resp = await _client().send(req, stream=True)
    if resp.status_code != 200:
        await resp.aread()
        await resp.aclose()
        return _refusal(
            resp.status_code, f"SIVACOR refused this: {_girder_message(resp)}"
        )
    headers = {
        k: v
        for k, v in resp.headers.items()
        if k.lower()
        in ("content-length", "content-type", "content-disposition", "content-encoding")
    }

    async def body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(body(), headers=headers)


def main():
    # Only the path comes from MCP_URL: its port is the public one, which
    # behind a proxy is not what this process should bind (443 would fail
    # outright as a non-root user).
    mcp.run(
        "streamable-http",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        streamable_http_path=urlsplit(MCP_URL).path or "/",
    )


if __name__ == "__main__":
    main()
