"""Build app-server events for Vibe client scenarios."""

from __future__ import annotations

from collections.abc import Sequence
import json
from typing import Any
from urllib.parse import urlparse
import uuid

from e2e.app_server.config import FIXTURE_PATH, REPLAY_NOW_MS
from e2e.app_server.scenario import AppServerEvent

_fixture = json.loads(FIXTURE_PATH.read_text())
SESSION_ID: str = _fixture["sessionId"]
TURN_ID: str = _fixture["turnId"]
QUEUE_ITEM_ID: str = _fixture["handshake"]["session/turn/enqueue"]["queueItemId"]
CLEARED_SESSION_ID = "00000000-0000-4000-8000-000000000003"
_TIMESTAMP = 1_787_593_260_000


def _event(method: str, params: dict[str, Any]) -> AppServerEvent:
    return {"method": method, "params": params}


def _entry(
    entry_type: str,
    *,
    entry_id: str | None = None,
    generation_status: str = "completed",
    session_id: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "id": entry_id or str(uuid.uuid4()),
        "sessionId": session_id or SESSION_ID,
        "turnId": TURN_ID,
        "createdAt": _TIMESTAMP,
        "updatedAt": _TIMESTAMP,
        "generationStatus": generation_status,
        "relatedEntryId": None,
        "type": entry_type,
        **fields,
    }


def _added(entry: dict[str, Any], session_id: str | None = None) -> AppServerEvent:
    return _event(
        "history/entryAdded",
        {
            "sessionId": session_id or SESSION_ID,
            "emittedAt": _TIMESTAMP,
            "turnId": TURN_ID,
            "entry": entry,
        },
    )


def _updated(entry_id: str, patch: list[dict[str, Any]]) -> AppServerEvent:
    return _event(
        "history/entryUpdated",
        {
            "sessionId": SESSION_ID,
            "emittedAt": _TIMESTAMP,
            "turnId": TURN_ID,
            "entryId": entry_id,
            "patch": patch,
        },
    )


def _turn(
    *, completed: bool, stop_reason: str | None = None, session_id: str | None = None
) -> AppServerEvent:
    resolved = session_id or SESSION_ID
    return _event(
        "turn/completed" if completed else "turn/started",
        {
            "sessionId": resolved,
            "emittedAt": _TIMESTAMP,
            "turn": {
                "id": TURN_ID,
                "sessionId": resolved,
                "status": "completed" if completed else "in_progress",
                "startedAt": _TIMESTAMP,
                "completedAt": _TIMESTAMP if completed else None,
                "error": None,
                "stopReason": stop_reason,
                "queueItemId": QUEUE_ITEM_ID,
            },
        },
    )


def cleared_state(*carried: AppServerEvent) -> dict[str, Any]:
    """Build the replacement state a `session/history/clear` answers with, carrying `carried` before its checkpoint."""
    state = json.loads(json.dumps(_fixture["handshake"]["session/start"]["state"]))
    state["session"]["id"] = CLEARED_SESSION_ID
    state["history"] = [event["params"]["entry"] for event in carried]
    if carried:
        checkpoint = _entry(
            "checkpoint", kind="clear", message="New conversation started"
        )
        state["history"].append(checkpoint)
    return state


def live_snapshot(*events: AppServerEvent) -> AppServerEvent:
    """A same-session `session/snapshot` whose history holds the given added entries."""
    state = json.loads(json.dumps(_fixture["handshake"]["session/start"]["state"]))
    state["history"] = [event["params"]["entry"] for event in events]
    return _event("session/snapshot", {"sessionId": SESSION_ID, "state": state})


def paste(text: str) -> str:
    """Wrap clipboard text in terminal bracketed-paste markers."""
    return f"\x1b[200~{text}\x1b[201~"


def turn_started(session_id: str | None = None) -> AppServerEvent:
    return _turn(completed=False, session_id=session_id)


def turn_completed(
    stop_reason: str | None = None, session_id: str | None = None
) -> AppServerEvent:
    """Build a `turn/completed`, optionally stopped for a reason (e.g. `limit`)."""
    return _turn(completed=True, stop_reason=stop_reason, session_id=session_id)


def turn_interrupted() -> AppServerEvent:
    """A turn/completed the user interrupted (Esc)."""
    event = _turn(completed=True)
    event["params"]["turn"]["status"] = "interrupted"
    return event


def turn_failed(
    code: str = "backend_error",
    message: str = "Upstream service error",
    *,
    oidc_recovery: str | None = None,
) -> AppServerEvent:
    """A turn/completed with status=failed and a retryable error code."""
    error: dict[str, Any] = {"code": code, "message": message}
    if oidc_recovery is not None:
        error["oidcRecovery"] = oidc_recovery
    return _event(
        "turn/completed",
        {
            "sessionId": SESSION_ID,
            "emittedAt": _TIMESTAMP,
            "turn": {
                "id": TURN_ID,
                "sessionId": SESSION_ID,
                "status": "failed",
                "startedAt": _TIMESTAMP,
                "completedAt": _TIMESTAMP,
                "error": error,
                "stopReason": None,
                "queueItemId": QUEUE_ITEM_ID,
            },
        },
    )


def queued_turn(enqueue_index: int, text: str = "") -> dict[str, Any]:
    """One still-queued prompt, identified by which enqueue accepted it (1-based)."""
    item_id = (
        QUEUE_ITEM_ID if enqueue_index == 1 else f"{QUEUE_ITEM_ID}-{enqueue_index}"
    )
    return {
        "id": item_id,
        "createdAt": _TIMESTAMP,
        "entries": [
            {
                "annotations": {},
                "content": [{"type": "text", "text": text}],
                "entryId": f"queued-{enqueue_index}",
                "role": "user",
            }
        ],
    }


def turn_queue_updated(
    items: list[dict[str, Any]] | None = None, *, paused: bool = False
) -> AppServerEvent:
    """Announce the prompt queue the server holds, empty by default."""
    return _event(
        "turn/queueUpdated",
        {
            "sessionId": SESSION_ID,
            "emittedAt": _TIMESTAMP,
            "queue": {"items": items or [], "paused": paused},
        },
    )


def user_msg(
    text: str,
    *,
    images: list[dict[str, Any]] | None = None,
    entry_id: str | None = None,
    session_id: str | None = None,
) -> AppServerEvent:
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    content.extend(
        {"type": "image", "attachment": attachment} for attachment in images or []
    )
    return _added(
        _entry(
            "message",
            entry_id=entry_id,
            session_id=session_id,
            role="user",
            content=content,
            source="turn_start",
            userDisplayContent=None,
        ),
        session_id,
    )


def file_image_attachment(alias: str, path: str | None = None) -> dict[str, Any]:
    """One file-backed image attachment; the display link targets `path`."""
    return {
        "source": {"kind": "file", "path": path if path is not None else alias},
        "alias": alias,
        "mimeType": "image/png",
    }


def inline_image_attachment(alias: str) -> dict[str, Any]:
    """One inline image attachment with no file on disk to link."""
    return {
        "source": {"kind": "inline", "data": "aW1hZ2U="},
        "alias": alias,
        "mimeType": "image/png",
    }


def user_msg_with_images(
    text: str, attachments: Sequence[dict[str, Any]]
) -> AppServerEvent:
    """One user message whose content also carries image attachments."""
    return _added(
        _entry(
            "message",
            role="user",
            content=[
                {"type": "text", "text": text},
                *(
                    {"type": "image", "attachment": attachment}
                    for attachment in attachments
                ),
            ],
            source="turn_start",
            userDisplayContent=None,
        )
    )


def assistant_msg(
    text: str,
    *,
    entry_id: str | None = None,
    generation_status: str = "completed",
    session_id: str | None = None,
) -> AppServerEvent:
    return _added(
        _entry(
            "message",
            entry_id=entry_id,
            generation_status=generation_status,
            session_id=session_id,
            role="assistant",
            content=[{"type": "text", "text": text}],
            source=None,
            userDisplayContent=None,
        ),
        session_id,
    )


def assistant_delta(entry_id: str, text: str) -> AppServerEvent:
    """Append one streaming assistant delta without completing its entry."""
    return _updated(
        entry_id, [{"op": "append", "path": "/content/0/text", "value": text}]
    )


def complete_entry(entry_id: str) -> AppServerEvent:
    """Mark one streaming entry completed."""
    return _updated(
        entry_id, [{"op": "replace", "path": "/generationStatus", "value": "completed"}]
    )


def discard_entry(entry_id: str, cause: str = "failure") -> AppServerEvent:
    """Settle one streaming entry as output the model never kept, as an ended turn does."""
    return _updated(
        entry_id,
        [
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
            {
                "op": "add",
                "path": "/outcome",
                "value": {"type": "discarded", "cause": cause},
            },
        ],
    )


def resumed_checkpoint() -> AppServerEvent:
    """Build the checkpoint the server adds when a turn carries on after a restart."""
    return _added(
        _entry("checkpoint", kind="resumed", message="Resumed after a restart")
    )


COMPACTION_ENTRY_ID = "checkpoint-compaction-00000000-0000-4000-8000-0000000000c1"


def compaction_started(trigger: str = "automatic") -> AppServerEvent:
    """Open a compaction checkpoint as the harness projects its running attempt."""
    entry = _entry(
        "checkpoint",
        entry_id=COMPACTION_ENTRY_ID,
        generation_status="in_progress",
        kind="compaction",
        message="Compacting context",
        details={"trigger": trigger, "attempt": 1},
    )
    if trigger == "manual":
        entry["turnId"] = None
    return _added(entry)


def compaction_settled(
    trigger: str = "automatic", *, failed: bool = False
) -> AppServerEvent:
    """Settle the open compaction checkpoint as a compacted or failed attempt."""
    details: dict[str, Any] = {"trigger": trigger, "attempt": 1}
    if failed:
        details["error"] = {"code": "invalid_compaction_summary"}
        details["reason"] = "empty_summary"
    else:
        details["summaryLength"] = 42
    message = "Context compaction failed" if failed else "Context compacted"
    return _updated(
        COMPACTION_ENTRY_ID,
        [
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
            {"op": "replace", "path": "/message", "value": message},
            {"op": "replace", "path": "/details", "value": details},
        ],
    )


def notice(message: str, detail: dict[str, Any]) -> AppServerEvent:
    """Build a completed notice entry; `detail` carries its discriminating kind."""
    return _added(_entry("notice", level="info", message=message, detail=detail))


def session_title_updated(title: str) -> AppServerEvent:
    return notice(
        "Session title updated", {"kind": "session_title_updated", "title": title}
    )


def scheduled_loop_fired(message: str, loop_id: str) -> AppServerEvent:
    return notice(message, {"kind": "scheduled_loop_fired", "loopId": loop_id})


def hook_run_started(scope: str, tool_call_id: str | None = None) -> AppServerEvent:
    """Open the hook-run container that later hook lines render inside."""
    return notice(
        "Hook run started",
        {"kind": "hook_run_started", "scope": scope, "toolCallId": tool_call_id},
    )


def hook_run_completed(scope: str, tool_call_id: str | None = None) -> AppServerEvent:
    """Close the hook-run container a `hook_run_started` opened."""
    return notice(
        "Hooks completed",
        {"kind": "hook_run_completed", "scope": scope, "toolCallId": tool_call_id},
    )


def hook_completed(
    hook_name: str,
    content: str,
    status: str,
    scope: str,
    tool_call_id: str | None = None,
) -> AppServerEvent:
    """A completed hook whose output renders as a system message line."""
    return notice(
        "Hook completed",
        {
            "kind": "hook_completed",
            "scope": scope,
            "toolCallId": tool_call_id,
            "hookName": hook_name,
            "status": status,
            "content": content,
        },
    )


def server_warning(message: str, *, code: str = "warning") -> AppServerEvent:
    """Build a server-pushed operational warning (Python `ServerWarning`)."""
    return _event("warning", {"warning": {"code": code, "message": message}})


def runtime_updated(
    validation_warnings: list[str] | None = None, *, session_id: str | None = None
) -> AppServerEvent:
    """Build a `runtime/updated` notification over the fixture runtime."""
    runtime = json.loads(json.dumps(_fixture["handshake"]["runtime/read"]["runtime"]))
    if validation_warnings is not None:
        runtime["config"]["validationWarnings"] = validation_warnings
    return _event(
        "runtime/updated", {"sessionId": session_id or SESSION_ID, "runtime": runtime}
    )


def reasoning(
    text: str, *, generation_status: str = "completed", entry_id: str | None = None
) -> AppServerEvent:
    return _added(
        _entry(
            "reasoning",
            entry_id=entry_id,
            generation_status=generation_status,
            text=text,
            summary=[],
        )
    )


def reasoning_delta(entry_id: str, text: str) -> AppServerEvent:
    """Append one streaming reasoning delta without completing its entry."""
    return _updated(entry_id, [{"op": "append", "path": "/text", "value": text}])


def _bash_detail(command: str, suffix: str = "") -> dict[str, Any]:
    return {
        "toolName": "bash",
        "display": {
            "summary": f"bash: {command}",
            "content": None,
            "suffix": suffix,
            "verb": "Running",
            "message": command,
            "settledVerb": "Ran",
            "settledMessage": command,
            "statusText": "Running command",
        },
        "kind": "shell",
        "input": {"command": command},
    }


def bash(
    command: str,
    stdout: str = "",
    *,
    entry_id: str | None = None,
    suffix: str = "",
    warnings: Sequence[str] = (),
) -> AppServerEvent:
    """Build a completed bash effect, optionally under a stable entry id."""
    return _added(
        _entry(
            "effect",
            entry_id=entry_id,
            title="bash",
            detail=_bash_detail(command, suffix),
            state={
                "status": "completed",
                "outputText": stdout,
                "output": {
                    "stdout": stdout,
                    "stderr": "",
                    "output": stdout,
                    "truncated": False,
                },
                "display": {
                    "success": True,
                    "verb": "Ran",
                    "message": command,
                    "suffix": suffix,
                    "warnings": list(warnings),
                },
            },
        )
    )


def _manual_shell_detail(command: str) -> dict[str, Any]:
    """Detail for a user's `!` command: a standalone `shell` tool, not an agent bash call."""
    return {
        "toolName": "shell",
        "display": {
            "summary": f"shell: {command}",
            "content": None,
            "suffix": "",
            "verb": "Running",
            "message": command,
            "settledVerb": "Ran",
            "settledMessage": command,
            "statusText": "Running command",
        },
        "kind": "shell",
        "input": {"command": command},
    }


def manual_shell(
    command: str, stdout: str = "", *, entry_id: str | None = None
) -> AppServerEvent:
    """Build a completed manual `!` shell effect: turnless and never folded."""
    event = _added(
        _entry(
            "effect",
            entry_id=entry_id,
            title="shell",
            detail=_manual_shell_detail(command),
            state={
                "status": "completed",
                "outputText": stdout,
                "output": {
                    "stdout": stdout,
                    "stderr": "",
                    "output": stdout,
                    "truncated": False,
                },
                "display": {"success": True, "verb": "", "message": f"Ran {command}"},
            },
        )
    )
    event["params"]["turnId"] = None
    event["params"]["entry"]["turnId"] = None
    return event


def bash_failed(
    command: str,
    error: str = "command failed",
    *,
    entry_id: str | None = None,
    code: str | None = None,
) -> AppServerEvent:
    """Build a failed bash effect whose result display reports success=False."""
    return _added(
        _entry(
            "effect",
            entry_id=entry_id,
            title="bash",
            detail=_bash_detail(command),
            state={
                "status": "failed",
                "error": {"message": error, "code": code, "details": None},
                "output": None,
                "outputText": "",
                "durationMs": 0.0,
                "display": {
                    "success": False,
                    "verb": "Failed",
                    "message": command,
                    "suffix": "",
                    "warnings": [],
                },
            },
        )
    )


def bash_started(command: str, entry_id: str) -> AppServerEvent:
    """Build a running bash effect whose output stream can be fed."""
    return _added(
        _entry(
            "effect",
            entry_id=entry_id,
            generation_status="in_progress",
            title="bash",
            detail=_bash_detail(command),
            state={"status": "running", "outputText": ""},
        )
    )


def bash_output_chunk(entry_id: str, chunk: str) -> AppServerEvent:
    """Append one streamed output chunk to a running bash effect."""
    return _updated(
        entry_id, [{"op": "append", "path": "/state/outputText", "value": chunk}]
    )


def bash_completed(
    entry_id: str,
    command: str,
    stdout: str = "",
    *,
    suffix: str = "",
    warnings: Sequence[str] = (),
) -> AppServerEvent:
    """Settle a running bash effect with its final output and display."""
    return _updated(
        entry_id,
        [
            {
                "op": "replace",
                "path": "/state",
                "value": {
                    "status": "completed",
                    "output": {
                        "stdout": stdout,
                        "stderr": "",
                        "output": "",
                        "truncated": False,
                    },
                    "display": {
                        "success": True,
                        "verb": "Ran",
                        "message": command,
                        "suffix": suffix,
                        "warnings": list(warnings),
                    },
                },
            },
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
            {"op": "replace", "path": "/updatedAt", "value": _TIMESTAMP},
        ],
    )


def read_file(
    path: str,
    content: str,
    num_lines: int,
    *,
    entry_id: str | None = None,
    warnings: Sequence[str] = (),
) -> AppServerEvent:
    """Build a completed read-file effect."""
    return _added(
        _entry(
            "effect",
            entry_id=entry_id,
            title="read_file",
            detail={
                "toolName": "read_file",
                "display": {
                    "summary": f"Reading {path}",
                    "content": None,
                    "suffix": "",
                    "verb": "Reading",
                    "message": path,
                    "settledVerb": "Read",
                    "settledMessage": path,
                    "statusText": "Reading file",
                },
                "kind": "file_read",
                "input": {"filePath": path, "offset": None, "limit": 2000},
            },
            state={
                "status": "completed",
                "output": {
                    "filePath": path,
                    "content": content,
                    "numLines": num_lines,
                    "startLine": 1,
                    "requestedOffset": None,
                    "requestedLimit": 2000,
                    "totalLines": num_lines,
                    "wasTruncated": False,
                },
                "display": {
                    "success": True,
                    "verb": "Read",
                    "message": f"{num_lines} {'line' if num_lines == 1 else 'lines'} from {path}",
                    "warnings": list(warnings),
                },
            },
        )
    )


def oversized_read_file(path: str) -> AppServerEvent:
    """A Unified read whose result the Harness swapped for a large-output receipt."""
    return _added(
        _entry(
            "effect",
            title="file_system.read_file",
            detail={
                "toolName": "file_system.read_file",
                "display": {
                    "summary": f"Reading {path}",
                    "content": None,
                    "suffix": "",
                    "verb": "Reading",
                    "message": path,
                    "settledVerb": "Read",
                    "settledMessage": path,
                    "statusText": "Reading file",
                },
                "kind": "file_read",
                "input": {"filePath": path, "offset": None, "limit": 2000},
            },
            state={
                "status": "completed",
                "output": None,
                "outputText": (
                    "<system>The tool output is large. It was saved to "
                    "/tmp/read_file.json.</system>\n<truncated-output>\n"
                    '{"content": "# Title…\n</truncated-output>'
                ),
                "display": {
                    "success": True,
                    "verb": "Read",
                    "message": path,
                    "suffix": "(truncated)",
                },
            },
        )
    )


def subagent(
    task: str, *, tool_name: str = "subagent.spawn", response: str | None = None
) -> AppServerEvent:
    """Build a completed subagent effect with optional native task output."""
    return _added(
        _entry(
            "effect",
            title=tool_name,
            detail={
                "toolName": tool_name,
                "display": {
                    "summary": f"Exploring: {task}",
                    "content": None,
                    "suffix": "",
                    "verb": "Exploring",
                    "message": task,
                    "settledVerb": "Explored",
                    "settledMessage": task,
                    "statusText": "Running subagent",
                },
                "kind": "subagent",
                "input": {"task": task, "agent": "explore"},
                "childSessionId": "child-session",
            },
            state={
                "status": "completed",
                "output": (
                    {"response": response, "turns_used": 1, "completed": True}
                    if response is not None
                    else None
                ),
                "display": {"success": True, "verb": "Explored", "message": task},
            },
        )
    )


def agent_result(
    outcome: str,
    *,
    message: str | None = None,
    output: str | None = None,
    agent_name: str = "explore-1",
) -> AppServerEvent:
    """Build the parent-session entry for how one subagent Turn ended."""
    return _added(
        _entry(
            "agent_result",
            agentPath=f"/root/{agent_name}",
            childSessionId="child-session",
            outcome=outcome,
            message=message,
            output=output,
        )
    )


_SUBAGENT_WAIT_ID = "effect-subagent-wait"


def subagent_wait_started() -> AppServerEvent:
    """Build the running wait effect that precedes a completion notification."""
    return _added(
        _entry(
            "effect",
            entry_id=_SUBAGENT_WAIT_ID,
            generation_status="in_progress",
            title="subagent.wait",
            detail={
                "toolName": "subagent.wait",
                "display": {
                    "summary": "Waiting for a subagent",
                    "content": None,
                    "suffix": "",
                    "verb": "Waiting",
                    "message": "for a subagent",
                    "settledVerb": "Waited",
                    "settledMessage": "for a subagent",
                    "statusText": "Waiting for a subagent",
                },
                "kind": "tool",
                "input": {"agentName": "explore-1", "timeoutMs": 10_000},
            },
            state={"status": "running", "outputText": ""},
        )
    )


def model_wait_started() -> AppServerEvent:
    """Build the running standalone `wait` the model calls for its background work."""
    return _added(
        _entry(
            "effect",
            entry_id="effect-model-wait",
            generation_status="in_progress",
            title="self.wait",
            detail={
                "toolName": "self.wait",
                "display": {
                    "summary": "Waiting for background work",
                    "content": None,
                    "suffix": "",
                    "verb": "Waiting",
                    "message": "for background work",
                    "settledVerb": "Waited",
                    "settledMessage": "for background work",
                    "statusText": "Waiting for background work",
                },
                "kind": "tool",
                "input": {"timeout_ms": 3_600_000},
            },
            state={"status": "running", "outputText": ""},
        )
    )


def model_wait_completed() -> AppServerEvent:
    """Settle the standalone `wait` once new input reached the model."""
    return _updated(
        "effect-model-wait",
        [
            {
                "op": "replace",
                "path": "/state",
                "value": {
                    "status": "completed",
                    "output": {
                        "type": "success",
                        "content": [],
                        "structured_content": {"reason": "input_available"},
                    },
                    "outputText": "",
                    "display": {
                        "success": True,
                        "verb": "Waited",
                        "message": "for background work",
                    },
                },
            },
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
        ],
    )


def subagent_wait_completed(response: str) -> AppServerEvent:
    """Complete the wait after the Harness has injected its notification."""
    return _updated(
        _SUBAGENT_WAIT_ID,
        [
            {
                "op": "replace",
                "path": "/state",
                "value": {
                    "status": "completed",
                    "output": {
                        "type": "success",
                        "content": [],
                        "structured_content": {"type": "success", "value": response},
                    },
                    "outputText": "",
                    "display": {
                        "success": True,
                        "verb": "Waited",
                        "message": "for a subagent",
                    },
                },
            },
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
        ],
    )


def child_entry(entry: dict[str, Any], child_session_id: str) -> dict[str, Any]:
    """Re-stamp a history entry as belonging to a child session."""
    return {**entry, "sessionId": child_session_id}


def child_history_state(
    child_session_id: str, history: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    """The session-scoped pin answering a child transcript `session/read`."""
    return {
        "state": {
            "eventId": 9,
            "session": {"id": child_session_id},
            "history": list(history),
        }
    }


def child_session_updated(
    status: str = "running",
    *,
    child_session_id: str = "child-session",
    name: str = "explore-1",
    agent_type: str = "explore",
    total_tokens: int = 0,
    context_tokens: int | None = None,
    created_at: int = _TIMESTAMP,
    model: dict[str, str] | None = None,
    message: str = "the subagent failed",
) -> AppServerEvent:
    """Build a `session/childSessionUpdated` notification (PublicChildSession)."""
    child = child_session(
        status,
        child_session_id=child_session_id,
        name=name,
        agent_type=agent_type,
        total_tokens=total_tokens,
        context_tokens=context_tokens,
        created_at=created_at,
        model=model,
        message=message,
    )
    return _event(
        "session/childSessionUpdated",
        {"sessionId": SESSION_ID, "emittedAt": _TIMESTAMP, "childSession": child},
    )


def child_session(
    status: str = "running",
    *,
    child_session_id: str = "child-session",
    name: str = "explore-1",
    agent_type: str = "explore",
    total_tokens: int = 0,
    context_tokens: int | None = None,
    created_at: int = _TIMESTAMP,
    model: dict[str, str] | None = None,
    message: str = "the subagent failed",
) -> dict[str, Any]:
    """Build a `PublicChildSession`, as session state and child updates carry it."""
    status_union: dict[str, Any] = {"type": status}
    if status in {"running", "blocked"}:
        status_union["activeTurnId"] = TURN_ID
    if status == "blocked":
        status_union["callbackId"] = "callback-1"
        status_union["reason"] = "waiting for input"
    elif status == "failed":
        status_union["message"] = message

    def usage(tokens: int) -> dict[str, Any]:
        half = tokens // 2
        return {
            "inputTokens": half,
            "outputTokens": tokens - half,
            "totalTokens": tokens,
        }

    child: dict[str, Any] = {
        "id": child_session_id,
        "name": name,
        "agentType": agent_type,
        "status": status_union,
        "tokenUsage": usage(total_tokens),
        "createdAt": created_at,
        "updatedAt": _TIMESTAMP,
    }
    if context_tokens is not None:
        child["contextUsage"] = usage(context_tokens)
    if model is not None:
        child["model"] = model
    return child


def subagent_notification(response: str) -> AppServerEvent:
    """Build the parent-session message carrying a completed subagent response."""
    notification = {
        "id": "subagent:child-session:explore-1:1:completed",
        "source": {
            "type": "subagent",
            "agent_name": "explore-1",
            "status": "completed",
        },
        "level": "info",
        "message": "Subagent explore-1 completed turn 1.",
    }
    return _added(
        _entry(
            "message",
            role="user",
            content=[
                {
                    "type": "text",
                    "text": f"Runtime notification:\n{json.dumps(notification)}",
                },
                {"type": "text", "text": response},
            ],
            source="harness",
            userDisplayContent=None,
        )
    )


def loaded_skill(
    name: str, content: str, *, related_entry_id: str | None = None
) -> AppServerEvent:
    """Build a completed skill effect."""
    return _added(
        _entry(
            "effect",
            title="skill",
            relatedEntryId=related_entry_id,
            detail={
                "toolName": "skill",
                "display": {
                    "summary": f"Loading skill: {name}",
                    "content": None,
                    "suffix": "",
                    "verb": "Loading",
                    "message": f"skill: {name}",
                    "settledVerb": "Loaded",
                    "settledMessage": f"skill: {name}",
                    "statusText": "Loading skill",
                },
                "kind": "skill",
                "input": {"name": name},
            },
            state={
                "status": "completed",
                "output": None,
                "outputText": content,
                "durationMs": 0,
                "display": {
                    "success": True,
                    "verb": "Loaded",
                    "message": f"skill: {name}",
                },
            },
        )
    )


def edit_file(
    path: str,
    occurrences: list[tuple[int | None, str, str]],
    *,
    replace_all: bool = False,
    occurrences_only: bool = False,
) -> AppServerEvent:
    """Build a completed file-edit effect from `(start_line, old_text, new_text)`."""
    old_string = occurrences[0][1] if occurrences else ""
    new_string = occurrences[0][2] if occurrences else ""
    # The unified harness projection reports occurrences with a null legacy pair.
    output_old = None if occurrences_only else old_string
    output_new = None if occurrences_only else new_string
    return _added(
        _entry(
            "effect",
            title="edit",
            detail={
                "toolName": "edit",
                "display": {
                    "summary": f"Editing {path}",
                    "content": None,
                    "suffix": "",
                    "verb": "Editing",
                    "message": path,
                    "settledVerb": "Edited",
                    "settledMessage": path,
                    "statusText": "Editing files",
                },
                "kind": "file_edit",
                "input": {
                    "filePath": path,
                    "oldString": old_string,
                    "newString": new_string,
                    "replaceAll": replace_all,
                },
            },
            state={
                "status": "completed",
                "output": {
                    "file": path,
                    "oldString": output_old,
                    "newString": output_new,
                    "occurrences": [
                        {
                            "startLine": start_line,
                            "oldText": old_text,
                            "newText": new_text,
                        }
                        for start_line, old_text, new_text in occurrences
                    ],
                },
                "display": {"success": True, "verb": "Edited", "message": path},
            },
        )
    )


def write_file(path: str, content: str) -> AppServerEvent:
    """Build a completed file-write effect whose body is the written content."""
    return _added(
        _entry(
            "effect",
            title="write",
            detail={
                "toolName": "write",
                "display": {
                    "summary": f"Writing {path}",
                    "content": None,
                    "suffix": "",
                    "verb": "Writing",
                    "message": path,
                    "settledVerb": "Wrote",
                    "settledMessage": path,
                    "statusText": "Writing files",
                },
                "kind": "file_write",
                "input": {"filePath": path, "content": content},
            },
            state={
                "status": "completed",
                "output": {"filePath": path, "content": content},
                "display": {"success": True, "verb": "Wrote", "message": path},
            },
        )
    )


def todo(todos: Sequence[dict[str, Any]]) -> AppServerEvent:
    """Build a completed todo effect carrying `todos` items in mixed states."""
    return _added(
        _entry(
            "effect",
            title="todo",
            detail={
                "toolName": "todo",
                "display": {
                    "summary": "Updating todos",
                    "content": None,
                    "suffix": "",
                    "verb": "Updating",
                    "message": "todos",
                    "settledVerb": "Updated",
                    "settledMessage": "todos",
                    "statusText": "Updating todos",
                },
                "kind": "todo",
                "input": {"action": "write", "todos": list(todos)},
            },
            state={
                "status": "completed",
                "output": {"todos": list(todos)},
                "display": {"success": True, "verb": "Updated", "message": "todos"},
            },
        )
    )


def todo_item(item_id: str, content: str, status: str) -> dict[str, Any]:
    """One todo item; `status` is pending/in_progress/completed/cancelled."""
    return {"id": item_id, "content": content, "status": status, "priority": "medium"}


def _web_fetch_detail(url: str, suffix: str) -> dict[str, Any]:
    """The web-fetch call detail shared by its event builders."""
    return {
        "toolName": "web_fetch",
        "display": {
            "summary": f"Fetching {url}",
            "content": None,
            "suffix": suffix,
            "verb": "Fetching",
            "message": url,
            "settledVerb": "Fetched",
            "settledMessage": url,
            "statusText": "Fetching url",
        },
        "kind": "web_fetch",
        "input": {"url": url, "timeout": None},
    }


def web_fetch(url: str, content: str, *, was_truncated: bool = False) -> AppServerEvent:
    """Build a completed web-fetch effect whose settled header linkifies `url`."""
    return _added(
        _entry(
            "effect",
            title="web_fetch",
            detail=_web_fetch_detail(url, "(truncated)" if was_truncated else ""),
            state={
                "status": "completed",
                "output": {
                    "url": url,
                    "content": content,
                    "contentType": "text/html",
                    "wasTruncated": was_truncated,
                },
                "display": {
                    "success": True,
                    "verb": "Fetched",
                    "message": url,
                    "suffix": "(truncated)" if was_truncated else "",
                },
            },
        )
    )


def web_fetch_without_output(url: str) -> AppServerEvent:
    """Build a completed web-fetch effect whose state carries no output."""
    return _added(
        _entry(
            "effect",
            title="web_fetch",
            detail=_web_fetch_detail(url, ""),
            state={
                "status": "completed",
                "display": {"success": True, "verb": "Fetched", "message": url},
            },
        )
    )


def _callback_entry(
    questions: list[dict[str, Any]],
    footer_note: str | None,
    callback_id: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    return _entry(
        "callback",
        entry_id=callback_id,
        generation_status="in_progress",
        session_id=session_id,
        callbackId=callback_id,
        title="User input required",
        detail={
            "kind": "user_input",
            "request": {"questions": questions, "footerNote": footer_note},
            "relatedEntryId": None,
        },
        state={"status": "open"},
    )


def ask_user_question_added(
    questions: list[dict[str, Any]],
    *,
    footer_note: str | None = None,
    callback_id: str = "callback-ask_user_question",
    session_id: str | None = None,
) -> AppServerEvent:
    """Build the callback history entry the projector broadcasts alongside the call."""
    return _added(_callback_entry(questions, footer_note, callback_id, session_id))


def ask_user_question_answered(
    answers: list[dict[str, Any]], *, callback_id: str = "callback-ask_user_question"
) -> AppServerEvent:
    """Move the callback history entry to `answered`, as the projector does on reply."""
    return _updated(
        callback_id,
        [
            {
                "op": "replace",
                "path": "/state",
                "value": {
                    "status": "answered",
                    "output": {
                        "type": "user_input",
                        "result": {"answers": answers, "cancelled": False},
                    },
                },
            },
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
        ],
    )


def ask_user_question_cancelled(
    *, callback_id: str = "callback-ask_user_question", reason: str = "Turn interrupted"
) -> AppServerEvent:
    """Move the callback history entry to `cancelled`, as the server does when its turn is interrupted."""
    return _updated(
        callback_id,
        [
            {
                "op": "replace",
                "path": "/state",
                "value": {"status": "cancelled", "reason": reason},
            },
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
        ],
    )


def ask_user_question(
    questions: list[dict[str, Any]],
    *,
    footer_note: str | None = None,
    callback_id: str = "callback-ask_user_question",
    request_id: int = 9001,
    session_id: str | None = None,
) -> AppServerEvent:
    """Build the server-to-client `callback/call` an `ask_user_question` tool opens."""
    entry = _callback_entry(questions, footer_note, callback_id, session_id)
    event = _event("callback/call", {"callback": entry})
    event["id"] = request_id
    return event


def _tool_approval_entry(
    tool_name: str,
    effect_kind: str,
    tool_input: dict[str, Any],
    required_permissions: list[dict[str, Any]],
    callback_id: str,
    session_id: str,
    choices: list[str] | None = None,
    grant_scopes: dict[str, list[dict[str, Any]]] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    detail: dict[str, Any] = {
        "kind": "approval",
        "effect": {
            "toolName": tool_name,
            "display": {
                "summary": tool_name,
                "content": None,
                "suffix": "",
                "verb": "Running",
                "message": tool_name,
                "settledVerb": "Ran",
                "settledMessage": tool_name,
                "statusText": f"Waiting for approval to run {tool_name}",
            },
            "kind": effect_kind,
            "input": tool_input,
        },
        "requiredPermissions": required_permissions,
        "choices": choices
        or [
            "approve",
            "approve_for_session",
            "approve_permanently",
            "deny",
            "cancel_turn",
        ],
        "grantScopes": grant_scopes or {},
        "relatedEntryId": None,
    }
    if reason is not None:
        detail["reason"] = reason
    return _entry(
        "callback",
        entry_id=callback_id,
        generation_status="in_progress",
        sessionId=session_id,
        callbackId=callback_id,
        title=f"Allow {tool_name}?",
        detail=detail,
        state={"status": "open"},
    )


def tool_approval_added(
    tool_name: str,
    effect_kind: str,
    tool_input: dict[str, Any],
    *,
    required_permissions: list[dict[str, Any]] | None = None,
    callback_id: str = "callback-tool-approval",
    session_id: str = SESSION_ID,
) -> AppServerEvent:
    """Build the callback history entry broadcast with a tool approval request."""
    return _added(
        _tool_approval_entry(
            tool_name,
            effect_kind,
            tool_input,
            required_permissions or [],
            callback_id,
            session_id,
        )
    )


def tool_approval_answered(
    *, callback_id: str = "callback-tool-approval", decision: str = "approve"
) -> AppServerEvent:
    """Move the approval history entry to `answered`, as the projector does on reply."""
    return _updated(
        callback_id,
        [
            {
                "op": "replace",
                "path": "/state",
                "value": {
                    "status": "answered",
                    "output": {"type": "approval", "decision": {"type": decision}},
                },
            },
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
        ],
    )


def tool_approval_expired(
    *,
    callback_id: str = "callback-tool-approval",
    reason: str = "Tool approval timed out after 5m: the user did not respond in time.",
) -> AppServerEvent:
    """Move the approval history entry to `expired`, as the server does on timeout."""
    return _updated(
        callback_id,
        [
            {
                "op": "replace",
                "path": "/state",
                "value": {"status": "expired", "reason": reason},
            },
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
        ],
    )


def tool_approval(
    tool_name: str,
    effect_kind: str,
    tool_input: dict[str, Any],
    *,
    required_permissions: list[dict[str, Any]] | None = None,
    callback_id: str = "callback-tool-approval",
    request_id: int = 9001,
    session_id: str = SESSION_ID,
    choices: list[str] | None = None,
    grant_scopes: dict[str, list[dict[str, Any]]] | None = None,
    reason: str | None = None,
) -> AppServerEvent:
    """Build the server-to-client `callback/call` for a tool approval."""
    entry = _tool_approval_entry(
        tool_name,
        effect_kind,
        tool_input,
        required_permissions or [],
        callback_id,
        session_id,
        choices,
        grant_scopes,
        reason,
    )
    event = _event("callback/call", {"callback": entry})
    event["id"] = request_id
    return event


def ask_user_question_effect(
    question: str, answer: str, *, is_other: bool = False, header: str = ""
) -> AppServerEvent:
    """Build the settled single-question `ask_user_question` effect."""
    return ask_user_questions_effect([(header, question, answer, is_other)])


def ask_user_questions_effect(
    answered: Sequence[tuple[str, str, str, bool]],
) -> AppServerEvent:
    """Build the settled `ask_user_question` effect from `(header, question, answer, is_other)` rows."""
    first = answered[0][1]
    asked = first if len(answered) == 1 else f"{len(answered)} questions"
    return _added(
        _entry(
            "effect",
            title="ask_user_question",
            detail={
                "toolName": "ask_user_question",
                "display": {
                    "summary": f"Asking: {asked}",
                    "content": None,
                    "suffix": "",
                    "verb": "Asking",
                    "message": asked,
                    "settledVerb": "Asked",
                    "settledMessage": asked,
                    "statusText": "Waiting for user input",
                },
                "kind": "user_question",
                "input": {
                    "questions": [
                        {
                            "question": question,
                            "header": header,
                            "options": [{"label": answer}, {"label": "Something else"}],
                        }
                        for header, question, answer, _ in answered
                    ],
                    "footerNote": None,
                },
            },
            state={
                "status": "completed",
                "output": {
                    "answers": [
                        {"question": question, "answer": answer, "isOther": is_other}
                        for _, question, answer, is_other in answered
                    ],
                    "cancelled": False,
                },
                "display": {
                    "success": True,
                    "verb": "Answered",
                    "message": " \u00b7 ".join(
                        f'"{question}" \u2192 {"(Other) " if is_other else ""}{answer}'
                        for _, question, answer, is_other in answered
                    ),
                },
            },
        )
    )


def _web_search_id(query: str) -> str:
    return f"effect-web_search-{query}"


def _web_search_detail(query: str) -> dict[str, Any]:
    return {
        "toolName": "web_search",
        "display": {
            "summary": f"Searching the web: '{query}'",
            "content": None,
            "suffix": "",
            "verb": "Searching",
            "message": f"the web: '{query}'",
            "settledVerb": "Searched",
            "settledMessage": f"the web: '{query}'",
            "statusText": "Searching the web",
        },
        "kind": "web_search",
        "input": {"query": query},
    }


def web_search_started(query: str) -> AppServerEvent:
    return _added(
        _entry(
            "effect",
            entry_id=_web_search_id(query),
            generation_status="in_progress",
            title="web_search",
            detail=_web_search_detail(query),
            state={"status": "running", "outputText": ""},
        )
    )


def web_search_completed(
    query: str, answer: str, *, sources: list[dict[str, str]] | None = None
) -> AppServerEvent:
    return _updated(
        _web_search_id(query),
        [
            {
                "op": "replace",
                "path": "/state",
                "value": {
                    "status": "completed",
                    "output": {
                        "query": query,
                        "answer": answer,
                        "sources": sources or [],
                    },
                    "display": {
                        "success": True,
                        "verb": "Searched",
                        "message": f"the web: '{query}'",
                    },
                },
            },
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
            {"op": "replace", "path": "/updatedAt", "value": _TIMESTAMP},
        ],
    )


def web_connector_call(
    tool: str, arguments: dict[str, Any], structured_content: dict[str, Any]
) -> AppServerEvent:
    """Build a completed Unified `connector_web_search.<tool>` effect as the app server projects it.

    The app server classifies the web-search connector's `web_search` and
    `open_url` tools into the built-in web kinds, so a connector call renders
    exactly like the built-in it replaced: the detail carries the semantic
    kind/input and the state carries the semantic output projected from the
    connector's structured content (result cards keyed by reference id, or a
    page object).
    """
    if tool == "web_search":
        query = str(arguments.get("query", ""))
        cards = sorted(
            structured_content.values(), key=lambda card: card.get("rank", 0)
        )
        sources = [
            {"title": str(card.get("title", "")), "url": str(card.get("url", ""))}
            for card in cards
        ]
        plural = "" if len(sources) == 1 else "s"
        return _added(
            _entry(
                "effect",
                title=f"connector_web_search.{tool}",
                detail={
                    "toolName": f"connector_web_search.{tool}",
                    "display": {
                        "summary": f"Searching the web: '{query}'",
                        "content": None,
                        "suffix": "",
                        "verb": "Searching",
                        "message": f"the web: '{query}'",
                        "settledVerb": "Searched",
                        "settledMessage": f"the web: '{query}'",
                        "statusText": "Searching the web",
                    },
                    "kind": "web_search",
                    "input": {"query": query},
                },
                state={
                    "status": "completed",
                    "output": {"query": query, "answer": "", "sources": sources},
                    "display": {
                        "success": True,
                        "verb": "Searched",
                        "message": f"'{query}' ({len(sources)} source{plural})",
                    },
                },
            )
        )
    if tool == "open_url":
        url = str(arguments.get("url", ""))
        content = str(structured_content.get("content", ""))
        page_url = str(structured_content.get("url", url))
        readable = structured_content.get("can_open", True) is not False
        domain = urlparse(url).netloc or url[:50]
        return _added(
            _entry(
                "effect",
                title=f"connector_web_search.{tool}",
                detail={
                    "toolName": f"connector_web_search.{tool}",
                    "display": {
                        "summary": f"Fetching: {domain}",
                        "content": None,
                        "suffix": "",
                        "verb": "Fetching",
                        "message": domain,
                        "settledVerb": "Fetched",
                        "settledMessage": domain,
                        "statusText": "Fetching URL",
                    },
                    "kind": "web_fetch",
                    "input": {"url": url, "timeout": None},
                },
                state={
                    "status": "completed",
                    "output": {
                        "url": page_url,
                        "content": content,
                        "contentType": "",
                        "wasTruncated": False,
                    },
                    "display": {
                        "success": True,
                        "verb": "Fetched",
                        "message": f"{page_url} ({len(content):,} chars)"
                        if readable
                        else page_url,
                        "suffix": "" if readable else "(unreadable)",
                    },
                },
            )
        )
    raise ValueError(f"unsupported connector tool for golden fabrication: {tool}")


def worktree_settled(
    *, cwd: str, name: str, branch: str, path: str, created: bool = True
) -> AppServerEvent:
    """Build the move announce (`session/updated` with `/cwd` + `/worktree`).

    The real server sends it as soon as the worktree exists, before the move's
    context rebuild; a client gating its UI on the worktree settles on it.
    """
    return _event(
        "session/updated",
        {
            "eventId": 0,
            "sessionId": SESSION_ID,
            "emittedAt": _TIMESTAMP,
            "patch": [
                {"op": "replace", "path": "/cwd", "value": cwd},
                {
                    "op": "replace",
                    "path": "/worktree",
                    "value": {
                        "name": name,
                        "branch": branch,
                        "path": path,
                        "created": created,
                    },
                },
            ],
        },
    )


def scheduled_loop(
    loop_id: str,
    prompt: str,
    *,
    in_seconds: int,
    interval_seconds: int | None = None,
    cron: str | None = None,
) -> dict[str, Any]:
    """A `ScheduledLoop` whose next run is `in_seconds` after the replay's frozen now."""
    scheduled: dict[str, Any] = {
        "id": loop_id,
        "prompt": prompt,
        "intervalSeconds": interval_seconds,
        "nextFireAt": REPLAY_NOW_MS / 1000 + in_seconds,
    }
    if cron is not None:
        scheduled["cron"] = cron
    return scheduled


def loops_updated(loops: Sequence[dict[str, Any]]) -> AppServerEvent:
    """Build the `session/updated` a loop mutation sends with the session's loops."""
    return _event(
        "session/updated",
        {
            "eventId": 0,
            "sessionId": SESSION_ID,
            "emittedAt": _TIMESTAMP,
            "patch": [{"op": "replace", "path": "/loops", "value": list(loops)}],
        },
    )


def worktree_failed(name: str, message: str) -> AppServerEvent:
    """Build the pushed failed session-start worktree entry.

    The real server emits one because a client gating its UI on the worktree
    has no turn to carry the failure.
    """
    return _added(
        _entry(
            "effect",
            title="worktree",
            detail={
                "toolName": "worktree",
                "kind": "worktree",
                "input": {"name": name, "branch": name, "path": ""},
                "display": {
                    "summary": f"worktree: {name}",
                    "content": None,
                    "suffix": "",
                    "verb": "Creating",
                    "message": name,
                    "settledVerb": "Created",
                    "settledMessage": name,
                    "statusText": "Creating worktree",
                },
            },
            state={
                "status": "failed",
                "error": {"code": "WorktreeError", "message": message},
                "display": {
                    "success": False,
                    "verb": "Failed",
                    "message": "Worktree creation failed",
                },
            },
        )
    )


def worktree(
    name: str,
    *,
    branch: str | None = None,
    path: str,
    created: bool = True,
    session_id: str | None = None,
) -> AppServerEvent:
    """Build the settled session-start worktree effect (WorktreeEffect shape)."""
    branch = branch if branch is not None else name
    present_verb = "Creating" if created else "Reusing"
    settled_verb = "Created" if created else "Reused"
    settled_message = f"{name} on {branch}"
    return _added(
        _entry(
            "effect",
            title="worktree",
            session_id=session_id,
            detail={
                "toolName": "worktree",
                "kind": "worktree",
                "input": {"name": name, "branch": branch, "path": path},
                "display": {
                    "summary": f"worktree: {name}",
                    "content": None,
                    "suffix": "",
                    "verb": present_verb,
                    "message": name,
                    "settledVerb": settled_verb,
                    "settledMessage": settled_message,
                    "statusText": f"{present_verb} worktree",
                },
            },
            state={
                "status": "completed",
                "display": {
                    "success": True,
                    "verb": settled_verb,
                    "message": settled_message,
                },
            },
        ),
        session_id,
    )


def artifact(
    artifact_id: str,
    *,
    number: int,
    url: str,
    discovered_at: str,
    provider: str = "github",
    display_title: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """One session artifact (PublicSessionArtifact) as the server sends it."""
    details: dict[str, Any]
    if provider == "gitlab":
        details = {
            "kind": "pull_request",
            "schemaVersion": 1,
            "repoHost": "gitlab.com",
            "repoId": 42,
            "projectPath": "mistral-ai/vibe",
            "mergeRequestIid": number,
        }
        external_key = f"gitlab.com/42/merge_requests/{number}"
    else:
        details = {
            "kind": "pull_request",
            "schemaVersion": 1,
            "repoHost": "github.com",
            "repoOwner": "mistral-ai",
            "repoName": "vibe",
            "pullRequestNumber": number,
        }
        external_key = f"github.com/mistral-ai/vibe/pull/{number}"
    return {
        "id": artifact_id,
        "sessionId": session_id or SESSION_ID,
        "kind": "pull_request",
        "provider": provider,
        "externalKey": external_key,
        "externalUrl": url,
        "displayTitle": display_title,
        "discoveredAt": discovered_at,
        "viewedAt": None,
        "details": details,
    }


def artifact_created(artifact: dict[str, Any]) -> AppServerEvent:
    """The `artifacts/created` notification announcing a discovered artifact."""
    return _event(
        "artifacts/created",
        {"sessionId": SESSION_ID, "emittedAt": _TIMESTAMP, "artifact": artifact},
    )


def goal(
    status: str = "active",
    *,
    objective: str = "Make the parity suite pass",
    status_reason: str | None = None,
    token_budget: int | None = 50_000,
    tokens_used: int = 12_500,
    time_used_seconds: int = 240,
    revision: int = 3,
    cost: dict[str, Any] | None = None,
    cost_budget_usd: float | None = None,
    reached_budget: str | None = None,
) -> dict[str, Any]:
    """Build a `PublicGoal` as `session/updated` and session reads carry it; `cost`, its budget and the reached budget only when given."""
    value: dict[str, Any] = {
        "goalId": "goal-1",
        "revision": revision,
        "objectiveRevision": 1,
        "objective": objective,
        "status": status,
        "statusReason": status_reason,
        "tokenBudget": token_budget,
        "tokensUsed": tokens_used,
        "timeUsedSeconds": time_used_seconds,
        "createdAt": _TIMESTAMP,
        "updatedAt": _TIMESTAMP,
    }
    if cost is not None:
        value["cost"] = cost
    if cost_budget_usd is not None:
        value["costBudgetUsd"] = cost_budget_usd
    if reached_budget is not None:
        value["reachedBudget"] = reached_budget
    return value


def goal_updated(
    value: dict[str, Any] | None, session_id: str | None = None
) -> AppServerEvent:
    """The `session/updated` patch setting, replacing (`add`) or clearing (`remove`) the goal."""
    op = (
        {"op": "remove", "path": "/goal"}
        if value is None
        else {"op": "add", "path": "/goal", "value": value}
    )
    return _event(
        "session/updated",
        {
            "eventId": 0,
            "sessionId": session_id or SESSION_ID,
            "emittedAt": _TIMESTAMP,
            "patch": [op],
        },
    )


def goal_notice(
    event: str,
    message: str,
    *,
    level: str = "info",
    objective: str | None = None,
    continuation: int | None = None,
    status: str = "active",
    tokens_used: int = 12_500,
    token_budget: int | None = 50_000,
    time_used_seconds: int = 240,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Build a goal notice history entry (`GoalNoticeDetail`), outside any turn."""
    entry = _entry(
        "notice",
        entry_id=f"goal-notice-{event}-{continuation or 0}",
        session_id=session_id,
        level=level,
        message=message,
        detail={
            "kind": "goal",
            "event": event,
            "goalId": "goal-1",
            "objective": objective,
            "status": status,
            "statusReason": None,
            "continuation": continuation,
            "tokensUsed": tokens_used,
            "tokenBudget": token_budget,
            "timeUsedSeconds": time_used_seconds,
        },
    )
    entry["turnId"] = None
    return entry


def entry_added(entry: dict[str, Any]) -> AppServerEvent:
    """Announce a built history entry live."""
    return _added(entry)


def in_turn(event: AppServerEvent, turn_id: str) -> AppServerEvent:
    """Re-address a built event and its entry or turn to `turn_id`."""
    params = json.loads(json.dumps(event["params"]))
    if "turnId" in params:
        params["turnId"] = turn_id
    for key in ("entry", "turn"):
        if isinstance(params.get(key), dict):
            params[key]["turnId" if key == "entry" else "id"] = turn_id
    return {**event, "params": params}


def artifact_updated(artifact: dict[str, Any]) -> AppServerEvent:
    """The `artifacts/updated` notification carrying a synced artifact."""
    return _event(
        "artifacts/updated",
        {"sessionId": SESSION_ID, "emittedAt": _TIMESTAMP, "artifact": artifact},
    )


def artifact_dismissed(artifact: dict[str, Any]) -> AppServerEvent:
    return _event(
        "artifacts/dismissed",
        {"sessionId": SESSION_ID, "emittedAt": _TIMESTAMP, "artifact": artifact},
    )
