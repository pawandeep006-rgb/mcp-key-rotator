# Optional Docker image

The included image contains only Python and MCP Key Rotator. It does not bundle Node.js,
`uvx`, provider MCP servers, or a Docker daemon. Install the chosen upstream server in a
derived image, or run the wrapper directly on the host (the simpler option for most stdio
setups).

Build:

```bash
docker build -t mcp-key-rotator:local .
```

Validate a mounted configuration:

```bash
docker run --rm \
  -e ACME_KEY_1 \
  -e ACME_KEY_2 \
  -v /absolute/path/config.yaml:/home/rotator/config.yaml:ro \
  -v /absolute/path/state:/home/rotator/state \
  mcp-key-rotator:local --config /home/rotator/config.yaml validate
```

Use a `state_path` under `/home/rotator/state` so the unprivileged container user can write it.
For `run`, add `-i` and keep stdin open just as for any other stdio MCP container. Pass every
source key variable explicitly; never bake credentials into the image or Dockerfile.

A derived image can install an upstream server and set its command in mounted YAML:

```dockerfile
FROM mcp-key-rotator:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm \
    && rm -rf /var/lib/apt/lists/*
USER rotator
```

Pin and audit the actual server/runtime for production rather than installing an unpinned
package. Running the official GitHub MCP container from inside this container requires access
to a Docker daemon and is not configured by default; prefer launching both through the host
wrapper as shown in `examples/github.yaml`.
