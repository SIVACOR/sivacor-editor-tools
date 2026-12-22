# SIVACOR toolkit

## How to install

1. Install [`uv`](https://docs.astral.sh/uv/) if you don't have it already:

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

   or follow more detailed instructions at
   [https://docs.astral.sh/uv/getting-started/installation/](https://docs.astral.sh/uv/getting-started/installation/).

2. Install the SIVACOR toolkit as a `uv` tool:

   ```bash
   uv tool install git+https://github.com/SIVACOR/sivacor-editor-tools.git
   ```

   Add `uv tool update-shell` (once) if `~/.local/bin` isn't on your `PATH` yet.

   To also read configuration from a `.env` file, install with the `extras` extra:

   ```bash
   uv tool install "sivacor[extras] @ git+https://github.com/SIVACOR/sivacor-editor-tools.git"
   ```

3. Verify the installation by running:

   ```bash
   sivacor --help
   ```

   Later, upgrade with `uv tool upgrade sivacor`, or remove it with
   `uv tool uninstall sivacor`.

   You can also run it without installing anything:

   ```bash
   uvx --from git+https://github.com/SIVACOR/sivacor-editor-tools.git sivacor --help
   ```

## How to use

1. Ensure that you have Girder API Key set in your environment variables:

   ```bash
   export GIRDER_API_KEY="your_api_key_here"
   ```

2. You can use the SIVACOR toolkit by running the `sivacor` command in your terminal. For example

   ```bash
   sivacor submission list --user <login or name>
   ```

   ```bash
   sivacor submission get <id>
   ```

   ```bash
   sivacor user list
   ```

## MCP server

`sivacor-mcp` lets a researcher drive their own submissions from an MCP client
(Claude, the MCP Inspector, ...): list images and limits, upload a package or
find one uploaded in the web interface, submit it, watch it, cancel it, read the
signed TRO, and get short-lived download links for the results. Users sign in
with OAuth through Girder's `mcp_auth` plugin
([girder-mcp-auth](https://github.com/Xarthisius/girder-mcp-auth)); an API key
is not accepted. It needs Python 3.12 (the CLI alone runs on 3.10) and the
`mcp` extra:

```bash
uv tool install "sivacor[mcp] @ git+https://github.com/SIVACOR/sivacor-editor-tools.git"
GIRDER_URL=https://girder.sivacor.org MCP_URL=https://mcp.sivacor.org/mcp sivacor-mcp
```

`MCP_URL` must be listed in the Girder's `mcp_auth.resource_servers`.
`GIRDER_API_URL` reaches the API somewhere other than `$GIRDER_URL/api/v1`, `HOST`
and `PORT` set the listen address (default `127.0.0.1:8000`; `MCP_URL` is the
public URL, so its port is the proxy's, not this one). The per-user hourly submit
limit is Girder's setting `sivacor.mcp_submits_per_hour`. The `Dockerfile` builds it as an image
(`docker build -t xarthisius/sivacor-mcp:dev .`).

By design there is no delete tool, no way to pass secrets, and no tool returns a
submission's TRO HMAC key: what a tool receives or returns reaches the AI
provider's transcript. Those stay in the web interface.

Files never pass through tool arguments. `create_upload` returns a shell command
that PUTs the file to a one-time URL on this server in 16 MiB pieces (Traefik cuts
any request after 60 s, so one multi-GB PUT would never finish); each piece is
streamed on to Girder's chunked upload as the user, and a stopped upload resumes
from a new `create_upload` with its `upload_id`. `get_download_link` returns a URL
that streams one result file from Girder for 15 minutes. Both URLs are
credentials that end with the sign-in token behind them, or sooner, and live in
this process's memory, so the server must run as a single replica.

## Development

The project is managed with `uv`; `uv.lock` pins the full dependency set.

```bash
uv sync --extra extras   # create .venv from the lockfile
uv run sivacor --help    # run the CLI from the project environment
uv run ruff check src/   # lint
uv build                 # build sdist + wheel into dist/
uv lock --upgrade        # refresh pinned versions
```
