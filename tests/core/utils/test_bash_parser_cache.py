from __future__ import annotations

from vibe.core.utils.bash_parser import parse_bash


def test_a_small_command_is_parsed_once() -> None:
    source = b"echo a > f"

    assert parse_bash(source) is parse_bash(source)


def test_a_large_command_is_not_kept_after_its_check() -> None:
    """*Prepare*: A generated command over 16 KiB.
    *Do*: Parse it twice.
    *Assert*: Each parse is a new tree: the process-wide cache keeps only small
        commands, so long ones cannot pile up in memory.
    """
    source = b"; ".join(b"echo a%d b%d > f%d" % (i, i, i) for i in range(2000))
    assert len(source) > 16 * 1024

    first = parse_bash(source)
    second = parse_bash(source)

    assert first is not second
    assert first.root_node.child_count == second.root_node.child_count
