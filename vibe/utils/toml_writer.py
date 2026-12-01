"""The one writer for the TOML files Vibe saves."""

from __future__ import annotations

from collections.abc import Mapping
from typing import IO, Any


def dump_toml(data: Mapping[str, Any], file: IO[bytes]) -> None:
    """Write ``data`` to a binary file as UTF-8 TOML.

    A non-empty list of tables is always written as ``[[name]]`` blocks, never
    as one ``name = [ {...} ]`` key. The docs tell users to add entries such as
    models as ``[[models]]`` blocks, and TOML cannot hold both forms of one
    key: a block added after the key makes the file unreadable, and a block
    added above it captures the key as one of its own fields. An empty list
    is still written ``name = []``: nothing tells it apart from a list of
    plain values.

    Raises ``TypeError`` for a value TOML cannot hold, such as ``None``,
    before anything is written.
    """
    # Imported here, not at module level: the modules that call this are
    # imported at app-server startup, and tomlkit is only needed to write.
    import tomlkit
    from tomlkit.items import AoT, Array

    def one_value_per_line(item: object, depth: int) -> None:
        # Every array one value per line, each nesting level indented, as the
        # files have always been written.
        if isinstance(item, Array):
            item.trivia.indent = "    " * depth
            item.multiline(bool(item))
            for value in item:
                one_value_per_line(value, depth + 1)
        elif isinstance(item, AoT):
            for table in item:
                one_value_per_line(table, depth)
        elif isinstance(item, Mapping):
            for value in item.values():
                one_value_per_line(value, depth)

    document = tomlkit.document()
    document.update(data)
    one_value_per_line(document, 0)
    file.write(tomlkit.dumps(document).encode())


def toml_key_value(key: str, value: Any) -> str:
    """``key = value`` for one plain value, without a trailing line break.

    A string holding a line break is written as a multi-line string whose
    text starts on the line after the opening quotes, so it stays readable in
    the file; the result then spans several lines.

    Raises ``TypeError`` for a value TOML cannot hold, such as ``None``.
    """
    import tomlkit
    from tomlkit.items import String, StringType, Trivia

    item: Any = value
    if isinstance(value, str) and "\n" in value:
        body = tomlkit.string(value, multiline=True).as_string()[3:-3]
        # tomlkit starts the text on the line of the opening quotes, unless
        # the text itself starts with a line break.
        if not body.startswith("\n"):
            body = "\n" + body
        item = String(StringType.MLB, value, body, Trivia())
    document = tomlkit.document()
    document[key] = item
    return tomlkit.dumps(document).rstrip("\n")
