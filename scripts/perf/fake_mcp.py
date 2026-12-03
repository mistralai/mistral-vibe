"""Minimal stdio JSON-RPC MCP server for the shared-resources benchmark."""

from __future__ import annotations

import json
import sys
from typing import Any


def handle_request(name: str, message: dict[str, Any]) -> dict[str, Any] | None:
    msg_id = message.get("id")
    if msg_id is None:
        return None
    method = message.get("method")
    if method == "initialize":
        result: dict[str, Any] = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": name, "version": "1.0.0"},
        }
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": f"{name}_echo",
                    "description": f"Echo tool from {name}",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                    },
                }
            ]
        }
    elif method == "tools/call":
        arguments = (message.get("params") or {}).get("arguments") or {}
        result = {
            "content": [{"type": "text", "text": str(arguments.get("text", "ok"))}]
        }
    else:
        result = {}
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    name = args[0] if args else "fake_mcp"
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        response = handle_request(name, message)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
