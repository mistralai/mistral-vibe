from __future__ import annotations

from collections.abc import Collection
from copy import deepcopy
from typing import Any, cast

from jsonpatch import apply_patch, make_patch
from jsonpointer import JsonPointer, resolve_pointer
from pydantic import JsonValue

from vibe.app_server.models import JsonPatchOperation


def apply_json_patch(
    value: JsonValue, operations: list[JsonPatchOperation]
) -> JsonValue:
    document: JsonValue = deepcopy(value)
    for operation in operations:
        document = cast(
            JsonValue,
            apply_patch(
                document, [_standard_operation(document, operation)], in_place=True
            ),
        )
    return document


def _model_operations(
    source: dict[str, Any], raw_operation: dict[str, JsonValue]
) -> list[JsonPatchOperation]:
    """Validate a raw ``jsonpatch`` operation, expanding unsupported ops.

    ``jsonpatch``'s diff builder can emit ``move`` and ``copy`` operations, which
    carry a ``from`` pointer and are not part of the wire ``JsonPatchOperation``
    op set. Expand them into the modeled ``add``/``remove`` equivalents before
    validation so a relocated value never crashes the event stream.
    """
    match raw_operation.get("op"):
        case "move":
            from_path = str(raw_operation["from"])
            value = cast(JsonValue, resolve_pointer(source, from_path))
            return [
                JsonPatchOperation(op="remove", path=from_path),
                JsonPatchOperation(
                    op="add", path=str(raw_operation["path"]), value=value
                ),
            ]
        case "copy":
            value = cast(JsonValue, resolve_pointer(source, str(raw_operation["from"])))
            return [
                JsonPatchOperation(
                    op="add", path=str(raw_operation["path"]), value=value
                )
            ]
    return [JsonPatchOperation.model_validate(raw_operation)]


def make_json_patch(
    source: dict[str, Any],
    target: dict[str, Any],
    *,
    append_paths: Collection[str] = (),
    whole_keys: Collection[str] = (),
) -> list[JsonPatchOperation]:
    """The ops that turn `source` into `target`.

    A changed top-level key in `whole_keys` travels as one `replace` of its
    whole value, never as per-item ops, for clients that follow it as a list.
    """
    whole = [key for key in whole_keys if source.get(key) != target.get(key)]
    operations = _diff(
        {key: value for key, value in source.items() if key not in whole_keys},
        {key: value for key, value in target.items() if key not in whole_keys},
        append_paths,
    )
    for key in whole:
        if key not in target:
            operations.append(JsonPatchOperation(op="remove", path=f"/{key}"))
        elif key not in source:
            operations.append(
                JsonPatchOperation(op="add", path=f"/{key}", value=target[key])
            )
        else:
            operations.append(
                JsonPatchOperation(op="replace", path=f"/{key}", value=target[key])
            )
    return operations


def _diff(
    source: dict[str, Any], target: dict[str, Any], append_paths: Collection[str]
) -> list[JsonPatchOperation]:
    # Grown text leaves leave the jsonpatch diff, which would serialize them
    # whole, and travel as appends of what was added.
    appends: list[JsonPatchOperation] = []
    stripped: list[str] = []
    bare_source, bare_target = source, target
    for path in append_paths:
        parts = JsonPointer(path).parts
        before = _leaf(source, parts)
        after = _leaf(target, parts)
        if not (
            isinstance(before, str)
            and isinstance(after, str)
            and after.startswith(before)
        ):
            continue
        bare_source = _without_leaf(bare_source, parts)
        bare_target = _without_leaf(bare_target, parts)
        stripped.append(path)
        if after != before:
            appends.append(
                JsonPatchOperation(op="append", path=path, value=after[len(before) :])
            )
    if not stripped:
        return _full_diff(source, target, append_paths)
    raw_operations = make_patch(bare_source, bare_target).patch
    if any(
        _moves(str(pointer), path)
        for raw_operation in raw_operations
        for pointer in (raw_operation["path"], raw_operation.get("from"))
        if pointer is not None
        for path in stripped
    ):
        return _full_diff(source, target, append_paths)
    operations = [
        operation
        for raw_operation in raw_operations
        for operation in _model_operations(source, raw_operation)
    ]
    return [*operations, *appends]


def _leaf(document: Any, parts: list[str]) -> Any:
    # jsonpointer formats the whole document into the error for a missing path.
    for part in parts:
        if isinstance(document, dict):
            document = cast(dict[str, Any], document).get(part)
        elif isinstance(document, list) and part.isdigit():
            items = cast(list[Any], document)
            document = items[int(part)] if int(part) < len(items) else None
        else:
            return None
    return document


def _without_leaf(document: Any, parts: list[str]) -> Any:
    if not parts:
        return ""
    head, *rest = parts
    if isinstance(document, list):
        items = list(cast(list[Any], document))
        index = int(head)
        items[index] = _without_leaf(items[index], rest)
        return items
    members = dict(cast(dict[str, Any], document))
    members[head] = _without_leaf(members[head], rest)
    return members


def _moves(pointer: str, leaf: str) -> bool:
    if leaf == pointer or leaf.startswith(f"{pointer}/"):
        return True
    parent, _, index = pointer.rpartition("/")
    if not (index.isdigit() or index == "-"):
        return False
    leaf_index = leaf.removeprefix(f"{parent}/").partition("/")[0]
    return leaf.startswith(f"{parent}/") and leaf_index.isdigit()


def _full_diff(
    source: dict[str, Any], target: dict[str, Any], append_paths: Collection[str]
) -> list[JsonPatchOperation]:
    operations: list[JsonPatchOperation] = []
    for raw_operation in make_patch(source, target).patch:
        modeled = _model_operations(source, raw_operation)
        if not (
            len(modeled) == 1
            and modeled[0].op == "replace"
            and modeled[0].path in append_paths
        ):
            operations.extend(modeled)
            continue
        previous = resolve_pointer(source, modeled[0].path)
        current = modeled[0].value
        if not (
            isinstance(previous, str)
            and isinstance(current, str)
            and current.startswith(previous)
        ):
            operations.extend(modeled)
            continue
        operations.append(
            JsonPatchOperation(
                op="append", path=modeled[0].path, value=current[len(previous) :]
            )
        )
    return operations


def _standard_operation(
    document: JsonValue, operation: JsonPatchOperation
) -> dict[str, JsonValue]:
    match operation.op:
        case "append":
            current = resolve_pointer(document, operation.path)
            if not isinstance(current, str) or not isinstance(operation.value, str):
                raise ValueError("Append patches require string values")
            return {
                "op": "replace",
                "path": operation.path,
                "value": current + operation.value,
            }
        case "remove":
            return {"op": operation.op, "path": operation.path}
        case "add" | "replace" | "test":
            return {
                "op": operation.op,
                "path": operation.path,
                "value": operation.value,
            }
