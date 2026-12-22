# The SIVACOR MCP server (sivacor.mcp) as an image:
#
#   docker build -t xarthisius/sivacor-mcp:dev .
#
# Run with GIRDER_URL (the Girder's public origin, its OAuth issuer) and MCP_URL
# (this server's public URL, as listed in mcp_auth.resource_servers); in the
# stack, also GIRDER_API_URL=http://girder:8080/api/v1. It listens on port 8000,
# or PORT.
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /bin/uv

WORKDIR /app
# From uv.lock, not a fresh resolve: girder-mcp-auth leans on mcp SDK internals
# and allows any mcp 2.x, so an unpinned rebuild could change auth behaviour
# under a version nobody tested. --frozen fails the build if the lock is stale.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --extra mcp --no-editable
ENV PATH=/app/.venv/bin:$PATH

# Behind a proxy, so not loopback; this also keeps the SDK's localhost-only Host check off.
ENV HOST=0.0.0.0
EXPOSE 8000
USER nobody
CMD ["sivacor-mcp"]
