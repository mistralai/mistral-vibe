from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextvars
import errno
import functools
import gc
import logging
import os
from pathlib import Path
import sys
import time
import types
from typing import Any, cast
from unittest.mock import patch
import uuid

import httpx2
import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sentry_sdk.types import Event, Hint

from vibe.app_server._background_worker import BackgroundWorkerOutdatedError
from vibe.observability.sentry import (
    APP_SERVER_MODE_ENV,
    APP_SERVER_MODE_REASON_ENV,
    CLI_CRASH_REPORT_DSN_ENV,
    _before_send,
    _before_send_cli,
    _close_sentry,
    capture_cli_exception,
    capture_sentry_exception,
    claim_app_server_mode,
    claim_cli_crash_report_dsn,
    cli_crash_reporting_available,
    hold_crash_reports,
    init_cli_sentry,
    init_sentry,
    release_held_crash_reports,
    report_unhandled_asyncio_errors,
)


@pytest.fixture
def sentry_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Event]]:
    events: list[Event] = []

    class _CapturingTransport(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            if (event := envelope.get_event()) is not None:
                events.append(event)

    monkeypatch.setattr(
        "vibe.observability.sentry._ACP_SENTRY_DSN", "http://key@127.0.0.1:9/1"
    )
    monkeypatch.setattr(
        "vibe.observability.sentry._cli_dsn", "http://key@127.0.0.1:9/2"
    )
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        functools.partial(sentry_sdk.init, transport=_CapturingTransport),
    )
    yield events
    _close_sentry()


def _send(event: dict[str, Any]) -> dict[str, Any]:
    result = _before_send(cast(Event, event), cast(Hint, {}))
    assert result is not None
    return cast(dict[str, Any], result)


def test_before_send_drops_ip_but_keeps_geo():
    event = {"user": {"geo": {"city": "Ulm"}, "ip_address": "1.2.3.4"}}
    result = _send(event)
    assert result["user"] == {"geo": {"city": "Ulm"}}


def test_cli_events_carry_the_launch_id_instead_of_the_user():
    event = {"user": {"id": "abc", "geo": {"city": "Ulm"}, "ip_address": "1.2.3.4"}}
    result = cast(dict[str, Any], _before_send_cli(cast(Event, event), cast(Hint, {})))
    assert result["user"]["geo"] == {"city": "Ulm"}
    assert "ip_address" not in result["user"]
    assert uuid.UUID(result["user"]["id"]).version == 4


def test_before_send_drops_breadcrumbs():
    event = {
        "breadcrumbs": {"values": [{"message": "cat /home/rk/secrets.txt"}]},
        "exception": {"values": [{"value": "boom"}]},
    }
    result = _send(event)
    assert "breadcrumbs" not in result
    assert result["exception"]["values"][0]["value"] == "boom"


def test_before_send_scrubs_paths_across_event():
    event = {
        "message": "boom at /Users/rk/x.py",
        "exception": {"values": [{"value": "failed in /home/rk/project/x.py"}]},
    }
    result = _send(event)
    assert result["message"] == "boom at [Filtered]/x.py"
    assert result["exception"]["values"][0]["value"] == "failed in [Filtered]/x.py"


def test_before_send_drops_a_full_disk_wrapped_in_another_error():
    try:
        try:
            raise OSError(errno.ENOSPC, "No space left on device")
        except OSError as disk_full:
            raise RuntimeError("Failed to persist session metadata") from disk_full
    except RuntimeError as wrapped:
        hint = cast(Hint, {"exc_info": (RuntimeError, wrapped, None)})

    assert _before_send_cli(cast(Event, {}), hint) is None


def test_before_send_drops_a_background_worker_removed_by_an_update():
    error = BackgroundWorkerOutdatedError()
    record = logging.LogRecord(
        "vibe", logging.ERROR, __file__, 1, "Failed to clear", None, None
    )
    hint = cast(Hint, {"exc_info": (type(error), error, None), "log_record": record})

    assert _before_send(cast(Event, {}), hint) is None


def test_before_send_drops_a_write_to_a_read_only_file_system():
    error = OSError(errno.EROFS, "Read-only file system", "0000000000000106.jsonl")
    hint = cast(Hint, {"exc_info": (OSError, error, None)})

    assert _before_send(cast(Event, {}), hint) is None
    assert _before_send_cli(cast(Event, {}), hint) is None


def test_before_send_drops_a_denied_registry_lock_inside_a_shutdown_group():
    denied = PermissionError(errno.EACCES, "Permission denied", "/s/active/.registry")
    group = BaseExceptionGroup("Failed to shut down session adapters", [denied])
    hint = cast(Hint, {"exc_info": (type(group), group, None)})

    assert _before_send_cli(cast(Event, {}), hint) is None


def test_before_send_drops_nested_groups_of_environmental_errors():
    denied = PermissionError(errno.EACCES, "Permission denied", "/s/active/.registry")
    inner = BaseExceptionGroup("Failed to shut down session adapters", [denied])
    outer = BaseExceptionGroup("", [inner, ConnectionResetError(errno.ECONNRESET, "")])
    hint = cast(Hint, {"exc_info": (type(outer), outer, None)})

    assert _before_send_cli(cast(Event, {}), hint) is None


def test_before_send_keeps_a_bug_unwrapped_from_its_own_group():
    try:
        try:
            raise BaseExceptionGroup("", [RuntimeError("bug")])
        except BaseExceptionGroup as group:
            raise group.exceptions[0]
    except RuntimeError as unwrapped:
        hint = cast(Hint, {"exc_info": (type(unwrapped), unwrapped, None)})

    assert _before_send_cli(cast(Event, {}), hint) is not None


def test_before_send_keeps_a_shutdown_group_with_a_real_bug():
    denied = PermissionError(errno.EACCES, "Permission denied", "/s/active/.registry")
    group = BaseExceptionGroup("Failed to shut down", [denied, RuntimeError("bug")])
    hint = cast(Hint, {"exc_info": (type(group), group, None)})

    assert _before_send_cli(cast(Event, {}), hint) is not None


def test_before_send_drops_a_file_the_os_does_not_permit():
    error = PermissionError(
        errno.EPERM, "Operation not permitted", "/s/active/.registry"
    )
    hint = cast(Hint, {"exc_info": (type(error), error, None)})

    assert _before_send(cast(Event, {}), hint) is None
    assert _before_send_cli(cast(Event, {}), hint) is None


def test_before_send_keeps_a_not_permitted_error_without_a_file():
    error = PermissionError(errno.EPERM, "Operation not permitted")
    hint = cast(Hint, {"exc_info": (type(error), error, None)})

    assert _before_send_cli(cast(Event, {}), hint) is not None


@pytest.mark.parametrize(
    "network_error",
    [
        httpx2.ConnectError("offline"),
        httpx2.ReadTimeout("slow"),
        ConnectionResetError(errno.ECONNRESET, "reset"),
    ],
)
def test_before_send_drops_network_errors_even_when_wrapped(network_error):
    try:
        try:
            raise network_error
        except Exception as cause:
            raise RuntimeError("Failed to refresh the model catalog") from cause
    except RuntimeError as wrapped:
        hint = cast(Hint, {"exc_info": (RuntimeError, wrapped, None)})

    assert _before_send_cli(cast(Event, {}), hint) is None


@pytest.mark.skipif(sys.platform == "win32", reason="Windows locks the cwd")
@pytest.mark.parametrize("before_send", [_before_send, _before_send_cli])
def test_before_send_drops_a_cwd_lookup_after_the_cwd_was_deleted(
    tmp_path, monkeypatch, before_send
):
    gone = tmp_path / "worktree"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with pytest.raises(FileNotFoundError) as raised:
        os.getcwd()
    hint = cast(Hint, {"exc_info": (raised.type, raised.value, None)})

    assert before_send(cast(Event, {}), hint) is None


def test_before_send_keeps_a_missing_file_while_the_cwd_exists():
    error = FileNotFoundError(errno.ENOENT, "No such file or directory")
    hint = cast(Hint, {"exc_info": (type(error), error, None)})

    assert _before_send_cli(cast(Event, {}), hint) is not None


def test_before_send_keeps_an_http_status_error():
    request = httpx2.Request("GET", "https://api.mistral.ai")
    error = httpx2.HTTPStatusError(
        "bad", request=request, response=httpx2.Response(500, request=request)
    )
    hint = cast(Hint, {"exc_info": (type(error), error, None)})

    assert _before_send_cli(cast(Event, {}), hint) is not None


@pytest.mark.asyncio
async def test_only_task_errors_nobody_handled_are_reported(sentry_events):
    assert _init(enabled=True)
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    report_unhandled_asyncio_errors(loop)

    async def fail(error: Exception) -> None:
        raise error

    try:
        await asyncio.gather(fail(FileNotFoundError("npx")), return_exceptions=True)
        with pytest.raises(PermissionError):
            await asyncio.create_task(fail(PermissionError("denied")))
        lost = asyncio.ensure_future(fail(RuntimeError("lost")))
        await asyncio.wait({lost})
        del lost
        gc.collect()
    finally:
        loop.set_exception_handler(previous)

    values = [
        cast(dict[str, Any], event)["exception"]["values"][-1]["value"]
        for event in sentry_events
    ]
    assert values == ["lost"]


def test_capture_during_the_sdk_first_import_is_a_no_op(monkeypatch):
    # Another thread is still importing the SDK: the module has no attributes yet.
    monkeypatch.setitem(sys.modules, "sentry_sdk", types.ModuleType("sentry_sdk"))

    capture_sentry_exception(RuntimeError("boom"), fatal=False)


def test_capture_never_imports_the_sdk_when_reporting_is_off(monkeypatch):
    monkeypatch.delitem(sys.modules, "sentry_sdk")

    capture_sentry_exception(RuntimeError("boom"), fatal=False)

    assert "sentry_sdk" not in sys.modules


def test_a_fingerprint_groups_the_event(sentry_events):
    assert _init(enabled=True)

    capture_sentry_exception(
        RuntimeError("boom in session 1"), fatal=False, fingerprint=["a", "b"]
    )

    assert cast(dict[str, Any], sentry_events[0])["fingerprint"] == ["a", "b"]


@pytest.mark.asyncio
async def test_tags_set_by_an_init_in_a_worker_thread_reach_every_event(sentry_events):
    enabled = await asyncio.to_thread(
        init_cli_sentry,
        enabled=True,
        headless=True,
        tags={"entrypoint": "cli", "client_name": "vibe_rs"},
    )

    # A context the init never ran in, like the app server's event loop.
    contextvars.Context().run(
        capture_sentry_exception, RuntimeError("boom"), fatal=False
    )

    assert enabled is True
    event = cast(dict[str, Any], sentry_events[0])
    assert event["server_name"] == "vibe-app-server"
    assert {
        key: event["tags"][key] for key in ("headless", "entrypoint", "client_name")
    } == {"headless": "true", "entrypoint": "cli", "client_name": "vibe_rs"}


def test_error_logs_are_not_reported_but_exceptions_are(sentry_events):
    assert _init(enabled=True)

    logging.getLogger("vibe.test").error("handled failure")
    capture_sentry_exception(RuntimeError("boom"), fatal=True)

    assert len(sentry_events) == 1
    exception = cast(dict[str, Any], sentry_events[0])["exception"]
    assert exception["values"][0]["value"] == "boom"


def test_vibe_acp_still_reports_error_logs_and_its_own_name(sentry_events):
    assert init_sentry(enabled=True, headless=True, tags={})

    logging.getLogger("vibe.test").error("handled failure")
    capture_cli_exception(RuntimeError("cli only"), tags={})

    assert [
        (event["server_name"], event["logentry"]["message"])
        for event in cast(list[dict[str, Any]], sentry_events)
    ] == [("vibe-acp", "handled failure")]


def test_a_handled_failure_is_captured_by_the_cli_only(sentry_events):
    assert _init(enabled=True)

    capture_cli_exception(RuntimeError("survived"), tags={"vibe_boundary": "x"})

    event = cast(dict[str, Any], sentry_events[0])
    assert event["server_name"] == "vibe-app-server"
    assert event["tags"]["vibe_boundary"] == "x"


def test_events_share_one_random_launch_id_as_user(sentry_events):
    assert _init(enabled=True)

    capture_sentry_exception(RuntimeError("first"), fatal=True)
    capture_sentry_exception(RuntimeError("second"), fatal=False)

    ids = {cast(dict[str, Any], event)["user"]["id"] for event in sentry_events}
    assert len(sentry_events) == 2
    assert len(ids) == 1
    assert uuid.UUID(ids.pop()).version == 4


def test_a_second_init_keeps_the_client_and_the_gate_turns_it_off(sentry_events):
    assert _init(enabled=True)
    client = sentry_sdk.get_client()

    assert _init(enabled=True)
    assert sentry_sdk.get_client() is client

    assert not _init(enabled=False)
    assert not sentry_sdk.is_initialized()
    capture_sentry_exception(RuntimeError("after opt-out"), fatal=True)
    assert sentry_events == []


@patch("sentry_sdk.init")
def test_init_sentry_stays_off_without_a_dsn(init_mock, monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)

    assert not _init(enabled=True)
    init_mock.assert_not_called()


def test_the_app_server_reports_to_the_project_the_terminal_ui_handed(
    sentry_events, monkeypatch
):
    monkeypatch.setenv(CLI_CRASH_REPORT_DSN_ENV, "http://key@127.0.0.1:9/3")

    claim_cli_crash_report_dsn()

    assert CLI_CRASH_REPORT_DSN_ENV not in os.environ
    assert _init(enabled=True)
    assert sentry_sdk.get_client().dsn == "http://key@127.0.0.1:9/3"


@patch("sentry_sdk.init")
def test_the_app_server_stays_off_when_no_terminal_ui_handed_a_dsn(
    init_mock, monkeypatch
):
    monkeypatch.setattr(
        "vibe.observability.sentry._ACP_SENTRY_DSN", "http://key@127.0.0.1:9/1"
    )
    monkeypatch.setattr("vibe.observability.sentry._cli_dsn", "stale")
    monkeypatch.delenv(CLI_CRASH_REPORT_DSN_ENV, raising=False)

    claim_cli_crash_report_dsn()

    assert not cli_crash_reporting_available()
    assert not _init(enabled=True)
    init_mock.assert_not_called()


@pytest.fixture
def app_server_mode(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("vibe.observability.sentry._app_server_tags", {})
    for name in (APP_SERVER_MODE_ENV, APP_SERVER_MODE_REASON_ENV):
        monkeypatch.delenv(name, raising=False)
    # The global scope outlives each test: no test sees another's mode.
    scope = sentry_sdk.get_global_scope()
    for tag in ("app_server_mode", "app_server_reason"):
        scope.remove_tag(tag)
    yield
    for tag in ("app_server_mode", "app_server_reason"):
        scope.remove_tag(tag)


def _mode_tags(event: Event) -> dict[str, str]:
    tags = cast(dict[str, Any], event)["tags"]
    return {
        key: tags[key]
        for key in ("app_server_mode", "app_server_reason")
        if key in tags
    }


def test_a_fallback_private_server_tags_its_reports_with_the_reason_it_was_handed(
    sentry_events, app_server_mode, monkeypatch
):
    monkeypatch.setenv(APP_SERVER_MODE_ENV, "private_fallback")
    monkeypatch.setenv(APP_SERVER_MODE_REASON_ENV, "not_responding")

    claim_app_server_mode(shared=False)
    assert _init(enabled=True)
    capture_sentry_exception(RuntimeError("boom"), fatal=False)

    assert APP_SERVER_MODE_ENV not in os.environ
    assert APP_SERVER_MODE_REASON_ENV not in os.environ
    assert _mode_tags(sentry_events[0]) == {
        "app_server_mode": "private_fallback",
        "app_server_reason": "not_responding",
    }


def test_the_shared_server_is_tagged_shared_whatever_its_environment_says(
    sentry_events, app_server_mode, monkeypatch
):
    monkeypatch.setenv(APP_SERVER_MODE_ENV, "private_fallback")
    monkeypatch.setenv(APP_SERVER_MODE_REASON_ENV, "not_responding")

    claim_app_server_mode(shared=True)
    assert _init(enabled=True)
    capture_sentry_exception(RuntimeError("boom"), fatal=False)

    assert APP_SERVER_MODE_ENV not in os.environ
    assert _mode_tags(sentry_events[0]) == {"app_server_mode": "shared"}


@pytest.mark.parametrize(
    ("mode", "reason", "expected"),
    [
        (None, None, {"app_server_mode": "private"}),
        ("shared", "flag_off", {"app_server_mode": "private"}),
        ("private", "/Users/someone/x", {"app_server_mode": "private"}),
        (
            "private",
            "flag_off",
            {"app_server_mode": "private", "app_server_reason": "flag_off"},
        ),
        (
            "private",
            "onboarding",
            {"app_server_mode": "private", "app_server_reason": "onboarding"},
        ),
    ],
)
def test_a_private_server_keeps_a_known_mode_and_a_code_shaped_reason(
    sentry_events, app_server_mode, monkeypatch, mode, reason, expected
):
    if mode is not None:
        monkeypatch.setenv(APP_SERVER_MODE_ENV, mode)
    if reason is not None:
        monkeypatch.setenv(APP_SERVER_MODE_REASON_ENV, reason)

    claim_app_server_mode(shared=False)
    assert _init(enabled=True)
    capture_sentry_exception(RuntimeError("boom"), fatal=False)

    assert _mode_tags(sentry_events[0]) == expected


def test_vibe_acp_reports_carry_no_app_server_mode(
    sentry_events, app_server_mode, monkeypatch
):
    claim_app_server_mode(shared=True)

    assert init_sentry(enabled=True, headless=True, tags={})
    capture_sentry_exception(RuntimeError("boom"), fatal=False)

    assert _mode_tags(sentry_events[0]) == {}


@patch("sentry_sdk.init")
def test_init_sentry_stays_disabled(init_mock):
    enabled = _init(enabled=False)

    assert enabled is False
    init_mock.assert_not_called()


def _init(*, enabled: bool) -> bool:
    return init_cli_sentry(enabled=enabled, headless=True, tags={})


def _hold_one_report(directory: Path) -> None:
    assert hold_crash_reports(directory, headless=True, tags={})
    capture_sentry_exception(
        RuntimeError("config failed"), fatal=False, tags={"vibe_boundary": "test"}
    )


def test_reports_held_before_the_gate_are_sent_once_it_allows_them(
    sentry_events, tmp_path: Path
):
    held = tmp_path / "crash-reports" / "held"
    _hold_one_report(held)
    assert sentry_events == []
    assert len(list(held.glob("*.envelope"))) == 1

    assert init_sentry(enabled=True, headless=True, tags={})
    release_held_crash_reports(held)

    exception = cast(dict[str, Any], sentry_events[0])["exception"]
    assert exception["values"][0]["value"] == "config failed"
    assert list(held.glob("*.envelope")) == []


def test_a_release_deletes_writes_cut_off_over_an_hour_ago(
    sentry_events, tmp_path: Path
):
    held = tmp_path / "crash-reports" / "held"
    _hold_one_report(held)
    abandoned = held / "abandoned.partial"
    in_flight = held / "in-flight.partial"
    abandoned.write_bytes(b"half")
    in_flight.write_bytes(b"half")
    two_hours_ago = time.time() - 2 * 60 * 60
    os.utime(abandoned, (two_hours_ago, two_hours_ago))

    assert init_sentry(enabled=True, headless=True, tags={})
    release_held_crash_reports(held)

    assert not abandoned.exists()
    assert in_flight.exists()


def test_error_logs_are_not_held_before_the_gate(sentry_events, tmp_path: Path):
    held = tmp_path / "crash-reports" / "held"
    secret = "ghp_" + "FAKESECRET0123"
    assert hold_crash_reports(held, headless=True, tags={})

    logging.getLogger("vibe.config").error("config rejected token=%s", secret)

    assert list(held.glob("*.envelope")) == []
