"""Mock MCP server used by integration tests; never makes network requests."""

from __future__ import annotations

import json
import os
import sys
import time


def response(request_id, result=None, error=None) -> None:
    message = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> None:
    secret = os.environ.get("TEST_API_KEY", "missing")
    print(f"mock received credential {secret}", file=sys.stderr, flush=True)
    if os.environ.get("MOCK_EXIT_EARLY") == "1":
        raise SystemExit(3)
    for line in sys.stdin:
        request = json.loads(line)
        method = request.get("method")
        request_id = request.get("id")
        if request_id is None:
            continue
        if method == "initialize":
            response(request_id, {"protocolVersion": "2025-11-25", "capabilities": {}})
        elif method == "tools/call":
            mode = request.get("params", {}).get("arguments", {}).get("mode", "echo")
            if mode == "quota":
                response(request_id, {
                    "isError": True,
                    "content": [{"type": "text", "text": "monthly quota exceeded"}],
                })
            elif mode == "rate":
                response(request_id, error={"code": 429, "message": "Rate limit exceeded"})
            elif mode == "invalid":
                response(request_id, error={"code": 401, "message": "Invalid API key"})
            elif mode == "large":
                response(request_id, {"content": [{"type": "text", "text": "x" * 2_000_000}]})
            elif mode == "stderr":
                print("noisy-" + "y" * 200_000 + secret, file=sys.stderr, flush=True)
                response(request_id, {"content": [{"type": "text", "text": "after-stderr"}]})
            else:
                response(request_id, {"content": [{"type": "text", "text": secret}]})
        else:
            response(request_id, {})
    if os.environ.get("MOCK_IGNORE_EOF") == "1":
        time.sleep(60)


if __name__ == "__main__":
    main()
