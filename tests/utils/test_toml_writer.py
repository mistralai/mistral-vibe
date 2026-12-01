from __future__ import annotations

import datetime
import io
import math
import tomllib
from typing import Any

import pytest
import tomli_w

from vibe.utils.toml_writer import dump_toml, toml_key_value


def _dumps(data: dict[str, Any]) -> str:
    buffer = io.BytesIO()
    dump_toml(data, buffer)
    return buffer.getvalue().decode()


def test_a_list_of_short_tables_is_written_as_blocks() -> None:
    written = _dumps({
        "active_model": "mistral-medium-3.5",
        "models": [
            {"thinking": "high", "alias": "glm-5-3"},
            {"thinking": "off", "alias": "mistral-medium-3.5"},
        ],
    })

    assert written == (
        'active_model = "mistral-medium-3.5"\n'
        "\n"
        "[[models]]\n"
        'thinking = "high"\n'
        'alias = "glm-5-3"\n'
        "\n"
        "[[models]]\n"
        'thinking = "off"\n'
        'alias = "mistral-medium-3.5"\n'
    )


def test_files_without_a_list_of_tables_keep_their_layout() -> None:
    data = {
        "active_model": "mistral-medium-3.5",
        "enabled": True,
        "empty": [],
        "trusted": ["/Users/a/project", "/Users/a/other"],
        "tools": {"bash": {"allowlist": ["ls", "cat"], "timeout": 30}},
        "nested": [[1, 2], ["x"]],
    }

    assert _dumps(data) == tomli_w.dumps(data)


@pytest.mark.parametrize(
    "data",
    [
        {"empty_list": [], "empty_table": {}},
        {"m": [{"a": 1, "levels": [{"b": 2}], "headers": {"X-A": "1"}}]},
        {
            "lists": [[1, 2], ["x"]],
            "mixed": [1, "x"],
            "tables_and_values": [{"k": 1}, 2],
        },
        {"a.b": 1, "c d": {"é": "ü"}},
        {"s": 'l1\nl2\t"q"\\\x00\x1f'},
        {"f": 1.0, "big": 2**64, "inf": math.inf},
        {"at": datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)},
        {"day": datetime.date(2026, 1, 2)},
    ],
)
def test_the_written_text_reads_back_to_the_same_data(data: dict[str, Any]) -> None:
    assert tomllib.loads(_dumps(data)) == data


def test_nan_reads_back_as_nan() -> None:
    assert math.isnan(tomllib.loads(_dumps({"n": math.nan}))["n"])


def test_a_tuple_is_written_as_a_list() -> None:
    assert tomllib.loads(_dumps({"t": (1, 2)})) == {"t": [1, 2]}


@pytest.mark.parametrize("value", [None, [1, None], object()])
def test_a_value_toml_cannot_hold_raises_type_error_and_writes_nothing(
    value: object,
) -> None:
    buffer = io.BytesIO()

    with pytest.raises(TypeError):
        dump_toml({"a": value}, buffer)

    assert buffer.getvalue() == b""


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("timeout", 45, "timeout = 45"),
        ("strict", True, "strict = true"),
        ("name", 'say "done"', 'name = "say \\"done\\""'),
        ("command", "a\tb", 'command = "a\\tb"'),
        ("command", "X=2\necho $X\n", 'command = """\nX=2\necho $X\n"""'),
        ("command", 'a\nb"', 'command = """\na\nb""""'),
        ("command", "\nstarts with a break", 'command = """\n\nstarts with a break"""'),
        ("my key", "v", '"my key" = "v"'),
    ],
)
def test_toml_key_value_writes_one_key(key: str, value: Any, expected: str) -> None:
    assert toml_key_value(key, value) == expected


@pytest.mark.parametrize(
    "value", ['quotes """ and\ttab\nand \\ backslash', "a\nb", "é\nü"]
)
def test_toml_key_value_reads_back_to_the_same_value(value: str) -> None:
    assert tomllib.loads(toml_key_value("k", value)) == {"k": value}


def test_toml_key_value_raises_type_error_for_none() -> None:
    with pytest.raises(TypeError):
        toml_key_value("k", None)
