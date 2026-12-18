"""A stdio MCP server with an MCP App, on the standard library alone.

``show`` renders ``ui://charts/chart``; ``refresh`` only the app may call;
``peek`` is read-only. Every ``tools/call`` is appended to the file named by
the first argument, so a test sees which calls reached the server.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

_UI = "ui://charts/chart"
_SCHEMA = {
    "type": "object",
    "properties": {"series": {"type": "array", "items": {"type": "integer"}}},
    "required": ["series"],
}
_TOOLS = [
    {"name": "show", "inputSchema": _SCHEMA, "_meta": {"ui": {"resourceUri": _UI}}},
    {
        "name": "refresh",
        "inputSchema": _SCHEMA,
        "_meta": {"ui": {"resourceUri": _UI, "visibility": ["app"]}},
    },
    {
        "name": "peek",
        "inputSchema": _SCHEMA,
        "annotations": {"readOnlyHint": True},
        "_meta": {"ui": {"resourceUri": _UI}},
    },
]


def _result(
    method: str, params: dict[str, Any], log: Path, reads_log: Path | None = None
) -> Any:
    if method == "initialize":
        return {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "fake-mcp-app", "version": "1.0.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": _TOOLS}
    if method == "resources/read":
        if reads_log is not None:
            with reads_log.open("a", encoding="utf-8") as stream:
                stream.write(params["uri"] + "\n")
        return {
            "contents": [
                {
                    "uri": params["uri"],
                    "mimeType": "text/html;profile=mcp-app",
                    "text": "<html>chart</html>",
                }
            ]
        }
    if method == "tools/call":
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(params) + "\n")
        return {"content": [{"type": "text", "text": "drawn"}], "isError": False}
    raise LookupError(method)


def main() -> None:
    log = Path(sys.argv[1])
    reads_log = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    while line := sys.stdin.readline():
        request = json.loads(line)
        if "id" not in request:
            continue
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            response["result"] = _result(
                request["method"], request.get("params") or {}, log, reads_log
            )
        except LookupError as exc:
            response["error"] = {"code": -32601, "message": f"Method not found: {exc}"}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
