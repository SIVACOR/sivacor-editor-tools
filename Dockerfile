# The SIVACOR MCP server (sivacor.mcp) as an image:
#
#   docker build -t xarthisius/sivacor-mcp:dev .
#
# Run with GIRDER_URL (the Girder's public origin, its OAuth issuer) and MCP_URL
# (this server's public URL, as listed in mcp_auth.resource_servers); in the
# stack, also GIRDER_API_URL=http://girder:8080/api/v1. It listens on port 8000,
# or MCP_URL's port.
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir '.[mcp]'

# Behind a proxy, so not loopback; this also keeps the SDK's localhost-only Host check off.
ENV HOST=0.0.0.0
EXPOSE 8000
USER nobody
CMD ["sivacor-mcp"]
