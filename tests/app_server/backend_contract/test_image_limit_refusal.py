"""A route's refusal for too many images lowers a Vibe session's image limit."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from pathlib import Path
import tomllib
from typing import Any

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.protocol import ClientCapabilities, SessionOptions
from vibe.app_server.session import AppServerSession, AppServerTurnError

pytestmark = pytest.mark.both_paths

# A valid 1x1 PNG: the Harness reads the file's dimensions to cost the image.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _images(payload: dict[str, Any]) -> int:
    return json.dumps(payload["messages"]).count("data:image/png;base64,")


@dataclass
class _ImageRoute:
    """The route's image limit, which a test can lower, what each prompt's requests
    sent, and whether the route refused a request yet.
    """

    limit: int = 6
    sent: dict[str, list[int]] = field(default_factory=dict)
    refused: bool = False


@pytest.fixture
def image_route(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> _ImageRoute:
    """A model whose ``max_images`` setting is 100, behind a route that takes
    ``limit`` images and refuses more, naming its limit. A prompt that starts with
    "read" makes the model read 10 screenshots.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"][0]["supports_images"] = True
    config["models"][0]["max_images"] = 100
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    shot = tmp_path / "shot.png"
    shot.write_bytes(_PNG)
    read = json.dumps({"path": str(shot)})
    route = _ImageRoute()

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        prompt = next(m for m in reversed(payload["messages"]) if m["role"] == "user")
        route.sent.setdefault(str(prompt["content"]), []).append(_images(payload))
        if _images(payload) > route.limit:
            route.refused = True
            return httpx.Response(
                400,
                json={
                    "message": "Total number of images exceeds the maximum allowed "
                    f"of {route.limit}.",
                    "type": "invalid_request_invalid_args",
                    "code": "3051",
                },
            )
        if prompt["content"].startswith("read") and payload["messages"][-1] is prompt:
            calls = [
                {
                    "id": f"r{n}",
                    "index": n,
                    "function": {"name": "read_file", "arguments": read},
                }
                for n in range(10)
            ]
            return backend_contract_mistral_response("", tool_calls=calls)
        return backend_contract_mistral_response("seen")

    backend_contract_mistral_api.mock(side_effect=respond)
    return route


@asynccontextmanager
async def _session(
    tmp_path: Path, process_services: ProcessServices, session_id: str = ""
) -> AsyncIterator[AppServerSession]:
    """A session on a new host: a new one, or ``session_id`` reopened."""
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await (
        connection.host.resume_session(session_id)
        if session_id
        else connection.host.open_session()
    )
    try:
        yield session
    finally:
        await session.close()
        await connection.host.close()


async def _refused(session: AppServerSession, prompt: str) -> None:
    with pytest.raises(AppServerTurnError, match="maximum allowed"):
        _ = [event async for event in session.act(prompt)]


@pytest.mark.asyncio
async def test_a_refused_image_count_holds_the_session_and_its_reopen_to_the_route(
    tmp_path: Path, image_route: _ImageRoute, process_services: ProcessServices
) -> None:
    """*Prepare*: The image route, at 6 images.
    *Do*: In a new session, ask the model to read the screenshots, then to describe
    them. Reopen the session from a new host, lower the route to 2 images, and do
    the same again.
    *Assert*: Each reading Turn sends more images than the route takes and fails
    on the refusal; each Turn after it sends no more than the route takes. The
    reopened session starts at 6, not at the setting of 100.
    """
    # Do
    session_id = ""
    for prompts in (("read 1", "describe 1"), ("read 2", "describe 2")):
        async with _session(tmp_path, process_services, session_id) as session:
            await _refused(session, prompts[0])
            _ = [event async for event in session.act(prompts[1])]
            session_id = session.session_id
        image_route.limit = 2

    # Assert
    sent = image_route.sent
    assert max(sent["read 1"]) == 10
    assert max(sent["describe 1"]) <= 6
    assert 2 < max(sent["read 2"]) <= 6
    assert max(sent["describe 2"]) <= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["close", "settle-never-runs", "converge-fails"])
async def test_a_refused_image_limit_survives_a_close_right_after_the_refused_turn(
    tmp_path: Path,
    image_route: _ImageRoute,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """*Prepare*: The image route, at 6 images. ``settle-never-runs``: the session
    closes before the refused Turn's end is settled. ``converge-fails``: the
    configuration converge at that end fails, and so does the save the close makes.
    *Do*: In a new session, run a Turn that reads 10 screenshots and is refused,
    close the session at once, reopen it from a new host and run one more Turn.
    *Assert*: The reopened Turn sends no more than 6 images: the close saves the
    refused limit when the settle did not, and the settle saves it before the
    converge that can fail.
    """
    # Prepare
    state = {"failed": False}
    # Set only in the task that closes the session, so a turn-end settle that runs
    # late, in its own task, still saves.
    closing: ContextVar[bool] = ContextVar("closing", default=False)
    adapter = UnifiedHarnessBackendAdapter
    if mode == "settle-never-runs":

        async def unsettled(_self: UnifiedHarnessBackendAdapter) -> None:
            return None

        monkeypatch.setattr(adapter, "_settle_configuration", unsettled)
    if mode == "converge-fails":
        converge = adapter._converge
        persist = adapter._persist_refused_image_limit
        save_and_close = adapter._save_and_close_runtime

        async def failing_converge(
            self: UnifiedHarnessBackendAdapter, *, strict: bool = False
        ) -> None:
            if image_route.refused and not state["failed"]:
                state["failed"] = True
                raise RuntimeError("converge failed")
            await converge(self, strict=strict)

        async def persist_but_not_at_close(self: UnifiedHarnessBackendAdapter) -> None:
            if closing.get():
                raise RuntimeError("save at close failed")
            await persist(self)

        async def close_failing_its_save(self: UnifiedHarnessBackendAdapter) -> None:
            token = closing.set(True)
            try:
                await save_and_close(self)
            finally:
                closing.reset(token)

        monkeypatch.setattr(adapter, "_converge", failing_converge)
        monkeypatch.setattr(
            adapter, "_persist_refused_image_limit", persist_but_not_at_close
        )
        monkeypatch.setattr(adapter, "_save_and_close_runtime", close_failing_its_save)
    async with _session(tmp_path, process_services) as session:
        await _refused(session, "read")
        session_id = session.session_id

    # Do
    async with _session(tmp_path, process_services, session_id) as reopened:
        _ = [event async for event in reopened.act("describe")]

    # Assert
    assert max(image_route.sent["read"]) == 10
    assert state["failed"] is (mode == "converge-fails")
    assert max(image_route.sent["describe"]) <= 6


@pytest.mark.asyncio
async def test_a_failed_save_of_the_refused_image_limit_does_not_skip_the_settle(
    tmp_path: Path,
    image_route: _ImageRoute,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: The image route, at 6 images. The first save of the refused limit
    after the refusal fails.
    *Do*: In one session, run a Turn that reads 10 screenshots and is refused, then
    one more Turn.
    *Assert*: The settle after the failed save still converges, publishes the
    integrations and reloads the parked plugins, so the next Turn sends no more
    than 6 images.
    """
    # Prepare
    state = {"failed": False}
    after_failure: list[str] = []
    adapter = UnifiedHarnessBackendAdapter
    persist = adapter._persist_refused_image_limit

    async def failing_once(self: UnifiedHarnessBackendAdapter) -> None:
        if image_route.refused and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("pin save failed")
        await persist(self)

    monkeypatch.setattr(adapter, "_persist_refused_image_limit", failing_once)
    for step in ("_converge", "_publish_integrations", "_reload_parked_plugins"):
        original = getattr(adapter, step)

        async def recorded(
            self: UnifiedHarnessBackendAdapter,
            *args: Any,
            _step: str = step,
            _original: Any = original,
            **kwargs: Any,
        ) -> None:
            if state["failed"]:
                after_failure.append(_step)
            await _original(self, *args, **kwargs)

        monkeypatch.setattr(adapter, step, recorded)

    # Do
    async with _session(tmp_path, process_services) as session:
        await _refused(session, "read")
        _ = [event async for event in session.act("describe")]

    # Assert
    assert state["failed"] is True
    assert {"_converge", "_publish_integrations", "_reload_parked_plugins"} <= set(
        after_failure
    )
    assert max(image_route.sent["describe"]) <= 6
