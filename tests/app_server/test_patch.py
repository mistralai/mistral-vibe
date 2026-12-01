from __future__ import annotations

import json
from typing import Any, Literal

from jsonpatch import DiffBuilder, JsonPatch, JsonPatchConflict, make_patch
from jsonpointer import JsonPointerException
from pydantic import JsonValue
import pytest

from vibe.app_server import _patch
from vibe.app_server._patch import apply_json_patch, make_json_patch
from vibe.app_server.models import JsonPatchOperation


def test_standard_operations_apply_sequentially_without_mutating_input() -> None:
    original = {"items": ["first"], "status": "pending"}

    patched = apply_json_patch(
        original,
        [
            JsonPatchOperation(op="add", path="/items/-", value="second"),
            JsonPatchOperation(op="replace", path="/status", value="completed"),
            JsonPatchOperation(op="remove", path="/items/0"),
        ],
    )

    assert patched == {"items": ["second"], "status": "completed"}
    assert original == {"items": ["first"], "status": "pending"}


@pytest.mark.parametrize("operation", ["replace", "remove"])
def test_standard_operations_reject_missing_paths(
    operation: Literal["replace", "remove"],
) -> None:
    with pytest.raises(JsonPatchConflict):
        apply_json_patch(
            {"present": True},
            [JsonPatchOperation(op=operation, path="/missing", value=None)],
        )


def test_standard_operations_reject_invalid_json_pointers() -> None:
    with pytest.raises(JsonPointerException):
        apply_json_patch(
            {"value": "before"},
            [JsonPatchOperation(op="replace", path="value", value="after")],
        )


def test_append_updates_an_existing_string_after_prior_operations() -> None:
    patched = apply_json_patch(
        {"message": "ignored"},
        [
            JsonPatchOperation(op="replace", path="/message", value="hell"),
            JsonPatchOperation(op="append", path="/message", value="o"),
        ],
    )

    assert patched == {"message": "hello"}


def test_append_supports_escaped_json_pointer_paths() -> None:
    patched = apply_json_patch(
        {"a/b": {"~text": "before"}},
        [JsonPatchOperation(op="append", path="/a~1b/~0text", value=" after")],
    )

    assert patched == {"a/b": {"~text": "before after"}}


def test_append_rejects_a_missing_path() -> None:
    with pytest.raises(JsonPointerException):
        apply_json_patch(
            {}, [JsonPatchOperation(op="append", path="/missing", value="text")]
        )


@pytest.mark.parametrize(
    ("document", "value"), [({"target": 1}, "text"), ({"target": "text"}, 1)]
)
def test_append_requires_string_target_and_value(
    document: JsonValue, value: JsonValue
) -> None:
    with pytest.raises(ValueError, match="Append patches require string values"):
        apply_json_patch(
            document, [JsonPatchOperation(op="append", path="/target", value=value)]
        )


def test_make_json_patch_expands_a_relocated_field_into_remove_then_add() -> None:
    source: JsonValue = {"detail": {"input": {"filePath": "/a/b/c"}, "other": 1}}
    target: JsonValue = {"detail": {"input": {}, "filePath": "/a/b/c", "other": 1}}

    operations = make_json_patch(source, target)

    assert operations == [
        JsonPatchOperation(op="remove", path="/detail/input/filePath"),
        JsonPatchOperation(op="add", path="/detail/filePath", value="/a/b/c"),
    ]
    assert apply_json_patch(source, operations) == target


def test_make_json_patch_expands_a_relocated_list_element_into_remove_then_add() -> (
    None
):
    source: JsonValue = {"items": ["a", "b", "c"]}
    target: JsonValue = {"items": ["c", "a", "b"]}

    operations = make_json_patch(source, target)

    assert operations == [
        JsonPatchOperation(op="remove", path="/items/2"),
        JsonPatchOperation(op="add", path="/items/0", value="c"),
    ]
    assert apply_json_patch(source, operations) == target


def test_make_json_patch_sends_a_whole_key_as_one_replace() -> None:
    source: dict[str, JsonValue] = {"loops": [{"id": "a"}, {"id": "b"}], "title": "x"}
    target: dict[str, JsonValue] = {"loops": [{"id": "b"}], "title": "y"}

    operations = make_json_patch(source, target, whole_keys=("loops",))

    assert operations == [
        JsonPatchOperation(op="replace", path="/title", value="y"),
        JsonPatchOperation(op="replace", path="/loops", value=[{"id": "b"}]),
    ]
    assert apply_json_patch(source, operations) == target


def test_make_json_patch_leaves_an_unchanged_whole_key_out() -> None:
    source: dict[str, JsonValue] = {"loops": [{"id": "a"}], "title": "x"}
    target: dict[str, JsonValue] = {"loops": [{"id": "a"}], "title": "y"}

    operations = make_json_patch(source, target, whole_keys=("loops",))

    assert operations == [JsonPatchOperation(op="replace", path="/title", value="y")]


def test_make_json_patch_adds_or_removes_a_whole_key() -> None:
    added = make_json_patch({}, {"loops": []}, whole_keys=("loops",))
    removed = make_json_patch({"loops": []}, {}, whole_keys=("loops",))

    assert added == [JsonPatchOperation(op="add", path="/loops", value=[])]
    assert removed == [JsonPatchOperation(op="remove", path="/loops")]


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ({"v": 1}, {"v": 1.0}),
        ({"v": True}, {"v": 1}),
        ({"v": 0.0}, {"v": -0.0}),
        ({"v": None}, {"v": 0}),
        ({"v": 1}, {"v": "1"}),
        ({"v": "same"}, {"v": "same"}),
        ({"v": {"a": 1}}, {"v": [1]}),
        ({"v": [1, True, None]}, {"v": [1.0, 1, None]}),
        ({"v": {"text": "x" * 100, "n": 1}}, {"v": {"text": "x" * 100, "n": 2}}),
    ],
)
def test_make_json_patch_matches_jsonpatch_on_json_type_changes(
    source: dict[str, JsonValue], target: dict[str, JsonValue]
) -> None:
    expected = [
        JsonPatchOperation.model_validate(raw)
        for raw in make_patch(source, target).patch
    ]

    assert make_json_patch(source, target) == expected


def test_make_json_patch_does_not_serialize_streamed_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serialized: list[object] = []
    dumps = json.dumps

    def recording_dumps(value: object, **kwargs: Any) -> str:
        serialized.append(value)
        return dumps(value, **kwargs)

    monkeypatch.setattr(json, "dumps", recording_dumps)
    monkeypatch.setattr(JsonPatch, "json_dumper", staticmethod(recording_dumps))
    streamed = "x" * 10_000
    source: dict[str, JsonValue] = {"state": {"output": streamed}, "status": "running"}
    target: dict[str, JsonValue] = {
        "state": {"output": streamed + " more"},
        "status": "done",
    }

    operations = make_json_patch(source, target, append_paths={"/state/output"})

    assert sorted(operations, key=lambda operation: operation.path) == [
        JsonPatchOperation(op="append", path="/state/output", value=" more"),
        JsonPatchOperation(op="replace", path="/status", value="done"),
    ]
    assert not any(streamed in dumps(value) for value in serialized)


def test_make_json_patch_gives_jsonpatch_serialized_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init = DiffBuilder.__init__

    def checking_init(self: DiffBuilder, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        dumps = self.dumps

        def checked(value: object) -> str:
            serialized = dumps(value)
            assert isinstance(serialized, str)
            return serialized

        self.dumps = checked

    monkeypatch.setattr(DiffBuilder, "__init__", checking_init)
    source: dict[str, JsonValue] = {"content": [{"text": "a"}], "n": 1}
    target: dict[str, JsonValue] = {"content": [{"text": "ab"}], "n": 2}

    operations = make_json_patch(source, target, append_paths={"/content/0/text"})

    assert apply_json_patch(source, operations) == target


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ({"content": [{"text": "a"}]}, {"content": [{"text": "x"}, {"text": "ab"}]}),
        ({"content": [{"text": "a"}, {"text": "b"}]}, {"content": [{"text": "ab"}]}),
        ({"content": [{"text": "a"}]}, {"content": [{"text": {"nested": "a"}}]}),
        ({"content": [{"text": "a"}]}, {"content": []}),
        ({"content": [{"text": "a"}]}, {"content": {"0": {"text": "ab"}}}),
        ({"content": [{"text": "ab"}]}, {"content": [{"text": "a"}]}),
        ({"content": [{"text": "a"}], "other": "b"}, {"content": [{"text": "ab"}]}),
        ({}, {"content": [{"text": "a"}]}),
    ],
)
def test_make_json_patch_turns_source_into_target_around_an_append_path(
    source: dict[str, JsonValue], target: dict[str, JsonValue]
) -> None:
    operations = make_json_patch(source, target, append_paths={"/content/0/text"})

    assert apply_json_patch(source, operations) == target


def test_make_json_patch_falls_back_when_an_operation_reads_a_stripped_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def copying_make_patch(source: dict[str, Any], target: dict[str, Any]) -> JsonPatch:
        if source["content"][0]["text"] == "" and target.get("note") == "":
            return JsonPatch([
                {"op": "copy", "from": "/content/0/text", "path": "/note"}
            ])
        return make_patch(source, target)

    monkeypatch.setattr(_patch, "make_patch", copying_make_patch)
    source: dict[str, JsonValue] = {"content": [{"text": "abc"}]}
    target: dict[str, JsonValue] = {"content": [{"text": "abcd"}], "note": ""}

    operations = make_json_patch(source, target, append_paths={"/content/0/text"})

    assert apply_json_patch(source, operations) == target
