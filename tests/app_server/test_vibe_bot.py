from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest

from tests.stubs.fake_platform_credentials import FakePlatformCredentials
from vibe.app_server import _session_reply
from vibe.app_server._connection_protocol import ClientCapabilities
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_backend_port import SessionBackendHost
from vibe.app_server._session_hosts import NO_SESSION_HOSTS, HostedSendParams
from vibe.app_server._session_peers import SessionPeerError
from vibe.app_server._session_reply import ReplyDropped, ReplyRoute, send_reply
from vibe.app_server._unified_history_projection import project_history_entry
from vibe.app_server._vibe_bot import (
    VibeBotCallRefused,
    VibeBotClient,
    VibeBotController,
    VibeBotLocalSessionGone,
    VibeBotLocalSessions,
    VibeBotNotServed,
    VibeBotReportResponse,
    _bot_thread_of_sender,
    answer_option,
    bot_sender_id,
    vibe_bot_session_hosts,
)
from vibe.app_server._vibe_bot_session_policy import MAX_BOT_WAITING_SUMMARY_CHARS
from vibe.app_server._vibe_bot_tools import LocalTools
from vibe.app_server.models import PublicCallbackEntry
from vibe.app_server.protocol import (
    ArtifactsListParams,
    ArtifactsListResponse,
    ProtocolErrorCode,
    PublicGitHubPullRequestDetails,
    PublicGitLabMergeRequestDetails,
    PublicSessionArtifact,
    SessionBotApprovalParams,
    SessionMessageSender,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
    SessionWaitingForUser,
)
from vibe.app_server.server import (
    AppServer,
    _ClientRequestFailed,
    _VibeBotClientRequests,
)
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.types import OwedReply, ReplyOutcome

ORCH = "01a1e9c9-97cb-734e-944f-fdbc80cb80d2"
BOT = "vibe-bot--u1--default"
BASE = "https://api.mistral.ai/v2/agents/sessions"


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def _sse_response(body: bytes | AsyncIterator[bytes]) -> httpx2.Response:
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, content=body
    )


def _callbacks_stream(
    read: Callable[[], list[dict[str, Any]]], ended: Callable[[], bool] = lambda: False
) -> httpx2.Response:
    """The Controller's stream: the open callbacks again whenever they change."""

    async def body() -> AsyncIterator[bytes]:
        yield b": ping\n\n"
        sent: list[dict[str, Any]] | None = None
        while not ended():
            current = copy.deepcopy(read())
            if current != sent:
                sent = current
                yield _sse("callbacks", {"callbacks": current})
            await asyncio.sleep(0.005)
        yield _sse("session_updated", {"sessionId": ORCH, "status": "terminated"})

    return _sse_response(body())


class _FakeSessionApi:
    def __init__(self, callbacks: list[dict[str, Any]]) -> None:
        self.callbacks = callbacks
        self.answers: list[dict[str, Any]] = []
        self.answer_received = asyncio.Event()
        self.reads = 0
        self.stream_opens = 0
        self.ended = False

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if request.method == "GET" and url == f"{BASE}/{ORCH}/callbacks":
            self.reads += 1
            return httpx2.Response(200, json={"callbacks": self.callbacks})
        if request.method == "GET" and url == f"{BASE}/{ORCH}/callbacks/stream":
            self.stream_opens += 1
            return _callbacks_stream(lambda: self.callbacks, lambda: self.ended)
        if request.method == "POST" and url == f"{BASE}/{ORCH}/callback/result":
            result = json.loads(request.content)["result"]
            self.answers.append(result)
            self.callbacks = [
                c for c in self.callbacks if c["callback"]["id"] != result["callbackId"]
            ]
            self.answer_received.set()
            return httpx2.Response(200, json={})
        return httpx2.Response(404)


def _call(callback_id: str, tool: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    return {
        "sessionId": ORCH,
        "agentPath": "/root",
        "callback": {
            "id": callback_id,
            "kind": "client_tool",
            "name": f"bot.{tool}",
            "toolCallId": f"tc-{callback_id}",
            "input": tool_input,
        },
    }


class _FakeClient(VibeBotClient):
    """Desktop: starts and messages local sessions, and passes reports to the bot's workflow."""

    def __init__(
        self,
        *,
        duplicate: bool = False,
        claim_refused: str | None = None,
        session_peers: bool = True,
    ) -> None:
        self.session_peers = session_peers
        self.started: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.stopped: list[str] = []
        self.archived: list[str] = []
        self.reports: list[dict[str, Any]] = []
        self.report_bots: list[str] = []
        self.duplicate = duplicate
        self.claim_refused = claim_refused
        self.failing_starts = 0
        self.failing_sends = 0
        self.failing_reports: list[Exception] = []
        self.answered: list[dict[str, Any]] = []
        self.failing_answers: list[Exception] = []
        self.answer_gate: asyncio.Event | None = None

    def session_tools(self) -> bool:
        return self.session_peers

    async def start_local(
        self,
        *,
        bot: str,
        idempotency_key: str,
        thread_id: str,
        prompt: str,
        title: str,
        checkout: dict[str, Any] | None,
        model: str | None = None,
        approval_policy: str | None = None,
    ) -> tuple[str, str | None]:
        if self.failing_starts:
            self.failing_starts -= 1
            raise RuntimeError("the model `nope` is not in this computer's Vibe config")
        self.started.append({
            "bot": bot,
            "key": idempotency_key,
            "thread": thread_id,
            "prompt": prompt,
            "title": title,
            "checkout": checkout,
            "model": model,
            "approval_policy": approval_policy,
        })
        return "ls-1", "turn-first"

    async def send_local(
        self,
        *,
        bot: str,
        local_session_id: str,
        thread_id: str,
        text: str,
        idempotency_key: str,
        delivery: str = "start_turn",
    ) -> str | None:
        if self.failing_sends:
            self.failing_sends -= 1
            raise RuntimeError("the local session is busy starting")
        self.sent.append({
            "bot": bot,
            "session": local_session_id,
            "thread": thread_id,
            "text": text,
            "key": idempotency_key,
            "delivery": delivery,
        })
        return f"turn-{idempotency_key}"

    async def stop_local(
        self, *, bot: str, local_session_id: str, idempotency_key: str
    ) -> None:
        self.stopped.append(local_session_id)

    async def archive_local(self, *, bot: str, local_session_id: str) -> None:
        self.archived.append(local_session_id)

    async def answer_local(
        self, *, bot: str, local_session_id: str, callback_id: str, option_id: str
    ) -> None:
        if self.answer_gate is not None:
            await self.answer_gate.wait()
        if self.failing_answers:
            raise self.failing_answers.pop(0)
        self.answered.append({
            "bot": bot,
            "session": local_session_id,
            "callback": callback_id,
            "option": option_id,
        })

    async def report(self, bot: str, event: dict[str, Any]) -> bool:
        if self.failing_reports:
            raise self.failing_reports.pop(0)
        self.reports.append(event)
        self.report_bots.append(bot)
        if event["kind"] == "message" and self.claim_refused is not None:
            raise VibeBotCallRefused(self.claim_refused)
        return self.duplicate and event["kind"] == "accepted"


def _controller(
    api: _FakeSessionApi,
    client: _FakeClient,
    sessions: VibeBotLocalSessions,
    *,
    api_origin: str = "https://api.mistral.ai",
    not_yet_grace_seconds: float = 0.0,
    project_roots: list[str] | None = None,
    reconnect_seconds: float = 0.01,
    max_reconnect_seconds: float = 0.01,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    local_tools: LocalTools | None = None,
    instance: str | None = None,
    session_artifacts: dict[str, list[PublicSessionArtifact]] | None = None,
    session_states: dict[str, tuple[str | None, list[PublicCallbackEntry]]]
    | None = None,
) -> VibeBotController:
    # The mocked API does not need the production provider's worker thread.
    credentials = FakePlatformCredentials()

    async def origin() -> str:
        return api_origin

    async def roots() -> list[Path]:
        return [Path(root) for root in project_roots or []]

    async def artifacts(session_id: str) -> list[PublicSessionArtifact]:
        return (session_artifacts or {}).get(session_id, [])

    async def session_state(
        session_id: str,
    ) -> tuple[str | None, list[PublicCallbackEntry]] | None:
        return (session_states or {}).get(session_id)

    controller = VibeBotController(
        credentials=lambda: credentials,
        client=client,
        sessions=sessions,
        api_origin=origin,
        project_roots=roots,
        not_yet_grace_seconds=not_yet_grace_seconds,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(api.handler)),
        reconnect_seconds=reconnect_seconds,
        max_reconnect_seconds=max_reconnect_seconds,
        not_yet_retry_seconds=0.01,
        local_tools=local_tools,
        client_instance=lambda: instance,
        session_artifacts=artifacts,
        session_state=session_state,
    )
    controller.sleep = sleep
    return controller


async def _until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    async def wait() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout)


@pytest.fixture
def sessions(tmp_path: Path) -> VibeBotLocalSessions:
    return VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")


async def _follow(
    controller: VibeBotController,
    threads: list[dict[str, Any]] | None = None,
    *,
    bot: str = BOT,
    session_ids: list[str] | None = None,
) -> str:
    response = await controller.dispatch(
        "vibebot/follow",
        {
            "botWorkflowId": bot,
            "sessionIds": session_ids if session_ids is not None else [ORCH],
            "localSessions": threads or [],
        },
    )
    return str(response.model_dump(by_alias=True)["clientId"])


@pytest.mark.asyncio
async def test_the_bots_calls_are_read_on_the_api_the_client_signed_in_to(
    sessions: VibeBotLocalSessions,
) -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(200, json={"callbacks": []})

    api = _FakeSessionApi([])
    api.handler = handler  # type: ignore[method-assign]
    controller = _controller(api, _FakeClient(), sessions)
    try:
        await controller.dispatch(
            "vibebot/follow",
            {
                "botWorkflowId": BOT,
                "sessionIds": [ORCH],
                "localSessions": [],
                "apiBaseUrl": "https://api.staging.example/",
            },
        )
        await _until(lambda: bool(seen))

        assert seen[0] == (
            f"https://api.staging.example/v2/agents/sessions/{ORCH}/callbacks"
        )
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_the_bots_calls_are_read_on_the_api_of_the_signed_in_account(
    sessions: VibeBotLocalSessions,
) -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(200, json={"callbacks": []})

    api = _FakeSessionApi([])
    api.handler = handler  # type: ignore[method-assign]
    controller = _controller(
        api, _FakeClient(), sessions, api_origin="https://api.staging.example"
    )
    try:
        await _follow(controller)
        await _until(lambda: bool(seen))

        assert (
            seen[0]
            == f"https://api.staging.example/v2/agents/sessions/{ORCH}/callbacks"
        )
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_reply_reaches_a_thread_whose_id_has_colons(
    sessions: VibeBotLocalSessions,
) -> None:
    """Staging QA of #83140: a `code_local` thread is named after its tool call (`local_typescript:146:x:0:tool:0`)."""
    thread_id = "local_typescript:146:hJrPQ7EqO:0:tool:0"
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(
            controller,
            [{"threadId": thread_id, "handle": "run-tests", "localSessionId": "ls-1"}],
        )

        await sessions.deliver_reply(
            HostedSendParams(
                target_session_id=bot_sender_id(BOT, thread_id),
                text="All green.",
                idempotency_key="k",
                sender=SessionMessageSender(session_id="ls-1"),
                reply=True,
                reply_turn_id="turn-7",
            )
        )

        assert client.report_bots == [BOT]
        assert client.reports[0]["threadId"] == thread_id
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "final"),
    [(VibeBotCallRefused("no such thread"), True), (RuntimeError("offline"), False)],
)
async def test_a_reply_the_bot_refuses_is_final_and_a_lost_one_is_not(
    sessions: VibeBotLocalSessions, failure: Exception, final: bool
) -> None:
    """A refused turn end never lands, so the session stops sending it; one that
    did not reach the bot is sent again (`send_reply` reads which).
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )
        client.failing_reports.append(failure)

        with pytest.raises(Exception) as raised:
            await sessions.deliver_reply(
                HostedSendParams(
                    target_session_id=bot_sender_id(BOT, "local_cb-1"),
                    text="All green.",
                    idempotency_key="k",
                    sender=SessionMessageSender(session_id="ls-1"),
                    reply=True,
                    reply_turn_id="turn-7",
                )
            )

        assert isinstance(raised.value, SessionPeerError) is final
        assert not final or cast(SessionPeerError, raised.value).final
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_reply_to_a_malformed_bot_id_is_refused_for_good(
    sessions: VibeBotLocalSessions,
) -> None:
    """No later attempt can land, so `send_reply` drops it instead of retrying."""
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        with pytest.raises(SessionPeerError):
            await sessions.deliver_reply(
                HostedSendParams(
                    target_session_id="vibebot:x",
                    text="All green.",
                    idempotency_key="k",
                    sender=SessionMessageSender(session_id="ls-1"),
                    reply=True,
                )
            )
        assert client.reports == []
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_the_owed_reply_of_a_local_turn_becomes_the_bots_turn_end_with_its_turn_id(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        response = await sessions.deliver_reply(
            HostedSendParams(
                target_session_id=bot_sender_id(BOT, "local_cb-1"),
                text="All green.",
                idempotency_key="k",
                sender=SessionMessageSender(session_id="ls-1"),
                reply=True,
                reply_turn_id="turn-7",
            )
        )

        assert response.session_id == bot_sender_id(BOT, "local_cb-1")
        assert client.report_bots == [BOT]
        assert client.reports == [
            {
                "kind": "turn_ended",
                "clientId": client_id,
                "threadId": "local_cb-1",
                "localSessionId": "ls-1",
                "turnId": "turn-7",
                "result": {"outcome": "completed", "finalText": "All green."},
            }
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "result"),
    [
        ("failed", {"outcome": "failed", "error": "Its turn failed: Rate limited"}),
        ("interrupted", {"outcome": "cancelled"}),
        (None, {"outcome": "completed", "finalText": "Its turn failed: Rate limited"}),
    ],
)
async def test_a_local_turn_that_failed_or_was_stopped_reaches_the_bot_as_such(
    sessions: VibeBotLocalSessions, outcome: ReplyOutcome | None, result: dict[str, str]
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await sessions.deliver_reply(
            HostedSendParams(
                target_session_id=bot_sender_id(BOT, "local_cb-1"),
                text="Its turn failed: Rate limited",
                idempotency_key="k",
                sender=SessionMessageSender(session_id="ls-1"),
                reply=True,
                reply_turn_id="turn-7",
                reply_outcome=outcome,
            )
        )

        [report] = client.reports
        assert report["result"] == result
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


def _github_pr(
    number: int,
    *,
    title: str | None = None,
    state: str | None = None,
    checks: str | None = None,
    url: str | None = None,
) -> PublicSessionArtifact:
    return PublicSessionArtifact(
        id=f"a-{number}",
        session_id="ls-1",
        provider="github",
        external_key=f"github.com/mistralai/dashboard/pull/{number}",
        external_url=url or f"https://github.com/mistralai/dashboard/pull/{number}",
        display_title=title,
        discovered_at="2026-11-25T10:00:00Z",
        details=PublicGitHubPullRequestDetails.model_validate({
            "repoHost": "github.com",
            "repoOwner": "mistralai",
            "repoName": "dashboard",
            "pullRequestNumber": number,
            **({"state": state} if state else {}),
            **({"checksStatus": checks} if checks else {}),
        }),
    )


async def _reply(sessions: VibeBotLocalSessions) -> None:
    await sessions.deliver_reply(
        HostedSendParams(
            target_session_id=bot_sender_id(BOT, "local_cb-1"),
            text="Opened the PR.",
            idempotency_key="k",
            sender=SessionMessageSender(session_id="ls-1"),
            reply=True,
            reply_turn_id="turn-7",
        )
    )


@pytest.mark.asyncio
async def test_a_local_turn_end_reports_the_sessions_pull_requests_first(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    gitlab = PublicSessionArtifact(
        id="a-mr",
        session_id="ls-1",
        provider="gitlab",
        external_key="gitlab.com/42/merge_requests/7",
        external_url="https://gitlab.com/acme/app/-/merge_requests/7",
        discovered_at="2026-11-25T10:00:00Z",
        details=PublicGitLabMergeRequestDetails.model_validate({
            "repoHost": "gitlab.com",
            "projectPath": "acme/app",
            "mergeRequestIid": 7,
        }),
    )
    controller = _controller(
        _FakeSessionApi([]),
        client,
        sessions,
        session_artifacts={
            "ls-1": [
                _github_pr(1, title="Fix login", state="merged", checks="passing"),
                _github_pr(2, state="draft"),
                gitlab,
            ]
        },
    )
    try:
        client_id = await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await _reply(sessions)

        assert [r["kind"] for r in client.reports] == ["pull_requests", "turn_ended"]
        assert client.reports[0] == {
            "kind": "pull_requests",
            "clientId": client_id,
            "threadId": "local_cb-1",
            "localSessionId": "ls-1",
            "pullRequests": [
                {
                    "url": "https://github.com/mistralai/dashboard/pull/1",
                    "title": "Fix login",
                    "state": "merged",
                    "checks": "passing",
                },
                {
                    "url": "https://github.com/mistralai/dashboard/pull/2",
                    "title": "mistralai/dashboard#2",
                    "state": "draft",
                    "checks": "none",
                },
            ],
        }
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_the_report_is_the_latest_pull_requests_the_bot_keeps_as_found(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]),
        client,
        sessions,
        session_artifacts={
            "ls-1": [
                *(_github_pr(n) for n in range(1, 12)),
                _github_pr(12, title="x" * 200),
            ]
        },
    )
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await _reply(sessions)

        prs = client.reports[0]["pullRequests"]
        assert [pr["url"].rsplit("/", 1)[-1] for pr in prs] == [
            str(n) for n in range(3, 13)
        ]
        assert prs[-1]["title"] == "x" * 200
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


def _gitlab_mr(iid: int) -> PublicSessionArtifact:
    return PublicSessionArtifact(
        id=f"mr-{iid}",
        session_id="ls-1",
        provider="gitlab",
        external_key=f"gitlab.com/42/merge_requests/{iid}",
        external_url=f"https://gitlab.com/acme/app/-/merge_requests/{iid}",
        discovered_at="2026-11-25T10:00:00Z",
        details=PublicGitLabMergeRequestDetails.model_validate({
            "repoHost": "gitlab.com",
            "projectPath": "acme/app",
            "mergeRequestIid": iid,
        }),
    )


@pytest.mark.asyncio
async def test_newer_merge_requests_of_another_forge_never_push_out_a_github_pull_request(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]),
        client,
        sessions,
        session_artifacts={
            "ls-1": [_github_pr(1), *(_gitlab_mr(n) for n in range(10))]
        },
    )
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await _reply(sessions)

        assert [pr["url"] for pr in client.reports[0]["pullRequests"]] == [
            "https://github.com/mistralai/dashboard/pull/1"
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_pull_requests_that_are_gone_are_cleared_once(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    artifacts = {"ls-1": [_github_pr(1)]}
    controller = _controller(
        _FakeSessionApi([]), client, sessions, session_artifacts=artifacts
    )
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await _reply(sessions)
        artifacts["ls-1"] = []
        await _reply(sessions)
        await _reply(sessions)

        assert [
            (r["kind"], len(r.get("pullRequests", ()))) for r in client.reports
        ] == [
            ("pull_requests", 1),
            ("turn_ended", 0),
            ("pull_requests", 0),
            ("turn_ended", 0),
            ("turn_ended", 0),
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_pull_requests_already_reported_are_not_reported_again(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    artifacts = {"ls-1": [_github_pr(1)]}
    controller = _controller(
        _FakeSessionApi([]), client, sessions, session_artifacts=artifacts
    )
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await _reply(sessions)
        await _reply(sessions)
        artifacts["ls-1"] = [_github_pr(1, state="merged")]
        await _reply(sessions)

        assert [r["kind"] for r in client.reports] == [
            "pull_requests",
            "turn_ended",
            "turn_ended",
            "pull_requests",
            "turn_ended",
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_thread_followed_again_after_it_left_reports_its_pull_requests_again(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]),
        client,
        sessions,
        session_artifacts={"ls-1": [_github_pr(1)]},
    )
    thread = {"threadId": "local_cb-1", "handle": "run-tests", "localSessionId": "ls-1"}
    try:
        await _follow(controller, [thread])
        await _reply(sessions)
        await _follow(controller, [])
        await _follow(controller, [thread])

        await _reply(sessions)

        assert [r["kind"] for r in client.reports] == [
            "pull_requests",
            "turn_ended",
            "pull_requests",
            "turn_ended",
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_session_without_pull_requests_reports_only_its_turn_end(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await _reply(sessions)

        assert [r["kind"] for r in client.reports] == ["turn_ended"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [VibeBotCallRefused("unknown kind"), RuntimeError("the BFF is down")],
    ids=["refused", "failed"],
)
async def test_a_pull_request_report_that_fails_never_holds_the_turn_end(
    sessions: VibeBotLocalSessions, failure: Exception
) -> None:
    client = _FakeClient()
    client.failing_reports = [failure]
    controller = _controller(
        _FakeSessionApi([]),
        client,
        sessions,
        session_artifacts={"ls-1": [_github_pr(1)]},
    )
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await _reply(sessions)

        assert [r["kind"] for r in client.reports] == ["turn_ended"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_unreadable_artifacts_never_hold_the_turn_end(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)

    async def broken(session_id: str) -> list[PublicSessionArtifact]:
        raise OSError("meta.json is unreadable")

    controller.sessions.session_artifacts = broken
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )
        controller.sessions.session_artifacts = broken

        await _reply(sessions)

        assert [r["kind"] for r in client.reports] == ["turn_ended"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, VibeBotCallRefused("unknown kind"), RuntimeError("old BFF")]
)
async def test_a_local_turn_waiting_on_the_user_tells_the_bot_which_may_refuse_it(
    sessions: VibeBotLocalSessions, failure: Exception | None
) -> None:
    """VIB2-436: the bot hears a local turn waits on the user, with what it
    asks; its refusal is a peer error, as for any other send.
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )
        if failure is not None:
            client.failing_reports.append(failure)
        params = SessionPeerWaitingParams(
            target_session_id=bot_sender_id(BOT, "local_cb-1"),
            sender=SessionMessageSender(session_id="ls-1"),
            turn_id="turn-7",
            waiting=SessionWaitingForUser(
                kind="approval", summary="bash: rm -rf build"
            ),
            hops=2,
            idempotency_key="k",
        )

        if failure is None:
            await sessions.deliver_waiting(params)
        else:
            with pytest.raises(Exception) as raised:
                await sessions.deliver_waiting(params)
            assert isinstance(raised.value, SessionPeerError) is isinstance(
                failure, VibeBotCallRefused
            )

        if failure is None:
            assert client.reports == [
                {
                    "kind": "waiting_for_user",
                    "clientId": client_id,
                    "threadId": "local_cb-1",
                    "localSessionId": "ls-1",
                    "turnId": "turn-7",
                    "waitingFor": "approval",
                    "summary": "bash: rm -rf build",
                }
            ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_approval_wait_tells_the_bot_its_tool(
    sessions: VibeBotLocalSessions,
) -> None:
    """Paul on #86046: the bot skips an approval its session's rule answers."""
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await sessions.deliver_waiting(
            SessionPeerWaitingParams(
                target_session_id=bot_sender_id(BOT, "local_cb-1"),
                sender=SessionMessageSender(session_id="ls-1"),
                turn_id="turn-7",
                waiting=SessionWaitingForUser(
                    kind="approval", summary="bash: rm -rf build", tool="bash"
                ),
                hops=2,
                idempotency_key="k",
            )
        )

        [report] = client.reports
        assert report["tool"] == "bash"
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("summary", "told"),
    [
        ("x" * 5000, "x" * (MAX_BOT_WAITING_SUMMARY_CHARS - 1) + "…"),
        ("🙂" * 1000, "🙂" * ((MAX_BOT_WAITING_SUMMARY_CHARS - 1) // 2) + "…"),
    ],
    ids=["ascii", "astral"],
)
async def test_a_wait_reaches_the_bot_cut_to_what_its_validators_count(
    sessions: VibeBotLocalSessions, summary: str, told: str
) -> None:
    """The bot takes a summary of at most its limit in UTF-16 code units, as
    its JavaScript and Python validators count.
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                }
            ],
        )

        await sessions.deliver_waiting(
            SessionPeerWaitingParams(
                target_session_id=bot_sender_id(BOT, "local_cb-1"),
                sender=SessionMessageSender(session_id="ls-1"),
                turn_id="turn-7",
                waiting=SessionWaitingForUser(kind="question", summary=summary),
                hops=2,
                idempotency_key="k",
            )
        )

        [report] = client.reports
        assert report["summary"] == told
        assert (
            len(report["summary"].encode("utf-16-le")) // 2
            <= MAX_BOT_WAITING_SUMMARY_CHARS
        )
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


def _waiting(thread: str, session: str, turn: str) -> SessionPeerWaitingParams:
    return SessionPeerWaitingParams(
        target_session_id=bot_sender_id(BOT, thread),
        sender=SessionMessageSender(session_id=session),
        turn_id=turn,
        waiting=SessionWaitingForUser(kind="approval", summary=f"wait {turn}"),
        hops=2,
        idempotency_key=f"k-{turn}",
    )


async def _held(
    sessions: VibeBotLocalSessions, params: SessionPeerWaitingParams
) -> None:
    # Held, yet failed: the session keeps it untold and tells it on its next open.
    with pytest.raises(SessionPeerError, match="not started yet"):
        await sessions.deliver_waiting(params)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _waits(client: _FakeClient) -> list[str]:
    return [r["turnId"] for r in client.reports if r["kind"] == "waiting_for_user"]


@pytest.mark.asyncio
async def test_a_wait_before_its_start_is_accepted_reaches_the_bot_right_after_the_accept(
    sessions: VibeBotLocalSessions,
) -> None:
    """VIB2-436: a local turn can wait on the user before its start's accept
    reaches the bot, which does not know the thread yet; the latest such wait
    goes right after the accept instead.
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        await _held(sessions, _waiting("local_call-1", "ls-1", "turn-older"))
        await _held(sessions, _waiting("local_call-1", "ls-1", "turn-latest"))
        assert client.reports == []

        await _deliver(controller, [START])

        assert [(r["kind"], r.get("turnId")) for r in client.reports] == [
            ("accepted", "turn-first"),
            ("waiting_for_user", "turn-latest"),
        ]
        await _deliver(controller, [START])
        assert _waits(client) == ["turn-latest"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["refused", "duplicate"])
async def test_a_wait_held_for_a_start_the_bot_does_not_take_never_reaches_it(
    sessions: VibeBotLocalSessions, outcome: str
) -> None:
    client = _FakeClient(duplicate=outcome == "duplicate")
    if outcome == "refused":
        client.failing_starts = 1
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)
        await _held(sessions, _waiting("local_call-1", "ls-1", "turn-first"))

        await _deliver(controller, [START])
        client.duplicate = False
        await _follow(
            controller, [_local("local_call-1", "ls-1", sessions.client_id(BOT))]
        )
        await _settle()

        assert _waits(client) == []
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_wait_held_until_a_follow_lists_its_thread_then_reaches_the_bot(
    sessions: VibeBotLocalSessions,
) -> None:
    """After a restart, a session can tell its wait before the first follow
    lists its thread again.
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(controller)
        await _held(sessions, _waiting("local_cb-1", "ls-1", "turn-7"))
        assert client.reports == []

        await _follow(controller, [_local("local_cb-1", "ls-1", client_id)])
        await _settle()

        assert _waits(client) == ["turn-7"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [VibeBotCallRefused("unknown_thread"), RuntimeError("BFF down")]
)
async def test_a_held_wait_the_bot_fails_to_take_is_left_to_the_session(
    sessions: VibeBotLocalSessions, failure: Exception
) -> None:
    """Dropped either way: the session kept it untold, and tells it on its
    next open; a later follow tells nothing old.
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(controller)
        await _held(sessions, _waiting("local_cb-1", "ls-1", "turn-older"))
        client.failing_reports.append(failure)
        await _follow(controller, [_local("local_cb-1", "ls-1", client_id)])
        await _settle()
        await _follow(controller, [_local("local_cb-1", "ls-1", client_id)])
        await _settle()
        assert _waits(client) == []

        await sessions.deliver_waiting(_waiting("local_cb-1", "ls-1", "turn-latest"))
        await _follow(controller, [_local("local_cb-1", "ls-1", client_id)])
        await _settle()

        assert _waits(client) == ["turn-latest"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_wait_told_while_an_older_one_is_released_drops_the_older_one(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(controller)
        await _held(sessions, _waiting("local_cb-1", "ls-1", "turn-older"))
        # The follow's release runs later: the newer wait comes before it.
        await _follow(controller, [_local("local_cb-1", "ls-1", client_id)])

        await sessions.deliver_waiting(_waiting("local_cb-1", "ls-1", "turn-latest"))
        await _settle()

        assert _waits(client) == ["turn-latest"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


async def _deliver(
    controller: VibeBotController, deliveries: list[dict[str, Any]], bot: str = BOT
) -> None:
    await controller.dispatch(
        "vibebot/deliver", {"botWorkflowId": bot, "deliveries": deliveries}
    )


WAKE = {
    "kind": "send",
    "requestId": "wake-1",
    "threadId": "local_cb-1",
    "localSessionId": "ls-1",
    "text": "rerun them",
}


START = {
    "kind": "start",
    "requestId": "start-call-1",
    "threadId": "local_call-1",
    "handle": "run-tests",
    "title": "Run the tests",
    "brief": "Run the tests.",
}


@pytest.mark.asyncio
async def test_a_start_delivery_starts_one_local_session_under_its_key_and_reports_it(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(controller)

        await _deliver(
            controller,
            [
                {
                    **START,
                    "model": "glm-5-latest-short",
                    "approvalPolicy": "smart-approve",
                }
            ],
        )

        [started] = client.started
        assert (started["bot"], started["key"], started["thread"]) == (
            BOT,
            "start-call-1",
            "local_call-1",
        )
        assert (
            started["title"] == "Run the tests"
            and "Run the tests." in started["prompt"]
        )
        assert (started["model"], started["approval_policy"]) == (
            "glm-5-latest-short",
            "smart-approve",
        )
        # Benjamin's review: a peer's message is a request, and the cloud threads cannot read this computer's files.
        assert 'relation="peer"' in started["prompt"]
        assert "can't read files on this computer" in started["prompt"]
        assert "`send_to_session` with `session_id`" in started["prompt"]
        # The bot's threads are not project sessions, so what the session tools
        # say about the session that started the turn does not apply to them.
        assert "not sessions of this project" in started["prompt"]
        assert "`request_answer` is refused for them" in started["prompt"]
        assert client.reports == [
            {
                "kind": "accepted",
                "clientId": client_id,
                "requestId": "start-call-1",
                "threadId": "local_call-1",
                "localSessionId": "ls-1",
                "turnId": "turn-first",
            }
        ]
        assert sessions.of(BOT).find("run-tests") is not None
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_follow_says_this_server_starts_local_threads(
    sessions: VibeBotLocalSessions,
) -> None:
    controller = _controller(_FakeSessionApi([]), _FakeClient(), sessions)
    try:
        response = await controller.dispatch(
            "vibebot/follow",
            {"botWorkflowId": BOT, "sessionIds": [], "localSessions": []},
        )

        assert response.model_dump(by_alias=True)["startsLocal"] is True
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


def _local(thread: str, session: str, client_id: str) -> dict[str, Any]:
    return {
        "threadId": thread,
        "handle": thread,
        "localSessionId": session,
        "clientId": client_id,
    }


async def _archived(
    controller: VibeBotController, local_sessions: list[dict[str, Any]]
) -> dict[str, Any]:
    response = await controller.dispatch(
        "vibebot/follow",
        {
            "botWorkflowId": BOT,
            "sessionIds": [],
            "localSessions": local_sessions,
            "ended": "archived",
        },
    )
    return response.model_dump(by_alias=True)


@pytest.mark.asyncio
async def test_a_followed_bot_is_still_followed(sessions: VibeBotLocalSessions) -> None:
    controller = _controller(_FakeSessionApi([]), _FakeClient(), sessions)
    try:
        response = await controller.dispatch(
            "vibebot/follow",
            {"botWorkflowId": BOT, "sessionIds": [], "localSessions": []},
        )

        assert response.model_dump(by_alias=True)["following"] is True
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_archived_bot_is_no_longer_followed_and_its_sessions_here_stop(
    sessions: VibeBotLocalSessions,
) -> None:
    """VIB2-330: the bot's run ended without this machine taking its stops
    (offline then); the client relays why, and the server decides.
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        here = await _follow(controller)
        live = [_local("local_a", "ls-a", here), _local("local_b", "ls-b", "desk-2")]
        await _follow(controller, live)

        answer = await _archived(controller, live)

        assert answer["following"] is False
        assert client.stopped == ["ls-a"]
        assert not any(key[0] == BOT for key in controller._followers)
        assert sessions.of(BOT).threads == {}
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_archived_bot_this_server_never_followed_still_stops_its_sessions(
    sessions: VibeBotLocalSessions,
) -> None:
    """After a restart the server holds none of the bot's sessions: the
    ones the client relays, from the bot's last state, are stopped.
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        here = sessions.client_id(BOT)

        answer = await _archived(controller, [_local("local_a", "ls-a", here)])

        assert answer["following"] is False
        assert client.stopped == ["ls-a"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_archived_bot_stops_the_sessions_of_this_desktop_profile(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]), client, sessions, instance="/profiles/dev"
    )
    try:
        here = controller.client_id(BOT)
        other = sessions.client_id(BOT, instance="/profiles/dev-port-5182")
        live = [_local("local_a", "ls-a", here), _local("local_b", "ls-b", other)]

        answer = await _archived(controller, live)

        assert answer["clientId"] == here
        assert client.stopped == ["ls-a"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_archived_bot_whose_stop_failed_is_followed_until_it_stops(
    sessions: VibeBotLocalSessions,
) -> None:
    """A stop that failed is tried again on the next follow, so the client
    keeps asking.
    """
    client = _FakeClient()
    failing = [RuntimeError("the session is busy")]

    async def stop_local(
        *, bot: str, local_session_id: str, idempotency_key: str
    ) -> None:
        if failing:
            raise failing.pop()
        client.stopped.append(local_session_id)

    client.stop_local = stop_local  # type: ignore[method-assign]
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        local = [_local("local_a", "ls-a", sessions.client_id(BOT))]

        first = await _archived(controller, local)
        second = await _archived(controller, local)

        assert (first["following"], second["following"]) == (True, False)
        assert client.stopped == ["ls-a"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_archived_bot_whose_session_is_gone_counts_it_stopped(
    sessions: VibeBotLocalSessions,
) -> None:
    """A session the user deleted has nothing to stop: the client stops
    asking, rather than every 5 s for good.
    """
    client = _FakeClient()

    async def stop_local(
        *, bot: str, local_session_id: str, idempotency_key: str
    ) -> None:
        raise VibeBotLocalSessionGone(local_session_id)

    client.stop_local = stop_local  # type: ignore[method-assign]
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        local = [_local("local_a", "ls-a", sessions.client_id(BOT))]

        answer = await _archived(controller, local)

        assert answer["following"] is False
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_bot_that_stopped_otherwise_is_no_longer_followed_and_keeps_its_local_threads(
    sessions: VibeBotLocalSessions,
) -> None:
    """Its run ended (not archived): nothing to follow until the user starts
    it again, so the client stops asking until it follows the bot again.
    Nothing is stopped or sent again meanwhile.
    """
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        here = await _follow(controller)
        live = [_local("local_a", "ls-a", here)]
        await _follow(controller, live)

        response = await controller.dispatch(
            "vibebot/follow",
            {
                "botWorkflowId": BOT,
                "sessionIds": [],
                "localSessions": [],
                "ended": "stopped",
            },
        )

        assert response.model_dump(by_alias=True)["following"] is False
        assert not any(key[0] == BOT for key in controller._followers)
        assert set(sessions.of(BOT).threads) == {"local_a"}
        assert client.stopped == []
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_peers", "asks"),
    [
        (
            True,
            "ask the thread that gave you this task with `start_turn`, then end your turn",
        ),
        (False, "end your turn with a final reply that starts with `Question:`"),
    ],
)
async def test_a_started_session_asks_the_thread_that_gave_it_the_task(
    sessions: VibeBotLocalSessions, session_peers: bool, asks: str
) -> None:
    """VIB2-433: only the orchestrator asks the user, so the session asks
    its thread instead.
    """
    client = _FakeClient(session_peers=session_peers)
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        await _deliver(controller, [START])

        [started] = client.started
        assert asks in started["prompt"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_start_names_no_session_tool_the_session_will_not_have(
    sessions: VibeBotLocalSessions,
) -> None:
    """Staging QA of #83140: without `sessionPeers`, a local session has no
    `send_to_session`; its task must not tell it to call that tool.
    """
    client = _FakeClient(session_peers=False)
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        await _deliver(controller, [START])

        [started] = client.started
        assert "send_to_session" not in started["prompt"]
        assert "can't read files on this computer" in started["prompt"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_start_that_fails_here_is_refused_with_its_reason(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    client.failing_starts = 1
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(controller)

        await _deliver(controller, [START])

        assert client.reports == [
            {
                "kind": "refused",
                "clientId": client_id,
                "requestId": "start-call-1",
                "threadId": "local_call-1",
                "error": "the model `nope` is not in this computer's Vibe config",
            }
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_start_the_bot_no_longer_waits_for_archives_its_session(
    sessions: VibeBotLocalSessions,
) -> None:
    """Stopped, archived, or another machine's meanwhile: no session it does not know of keeps running."""
    client = _FakeClient(duplicate=True)
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        await _deliver(controller, [START])

        assert client.archived == ["ls-1"] and sessions.of(BOT).threads == {}
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "folder",
    ["/Users/ada/dev/app", "/Users/ada/dev/app/packages/web", "/Users/ada/dev/app/"],
)
async def test_a_start_runs_in_a_local_project_or_a_folder_inside_one(
    sessions: VibeBotLocalSessions, folder: str
) -> None:
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]), client, sessions, project_roots=["/Users/ada/dev/app"]
    )
    try:
        await _follow(controller)

        await _deliver(
            controller, [{**START, "checkout": {"kind": "directory", "path": folder}}]
        )

        assert [s["checkout"]["path"] for s in client.started] == [folder]
        assert [r["kind"] for r in client.reports] == ["accepted"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "checkout",
    [
        {
            "kind": "new_worktree",
            "repository": "/Users/ada",
            "path": "/Users/ada/dev/app",
        },
        {"kind": "directory", "path": "/Users/ada", "repository": "/Users/ada/dev/app"},
        {"kind": "new_worktree", "repository": "", "path": ""},
        {"kind": "elsewhere", "path": "/Users/ada/dev/app"},
    ],
)
async def test_a_start_checks_the_folder_its_checkout_kind_names(
    sessions: VibeBotLocalSessions, checkout: dict[str, str]
) -> None:
    """Benjamin's review: Desktop runs in the field the kind names, so that field is the one checked."""
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]), client, sessions, project_roots=["/Users/ada/dev/app"]
    )
    try:
        await _follow(controller)

        await _deliver(controller, [{**START, "checkout": checkout}])

        assert client.started == []
        assert [r["kind"] for r in client.reports] == ["refused"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_new_worktree_of_a_local_project_starts(
    sessions: VibeBotLocalSessions,
) -> None:
    checkout = {"kind": "new_worktree", "repository": "/Users/ada/dev/app"}
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]), client, sessions, project_roots=["/Users/ada/dev/app"]
    )
    try:
        await _follow(controller)

        await _deliver(controller, [{**START, "checkout": checkout}])

        assert [s["checkout"] for s in client.started] == [checkout]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_start_through_a_symlink_that_leaves_the_project_is_refused(
    sessions: VibeBotLocalSessions, tmp_path: Path
) -> None:
    """Gabriel's review: a link inside a project to a folder outside it does not make that folder a project."""
    project = tmp_path / "app"
    secrets = tmp_path / "secrets"
    project.mkdir()
    secrets.mkdir()
    (project / "escape").symlink_to(secrets)
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]), client, sessions, project_roots=[str(project)]
    )
    try:
        await _follow(controller)

        await _deliver(
            controller,
            [
                {
                    **START,
                    "checkout": {"kind": "directory", "path": str(project / "escape")},
                }
            ],
        )

        assert client.started == []
        [refused] = client.reports
        assert "not one of the user's local projects" in refused["error"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_start_in_a_project_reached_through_a_symlinked_root_runs(
    sessions: VibeBotLocalSessions, tmp_path: Path
) -> None:
    real = tmp_path / "real" / "app"
    real.mkdir(parents=True)
    (tmp_path / "linked").symlink_to(tmp_path / "real")
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]),
        client,
        sessions,
        project_roots=[str(tmp_path / "linked" / "app")],
    )
    try:
        await _follow(controller)

        await _deliver(
            controller,
            [{**START, "checkout": {"kind": "directory", "path": str(real / ".")}}],
        )

        assert [r["kind"] for r in client.reports] == ["accepted"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "folder",
    ["/Users/ada", "/Users/ada/dev/application", "/Users/ada/dev/app/../secrets", "~"],
)
async def test_a_start_outside_the_users_local_projects_is_refused_before_it_starts(
    sessions: VibeBotLocalSessions, folder: str
) -> None:
    """A trigger's payload must not pick any folder on the computer (review B1)."""
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]), client, sessions, project_roots=["/Users/ada/dev/app"]
    )
    try:
        await _follow(controller)

        await _deliver(
            controller, [{**START, "checkout": {"kind": "directory", "path": folder}}]
        )

        assert client.started == []
        [refused] = client.reports
        assert refused["kind"] == "refused"
        assert "not one of the user's local projects" in refused["error"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_start_handed_back_after_a_lost_report_starts_under_the_same_key(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    client.failing_reports = [RuntimeError("the BFF is down")]
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        await _deliver(controller, [START])
        await _deliver(controller, [START])

        assert [s["key"] for s in client.started] == ["start-call-1", "start-call-1"]
        assert [r["kind"] for r in client.reports] == ["accepted"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_held_delivery_is_sent_under_its_key_then_reported(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(controller)

        await _deliver(controller, [WAKE])

        assert [(s["text"], s["key"]) for s in client.sent] == [
            ("rerun them", "wake-1")
        ]
        assert client.reports == [
            {
                "kind": "accepted",
                "clientId": client_id,
                "requestId": "wake-1",
                "threadId": "local_cb-1",
                "localSessionId": "ls-1",
                "turnId": "turn-wake-1",
            }
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_deferred_delivery_is_queued_not_started(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        await _deliver(controller, [{**WAKE, "delivery": "deferred"}])

        assert [s["delivery"] for s in client.sent] == ["queue"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_delivery_handed_back_after_a_crash_goes_again_under_the_same_key(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    # Delivered, then the report was lost (a crash, the BFF down): the bot
    # hands it back in its next heartbeat.
    client.failing_reports = [RuntimeError("the BFF is down")]
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        await _deliver(controller, [WAKE])
        await _deliver(controller, [WAKE])

        assert [s["key"] for s in client.sent] == ["wake-1", "wake-1"]
        assert [r["requestId"] for r in client.reports] == ["wake-1"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_held_deliveries_go_in_the_order_the_bot_gives_them(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    stop = {
        "kind": "stop",
        "requestId": "stop-1",
        "threadId": "local_cb-2",
        "localSessionId": "ls-2",
    }
    try:
        await _follow(controller)

        await _deliver(controller, [stop, WAKE])

        assert client.stopped == ["ls-2"]
        assert [r["requestId"] for r in client.reports] == ["stop-1", "wake-1"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


def test_each_bot_gets_its_own_client_id_kept_across_restarts(tmp_path: Path) -> None:
    first = VibeBotLocalSessions(client_id_file=tmp_path / "id")
    ids = {
        bot: first.client_id(bot)
        for bot in ("vibe-bot--u1--default", "vibe-bot--u1--work")
    }
    again = VibeBotLocalSessions(client_id_file=tmp_path / "id")

    assert len(set(ids.values())) == 2
    assert {bot: again.client_id(bot) for bot in ids} == ids


def test_two_desktops_on_one_vibe_home_get_their_own_ids_kept_across_restarts(
    tmp_path: Path,
) -> None:
    """Two dev Desktops share the dev Vibe home: one id would make the bot take
    them for one Desktop, each taking the other's starts and tool calls.
    """
    one = VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")
    other = VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")
    first = one.client_id(BOT, instance="/profiles/dev")
    second = other.client_id(BOT, instance="/profiles/dev-port-5182")
    again = VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")

    assert first != second
    assert again.client_id(BOT, instance="/profiles/dev") == first
    assert again.client_id(BOT, instance="/profiles/dev-port-5182") == second


def test_the_first_desktop_after_the_upgrade_keeps_the_machines_ids(
    tmp_path: Path,
) -> None:
    """Its open start cards and local tool rules are keyed on the id it had."""
    legacy = tmp_path / "vibe_bot_client_id"
    legacy.write_text(json.dumps({BOT: "d2f98138", "vibe-bot--u1--work": "w-1"}))
    sessions = VibeBotLocalSessions(client_id_file=legacy)

    assert sessions.client_id(BOT, instance="/profiles/installed") == "d2f98138"
    assert sessions.client_id(BOT, instance="/profiles/dev") != "d2f98138"
    reopened = VibeBotLocalSessions(client_id_file=legacy)
    assert reopened.client_id(BOT, instance="/profiles/installed") == "d2f98138"
    assert (
        reopened.client_id("vibe-bot--u1--work", instance="/profiles/installed")
        == "w-1"
    )
    assert reopened.client_id(BOT, instance="/profiles/dev") != "d2f98138"


def test_a_side_by_side_copy_never_takes_the_machines_ids_from_its_desktop(
    tmp_path: Path,
) -> None:
    """Bugbot on #83930: a dev Desktop's Vibe home is inside its profile, and a
    per-port copy of that profile is deleted on quit. The copy asking first must
    not keep the ids the Desktop's open start cards and tool rules are keyed on.
    """
    profile = tmp_path / "le-chat-desktop-dev"
    legacy = profile / "vibe" / "vibe_bot_client_id"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({BOT: "d2f98138"}))
    sessions = VibeBotLocalSessions(client_id_file=legacy)

    copy = sessions.client_id(
        BOT, instance=str(tmp_path / "le-chat-desktop-dev-port-5182")
    )
    reopened = VibeBotLocalSessions(client_id_file=legacy)

    assert copy != "d2f98138"
    assert reopened.client_id(BOT, instance=str(profile)) == "d2f98138"


def test_a_side_by_side_copy_on_a_shared_vibe_home_never_adopts(tmp_path: Path) -> None:
    """Felix on #83930: a dev build run with `VIBE_HOME=~/.vibe` beside the
    installed app; its per-port copy must not keep the installed app's ids.
    """
    legacy = tmp_path / "home" / ".vibe" / "vibe_bot_client_id"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({BOT: "d2f98138"}))
    app_data = tmp_path / "Application Support"
    sessions = VibeBotLocalSessions(client_id_file=legacy)

    copy = sessions.client_id(
        BOT, instance=str(app_data / "le-chat-desktop-dev-port-5182")
    )
    installed = VibeBotLocalSessions(client_id_file=legacy).client_id(
        BOT, instance=str(app_data / "le-chat-desktop")
    )

    assert copy != "d2f98138"
    assert installed == "d2f98138"


def test_app_servers_of_one_desktop_share_its_id_for_a_new_bot(tmp_path: Path) -> None:
    """A multiplexed Desktop runs several app servers: each must report under
    the id the bot knows this Desktop by, whichever minted it first.
    """
    one = VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")
    two = VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")
    one.client_id("vibe-bot--u1--other", instance="/profiles/dev")
    two.client_id("vibe-bot--u1--other", instance="/profiles/dev")

    assert one.client_id(BOT, instance="/profiles/dev") == two.client_id(
        BOT, instance="/profiles/dev"
    )


@pytest.mark.asyncio
async def test_each_desktop_reports_its_deliveries_under_its_own_id(
    tmp_path: Path,
) -> None:
    sessions = VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")
    client = _FakeClient()
    here = _controller(
        _FakeSessionApi([]), client, sessions, instance="/profiles/dev-port-5182"
    )
    try:
        followed = await _follow(here, session_ids=[])
        await _deliver(here, [START])

        assert followed == sessions.client_id(BOT, instance="/profiles/dev-port-5182")
        assert followed != sessions.client_id(BOT, instance="/profiles/dev")
        assert [r["clientId"] for r in client.reports] == [followed]
        assert sessions.of(BOT).find("run-tests").client_id == followed  # type: ignore[union-attr]
    finally:
        await asyncio.gather(*here.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_the_desktops_profile_path_never_leaves_this_computer(
    sessions: VibeBotLocalSessions,
) -> None:
    """It names the OS user: the bot only ever sees the id minted from it."""
    profile = "/Users/someone/Library/Application Support/le-chat-desktop-dev"
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions, instance=profile)
    try:
        followed = await controller.dispatch(
            "vibebot/follow",
            {"botWorkflowId": BOT, "sessionIds": [], "localSessions": []},
        )
        await _deliver(controller, [START, {**WAKE, "localSessionId": "ls-1"}])

        sent = json.dumps([followed.model_dump(by_alias=True), *client.reports])
        assert client.reports
        assert "someone" not in sent and "le-chat-desktop" not in sent
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_local_sessions_message_to_its_bot_carries_its_desktops_id(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]), client, sessions, instance="/profiles/dev-port-5182"
    )
    try:
        client_id = await _follow(controller, session_ids=[])

        await sessions.deliver_reply(
            HostedSendParams(
                target_session_id=bot_sender_id(BOT, "local_cb-1"),
                text="Done?",
                idempotency_key="k-1",
                sender=SessionMessageSender(session_id="ls-1"),
            ),
            instance="/profiles/dev-port-5182",
        )

        assert client.reports[-1]["clientId"] == client_id
        assert client_id != sessions.client_id(BOT)
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_reply_goes_under_the_id_of_the_desktop_that_runs_its_session(
    sessions: VibeBotLocalSessions,
) -> None:
    """The reply may leave on a connection with no Desktop instance (a new
    channel, a reconnect): the session's own Desktop still names it.
    """
    client = _FakeClient()
    controller = _controller(
        _FakeSessionApi([]), client, sessions, instance="/profiles/dev-port-5182"
    )
    try:
        client_id = await _follow(
            controller,
            [
                {
                    "threadId": "local_cb-1",
                    "handle": "run-tests",
                    "localSessionId": "ls-1",
                    "clientId": "desk-of-the-session",
                }
            ],
            session_ids=[],
        )

        await sessions.deliver_reply(
            HostedSendParams(
                target_session_id=bot_sender_id(BOT, "local_cb-1"),
                text="Done.",
                idempotency_key="k-1",
                sender=SessionMessageSender(session_id="ls-1"),
                reply=True,
            )
        )

        assert client.reports[-1]["clientId"] == "desk-of-the-session"
        assert client_id != "desk-of-the-session"
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


def test_desktops_minting_at_once_agree_on_one_id(tmp_path: Path) -> None:
    """A multiplexed Desktop's app servers can mint its id at the same time."""
    barrier = threading.Barrier(8)

    def mint() -> str:
        sessions = VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")
        barrier.wait()
        return sessions.client_id(BOT, instance="/profiles/dev")

    with ThreadPoolExecutor(8) as pool:
        ids = list(pool.map(lambda _: mint(), range(8)))

    assert len(set(ids)) == 1


def test_a_first_desktop_with_no_machine_ids_mints_its_own(tmp_path: Path) -> None:
    sessions = VibeBotLocalSessions(client_id_file=tmp_path / "vibe_bot_client_id")

    mine = sessions.client_id(BOT, instance="/profiles/dev")

    assert mine != sessions.client_id(BOT, instance="/profiles/dev-port-5182")
    assert not (tmp_path / "vibe_bot_client_id").exists()


class _Peers:
    def __init__(self) -> None:
        self.sent: list[SessionPeerSendParams] = []

    def client_capabilities(self) -> ClientCapabilities:
        return ClientCapabilities(session_peers=True)

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        self.sent.append(params)
        return SessionPeerSendResponse(
            session_id=params.target_session_id, queued=False
        )


@pytest.mark.asyncio
async def test_an_owed_reply_carries_its_turn_id_which_never_reaches_the_client() -> (
    None
):
    peers = _Peers()

    async def sender() -> SessionMessageSender:
        return SessionMessageSender(session_id="ls-1")

    async def final(_turn: str) -> str | None:
        return None

    route = ReplyRoute(
        peers=peers,  # type: ignore[arg-type]
        hosts=vibe_bot_session_hosts(
            VibeBotLocalSessions(client_id_file=Path("vibe_bot_client_id"))
        ),
        session_id="ls-1",
        sender=sender,
        busy=lambda: False,
        final_message=final,
    )

    assert (
        await send_reply(
            route,
            OwedReply(to_session_id=bot_sender_id(BOT, "local_cb-1"), turn_id="turn-7"),
            "done",
        )
        == "delivered"
    )

    [params] = peers.sent
    assert isinstance(params, HostedSendParams)
    assert params.reply_turn_id == "turn-7"
    assert "replyTurnId" not in params.model_dump(by_alias=True)


@pytest.mark.asyncio
async def test_a_mid_turn_question_to_the_bot_goes_to_its_thread_as_a_message(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(controller)

        response = await sessions.deliver_reply(
            HostedSendParams(
                target_session_id=bot_sender_id(BOT, "local_cb-1"),
                text="Which policies go in the notes?",
                idempotency_key="k-1",
                sender=SessionMessageSender(session_id="ls-1"),
            )
        )

        assert response.session_id == bot_sender_id(BOT, "local_cb-1")
        assert client.reports == [
            {
                "kind": "message",
                "clientId": client_id,
                "requestId": "k-1",
                "threadId": "local_cb-1",
                "localSessionId": "ls-1",
                "text": "Which policies go in the notes?",
            }
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_message_to_another_thread_goes_to_the_bot_by_handle(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        response = await sessions.deliver_reply(
            HostedSendParams(
                target_session_id=bot_sender_id(BOT, "local_cb-1"),
                text="FYI: tests are slow here",
                idempotency_key="k-2",
                sender=SessionMessageSender(session_id="ls-1"),
                delivery="queue",
                to="fix-login",
            )
        )

        # Live QA: answering with the starter's id made the model think the
        # message went to the wrong session.
        assert response.session_id == "fix-login" and response.queued
        [report] = client.reports
        assert report["to"] == "fix-login" and report["delivery"] == "deferred"
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_message_the_bot_refuses_fails_the_send_with_its_reason(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    client.failing_reports = [RuntimeError("no thread matches `nobody`")]
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        with pytest.raises(
            SessionPeerError, match="may not have reached the bot.*nobody"
        ):
            await sessions.deliver_reply(
                HostedSendParams(
                    target_session_id=bot_sender_id(BOT, "local_cb-1"),
                    text="hi",
                    idempotency_key="k-3",
                    sender=SessionMessageSender(session_id="ls-1"),
                    to="nobody",
                )
            )
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


OTHER_BOT = "vibe-bot--u1--work"


@pytest.mark.asyncio
async def test_a_bots_held_messages_and_deliveries_stay_its_own(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller, bot=BOT, session_ids=[])
        await _follow(controller, bot=OTHER_BOT, session_ids=[])
        for bot in (BOT, OTHER_BOT):
            await _deliver(controller, [WAKE], bot=bot)

        assert [s["bot"] for s in client.sent] == [BOT, OTHER_BOT]
        assert client.report_bots == [BOT, OTHER_BOT]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


def test_a_local_sessions_starter_names_its_bot_and_thread() -> None:
    assert (
        bot_sender_id(BOT, "local_cb-1") == "vibebot:vibe-bot--u1--default:local_cb-1"
    )


@pytest.mark.parametrize(
    "thread_id", ["local_cb-1", "local_typescript:146:hJrPQ7EqO:0:tool:0"]
)
def test_a_local_sessions_starter_reads_back_as_its_bot_and_thread(
    thread_id: str,
) -> None:
    assert _bot_thread_of_sender(bot_sender_id(BOT, thread_id)) == (BOT, thread_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["start_local_session", "send_to_local_session"])
async def test_a_call_of_a_retired_local_session_tool_is_answered_with_what_replaced_it(
    sessions: VibeBotLocalSessions, tool: str
) -> None:
    """A bot session from before `start_session(kind: "code_local")` (then
    `spawn_thread`) may still call one: it must not hang.
    """
    api = _FakeSessionApi([
        _call("cb-old", tool, {"handle": "run-tests", "brief": "x"})
    ])
    client = _FakeClient()
    controller = _controller(api, client, sessions)
    try:
        await _follow(controller)
        await api.answer_received.wait()

        [answer] = api.answers
        assert answer["callbackId"] == "cb-old"
        # The tool's current name, and its name before the rename.
        assert 'start_session(kind: "code_local")' in answer["error"]["message"]
        assert "spawn_thread" in answer["error"]["message"]
        assert "send_message" in answer["error"]["message"]
        assert client.started == [] and client.sent == [] and client.reports == []
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_call_the_stream_shows_is_answered_without_reading_the_calls_again(
    sessions: VibeBotLocalSessions,
) -> None:
    api = _FakeSessionApi([])
    controller = _controller(api, _FakeClient(), sessions)
    try:
        await _follow(controller)
        await _until(lambda: api.stream_opens == 1)
        api.callbacks.append(_call("cb-1", "list_local_tools", {}))
        await _until(lambda: bool(api.answers))

        assert api.answers[0]["callbackId"] == "cb-1"
        assert api.reads == 1 and api.stream_opens == 1
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


class _ClosingStreamApi(_FakeSessionApi):
    """Each stream sends the open calls once, then closes without the end."""

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if str(request.url).endswith("/callbacks/stream"):
            self.stream_opens += 1
            return _sse_response(_sse("callbacks", {"callbacks": self.callbacks}))
        return super().handler(request)


@pytest.mark.asyncio
async def test_a_stream_that_closes_is_opened_again_after_reading_the_calls(
    sessions: VibeBotLocalSessions,
) -> None:
    api = _ClosingStreamApi([])
    controller = _controller(
        api, _FakeClient(), sessions, reconnect_seconds=60, max_reconnect_seconds=60
    )
    slept: list[float] = []
    resume = asyncio.Event()

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        await resume.wait()
        resume.clear()

    controller.sleep = sleep
    try:
        await _follow(controller)
        await _until(lambda: bool(slept))
        api.callbacks.append(_call("cb-1", "list_local_tools", {}))
        reads = api.reads
        resume.set()
        await _until(lambda: bool(api.answers))

        assert api.answers[0]["callbackId"] == "cb-1"
        assert api.reads == reads + 1 and api.stream_opens >= 2
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_the_session_ending_stops_following_it(
    sessions: VibeBotLocalSessions,
) -> None:
    api = _FakeSessionApi([])
    api.ended = True
    controller = _controller(api, _FakeClient(), sessions)
    try:
        await _follow(controller)
        [task] = [f.task for f in controller._followers.values()]
        assert task is not None
        await asyncio.wait_for(task, 2)

        assert api.stream_opens == 1 and api.reads == 1
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_failing_stream_is_retried_with_a_growing_wait(
    sessions: VibeBotLocalSessions,
) -> None:
    api = _FakeSessionApi([])
    stream_failures = [
        httpx2.ConnectError("down"),
        httpx2.Response(503),
        httpx2.Response(500),
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url).endswith("/callbacks/stream") and stream_failures:
            api.stream_opens += 1
            failure = stream_failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        return _FakeSessionApi.handler(api, request)

    api.handler = handler  # type: ignore[method-assign]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        await asyncio.sleep(0)

    controller = _controller(
        api,
        _FakeClient(),
        sessions,
        reconnect_seconds=1,
        max_reconnect_seconds=3,
        sleep=sleep,
    )
    try:
        await _follow(controller)
        await _until(lambda: api.stream_opens == 4)
        api.callbacks.append(_call("cb-1", "list_local_tools", {}))
        await _until(lambda: bool(api.answers))

        assert slept == [1, 2, 3]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


def test_a_failed_client_id_save_keeps_the_ids_already_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bugbot on 97805ff: a crash mid-write must not lose a bot's id, or its local threads stop getting deliveries."""
    client_id_file = tmp_path / "vibe_bot_client_id"
    first = VibeBotLocalSessions(client_id_file=client_id_file).client_id("bot-a")
    write_text = Path.write_text

    def torn_write(path: Path, data: str, *args: Any, **kwargs: Any) -> int:
        write_text(path, data[: len(data) // 2], *args, **kwargs)
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", torn_write)
    VibeBotLocalSessions(client_id_file=client_id_file).client_id("bot-b")
    monkeypatch.undo()

    assert (
        VibeBotLocalSessions(client_id_file=client_id_file).client_id("bot-a") == first
    )


@pytest.mark.asyncio
async def test_a_question_the_bot_refuses_fails_the_local_sessions_send(
    sessions: VibeBotLocalSessions,
) -> None:
    """Bugbot on #81759: a hop-limit refusal of a mid-turn question reaches the
    local session as its send's error.
    """
    client = _FakeClient(claim_refused="hops_exceeded: stop and tell the user")
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        with pytest.raises(SessionPeerError, match="hops_exceeded"):
            await sessions.deliver_reply(
                HostedSendParams(
                    target_session_id=bot_sender_id(BOT, "local_cb-1"),
                    text="and back to you",
                    idempotency_key="k-loop",
                    sender=SessionMessageSender(session_id="ls-1"),
                )
            )
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_start_whose_report_did_not_reach_the_bot_keeps_its_session_for_the_retry(
    sessions: VibeBotLocalSessions,
) -> None:
    """The bot hands the start back under the same key, which finds this session: archiving it would lose it."""
    client = _FakeClient()
    client.failing_reports = [RuntimeError("the BFF is down")]
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller)

        await _deliver(controller, [START])

        assert client.archived == []
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "raised"),
    [
        (ProtocolErrorCode.NOT_FOUND, VibeBotLocalSessionGone),
        (ProtocolErrorCode.INTERNAL_ERROR, RuntimeError),
    ],
)
async def test_a_session_the_client_no_longer_has_is_gone_and_any_other_failure_is_not(
    code: ProtocolErrorCode, raised: type[Exception]
) -> None:
    class _Server:
        async def _request_client(self, *_args: Any, **_kwargs: Any) -> Any:
            raise _ClientRequestFailed("No session ls-9", code)

    client = _VibeBotClientRequests(cast(Any, _Server()))

    with pytest.raises(raised):
        await client.stop_local(bot=BOT, local_session_id="ls-9", idempotency_key="k")


class _ClientAnswering:
    """The client's `vibebot/report` answers, one per call, then served."""

    def __init__(self, answers: list[dict[str, Any]]) -> None:
        self.answers = answers
        self.calls = 0

    async def _request_client(self, *_args: Any, **_kwargs: Any) -> Any:
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else {"duplicate": False}
        return VibeBotReportResponse.model_validate(answer)


async def _send_a_turn_end_through_the_client(
    sessions: VibeBotLocalSessions, server: _ClientAnswering
) -> Any:
    """What the app server does with an owed reply, through the real client
    request and the real retrying send.
    """
    sessions.reporter = _VibeBotClientRequests(cast(Any, server)).report

    class _ThroughTheHost:
        def client_capabilities(self) -> ClientCapabilities:
            return ClientCapabilities(session_peers=True)

        async def send_to_peer_session(
            self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
        ) -> SessionPeerSendResponse:
            return await sessions.deliver_reply(cast(HostedSendParams, params))

    async def sender() -> SessionMessageSender:
        return SessionMessageSender(session_id="ls-1")

    async def final(_turn: str) -> str | None:
        return None

    route = ReplyRoute(
        peers=cast(Any, _ThroughTheHost()),
        hosts=vibe_bot_session_hosts(sessions),
        session_id="ls-1",
        sender=sender,
        busy=lambda: False,
        final_message=final,
    )
    owed = OwedReply(
        to_session_id=bot_sender_id("vibe-bot--qa--default", "local_qa"),
        turn_id="turn-1",
    )
    async with asyncio.timeout(5):
        return await send_reply(route, owed, "The user stopped its turn.")


@pytest.mark.asyncio
async def test_a_reply_to_a_bot_its_desktop_says_the_user_does_not_have_is_dropped_not_retried(
    sessions: VibeBotLocalSessions,
) -> None:
    server = _ClientAnswering([
        {"duplicate": False, "notServed": "unknown_bot"},
        {"duplicate": False, "notServed": "unknown_bot"},
    ])

    sent = await _send_a_turn_end_through_the_client(sessions, server)

    assert isinstance(sent, ReplyDropped)
    assert sent.reason == "refused"
    assert server.calls == 1


@pytest.mark.asyncio
async def test_a_reply_to_a_bot_its_desktop_holds_is_kept_owed_and_not_retried(
    sessions: VibeBotLocalSessions,
) -> None:
    server = _ClientAnswering([
        {"duplicate": False, "notServed": "held"},
        {"duplicate": False, "notServed": "held"},
    ])

    sent = await _send_a_turn_end_through_the_client(sessions, server)

    assert sent == "kept"
    assert server.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["unknown_bot", "starting", "held"])
async def test_a_bot_its_desktop_does_not_serve_fails_every_other_report_as_it_did_before(
    sessions: VibeBotLocalSessions, reason: str
) -> None:
    """Only a turn's end acts on the reason: a tool claim or a start's refusal
    never reads it as the bot refusing them.
    """
    sessions.reporter = _VibeBotClientRequests(
        cast(Any, _ClientAnswering([{"duplicate": False, "notServed": reason}]))
    ).report

    with pytest.raises(RuntimeError) as raised:
        await sessions.reporter(BOT, {"kind": "tool_claimed"})

    assert not isinstance(raised.value, VibeBotCallRefused)


@pytest.mark.asyncio
async def test_a_bot_stuck_starting_is_warned_about_once_and_forgotten_once_served(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [100.0]
    server = _ClientAnswering([
        {"duplicate": False, "notServed": "starting"} for _ in range(5)
    ])
    client = _VibeBotClientRequests(cast(Any, server), clock=lambda: now[0])

    async def report() -> None:
        with pytest.raises(VibeBotNotServed):
            await client.report(BOT, {"kind": "turn_ended"})

    caplog.set_level("WARNING", logger="vibe")
    await report()
    now[0] += 100
    await report()
    now[0] += 100
    await report()
    assert "stuck" not in caplog.text
    now[0] += 101
    await report()
    await report()

    assert caplog.text.count("stuck") == 1
    assert getattr(caplog.records[-1], "bot", None) == BOT
    assert BOT not in caplog.text

    assert await client.report(BOT, {"kind": "turn_ended"}) is False
    server.answers.extend([{"duplicate": False, "notServed": "starting"}] * 4)
    caplog.clear()
    now[0] += 1000
    await report()
    now[0] += 100
    await report()
    now[0] += 100
    await report()
    assert "stuck" not in caplog.text
    now[0] += 101
    await report()
    assert caplog.text.count("stuck") == 1


@pytest.mark.asyncio
async def test_a_bot_that_stops_reporting_starting_for_a_while_is_not_stuck_when_it_returns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [100.0]
    server = _ClientAnswering([
        {"duplicate": False, "notServed": "starting"} for _ in range(3)
    ])
    client = _VibeBotClientRequests(cast(Any, server), clock=lambda: now[0])
    caplog.set_level("WARNING", logger="vibe")

    for gap in (0, 10_000, 10):
        now[0] += gap
        with pytest.raises(VibeBotNotServed):
            await client.report(BOT, {"kind": "turn_ended"})

    assert "stuck" not in caplog.text


@pytest.mark.asyncio
async def test_a_reply_to_a_bot_its_desktop_has_not_loaded_yet_is_sent_again_until_it_lands(
    sessions: VibeBotLocalSessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The startup race: a real byte's reply sent before the byte list is read
    must not be lost.
    """
    monkeypatch.setattr(_session_reply, "SEND_RETRY_SECONDS", 0.01)
    server = _ClientAnswering([
        {"duplicate": False, "notServed": "starting"},
        {"duplicate": False, "notServed": "starting"},
    ])

    sent = await _send_a_turn_end_through_the_client(sessions, server)

    assert sent == "delivered"
    assert server.calls == 3


class _HostWithArtifacts:
    def __init__(self, artifacts: list[PublicSessionArtifact]) -> None:
        self._artifacts = artifacts
        self.asked: list[str] = []

    async def list_artifacts(
        self, params: ArtifactsListParams
    ) -> ArtifactsListResponse:
        self.asked.append(params.session_id)
        return ArtifactsListResponse(artifacts=self._artifacts, worktrees=[])

    async def mark_artifacts_viewed(self, params: Any) -> Any:
        raise NotImplementedError

    async def sync_artifacts(self, params: Any) -> Any:
        raise NotImplementedError

    async def run_artifact_action(self, params: Any) -> Any:
        raise NotImplementedError

    def subscribe_artifacts(self, notify: Any) -> Callable[[], None]:
        raise NotImplementedError


def _app_server(host: object, process_services: ProcessServices) -> AppServer:
    _, server_transport = memory_transport_pair()
    return AppServer(
        server_transport,
        session_backend_host_factory=lambda _: cast(SessionBackendHost, host),
        host_handler=HostRequestHandler(
            HarnessFilesManager(sources=("user", "project")),
            org_config=process_services.org_config,
            worktrees=process_services.worktrees,
            experiments=process_services.experiments,
            model_catalog=process_services.model_catalog,
            session_configs=process_services.session_configs,
        ),
        oidc_tenants=process_services.oidc_tenants,
        platform_credential_lenders=process_services.platform_credential_lenders,
        session_hosts=NO_SESSION_HOSTS,
    )


@pytest.mark.asyncio
async def test_the_app_server_hands_the_bot_its_sessions_artifacts(
    process_services: ProcessServices,
) -> None:
    host = _HostWithArtifacts([_github_pr(1)])
    server = _app_server(host, process_services)

    read = server._vibe_bot._session_artifacts
    assert read is not None
    artifacts = await read("ls-1")

    assert ([a.external_url for a in artifacts], host.asked) == (
        ["https://github.com/mistralai/dashboard/pull/1"],
        ["ls-1"],
    )


@pytest.mark.asyncio
async def test_an_app_server_whose_sessions_keep_no_artifacts_hands_the_bot_none(
    process_services: ProcessServices,
) -> None:
    server = _app_server(object(), process_services)

    read = server._vibe_bot._session_artifacts
    assert read is not None
    assert await read("ls-1") == []


# ---------------------------------------------------------------------------
# A bot-started local session's approvals: reported to the bot, answered from
# its inbox
# ---------------------------------------------------------------------------

_THREAD = {"threadId": "local_cb-1", "handle": "run-tests", "localSessionId": "ls-1"}


def _approval(state: str = "pending", **fields: Any) -> SessionBotApprovalParams:
    return SessionBotApprovalParams.model_validate({
        "starter_session_id": bot_sender_id(BOT, "local_cb-1"),
        "session_id": "ls-1",
        "callback_id": "cb-a",
        "state": state,
        **(
            {
                "turn_id": "turn-7",
                "tool": "file_system.bash",
                "arguments": {"command": "rm -rf build"},
                "reason": "It deletes files.",
            }
            if state == "pending"
            else {}
        ),
        **fields,
    })


async def _no_wait(_seconds: float) -> None:
    return None


@pytest.mark.asyncio
async def test_an_approval_of_a_bot_started_session_reaches_its_bot_then_its_close(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        client_id = await _follow(controller, [_THREAD])

        await sessions.report_approval(_approval())
        await sessions.report_approval(_approval("settled"))

        assert client.report_bots == [BOT, BOT]
        assert client.reports == [
            {
                "kind": "approval_pending",
                "clientId": client_id,
                "threadId": "local_cb-1",
                "localSessionId": "ls-1",
                "callbackId": "cb-a",
                "turnId": "turn-7",
                "tool": "file_system.bash",
                "arguments": {"command": "rm -rf build"},
                "reason": "It deletes files.",
            },
            {
                "kind": "approval_settled",
                "clientId": client_id,
                "threadId": "local_cb-1",
                "localSessionId": "ls-1",
                "callbackId": "cb-a",
            },
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_a_call_too_long_for_the_bots_inbox_goes_without_its_input(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller, [_THREAD])

        await sessions.report_approval(_approval(arguments={"content": "x" * 20_000}))

        [report] = client.reports
        assert report["kind"] == "approval_pending" and report["arguments"] is None
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_approval_report_is_tried_again_after_an_error_but_not_a_refusal(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _controller(_FakeSessionApi([]), client, sessions)
    try:
        await _follow(controller, [_THREAD])
        client.failing_reports = [RuntimeError("the BFF is down")]
        await sessions.report_approval(_approval(), sleep=_no_wait)
        assert [r["kind"] for r in client.reports] == ["approval_pending"]

        client.reports.clear()
        client.failing_reports = [VibeBotCallRefused("unknown kind")] * 3
        await sessions.report_approval(_approval(), sleep=_no_wait)
        assert client.reports == [] and len(client.failing_reports) == 2
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


_ANSWER = {
    "kind": "session_approval",
    "requestId": "answer-ls-1-cb-a",
    "threadId": "local_cb-1",
    "localSessionId": "ls-1",
    "callbackId": "cb-a",
    "decision": "allow",
}


def _callback(
    callback_id: str = "cb-a",
    *,
    session_id: str = "ls-1",
    kind: str = "approval",
    status: str = "open",
    choices: list[str] | None = None,
) -> PublicCallbackEntry:
    """A session's callback as the projection reads it from the Runtime."""
    detail: dict[str, Any] = (
        {
            "kind": "approval",
            "effect": {
                "kind": "tool",
                "toolName": "bash",
                "input": {"command": "rm -rf build"},
                "display": {"summary": "bash", "statusText": "bash"},
            },
            **({"choices": choices} if choices is not None else {}),
        }
        if kind == "approval"
        else {
            "kind": "user_input",
            "request": {
                "questions": [
                    {
                        "question": "Which base?",
                        "options": [{"label": "main"}, {"label": "dev"}],
                    }
                ]
            },
        }
    )
    raw = {
        "id": callback_id,
        "sessionId": session_id,
        "turnId": "turn-7",
        "type": "callback",
        "callbackId": callback_id,
        "title": "Approve bash",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress" if status == "open" else "completed",
        "detail": detail,
        "state": {"status": status}
        if status == "open"
        else {"status": status, "reason": "its turn ended"},
    }
    callback = project_history_entry(raw, ())
    assert isinstance(callback, PublicCallbackEntry), callback
    return callback


_STARTER = bot_sender_id(BOT, "local_cb-1")


@pytest.mark.parametrize(
    ("starter", "callbacks", "decision", "option"),
    [
        pytest.param(
            _STARTER, [_callback()], "allow", "approve", id="its-own-approval"
        ),
        pytest.param(_STARTER, [_callback()], "deny", "deny", id="a-deny"),
        pytest.param(
            bot_sender_id("vibe-bot--u1--work", "local_cb-1"),
            [_callback()],
            "allow",
            None,
            id="another-bots-session",
        ),
        pytest.param(
            bot_sender_id(BOT, "local_other"),
            [_callback()],
            "allow",
            None,
            id="another-thread-of-the-bot",
        ),
        pytest.param("ls-parent", [_callback()], "allow", None, id="a-local-start"),
        pytest.param(None, [_callback()], "allow", None, id="the-users-own-session"),
        pytest.param(
            _STARTER, [_callback(kind="question")], "allow", None, id="a-question"
        ),
        pytest.param(_STARTER, [_callback("cb-b")], "allow", None, id="not-open-here"),
        pytest.param(
            _STARTER,
            [_callback(status="cancelled")],
            "allow",
            None,
            id="closed-already",
        ),
        pytest.param(
            _STARTER,
            [_callback(session_id="ls-child")],
            "allow",
            None,
            id="a-subagents-callback",
        ),
        pytest.param(
            _STARTER,
            [_callback(choices=["deny", "cancel_turn"])],
            "allow",
            None,
            id="allow-not-offered",
        ),
    ],
)
def test_only_an_open_approval_of_a_session_the_bots_thread_started_is_answered(
    starter: str | None,
    callbacks: list[PublicCallbackEntry],
    decision: Any,
    option: str | None,
) -> None:
    """polco on #87376: the delivery alone is no proof. The session's own state
    says who started it and what is open in it.
    """
    assert (
        answer_option(
            bot=BOT,
            thread_id="local_cb-1",
            starter=starter,
            callbacks=callbacks,
            session_id="ls-1",
            callback_id="cb-a",
            decision=decision,
        )
        == option
    )


def _answering(
    client: _FakeClient,
    sessions: VibeBotLocalSessions,
    state: tuple[str | None, list[PublicCallbackEntry]] | None = (
        _STARTER,
        [_callback()],
    ),
) -> VibeBotController:
    return _controller(
        _FakeSessionApi([]),
        client,
        sessions,
        session_states={} if state is None else {"ls-1": state},
    )


@pytest.mark.asyncio
async def test_the_users_answer_from_the_inbox_answers_the_session_then_settles(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _answering(client, sessions)
    try:
        await _follow(controller, [_THREAD])

        await _deliver(controller, [_ANSWER])
        await _until(lambda: bool(client.reports))

        assert client.answered == [
            {"bot": BOT, "session": "ls-1", "callback": "cb-a", "option": "approve"}
        ]
        assert [(r["kind"], r["callbackId"]) for r in client.reports] == [
            ("approval_settled", "cb-a")
        ]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        pytest.param(
            (bot_sender_id("vibe-bot--u1--work", "local_cb-1"), [_callback()]),
            id="another-bots-session",
        ),
        pytest.param(("ls-parent", [_callback()]), id="not-a-bots-session"),
        pytest.param((_STARTER, [_callback(kind="question")]), id="a-question"),
    ],
)
async def test_an_answer_this_session_does_not_wait_for_is_refused_and_settled(
    sessions: VibeBotLocalSessions,
    state: tuple[str | None, list[PublicCallbackEntry]] | None,
) -> None:
    """polco on #87376: another bot's, a stale or a replayed delivery answers
    nothing; the bot hears it settled, so it stops handing it out.
    """
    client = _FakeClient()
    controller = _answering(client, sessions, state)
    try:
        await _follow(controller, [_THREAD])

        await _deliver(controller, [_ANSWER])
        await _until(lambda: bool(client.reports))

        assert client.answered == []
        assert [r["kind"] for r in client.reports] == ["approval_settled"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_answer_whose_session_is_gone_settles_and_one_that_failed_waits(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _answering(client, sessions)
    try:
        await _follow(controller, [_THREAD])

        client.failing_answers = [RuntimeError("the session is busy")]
        await _deliver(controller, [_ANSWER])
        await _until(lambda: not client.failing_answers)
        await _until(lambda: not controller._answer_tasks)
        assert client.reports == []

        client.failing_answers = [VibeBotLocalSessionGone("no session ls-1")]
        await _deliver(controller, [_ANSWER])
        await _until(lambda: bool(client.reports))
        assert [r["kind"] for r in client.reports] == ["approval_settled"]
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_answer_handed_out_again_while_it_is_answered_runs_once(
    sessions: VibeBotLocalSessions,
) -> None:
    client = _FakeClient()
    controller = _answering(client, sessions)
    try:
        await _follow(controller, [_THREAD])
        client.answer_gate = asyncio.Event()

        await _deliver(controller, [_ANSWER])
        await _deliver(controller, [_ANSWER])
        client.answer_gate.set()
        await _until(lambda: not controller._answer_tasks)

        assert len(client.answered) == 1
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


class _LiveRoot:
    """A session a channel holds open: the part of its state the bot reads."""

    def __init__(self, session_id: str, starter: str | None) -> None:
        self.session_id = session_id
        self._starter = starter

    async def read(self, params: Any) -> Any:
        assert params.session_id == self.session_id
        session = SimpleNamespace(started_by_session_id=self._starter)
        return SimpleNamespace(
            state=SimpleNamespace(session=session, active_callbacks=[_callback()])
        )


class _Channel:
    def __init__(self, root: _LiveRoot | None) -> None:
        self._root = root

    def holding_owner(self) -> None:
        return None

    def held_root(self) -> _LiveRoot | None:
        return self._root


class _Parked:
    def __init__(self, root: _LiveRoot) -> None:
        self._root = root

    def has_turn_work(self) -> bool:
        return True

    async def stop(self) -> None:
        return None

    def owner(self) -> None:
        return None

    def root(self) -> _LiveRoot:
        return self._root


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["another-channel", "parked"])
async def test_the_bot_reads_a_live_session_from_whichever_channel_holds_it(
    process_services: ProcessServices, where: str
) -> None:
    """polco on #87376: what an answer may answer is read from the session's
    own state, which the channel that holds it (or the parked session) has.
    """
    server = _app_server(object(), process_services)
    sessions = OpenSessions()
    server._open_sessions = sessions
    root = _LiveRoot("ls-1", _STARTER)
    sessions.add_channel(cast(Any, _Channel(None)))
    if where == "parked":
        sessions.park("ls-1", cast(Any, _Parked(root)))
    else:
        sessions.add_channel(cast(Any, _Channel(root)))

    read = server._vibe_bot._session_callbacks
    assert read is not None
    live = await read("ls-1")

    assert live is not None
    starter, callbacks = live
    assert starter == _STARTER and [c.callback_id for c in callbacks] == ["cb-a"]
    assert await read("ls-other") is None


class _ClearedRoot(_LiveRoot):
    """A session `/clear` gave a new id: it still owns the ones it had."""

    def __init__(self, session_id: str, starter: str | None, earlier: str) -> None:
        super().__init__(session_id, starter)
        self.own_session_ids = frozenset({session_id, earlier})


@pytest.mark.asyncio
async def test_an_answer_naming_a_session_by_its_id_before_a_clear_settles(
    process_services: ProcessServices,
) -> None:
    """Cursor on #87376: after `/clear` the session goes by a new id. Nothing
    waits under the old one, so an answer naming it finds nothing open, and
    settles, rather than waiting for a session that never loads again.
    """
    server = _app_server(object(), process_services)
    sessions = OpenSessions()
    server._open_sessions = sessions
    sessions.add_channel(cast(Any, _Channel(_ClearedRoot("ls-2", _STARTER, "ls-1"))))

    read = server._vibe_bot._session_callbacks
    assert read is not None

    assert await read("ls-1") == (None, [])
    assert await read("ls-other") is None


@pytest.mark.asyncio
async def test_an_answer_that_takes_long_holds_no_other_delivery(
    sessions: VibeBotLocalSessions,
) -> None:
    """Cursor on #87376: answering may first attach the session; a message in
    the same heartbeat goes on meanwhile, as a local tool's approved run does.
    """
    client = _FakeClient()
    controller = _answering(client, sessions)
    try:
        await _follow(controller, [_THREAD])
        client.answer_gate = asyncio.Event()

        await asyncio.wait_for(_deliver(controller, [_ANSWER, WAKE]), 1.0)

        assert [s["key"] for s in client.sent] == ["wake-1"] and client.answered == []
        client.answer_gate.set()
        await _until(lambda: len(client.answered) == 1)
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)


@pytest.mark.asyncio
async def test_an_answer_for_a_session_not_loaded_here_waits_for_the_next_heartbeat(
    sessions: VibeBotLocalSessions,
) -> None:
    """Cursor on #87376: after a restart the session may not be loaded yet, its
    call still waiting. Its answer is not settled: the bot hands it out again,
    and it lands once the session is live (or stops at its turn's end).
    """
    client = _FakeClient()
    controller = _answering(client, sessions, None)
    try:
        await _follow(controller, [_THREAD])

        await _deliver(controller, [_ANSWER])
        await _until(lambda: not controller._answer_tasks)

        assert client.answered == [] and client.reports == []
    finally:
        await asyncio.gather(*controller.close(), return_exceptions=True)
