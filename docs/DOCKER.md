# Optional Docker image

The included image contains only Python and MCP Key Rotator. It does not bundle Node.js, `uvx`,
provider MCP servers, a Docker daemon, or host OS credential-vault integration. Install the
chosen upstream server in a derived image, or run the wrapper directly on the host (the simpler
option for most stdio setups).

Build and execute the version check:

```bash
docker build -t mcp-key-rotator:local .
docker run --rm mcp-key-rotator:local --version
```

Validate a mounted schema-v2 configuration:

```bash
docker run --rm \
  -e ACME_KEY_1 \
  -e ACME_KEY_2 \
  -e MKR_STATE_PATH=/home/rotator/state/state.db \
  -v /absolute/path/config.yaml:/home/rotator/config.yaml:ro \
  -v /absolute/path/state:/home/rotator/state \
  mcp-key-rotator:local --config /home/rotator/config.yaml config validate
```

For `run`, add `-i` and keep stdin open just as for any other stdio MCP container. Pass every
environment credential explicitly; never bake credentials into the image, Dockerfile, or
mounted YAML. Environment mode is normally simpler than attempting to share a host keyring with
a container.

A derived image can install a pinned upstream server:

```dockerfile
FROM mcp-key-rotator:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm \
    && npm install -g @acme/mcp-server@1.2.3 \
    && rm -rf /var/lib/apt/lists/*
USER rotator
```

Replace the illustrative package with the real server and verify its release integrity. Running
an upstream that itself needs Docker requires deliberate socket/container permissions and is not
recommended merely to enable key rotation.

For a loopback HTTP listener, container port publishing changes the network boundary. The
application still requires its bearer token and loopback peer checks; prefer direct host stdio
unless container networking has been reviewed. No provider calls are made by the image build or
version/doctor smoke tests.
