"""Sessions whose turns start background processes, for backend contract tests."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
from typing import Any

import httpx

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import ClientCapabilities, SessionOptions
from vibe.app_server.session import AppServerSession


async def act(session: AppServerSession, prompt: str, client_message_id: str) -> None:
    _ = [
        event
        async for event in session.act(prompt, client_message_id=client_message_id)
    ]


def process_starting_model(
    backend_contract_mistral_response: Callable[..., httpx.Response],
    commands: dict[str, str],
) -> Callable[[httpx.Request], httpx.Response]:
    """Answer each prompt, starting ``commands[prompt]`` in the background first."""

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        last = messages[-1]
        if last["role"] == "tool":
            return backend_contract_mistral_response("Started.")
        prompt = _last_text(last)
        command = commands.get(prompt)
        if command is None:
            return backend_contract_mistral_response(f"{prompt} answer")
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": f"call_{prompt}",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({
                            "code": "async function main() { return "
                            f"tools.process.start({{command: '{command}'}}); }}"
                        }),
                    },
                }
            ],
        )

    return respond


def _last_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return next(
        block["text"]
        for block in reversed(content or [])
        if block.get("type") == "text"
    )


async def open_auto_approved_session(
    process_services: ProcessServices, cwd: Path
) -> tuple[Any, AppServerSession]:
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(cwd), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    return connection, await connection.host.open_session()


def process_ids(session: AppServerSession) -> dict[str, str]:
    return {
        process.command: process.process_id
        for process in session.state.background_processes
    }
