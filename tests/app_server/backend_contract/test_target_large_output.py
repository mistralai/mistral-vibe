"""A direct tool result above the large-output threshold is saved to a file, as on local Sessions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
import errno
import json
import os
from pathlib import Path
import re
import stat
import sys

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    stop_session,
    until_idle,
)
from vibe.app_server import _target_saved_outputs
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResult,
    CallbackResultParams,
    ClientCapabilities,
    ServerRequest,
    SessionOptions,
    SessionResumeParams,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

# Each test runs its turns twice, on a local and on a target Session.
pytestmark = [pytest.mark.one_path, pytest.mark.asyncio, pytest.mark.timeout(90)]

type Step = Callable[[list[str]], httpx.Response]
type Script = list[Step]

_READ_FIELDS = ("content", "file_size_bytes", "was_truncated", "lines_read")
_RUNTIMES = ("local", "target")
_SAVED_NAME = re.compile(
    r"^(?P<tool>[a-z_]+)-(?P<call>[\w-]+)-(?P<digest>[0-9a-f]{16})\.json$"
)
_SESSION = re.compile(r"unified[\\/][0-9a-f-]{36}")
_CALL_ID = re.compile(r"(tool-results[\\/]run_typescript)-[\w]+(?=\.json)")
_SAVED_PATH = re.compile(r"\S*tool-results[\\/]\S+?\.json")
# Core saves a result whose pretty-printed JSON is over 4,000 tokens of four
# characters; a string is its length plus its two quotes.
_THRESHOLD_CHARACTERS = 16_000


def _run_typescript(
    respond: Callable[..., httpx.Response], code: str
) -> httpx.Response:
    return _tool_call(respond, "run_typescript", {"code": code})


def _returning(
    respond: Callable[..., httpx.Response], characters: int
) -> httpx.Response:
    return _run_typescript(
        respond, f"async function main() {{ return 'a'.repeat({characters}); }}"
    )


def _tool_call(
    respond: Callable[..., httpx.Response], name: str, arguments: dict[str, object]
) -> httpx.Response:
    return respond(
        "",
        tool_calls=[
            {
                "id": "call_1",
                "index": 0,
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    )


def _tool_messages(request: httpx.Request) -> list[str]:
    messages = json.loads(request.content)["messages"]
    return [
        m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])
        for m in messages
        if m["role"] == "tool"
    ]


def _without_path(text: str) -> str:
    """``text`` with the saved file's path, whose folder and call ID differ, replaced."""
    return _CALL_ID.sub(
        r"\1-<call>",
        _SESSION.sub("unified/<session>", _SAVED_PATH.sub("<saved>", text)),
    )


def _digest(saved: dict[str, str]) -> str:
    (name,) = saved
    match = _SAVED_NAME.match(name)
    assert match, name
    return f"{match['tool']}-{match['digest']}"


class _Observed:
    def __init__(
        self,
        results: list[str],
        saved: dict[str, str],
        approvals: int,
        requests: list[httpx.Request],
    ) -> None:
        self.results = results
        self.saved = saved
        self.approvals = approvals
        self.requests = requests

    @property
    def receipt(self) -> str:
        return self.results[0]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@pytest.fixture
def sessions(tmp_path: Path, backend_contract_persistent_config: None) -> Path:
    return tmp_path / "sessions"


@pytest.fixture
def respond(
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> Callable[..., httpx.Response]:
    return backend_contract_mistral_response


class _Rig:
    """What a test needs to run the same Turns on a local and on a target Session."""

    def __init__(
        self,
        target_model: respx.Route,
        respond: Callable[..., httpx.Response],
        process_services: ProcessServices,
        workspace: Path,
        sessions: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.model = target_model
        self.respond = respond
        self.services = process_services
        self.workspace = workspace
        self.sessions = sessions
        self.monkeypatch = monkeypatch

    def use(self, runtime: str) -> None:
        self.monkeypatch.setenv(
            "VIBE_EXPERIMENTAL_TARGET_RUNTIME",
            "true" if runtime == "target" else "false",
        )

    @asynccontextmanager
    async def client(self) -> AsyncIterator[AppServerClient]:
        client = await connect_backend_contract_client(
            session_options=SessionOptions(),
            capabilities=ClientCapabilities(callback_kinds=["approval"]),
            process_services=self.services,
        )
        try:
            yield client
        finally:
            await client.close()

    async def start(self, client: AppServerClient, *, auto_approve: bool) -> str:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(
                        cwd=str(self.workspace), auto_approve=auto_approve
                    )
                ),
            )
        )
        return started.state.session.id

    async def turn(self, client: AppServerClient, session_id: str, text: str) -> int:
        """Run a Turn, approving each prompt; return how many prompts there were."""
        prompts = 0
        incoming = client.incoming()

        async def approve() -> None:
            nonlocal prompts
            async for request in incoming:
                if not (
                    isinstance(request, ServerRequest)
                    and request.method == "callback/call"
                ):
                    continue
                callback_id = CallbackCallParams.model_validate(
                    request.params
                ).callback.callback_id
                await client.respond(
                    request.id, CallbackCallResponse(callback_id=callback_id)
                )
                prompts += 1
                await client.request(
                    "callback/result",
                    CallbackResultParams(
                        session_id=session_id,
                        result=CallbackResult(
                            callback_id=callback_id,
                            output={
                                "type": "approval",
                                "decision": {"type": "approve"},
                            },
                        ),
                    ),
                )

        approving = asyncio.create_task(approve())
        try:
            await client.request(
                "turn/start",
                TurnStartParams(
                    session_id=session_id, message=[TextContentBlock(text=text)]
                ),
            )
            await until_idle(client, session_id)
        finally:
            approving.cancel()
            with suppress(asyncio.CancelledError, TimeoutError):
                await approving
            await incoming.aclose()
        return prompts

    def saved(self, session_id: str) -> dict[str, str]:
        return {
            path.name: path.read_text(encoding="utf-8")
            for path in self.sessions.rglob("tool-results/*")
            if session_id in path.parts
        }

    async def run(
        self,
        runtime: str,
        script: Script,
        *,
        auto_approve: bool = True,
        before: Callable[[str], None] | None = None,
    ) -> _Observed:
        """Run ``script`` (one model answer per call, given the receipts so far) on ``runtime``."""
        self.use(runtime)
        results: list[str] = []
        steps = iter(script)

        def answer(request: httpx.Request) -> httpx.Response:
            results[:] = [m for m in _tool_messages(request)]
            return next(steps)(results)

        self.model.mock(side_effect=answer)
        self.model.calls.reset()
        async with self.client() as client:
            session_id = await self.start(client, auto_approve=auto_approve)
            if before is not None:
                before(session_id)
            approvals = await self.turn(client, session_id, "go")
            return _Observed(
                results,
                self.saved(session_id),
                approvals,
                [call.request for call in self.model.calls],
            )

    async def both(
        self,
        script: Callable[[], Script],
        *,
        auto_approve: bool = True,
        before: Callable[[str], None] | None = None,
    ) -> tuple[_Observed, _Observed]:
        observed = {
            runtime: await self.run(
                runtime, script(), auto_approve=auto_approve, before=before
            )
            for runtime in _RUNTIMES
        }
        return observed["local"], observed["target"]


@pytest.fixture
def rig(
    target_model: respx.Route,
    respond: Callable[..., httpx.Response],
    process_services: ProcessServices,
    workspace: Path,
    sessions: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> _Rig:
    return _Rig(
        target_model, respond, process_services, workspace, sessions, monkeypatch
    )


def _large_then_done(rig: _Rig, characters: int) -> Callable[[], Script]:
    def script() -> Script:
        return [
            lambda _: _returning(rig.respond, characters),
            lambda _: rig.respond("Done"),
        ]

    return script


async def test_a_200_kb_result_gives_the_same_receipt_on_both_runtimes(
    rig: _Rig,
) -> None:
    """*Prepare*: A model that runs a program returning 200,000 characters.
    *Do*: Run the same turn on a local and on a target Session.
    *Assert*: The model reads the same receipt on both, up to the saved file's
    path, and the saved file holds the whole text.
    """
    # Do
    local, target = await rig.both(_large_then_done(rig, 200_000))

    # Assert
    assert "The tool output is large" in local.receipt
    assert _without_path(target.receipt) == _without_path(local.receipt)
    assert _digest(target.saved) == _digest(local.saved)
    assert list(target.saved.values()) == list(local.saved.values())
    assert any("a" * 200_000 in text for text in target.saved.values())


@pytest.mark.parametrize("edge", [-1, 0, 1])
async def test_a_result_at_the_threshold_is_saved_or_not_as_on_local(
    rig: _Rig, edge: int
) -> None:
    """*Prepare*: A program returning a string whose JSON is one character
    under, at, or over the 16,000-character threshold.
    *Do*: Run the turn on both runtimes.
    *Assert*: Both give the model the same text, saved only above the threshold.
    """
    # Do
    local, target = await rig.both(
        _large_then_done(rig, _THRESHOLD_CHARACTERS - 2 + edge)
    )

    # Assert
    assert _without_path(target.receipt) == _without_path(local.receipt)
    assert bool(target.saved) == bool(local.saved) == (edge > 0)
    if edge <= 0:
        assert target.receipt == local.receipt


async def test_the_model_reads_a_saved_result_back_with_read_file(rig: _Rig) -> None:
    """*Prepare*: A model that runs a large program, then reads the file named
    in the receipt.
    *Do*: Run the turn on both runtimes, without auto-approval.
    *Assert*: The read returns the start of the saved text on both, and asks
    for no approval.
    """

    def script() -> Script:
        def read(results: list[str]) -> httpx.Response:
            path = _SAVED_PATH.findall(results[0])[0]
            return _tool_call(
                rig.respond, "read_file", {"path": path, "offset": 0, "limit": 2}
            )

        return [
            lambda _: _returning(rig.respond, 50_000),
            read,
            lambda _: rig.respond("Done"),
        ]

    # Do
    local, target = await rig.both(script, auto_approve=False)

    # Assert
    assert "aaaaaaaaaa" in local.results[-1]
    read = {
        runtime: json.loads(o.results[-1])
        for runtime, o in (("local", local), ("target", target))
    }
    assert {k: read["target"][k] for k in _READ_FIELDS} == {
        k: read["local"][k] for k in _READ_FIELDS
    }
    assert target.approvals == local.approvals == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
async def test_the_model_inspects_a_saved_result_with_bash_without_approval(
    rig: _Rig,
) -> None:
    """*Prepare*: A model that runs a large program, then counts the bytes of
    the file named in the receipt with ``wc``.
    *Do*: Run the turn on both runtimes, without auto-approval.
    *Assert*: Both runs show the file's size and ask for no approval.
    """

    def script() -> Script:
        def count(results: list[str]) -> httpx.Response:
            path = _SAVED_PATH.findall(results[0])[0]
            return _tool_call(rig.respond, "bash", {"command": f"wc -c {path}"})

        return [
            lambda _: _returning(rig.respond, 50_000),
            count,
            lambda _: rig.respond("Done"),
        ]

    # Do
    local, target = await rig.both(script, auto_approve=False)

    # Assert
    assert "50002" in local.results[-1]
    assert "50002" in target.results[-1]
    assert target.approvals == local.approvals == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
async def test_a_bash_output_is_saved_as_far_as_the_target_shell_keeps_it(
    rig: _Rig,
) -> None:
    """*Prepare*: A model that runs ``bash`` printing 200,000 characters.
    *Do*: Run it on both runtimes.
    *Assert*: Both save the output and give the model a receipt. Local saves
    all of it; the target shell keeps only the head and the tail of an output
    over 64,000 bytes, so its file holds that and says how much it omitted.
    """

    def script() -> Script:
        command = "head -c 200000 /dev/zero | tr '\\0' a"
        return [
            lambda _: _tool_call(rig.respond, "bash", {"command": command}),
            lambda _: rig.respond("Done"),
        ]

    # Do
    local, target = await rig.both(script)

    # Assert
    # Delete the target half of this test with the shell's 64,000-byte cap.
    assert "The tool output is large" in target.receipt
    (local_text,) = local.saved.values()
    (target_text,) = target.saved.values()
    assert "a" * 200_000 in local_text
    assert "bytes omitted" in target_text
    assert len(target_text) < 70_000


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_a_saved_result_is_private_and_named_as_on_local(rig: _Rig) -> None:
    """*Prepare*: A program returning 50,000 characters.
    *Do*: Run it on both runtimes.
    *Assert*: The file and its folder are owner-only on both, and the file is
    named after the tool, the call and a digest of the text.
    """
    # Do
    local, target = await rig.both(_large_then_done(rig, 50_000))

    # Assert
    for observed in (local, target):
        (path,) = {Path(p).resolve() for p in _SAVED_PATH.findall(observed.receipt)}
        assert _SAVED_NAME.match(path.name)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert not [p for p in path.parent.iterdir() if p != path]
    assert _digest(target.saved) == _digest(local.saved)


@pytest.mark.parametrize(
    ("characters", "expected"),
    [(50_000, "a" * 50_000), (200_000, "The full content was not saved")],
)
async def test_a_result_that_cannot_be_saved_reaches_the_model_as_on_local(
    rig: _Rig, characters: int, expected: str
) -> None:
    """*Prepare*: A Session whose ``tool-results`` folder cannot be created (a
    file holds its name), and a program returning a large result.
    *Do*: Run the turn on both runtimes.
    *Assert*: The turn completes and the model reads the same text as on a
    local Session: the result inline when it is small enough, the receipt that
    says it was not saved otherwise.
    """

    def block(session_id: str) -> None:
        folder = rig.sessions / "unified" / session_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "tool-results").write_text("")

    # Do
    local, target = await rig.both(_large_then_done(rig, characters), before=block)

    # Assert
    assert local.saved == target.saved == {}
    assert _without_path(target.receipt) == _without_path(local.receipt)
    assert expected in target.receipt


async def test_a_session_that_holds_a_receipt_resumes_and_reads_it(rig: _Rig) -> None:
    """*Prepare*: A target Session whose history holds a receipt.
    *Do*: Resume it in a new connection and send another message.
    *Assert*: The model sees the same receipt again, and the saved file is
    still there.
    """
    # Prepare
    rig.use("target")
    rig.model.mock(side_effect=[_returning(rig.respond, 50_000), rig.respond("Done")])
    async with rig.client() as client:
        session_id = await rig.start(client, auto_approve=True)
        await rig.turn(client, session_id, "go")
        await stop_session(client, session_id)
    receipt = _tool_messages(rig.model.calls[-1].request)[0]
    saved = rig.saved(session_id)
    rig.model.calls.reset()
    rig.model.mock(side_effect=[rig.respond("Again")])

    # Do
    async with rig.client() as client:
        await client.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
        await rig.turn(client, session_id, "again")

    # Assert
    assert _tool_messages(rig.model.calls[-1].request) == [receipt]
    assert rig.saved(session_id) == saved


async def test_a_full_disk_leaves_no_partial_file_and_the_result_inline(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A target Session whose disk is full when the result is written.
    *Do*: Run a turn whose program returns 50,000 characters.
    *Assert*: The model gets the result inline, and the folder holds nothing.
    """

    class _FullDisk:
        # Only this module's rename fails: the Runtime's own saves go on.
        def __getattr__(self, name: str) -> object:
            return getattr(os, name)

        @staticmethod
        def replace(*_: object, **__: object) -> None:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(_target_saved_outputs, "os", _FullDisk())

    # Do
    observed = await rig.run("target", _large_then_done(rig, 50_000)())

    # Assert
    assert "a" * 50_000 in observed.receipt
    assert observed.saved == {}
    assert not [
        p for p in rig.sessions.rglob("tool-results/*") if p.name.startswith(".")
    ]
