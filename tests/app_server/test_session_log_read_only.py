"""A session a newer build keeps as a log (vibe/docs/adr/0022) reads here but takes no turn."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
from typing import Any
import uuid

import pytest

from mistralai_vibe_local_harness.vibe._session_log import LOGS_DIRNAME, log_file_name
from mistralai_vibe_local_harness.vibe._storage import (
    STORE_FORMAT,
    _journal_record_bytes,
    canonical_json,
)
from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    _answer_at_once,
    _Multiplexed,
    _persist_sessions,
    _read_once_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import ProtocolErrorCode

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")

_LOG_LAYOUT_MINOR = 12


def _log_record(record_type: str, sequence: int, payload: Any) -> bytes:
    header: dict[str, Any] = {
        "recovery_journal_record_version": 1,
        "sequence": sequence,
        "type": record_type,
        "previous_record_sha256": None,
    }
    payload_bytes = canonical_json(payload)
    header["record_sha256"] = hashlib.sha256(
        _journal_record_bytes(payload_bytes, header)
    ).hexdigest()
    return _journal_record_bytes(payload_bytes, header) + b"\n"


def _convert_to_log(session_root: Path, session_id: str) -> None:
    """Rewrite a generation store as the log a newer build writes, as the
    harness tests' ``convert_to_log`` does.
    """
    current = json.loads((session_root / "CURRENT").read_bytes())
    generation_dir = session_root / "generations" / current["generation"]
    manifest = json.loads((generation_dir / "manifest.json").read_bytes())
    snapshot_sequence = manifest["snapshot_sequence"]
    assert snapshot_sequence >= 2, manifest
    documents_dir = session_root / "documents"
    documents_dir.mkdir(exist_ok=True)

    def document(descriptor: dict[str, Any]) -> dict[str, Any]:
        name = f"{descriptor['sha256']}.json"
        shutil.copyfile(generation_dir / descriptor["path"], documents_dir / name)
        return {**descriptor, "path": name}

    log_id = uuid.uuid4().hex
    header_sequence = snapshot_sequence - 1
    lines = [
        _log_record(
            "log_header",
            header_sequence,
            {
                "log_id": log_id,
                "session_id": session_id,
                "created_at": manifest["created_at"],
            },
        ),
        _log_record(
            "checkpoint",
            snapshot_sequence,
            {
                "kind": "import",
                "created_at": manifest["created_at"],
                "execution_state": manifest["execution_state"],
                "checkpoint": document(manifest["checkpoint"]),
                "runtime_state": document(manifest["runtime_state"]),
                "projection_state": document(manifest["projection_state"]),
            },
        ),
    ]
    journal = session_root / manifest["recovery_journal_segment"]["path"]
    for raw in journal.read_bytes().splitlines():
        record = json.loads(raw)
        lines.append(_log_record(record["type"], record["sequence"], record["payload"]))
    logs = session_root / LOGS_DIRNAME
    logs.mkdir()
    (logs / log_file_name(header_sequence, log_id)).write_bytes(b"".join(lines))
    (session_root / "CURRENT").write_bytes(
        canonical_json({
            "store_format": STORE_FORMAT,
            "store_format_minor": _LOG_LAYOUT_MINOR,
            "session_id": session_id,
            "layout": "log",
        })
        + b"\n"
    )
    shutil.rmtree(session_root / "generations")
    shutil.rmtree(session_root / "journal")


def _session_root(storage: Path, session_id: str) -> Path:
    (root,) = [
        path for path in storage.rglob(session_id) if path.parent.name == "unified"
    ]
    return root


async def _logged_and_plain_sessions(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    log_newest: bool = False,
) -> tuple[str, str]:
    """Two sessions with a finished turn each, the first (or with
    ``log_newest`` the second) rewritten as a log once their app server stopped.
    """
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    session_ids: list[str] = []
    for channel in ("1", "2"):
        await first.open(channel, **DESKTOP)
        session_id = await first.start(channel, tmp_path)
        await first.turn(channel, session_id, "say hi")
        await _read_once_idle(first, session_id, channel=channel)
        session_ids.append(session_id)
    await first.close()
    logged, plain = reversed(session_ids) if log_newest else session_ids
    _convert_to_log(_session_root(tmp_path / "logs", logged), logged)
    return logged, plain


@pytest.mark.asyncio
async def test_a_session_kept_as_a_log_is_listed_and_read_as_read_only(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session with a finished turn that a newer build rewrote as a
        log, and a plain one.
    *Do*: List the sessions and read the log one from a new app server.
    *Assert*: The log session is marked read-only for a newer writer and still
        shows its history; the plain one carries no read-only reason.
    """
    # Prepare
    logged, plain = await _logged_and_plain_sessions(
        config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)

    # Do
    listed = await second.rpc("1", "session/list", {})
    read = await second.rpc("1", "session/read", {"sessionId": logged})
    await second.close()

    # Assert
    rows = {item["id"]: item for item in listed["items"]}
    assert rows[logged]["readOnlyReason"] == "store_requires_newer_writer"
    assert "readOnlyReason" not in rows[plain]
    session = read["state"]["session"]
    assert session["readOnlyReason"] == "store_requires_newer_writer"
    assert read["state"]["history"]


@pytest.mark.asyncio
async def test_resuming_a_session_kept_as_a_log_is_a_conflict_naming_the_newer_writer(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session with a finished turn that a newer build rewrote as a
        log, and a plain one.
    *Do*: Resume each from a new app server.
    *Assert*: The log session is refused as a conflict naming the newer writer;
        the plain one resumes with no read-only reason.
    """
    # Prepare
    logged, plain = await _logged_and_plain_sessions(
        config_dir, tmp_path, monkeypatch, process_services
    )
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)
    await second.open("2", **DESKTOP)

    # Do
    refused = await second.request("1", "session/resume", {"sessionId": logged})
    resumed = await second.rpc("2", "session/resume", {"sessionId": plain})
    await second.close()

    # Assert
    assert refused["error"]["code"] == ProtocolErrorCode.CONFLICT.value, refused
    assert refused["error"]["data"]["harnessCode"] == "store_requires_newer_writer"
    assert "readOnlyReason" not in resumed["state"]["session"]


@pytest.mark.asyncio
async def test_a_session_kept_as_a_log_owes_no_reply_this_server_could_send(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A log session and a plain one, each owing a reply.
    *Do*: List the sessions that owe a reply.
    *Assert*: Only the plain one is listed: this server cannot resume the log
        session to send its reply.
    """
    # Prepare
    logged, plain = await _logged_and_plain_sessions(
        config_dir, tmp_path, monkeypatch, process_services
    )
    for session_id in (logged, plain):
        meta_path = _session_root(tmp_path / "logs", session_id) / "meta.json"
        meta = json.loads(meta_path.read_text())
        meta["owed_replies"] = [{"to_session_id": "starter", "turn_id": "t1"}]
        meta_path.write_text(json.dumps(meta))
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)

    # Do
    listed = await second.rpc("1", "session/list", {"owesReply": True})
    await second.close()

    # Assert
    assert [item["id"] for item in listed["items"]] == [plain]


@pytest.mark.asyncio
async def test_continue_skips_a_newer_session_kept_as_a_log(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Two sessions, the newer one rewritten as a log by a newer
        build.
    *Do*: Continue the latest session from a new app server.
    *Assert*: It continues the older plain session, which this server can
        resume, instead of failing on the log one.
    """
    # Prepare
    logged, plain = await _logged_and_plain_sessions(
        config_dir, tmp_path, monkeypatch, process_services, log_newest=True
    )
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)

    listed = await second.rpc("1", "session/list", {})
    assert [item["id"] for item in listed["items"]] == [logged, plain]

    # Do
    continued = await second.request(
        "1", "session/continue", {"agentConfig": {"cwd": str(tmp_path)}}
    )
    await second.close()

    # Assert
    assert "error" not in continued, continued
    assert continued["result"]["state"]["session"]["id"] == plain
