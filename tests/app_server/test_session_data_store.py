from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import json
from pathlib import Path
import subprocess
import sys
import textwrap
from typing import Any

from pydantic import JsonValue
import pytest

from vibe.app_server._session_data_store import (
    HOST_EFFECTS_FILENAME,
    TOOL_CALLS_FILENAME,
    SessionDataStore,
    read_session_metadata,
    tool_call_ids_of,
)
from vibe.core.types import OwedReply, SessionMetadata

_REQUIRED: dict[str, Any] = {
    "session_id": "s1",
    "start_time": "2026-11-23T10:00:00+00:00",
    "end_time": None,
    "git_commit": None,
    "git_branch": None,
    "environment": {"working_directory": "/work"},
    "username": "pierre",
}


def _write_raw(session_dir: Path, raw: object) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "meta.json").write_text(json.dumps(raw), encoding="utf-8")


def _read_raw(session_dir: Path) -> dict[str, Any]:
    return json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))


def _metadata(**fields: Any) -> SessionMetadata:
    return SessionMetadata.model_validate({**_REQUIRED, **fields})


def _ids(*ids: str) -> Callable[[], Awaitable[set[str]]]:
    async def read() -> set[str]:
        return set(ids)

    return read


@pytest.mark.asyncio
async def test_a_field_a_newer_build_wrote_survives_a_write(tmp_path: Path) -> None:
    _write_raw(
        tmp_path,
        {
            **_REQUIRED,
            "future_field": {"kept": True},
            "loops": [
                {
                    "id": "l1",
                    "interval_seconds": 60,
                    "prompt": "check",
                    "next_fire_at": 1.0,
                    "created_at": 0.0,
                    "cron": "* * * * *",
                }
            ],
        },
    )
    store = SessionDataStore(tmp_path)

    await store.update_metadata(
        lambda current: (
            current.model_copy(update={"pinned_at": "2026-11-23T11:00:00+00:00"})
            if current is not None
            else None
        )
    )

    raw = _read_raw(tmp_path)
    assert raw["future_field"] == {"kept": True}
    assert raw["loops"][0]["cron"] == "* * * * *"
    assert raw["pinned_at"] == "2026-11-23T11:00:00+00:00"


@pytest.mark.asyncio
async def test_a_write_of_a_model_built_without_the_unknown_field_keeps_it(
    tmp_path: Path,
) -> None:
    _write_raw(tmp_path, {**_REQUIRED, "future_field": 1})
    store = SessionDataStore(tmp_path)

    await store.write_metadata(_metadata(title="Rebuilt"), base=None)

    raw = _read_raw(tmp_path)
    assert raw["future_field"] == 1
    assert raw["title"] == "Rebuilt"


def test_an_older_file_reads_with_the_defaults(tmp_path: Path) -> None:
    _write_raw(tmp_path, _REQUIRED)

    metadata = read_session_metadata(tmp_path)

    assert metadata is not None
    assert metadata.title_source == "auto"
    assert "title_source" not in metadata.model_fields_set
    assert metadata.artifacts == []
    assert metadata.pinned_at is None


@pytest.mark.parametrize("field", ["token_usage", "context_usage"])
def test_saved_usage_is_optional_and_invalid_usage_is_dropped_alone(
    tmp_path: Path, field: str
) -> None:
    old = _metadata()
    assert getattr(old, field) is None
    assert field not in old.model_dump()

    _write_raw(
        tmp_path,
        {
            **_REQUIRED,
            "title": "Kept",
            field: {"input_tokens": -1, "output_tokens": 2, "total_tokens": 1},
        },
    )
    metadata = read_session_metadata(tmp_path)
    assert metadata is not None
    assert metadata.title == "Kept"
    assert getattr(metadata, field) is None
    assert field not in metadata.model_fields_set


@pytest.mark.asyncio
async def test_measurement_writes_preserve_nested_future_fields(tmp_path: Path) -> None:
    from mistralai_vibe_local_harness.session_protocol import (
        IdleSessionStatus,
        PublicSession,
        TokenUsage,
    )
    from vibe.app_server._unified_harness_backend_adapter import (
        _build_unified_session_metadata,
    )

    usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    _write_raw(
        tmp_path,
        {
            **_REQUIRED,
            "token_usage": {**usage, "future": {"kept": True}},
            "context_usage": {**usage, "future": [1, 2]},
        },
    )
    store = SessionDataStore(tmp_path)
    await store.update_metadata(
        lambda current: (
            current.model_copy(update={"title": "Changed"})
            if current is not None
            else None
        )
    )
    assert _read_raw(tmp_path)["token_usage"]["future"] == {"kept": True}
    measured = TokenUsage(
        input_tokens=20, output_tokens=4, total_tokens=24, cached_input_tokens=7
    )
    session = PublicSession(
        id="s1",
        status=IdleSessionStatus(),
        created_at=1,
        updated_at=2,
        token_usage=measured,
        context_usage=measured,
    )
    previous = store.read_metadata()
    assert previous is not None
    updated = _build_unified_session_metadata(session, "/work", previous=previous)
    await store.write_metadata(updated, base=previous)
    raw = _read_raw(tmp_path)
    assert raw["token_usage"] == {
        **measured.model_dump(by_alias=False),
        "future": {"kept": True},
    }
    assert raw["context_usage"] == {
        **measured.model_dump(by_alias=False),
        "future": [1, 2],
    }

    absent = session.model_copy(update={"token_usage": None, "context_usage": None})
    kept = _build_unified_session_metadata(absent, "/work", previous=updated)
    assert kept.token_usage == updated.token_usage
    assert kept.context_usage == updated.context_usage
    fork = _build_unified_session_metadata(
        absent.model_copy(update={"id": "fork"}), "/work", previous=updated
    )
    assert fork.token_usage is None
    assert fork.context_usage is None
    measured_fork = _build_unified_session_metadata(
        session.model_copy(update={"id": "fork"}), "/work", previous=updated
    )
    assert measured_fork.token_usage is not None
    assert measured_fork.token_usage.model_dump() == measured.model_dump(by_alias=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["token_usage", "context_usage"])
@pytest.mark.parametrize("had_extra", [False, True])
async def test_stale_usage_writes_replace_atomic_counters_and_keep_concurrent_extras(
    tmp_path: Path, field: str, had_extra: bool
) -> None:
    usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    _write_raw(
        tmp_path,
        {**_REQUIRED, field: {**usage, **({"future": "old"} if had_extra else {})}},
    )
    store = SessionDataStore(tmp_path)
    base = store.read_metadata()
    assert base is not None
    saved = getattr(base, field)
    incoming = base.model_copy(
        update={
            field: saved.model_copy(update={"input_tokens": 20, "total_tokens": 22})
        }
    )
    concurrent = {
        **usage,
        "output_tokens": 4,
        "total_tokens": 14,
        "cached_input_tokens": 7,
        "future": {"new": True},
        "added_later": [1, 2],
    }
    await store.patch_metadata_fields({field: concurrent})

    written = await store.write_metadata(incoming, base=base)

    expected = {
        **concurrent,
        "input_tokens": 20,
        "output_tokens": 2,
        "total_tokens": 22,
        "cached_input_tokens": 0,
    }
    assert _read_raw(tmp_path)[field] == expected
    assert getattr(written, field).model_dump() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["token_usage", "context_usage"])
async def test_stale_usage_writes_apply_intentional_extra_changes(
    tmp_path: Path, field: str
) -> None:
    usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    _write_raw(tmp_path, {**_REQUIRED, field: {**usage, "future": "old"}})
    store = SessionDataStore(tmp_path)
    base = store.read_metadata()
    assert base is not None
    incoming = base.model_copy(
        update={
            field: getattr(base, field).model_copy(
                update={"future": "intentional", "added_here": [3]}
            )
        }
    )
    concurrent = {**usage, "cached_input_tokens": 7, "future": "other", "kept": 1}
    await store.patch_metadata_fields({field: concurrent})

    written = await store.write_metadata(incoming, base=base)

    expected = {
        **concurrent,
        "cached_input_tokens": 0,
        "future": "intentional",
        "added_here": [3],
    }
    assert _read_raw(tmp_path)[field] == expected
    assert getattr(written, field).model_dump() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["token_usage", "context_usage"])
@pytest.mark.parametrize("whole_base_absent", [False, True])
@pytest.mark.parametrize("incoming_extras", [False, True])
async def test_first_usage_write_keeps_concurrently_added_extras(
    tmp_path: Path, field: str, whole_base_absent: bool, incoming_extras: bool
) -> None:
    _write_raw(tmp_path, _REQUIRED)
    store = SessionDataStore(tmp_path)
    base = None if whole_base_absent else store.read_metadata()
    usage = {
        "input_tokens": 20,
        "output_tokens": 2,
        "total_tokens": 22,
        "cached_input_tokens": 0,
    }
    incoming = _metadata(**{
        field: {
            **usage,
            **({"future": "incoming", "added_here": [3]} if incoming_extras else {}),
        }
    })
    concurrent = {
        "input_tokens": 10,
        "output_tokens": 4,
        "total_tokens": 14,
        "cached_input_tokens": 7,
        "future": {"new": True},
        "added_later": [1, 2],
    }
    await store.patch_metadata_fields({field: concurrent})

    written = await store.write_metadata(incoming, base=base)

    expected = {**concurrent, **usage}
    if incoming_extras:
        expected["added_here"] = [3]
        if not whole_base_absent:
            expected["future"] = "incoming"
    assert _read_raw(tmp_path)[field] == expected
    assert getattr(written, field).model_dump() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["token_usage", "context_usage"])
async def test_an_explicit_none_clears_saved_usage(tmp_path: Path, field: str) -> None:
    usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    _write_raw(tmp_path, {**_REQUIRED, field: {**usage, "future": "old"}})
    store = SessionDataStore(tmp_path)
    base = store.read_metadata()
    assert base is not None
    await store.patch_metadata_fields({field: {**usage, "future": "new"}})

    written = await store.write_metadata(
        base.model_copy(update={field: None}), base=base
    )

    assert field not in _read_raw(tmp_path)
    assert getattr(written, field) is None


def test_an_invalid_field_is_dropped_alone(tmp_path: Path) -> None:
    _write_raw(
        tmp_path,
        {
            **_REQUIRED,
            "pinned_at": "2026-11-23T11:00:00+00:00",
            "title_source": "invented",
            "owed_replies": [
                {"to_session_id": "s2", "turn_id": "t1"},
                {"to_session_id": 3},
            ],
        },
    )

    metadata = read_session_metadata(tmp_path)

    assert metadata is not None
    assert metadata.title_source == "auto"
    assert "title_source" not in metadata.model_fields_set
    assert metadata.pinned_at == "2026-11-23T11:00:00+00:00"
    assert [reply.to_session_id for reply in metadata.owed_replies] == ["s2"]


def test_a_file_without_a_required_field_reads_as_absent(tmp_path: Path) -> None:
    _write_raw(
        tmp_path,
        {key: value for key, value in _REQUIRED.items() if key != "session_id"},
    )

    assert read_session_metadata(tmp_path) is None


@pytest.mark.asyncio
async def test_a_broken_file_is_set_aside_before_a_new_one_is_written(
    tmp_path: Path,
) -> None:
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "meta.json").write_text(
        '{"session_id": "s1", "pinned', encoding="utf-8"
    )
    store = SessionDataStore(tmp_path)

    await store.write_metadata(_metadata(title="Fresh"), base=None)

    set_aside = list(tmp_path.glob("meta.json.unreadable-*"))
    assert len(set_aside) == 1
    assert set_aside[0].read_text(encoding="utf-8") == '{"session_id": "s1", "pinned'
    assert _read_raw(tmp_path)["title"] == "Fresh"


@pytest.mark.asyncio
async def test_a_field_patch_leaves_the_rest_of_the_file(tmp_path: Path) -> None:
    _write_raw(tmp_path, {**_REQUIRED, "future_field": 1, "title": "Kept"})
    store = SessionDataStore(tmp_path)

    patched = await store.patch_metadata_fields({"artifacts": []})

    assert patched is True
    raw = _read_raw(tmp_path)
    assert raw["future_field"] == 1
    assert raw["title"] == "Kept"
    assert raw["artifacts"] == []


@pytest.mark.asyncio
async def test_a_field_patch_does_not_create_the_file(tmp_path: Path) -> None:
    store = SessionDataStore(tmp_path / "unsaved")

    patched = await store.patch_metadata_fields({"artifacts": []})

    assert patched is False
    assert not (tmp_path / "unsaved" / "meta.json").exists()


@pytest.mark.asyncio
async def test_concurrent_updates_in_one_process_lose_nothing(tmp_path: Path) -> None:
    _write_raw(tmp_path, {**_REQUIRED, "owed_replies": []})
    store = SessionDataStore(tmp_path)

    def owe(index: int) -> Callable[[SessionMetadata | None], SessionMetadata | None]:
        def transform(current: SessionMetadata | None) -> SessionMetadata | None:
            assert current is not None
            reply = OwedReply(to_session_id=f"s{index}", turn_id="t")
            return current.model_copy(
                update={"owed_replies": [*current.owed_replies, reply]}
            )

        return transform

    await asyncio.gather(*(store.update_metadata(owe(index)) for index in range(20)))

    raw = _read_raw(tmp_path)
    assert sorted(reply["to_session_id"] for reply in raw["owed_replies"]) == sorted(
        f"s{index}" for index in range(20)
    )


_WRITER = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from vibe.app_server._session_data_store import SessionDataStore

    async def main(session_dir: str, name: str, count: int) -> None:
        store = SessionDataStore(Path(session_dir))
        for index in range(count):
            await store.append_tool_call(name, f"call-{index}", {"n": index})
            await store.update_metadata(
                lambda current: current.model_copy(
                    update={"title": f"{name}-{index}"}
                ) if current is not None else None
            )

    asyncio.run(main(sys.argv[1], sys.argv[2], int(sys.argv[3])))
    """
)


def test_two_processes_writing_at_once_lose_nothing(tmp_path: Path) -> None:
    _write_raw(tmp_path, {**_REQUIRED, "future_field": "kept"})
    count = 25

    writers = [
        subprocess.Popen([
            sys.executable,
            "-c",
            _WRITER,
            str(tmp_path),
            name,
            str(count),
        ])
        for name in ("cli", "desktop")
    ]
    for writer in writers:
        assert writer.wait(timeout=120) == 0

    records = SessionDataStore(tmp_path).read_tool_calls()
    assert len(records) == 2 * count
    raw = _read_raw(tmp_path)
    assert raw["future_field"] == "kept"
    assert raw["title"] in {f"cli-{count - 1}", f"desktop-{count - 1}"}


@pytest.mark.asyncio
async def test_tool_call_lines_merge_one_top_level_key_at_a_time(
    tmp_path: Path,
) -> None:
    store = SessionDataStore(tmp_path)

    await store.append_tool_call(
        "s1", "call_1", {"smart_approve": {"verdict": "ask"}, "approval": {"note": "a"}}
    )
    await store.append_tool_call("s1", "call_1", {"approval": {"decision": "approve"}})
    await store.append_tool_call("child", "call_1", {"approval": {"decision": "deny"}})

    records = store.read_tool_calls()
    assert records[("s1", "call_1")].data == {
        "smart_approve": {"verdict": "ask"},
        "approval": {"decision": "approve"},
    }
    assert records[("child", "call_1")].data == {"approval": {"decision": "deny"}}


@pytest.mark.asyncio
async def test_unreadable_and_newer_lines_are_skipped(tmp_path: Path) -> None:
    store = SessionDataStore(tmp_path)
    await store.append_tool_call("s1", "call_1", {"approval": {"decision": "approve"}})
    with (tmp_path / TOOL_CALLS_FILENAME).open("a", encoding="utf-8") as handle:
        handle.write('{"v": 2, "session_id": "s1", "tool_call_id": "call_2", "x": 1}\n')
        handle.write("not json\n")
        handle.write('{"v": 1, "session_id": "s1", "tool_call_id": "call_3"')

    await store.append_tool_call("s1", "call_4", {"approval": {"decision": "deny"}})

    assert set(store.read_tool_calls()) == {("s1", "call_1"), ("s1", "call_4")}


@pytest.mark.asyncio
async def test_one_sessions_records_are_read_without_decoding_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Lines of a session, of its subagent and of another session,
      one of the session's written with other spacing, as another writer may.
    *Do*: Read the session's records alone, counting the lines decoded.
    *Assert*: Its records are read, the spaced line too, and only lines that
      name it are decoded.
    """
    # Prepare
    import vibe.app_server._session_data_store as data_store

    store = SessionDataStore(tmp_path)
    await store.append_tool_call("s1", "call_1", {"plugin_name": "productivity"})
    await store.append_tool_call("child", "call_1", {"plugin_name": "elsewhere"})
    await store.append_tool_call("s2", "call_2", {"approval": {"note": "s1"}})
    with (tmp_path / TOOL_CALLS_FILENAME).open("a", encoding="utf-8") as handle:
        handle.write('{"v": 1, "session_id": "s1", "tool_call_id": "call_3", "x": 1}\n')
    decoded: list[str] = []
    loads = data_store.json.loads

    def counting(text: str) -> Any:
        decoded.append(text)
        return loads(text)

    monkeypatch.setattr(data_store.json, "loads", counting)

    # Do
    records = store.read_tool_calls(session_id="s1")

    # Assert
    assert {key: record.data for key, record in records.items()} == {
        ("s1", "call_1"): {"plugin_name": "productivity"},
        ("s1", "call_3"): {"x": 1},
    }
    # The ``s2`` line names ``"s1"`` as a value: decoded, then dropped.
    assert len(decoded) == 3


@pytest.mark.asyncio
async def test_tool_call_data_cannot_override_the_key(tmp_path: Path) -> None:
    store = SessionDataStore(tmp_path)

    with pytest.raises(ValueError, match="must not set"):
        await store.append_tool_call("s1", "call_1", {"session_id": "other"})


@pytest.mark.asyncio
async def test_a_fork_takes_only_the_roots_records_of_the_tool_calls_it_kept(
    tmp_path: Path,
) -> None:
    source = SessionDataStore(tmp_path / "source")
    fork = SessionDataStore(tmp_path / "fork")
    await source.append_tool_call(
        "source", "kept", {"approval": {"decision": "approve"}}
    )
    await source.append_tool_call(
        "source", "kept", {"smart_approve": {"verdict": "allow"}}
    )
    await source.append_tool_call(
        "source", "rewound", {"approval": {"decision": "deny"}}
    )
    await source.append_tool_call("child", "kept", {"approval": {"decision": "deny"}})

    copied = await source.copy_tool_calls_to(
        fork,
        source_session_id="source",
        target_session_id="fork",
        tool_call_ids=_ids("kept"),
    )

    assert copied == 1
    assert {key: record.data for key, record in fork.read_tool_calls().items()} == {
        ("fork", "kept"): {
            "approval": {"decision": "approve"},
            "smart_approve": {"verdict": "allow"},
        }
    }
    assert len(source.read_tool_calls()) == 3


@pytest.mark.asyncio
async def test_delete_removes_only_the_app_servers_files(tmp_path: Path) -> None:
    store = SessionDataStore(tmp_path)
    await store.write_metadata(_metadata(), base=None)
    await store.append_tool_call("s1", "call_1", {"approval": {"decision": "approve"}})
    await store.append_host_effects([{"id": "shell-1", "type": "effect"}])
    (tmp_path / "meta.json.unreadable-20261123T100000000000Z").write_text("{")
    (tmp_path / "CURRENT").write_text("generation-1")

    removed = await store.delete()

    assert removed is True
    assert await store.delete() is False
    assert sorted(path.name for path in tmp_path.iterdir()) == ["CURRENT"]


@pytest.mark.asyncio
async def test_a_value_this_build_cannot_read_survives_an_unrelated_write(
    tmp_path: Path,
) -> None:
    _write_raw(
        tmp_path,
        {
            **_REQUIRED,
            "runtime": "cloud",
            "title_source": "generated",
            "project": {"kind": "local", "id": "p1", "future": [1]},
            "owed_replies": [{"to_session_id": "s2", "turn_id": "t1", "future": 2}],
        },
    )
    store = SessionDataStore(tmp_path)

    await store.update_metadata(
        lambda current: (
            current.model_copy(update={"pinned_at": "2026-11-23T11:00:00+00:00"})
            if current is not None
            else None
        )
    )

    raw = _read_raw(tmp_path)
    assert raw["runtime"] == "cloud"
    assert raw["title_source"] == "generated"
    assert raw["project"] == {"kind": "local", "id": "p1", "future": [1]}
    assert raw["owed_replies"] == [
        {"to_session_id": "s2", "turn_id": "t1", "future": 2}
    ]
    assert raw["pinned_at"] == "2026-11-23T11:00:00+00:00"


@pytest.mark.asyncio
async def test_a_file_missing_a_required_field_is_set_aside_not_overwritten(
    tmp_path: Path,
) -> None:
    broken = {**_REQUIRED, "environment": "not a mapping", "pinned_at": "kept"}
    _write_raw(tmp_path, broken)
    store = SessionDataStore(tmp_path)

    await store.write_metadata(_metadata(title="Fresh"), base=None)

    [set_aside] = tmp_path.glob("meta.json.unreadable-*")
    assert json.loads(set_aside.read_text(encoding="utf-8")) == broken
    assert _read_raw(tmp_path)["title"] == "Fresh"


@pytest.mark.asyncio
async def test_a_write_from_a_stale_copy_keeps_what_another_writer_changed(
    tmp_path: Path,
) -> None:
    _write_raw(tmp_path, _REQUIRED)
    store = SessionDataStore(tmp_path)
    stale = store.read_metadata()
    assert stale is not None
    await store.update_metadata(
        lambda current: (
            current.model_copy(update={"archived_at": "2026-11-23T12:00:00+00:00"})
            if current is not None
            else None
        )
    )

    written = await store.write_metadata(
        stale.model_copy(update={"bumped_at": "2026-11-23T13:00:00+00:00"}), base=stale
    )

    raw = _read_raw(tmp_path)
    assert raw["archived_at"] == "2026-11-23T12:00:00+00:00"
    assert raw["bumped_at"] == "2026-11-23T13:00:00+00:00"
    assert written.archived_at == "2026-11-23T12:00:00+00:00"


@pytest.mark.asyncio
async def test_a_fork_copies_a_newer_builds_lines_as_written(tmp_path: Path) -> None:
    source = SessionDataStore(tmp_path / "source")
    fork = SessionDataStore(tmp_path / "fork")
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / TOOL_CALLS_FILENAME).write_text(
        '{"v": 2, "session_id": "source", "tool_call_id": "kept", "new": 1}\n',
        encoding="utf-8",
    )

    copied = await source.copy_tool_calls_to(
        fork,
        source_session_id="source",
        target_session_id="fork",
        tool_call_ids=_ids("kept"),
    )

    assert copied == 1
    assert json.loads((tmp_path / "fork" / TOOL_CALLS_FILENAME).read_text()) == {
        "v": 2,
        "session_id": "fork",
        "tool_call_id": "kept",
        "new": 1,
    }


def test_the_tool_call_id_of_a_history_entry_is_the_models_else_the_actions() -> None:
    entries = [
        {"type": "effect", "id": "effect-a1", "toolCallId": "call_model"},
        {"type": "effect", "id": "effect-a2"},
        {"type": "message", "id": "m1", "toolCallId": "ignored"},
    ]

    assert tool_call_ids_of(entries) == {"call_model", "a2"}


@pytest.mark.asyncio
async def test_a_fork_does_not_work_out_its_tool_calls_when_nothing_can_be_copied(
    tmp_path: Path,
) -> None:
    source = SessionDataStore(tmp_path / "source")
    await source.append_tool_call("a-subagent", "call", {"approval": {}})

    async def must_not_run() -> set[str]:
        raise AssertionError("the fork's history was read for nothing")

    copied = await source.copy_tool_calls_to(
        SessionDataStore(tmp_path / "fork"),
        source_session_id="source",
        target_session_id="fork",
        tool_call_ids=must_not_run,
    )

    assert copied == 0


@pytest.mark.asyncio
async def test_a_transform_that_writes_nothing_leaves_a_broken_file_in_place(
    tmp_path: Path,
) -> None:
    broken = {**_REQUIRED, "environment": "not a mapping"}
    _write_raw(tmp_path, broken)

    await SessionDataStore(tmp_path).update_metadata(lambda _current: None)

    assert _read_raw(tmp_path) == broken
    assert list(tmp_path.glob("meta.json.unreadable-*")) == []


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_read_fails_the_write_and_is_not_set_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_raw(tmp_path, _REQUIRED)
    meta = tmp_path / "meta.json"
    read_bytes = Path.read_bytes

    def locked_by_another_program(path: Path) -> bytes:
        if path == meta:
            raise PermissionError(13, "Permission denied", str(path))
        return read_bytes(path)

    # As an antivirus or indexer holding the file does; root ignores file modes.
    monkeypatch.setattr(Path, "read_bytes", locked_by_another_program)

    with pytest.raises(PermissionError):
        await SessionDataStore(tmp_path).write_metadata(_metadata(), base=None)

    monkeypatch.undo()
    assert list(tmp_path.glob("meta.json.unreadable-*")) == []
    assert _read_raw(tmp_path) == _REQUIRED


@pytest.mark.asyncio
async def test_a_field_set_to_its_default_gets_its_key_written(tmp_path: Path) -> None:
    _write_raw(tmp_path, _REQUIRED)
    store = SessionDataStore(tmp_path)

    await store.update_metadata(
        lambda current: (
            current.model_copy(update={"title_source": "auto"})
            if current is not None
            else None
        )
    )

    assert _read_raw(tmp_path)["title_source"] == "auto"


@pytest.mark.asyncio
async def test_an_explicit_change_replaces_a_value_this_build_cannot_read(
    tmp_path: Path,
) -> None:
    _write_raw(tmp_path, {**_REQUIRED, "pinned_at": 12345, "runtime": "cloud"})
    store = SessionDataStore(tmp_path)

    written = await store.update_metadata(
        lambda current: (
            current.model_copy(
                update={"pinned_at": "2026-11-23T11:00:00+00:00", "runtime": "local"}
            )
            if current is not None
            else None
        ),
        derived={"runtime"},
    )

    raw = _read_raw(tmp_path)
    assert raw["pinned_at"] == "2026-11-23T11:00:00+00:00"
    assert raw["runtime"] == "cloud"
    assert written is not None
    assert written.pinned_at == "2026-11-23T11:00:00+00:00"
    assert written.runtime is None


@pytest.mark.asyncio
async def test_a_stale_copy_of_an_old_file_does_not_undo_another_writers_pin(
    tmp_path: Path,
) -> None:
    _write_raw(tmp_path, _REQUIRED)
    store = SessionDataStore(tmp_path)
    stale = store.read_metadata()
    assert stale is not None
    await store.update_metadata(
        lambda current: (
            current.model_copy(update={"pinned_at": "2026-11-23T11:00:00+00:00"})
            if current is not None
            else None
        )
    )

    await store.write_metadata(
        stale.model_copy(
            update={"pinned_at": None, "bumped_at": "2026-11-23T13:00:00+00:00"}
        ),
        base=stale,
    )

    raw = _read_raw(tmp_path)
    assert raw["pinned_at"] == "2026-11-23T11:00:00+00:00"
    assert raw["bumped_at"] == "2026-11-23T13:00:00+00:00"


@pytest.mark.asyncio
async def test_writes_keep_no_lock_file_in_session_folders_and_bound_pool(
    tmp_path: Path,
) -> None:
    unified_root = tmp_path / "unified"
    for index in range(40):
        session_dir = unified_root / f"session-{index}"
        store = SessionDataStore(session_dir)
        await store.write_metadata(_metadata(session_id=f"session-{index}"), base=None)
        assert [path.name for path in session_dir.iterdir()] == ["meta.json"]

    lock_files = [path for path in unified_root.iterdir() if path.is_file()]
    assert 1 <= len(lock_files) <= 16
    assert all(
        path.name.startswith(".vibe-meta-") and path.name.endswith(".lock")
        for path in lock_files
    )


@pytest.mark.asyncio
async def test_host_effects_read_back_in_order_each_as_last_written(
    tmp_path: Path,
) -> None:
    store = SessionDataStore(tmp_path)
    await store.append_host_effects([{"id": "shell-1", "title": "first"}])
    await store.append_host_effects([
        {"id": "worktree-1", "title": "worktree"},
        {"id": "shell-1", "title": "first again"},
    ])
    with (tmp_path / HOST_EFFECTS_FILENAME).open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
        handle.write(json.dumps({"v": 2, "entry": {"id": "from-a-newer-build"}}) + "\n")
        handle.write(json.dumps({"v": 1, "entry": {"title": "no id"}}) + "\n")

    rows = store.read_host_effects()

    assert rows == [
        {"id": "shell-1", "title": "first again"},
        {"id": "worktree-1", "title": "worktree"},
    ]
    assert (tmp_path / HOST_EFFECTS_FILENAME).stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_keeping_host_effects_keeps_the_lines_this_build_cannot_read(
    tmp_path: Path,
) -> None:
    store = SessionDataStore(tmp_path)
    await store.append_host_effects([{"id": "shell-1"}, {"id": "shell-2"}])
    newer = {"v": 2, "entry": {"id": "from-a-newer-build", "shape": "unknown"}}
    with (tmp_path / HOST_EFFECTS_FILENAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(newer) + "\n")

    await store.keep_host_effects(lambda entry: entry.get("id") != "shell-1")
    lines = (tmp_path / HOST_EFFECTS_FILENAME).read_text(encoding="utf-8")
    await store.keep_host_effects(lambda entry: False)

    assert [json.loads(line) for line in lines.splitlines()] == [
        {"v": 1, "entry": {"id": "shell-2"}},
        {"v": 2, "entry": {"id": "from-a-newer-build", "shape": "unknown"}},
    ]
    assert not (tmp_path / HOST_EFFECTS_FILENAME).exists()


@pytest.mark.asyncio
async def test_a_fork_copies_the_host_effects_it_keeps_as_written(
    tmp_path: Path,
) -> None:
    # Prepare
    source = SessionDataStore(tmp_path / "source")
    fork = SessionDataStore(tmp_path / "fork")
    (tmp_path / "fork").mkdir()
    await source.append_host_effects([{"id": "shell-1"}, {"id": "shell-2"}])
    newer = {"v": 2, "entry": {"id": "from-a-newer-build", "shape": "unknown"}}
    with (tmp_path / "source" / HOST_EFFECTS_FILENAME).open(
        "a", encoding="utf-8"
    ) as handle:
        handle.write(json.dumps(newer) + "\n")

    async def keep() -> Callable[[Mapping[str, JsonValue]], bool]:
        return lambda entry: entry.get("id") != "shell-2"

    # Do
    await source.copy_host_effects_to(fork, keep=keep)

    # Assert
    lines = (tmp_path / "fork" / HOST_EFFECTS_FILENAME).read_text(encoding="utf-8")
    assert [json.loads(line) for line in lines.splitlines()] == [
        {"v": 1, "entry": {"id": "shell-1"}},
        newer,
    ]
    assert (tmp_path / "fork" / HOST_EFFECTS_FILENAME).stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_a_fork_of_a_session_without_host_effects_writes_none(
    tmp_path: Path,
) -> None:
    # Prepare
    asked: list[bool] = []

    async def keep() -> Callable[[Mapping[str, JsonValue]], bool]:
        asked.append(True)
        return lambda _: True

    # Do
    await SessionDataStore(tmp_path / "source").copy_host_effects_to(
        SessionDataStore(tmp_path / "fork"), keep=keep
    )

    # Assert
    assert not asked
    assert not (tmp_path / "fork" / HOST_EFFECTS_FILENAME).exists()
