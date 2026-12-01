from __future__ import annotations

from pathlib import Path

import pytest

from vibe.core.hooks.config import load_hooks_file
from vibe.core.hooks.edit import (
    ABSENT_VERSION,
    HookEditError,
    HookVersionConflict,
    delete_hook,
    lock_path,
    read_hook_file,
    save_hook,
)

COMMENTED = """\
# Team hooks: keep this header.

[[hooks]]
name = "lint"  # runs eslint
type = "post_agent"
command = "eslint ."

# The guard below blocks rm -rf.
[[hooks]]
name = "guard"
type = "pre_tool"
match = "bash"
strict = true
command = "./guard.sh"
"""


def _version(path: Path) -> str:
    return read_hook_file(path).version


def test_reads_an_absent_file_as_empty_and_editable(tmp_path: Path) -> None:
    content = read_hook_file(tmp_path / "hooks.toml")

    assert (content.exists, content.version, content.hooks, content.problem) == (
        False,
        ABSENT_VERSION,
        (),
        None,
    )


def test_creates_the_file_and_its_folder_on_first_save(tmp_path: Path) -> None:
    path = tmp_path / ".vibe" / "hooks.toml"

    save_hook(
        path,
        {"name": "lint", "type": "post_agent", "command": "make lint"},
        expected_version=ABSENT_VERSION,
        original_name=None,
    )

    assert path.read_text() == (
        '[[hooks]]\nname = "lint"\ntype = "post_agent"\ncommand = "make lint"\n'
    )
    assert [h.name for h in load_hooks_file(path).hooks] == ["lint"]


def test_adding_keeps_every_other_line_and_comment(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(COMMENTED)

    save_hook(
        path,
        {"name": "notify", "type": "notification", "command": "say done"},
        expected_version=_version(path),
        original_name=None,
    )

    text = path.read_text()
    assert text.startswith(COMMENTED)
    assert text.endswith(
        '\n\n[[hooks]]\nname = "notify"\ntype = "notification"\ncommand = "say done"\n'
    )
    assert [h.name for h in load_hooks_file(path, strict=True).hooks] == [
        "lint",
        "guard",
        "notify",
    ]


def test_a_hooks_block_added_by_hand_after_a_save_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    save_hook(
        path,
        {"name": "lint", "type": "post_agent", "command": "make lint"},
        expected_version=ABSENT_VERSION,
        original_name=None,
    )

    with path.open("a") as file:
        file.write(
            '\n[[hooks]]\nname = "notify"\ntype = "notification"\ncommand = "say done"\n'
        )

    assert [h.name for h in load_hooks_file(path, strict=True).hooks] == [
        "lint",
        "notify",
    ]
    assert read_hook_file(path).problem is None


def test_editing_rewrites_only_that_entry(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(COMMENTED)

    save_hook(
        path,
        {"name": "eslint", "type": "post_agent", "command": "eslint --fix ."},
        expected_version=_version(path),
        original_name="lint",
    )

    assert path.read_text() == COMMENTED.replace(
        'name = "lint"  # runs eslint\ntype = "post_agent"\ncommand = "eslint ."\n',
        'name = "eslint"  # runs eslint\ntype = "post_agent"\ncommand = "eslint --fix ."\n',
    )


def test_deleting_keeps_the_comment_above_the_next_entry(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(COMMENTED)

    delete_hook(path, "lint", expected_version=_version(path))

    assert path.read_text() == COMMENTED.replace(
        '[[hooks]]\nname = "lint"  # runs eslint\ntype = "post_agent"\ncommand = "eslint ."\n\n',
        "",
    )


def test_deleting_an_entry_takes_the_comment_above_it(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(COMMENTED)

    delete_hook(path, "guard", expected_version=_version(path))

    assert path.read_text() == (
        "# Team hooks: keep this header.\n\n[[hooks]]\n"
        'name = "lint"  # runs eslint\ntype = "post_agent"\ncommand = "eslint ."\n'
    )


def test_keeps_windows_line_endings(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_bytes(COMMENTED.replace("\n", "\r\n").encode())

    delete_hook(path, "guard", expected_version=_version(path))

    assert b"\n" not in path.read_bytes().replace(b"\r\n", b"")


def test_refuses_a_file_changed_since_it_was_read(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(COMMENTED)
    version = _version(path)
    path.write_text(COMMENTED + "\n# edited elsewhere\n")

    with pytest.raises(HookVersionConflict):
        delete_hook(path, "lint", expected_version=version)
    assert path.read_text().endswith("# edited elsewhere\n")


def test_refuses_a_duplicate_name(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(COMMENTED)

    with pytest.raises(HookEditError, match="already exists"):
        save_hook(
            path,
            {"name": "guard", "type": "post_agent", "command": "x"},
            expected_version=_version(path),
            original_name="lint",
        )


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"name": "", "type": "post_agent", "command": "x"}, "name"),
        ({"name": "a", "type": "post_agent", "command": " "}, "command"),
        ({"name": "a", "type": "nope", "command": "x"}, "type"),
        ({"name": "a", "type": "post_agent", "command": "x", "timeout": 0}, "timeout"),
        (
            {"name": "a", "type": "notification", "command": "x", "strict": True},
            "strict",
        ),
    ],
)
def test_refuses_an_entry_the_loader_would_drop(
    tmp_path: Path, entry: dict[str, object], message: str
) -> None:
    path = tmp_path / "hooks.toml"

    with pytest.raises(HookEditError, match=message):
        save_hook(path, entry, expected_version=ABSENT_VERSION, original_name=None)
    assert not path.exists()


@pytest.mark.parametrize(
    "text",
    [
        'hooks = [{name = "a", type = "post_agent", command = "x"}]\n',
        '[[hooks]]\nname = "a"\ntype = "post_agent"\ncommand = "x"\n[hooks.extra]\nk = 1\n',
    ],
)
def test_refuses_to_edit_a_file_it_cannot_split_by_entry(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(text)

    content = read_hook_file(path)
    with pytest.raises(HookEditError, match="cannot edit safely"):
        delete_hook(path, "a", expected_version=content.version)
    assert content.problem is not None
    assert path.read_text() == text


def test_reports_invalid_toml_without_touching_it(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text("[[hooks]\n")

    content = read_hook_file(path)

    assert content.problem is not None and "not valid TOML" in content.problem
    with pytest.raises(HookEditError):
        save_hook(
            path,
            {"name": "a", "type": "post_agent", "command": "x"},
            expected_version=content.version,
            original_name=None,
        )
    assert path.read_text() == "[[hooks]\n"


def test_lists_timeouts_as_written(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(
        '[[hooks]]\nname = "a"\ntype = "post_agent"\ncommand = "x"\n\n'
        '[[hooks]]\nname = "b"\ntype = "post_agent"\ncommand = "y"\ntimeout = 5.0\n'
    )

    assert [h.timeout for h in read_hook_file(path).hooks] == [None, 5.0]


TRAILING = """\
[[hooks]]
name = "lint"
type = "post_agent"
command = "make lint"

# [[hooks]]
# name = "disabled"
# type = "post_agent"
"""


def test_comments_after_the_last_entry_survive_an_edit_and_a_delete(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(TRAILING)

    save_hook(
        path,
        {"name": "lint", "type": "post_agent", "command": "make lint --fix"},
        expected_version=_version(path),
        original_name="lint",
    )
    assert path.read_text().endswith(
        '# [[hooks]]\n# name = "disabled"\n# type = "post_agent"\n'
    )

    delete_hook(path, "lint", expected_version=_version(path))
    assert (
        path.read_text() == '# [[hooks]]\n# name = "disabled"\n# type = "post_agent"\n'
    )


def test_an_edit_keeps_the_comments_and_unknown_keys_of_its_entry(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(
        '[[hooks]]\nname = "lint"  # eslint\n# why: CI parity\ntype = "post_agent"\n'
        'command = "make lint"\nowner = "web"\ntimeout = 30\n'
    )

    save_hook(
        path,
        {"name": "lint", "type": "post_agent", "command": "make fix", "timeout": 30},
        expected_version=_version(path),
        original_name="lint",
    )

    assert path.read_text() == (
        '[[hooks]]\nname = "lint"  # eslint\n# why: CI parity\ntype = "post_agent"\n'
        'command = "make fix"\nowner = "web"\ntimeout = 30\n'
    )


def test_an_edit_adds_new_keys_after_the_last_key_of_its_entry(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(TRAILING)

    save_hook(
        path,
        {"name": "lint", "type": "post_agent", "command": "make lint", "match": "main"},
        expected_version=_version(path),
        original_name="lint",
    )

    assert path.read_text().startswith(
        '[[hooks]]\nname = "lint"\ntype = "post_agent"\ncommand = "make lint"\n'
        'match = "main"\n\n# [[hooks]]'
    )


def test_reports_the_entries_the_loader_skips(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(
        '[[hooks]]\nname = "a"\ntype = "bogus"\ncommand = "x"\n\n'
        '[[hooks]]\nname = "b"\ntype = "post_agent"\ncommand = "y"\n'
    )

    content = read_hook_file(path)

    assert [h.name for h in content.hooks] == ["b"]
    assert content.problem is None
    assert len(content.issues) == 1 and content.issues[0].startswith(
        "a does not load: type"
    )


GUARDED = '''\
[[hooks]]
name = "guard"
# guards the repo
type = "pre_tool"
command = """
X=1 ./check.sh
"""
timeout = 30  # half a minute
'''


def test_an_edit_keeps_a_multi_line_value_it_does_not_change(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(GUARDED)

    save_hook(
        path,
        {
            "name": "guard",
            "type": "pre_tool",
            "command": "X=1 ./check.sh\n",
            "timeout": 45,
        },
        expected_version=_version(path),
        original_name="guard",
    )

    assert path.read_text() == GUARDED.replace(
        "timeout = 30  # half a minute", "timeout = 45  # half a minute"
    )


def test_writes_a_changed_multi_line_value_as_a_multi_line_string(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(GUARDED)

    save_hook(
        path,
        {
            "name": "guard",
            "type": "pre_tool",
            "command": "X=2\necho $X\n",
            "timeout": 30,
        },
        expected_version=_version(path),
        original_name="guard",
    )

    assert path.read_text() == GUARDED.replace("X=1 ./check.sh\n", "X=2\necho $X\n")


def test_keeps_a_hash_inside_a_value(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(
        '[[hooks]]\nname = "b"\ntype = "post_agent"\ncommand = "fmt # not a comment"\n'
    )

    save_hook(
        path,
        {"name": "b", "type": "post_agent", "command": "fmt # still a value"},
        expected_version=_version(path),
        original_name="b",
    )

    assert path.read_text().endswith('command = "fmt # still a value"\n')


def test_deleting_the_first_entry_keeps_the_comments_that_open_the_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(
        '# Project hooks. See docs.\n# Owner: infra\n[[hooks]]\nname = "a"\n'
        'type = "post_agent"\ncommand = "x"\n'
    )

    delete_hook(path, "a", expected_version=_version(path))

    assert path.read_text() == "# Project hooks. See docs.\n# Owner: infra\n"


def test_keeps_the_comment_after_an_edited_multi_line_value(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(
        '[[hooks]]\nname = "a"\ntype = "post_agent"\n'
        'command = """\n./check.sh\n"""  # the check\n'
    )

    save_hook(
        path,
        {"name": "a", "type": "post_agent", "command": "./check.sh --all\n"},
        expected_version=_version(path),
        original_name="a",
    )

    assert path.read_text().endswith(
        'command = """\n./check.sh --all\n"""  # the check\n'
    )


def test_keeps_a_byte_order_mark(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_bytes(b"\xef\xbb\xbf" + COMMENTED.encode())

    delete_hook(path, "guard", expected_version=_version(path))

    assert path.read_bytes().startswith(b"\xef\xbb\xbf# Team hooks")


def test_a_new_multi_line_command_keeps_windows_line_endings(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_bytes(COMMENTED.replace("\n", "\r\n").encode())

    save_hook(
        path,
        {"name": "two", "type": "post_agent", "command": "set -e\nmake\n"},
        expected_version=_version(path),
        original_name=None,
    )

    data = path.read_bytes()
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert data.endswith(b'command = """\r\nset -e\r\nmake\r\n"""\r\n')


def test_refuses_to_pick_between_entries_of_one_name(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    twice = '[[hooks]]\nname = "a"\ntype = "post_agent"\ncommand = "x"\n\n'
    path.write_text(twice + twice.replace('"x"', '"y"'))

    with pytest.raises(HookEditError, match="2 hooks named 'a'"):
        delete_hook(path, "a", expected_version=_version(path))
    assert path.read_text() == twice + twice.replace('"x"', '"y"')


def test_a_writer_waits_for_the_lock_then_checks_the_file_it_finds(
    tmp_path: Path,
) -> None:
    import threading

    from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock

    path = tmp_path / "hooks.toml"
    path.write_text(COMMENTED)
    stale = _version(path)
    errors: list[Exception] = []

    def save() -> None:
        try:
            delete_hook(path, "lint", expected_version=stale)
        except HookEditError as exc:
            errors.append(exc)

    lock = lock_path(path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as handle:
        acquire_file_lock(handle)
        writer = threading.Thread(target=save)
        writer.start()
        writer.join(0.3)
        assert writer.is_alive()
        # Another Vibe changes the file while it holds the lock.
        path.write_text(COMMENTED + "\n# edited elsewhere\n")
        release_file_lock(handle)
    writer.join(5)

    assert [type(e) for e in errors] == [HookVersionConflict]
    assert path.read_text().endswith("# edited elsewhere\n")


def test_refuses_to_add_beside_an_assigned_hooks_array(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text("hooks = []\n")

    content = read_hook_file(path)
    with pytest.raises(HookEditError, match="cannot edit safely"):
        save_hook(
            path,
            {"name": "a", "type": "post_agent", "command": "x"},
            expected_version=content.version,
            original_name=None,
        )
    assert content.problem is not None
    assert path.read_text() == "hooks = []\n"


def test_an_edit_keeps_a_strict_false_line(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(
        '[[hooks]]\nname = "g"\ntype = "pre_tool"\ncommand = "x"\nstrict = false\n'
    )

    save_hook(
        path,
        {"name": "g", "type": "pre_tool", "command": "y"},
        expected_version=_version(path),
        original_name="g",
    )

    assert path.read_text() == (
        '[[hooks]]\nname = "g"\ntype = "pre_tool"\ncommand = "y"\nstrict = false\n'
    )


def test_unchecking_strict_drops_its_line(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(
        '[[hooks]]\nname = "g"\ntype = "pre_tool"\ncommand = "x"\nstrict = true\n'
    )

    save_hook(
        path,
        {"name": "g", "type": "pre_tool", "command": "x"},
        expected_version=_version(path),
        original_name="g",
    )

    assert (
        path.read_text() == '[[hooks]]\nname = "g"\ntype = "pre_tool"\ncommand = "x"\n'
    )


BRACKETED = '''\
[[hooks]]
name = "guard"
type = "pre_tool"
command = """
[ -f Makefile ] || exit 0
[[ -n $CI ]] && make lint
"""

[[hooks]]
name = "lint"
type = "post_agent"
command = "make lint"
'''


def test_a_bracket_inside_a_multi_line_value_is_not_a_header(tmp_path: Path) -> None:
    path = tmp_path / "hooks.toml"
    path.write_text(BRACKETED)

    content = read_hook_file(path)
    assert content.problem is None
    assert [hook.name for hook in content.hooks] == ["guard", "lint"]

    save_hook(
        path,
        {"name": "lint", "type": "post_agent", "command": "make check"},
        expected_version=content.version,
        original_name="lint",
    )
    delete_hook(path, "guard", expected_version=_version(path))

    assert path.read_text() == (
        '[[hooks]]\nname = "lint"\ntype = "post_agent"\ncommand = "make check"\n'
    )


def test_a_save_leaves_only_the_hooks_file_in_its_folder(tmp_path: Path) -> None:
    folder = tmp_path / "repo" / ".vibe"
    path = folder / "hooks.toml"

    save_hook(
        path,
        {"name": "a", "type": "post_agent", "command": "x"},
        expected_version=ABSENT_VERSION,
        original_name=None,
    )

    assert [p.name for p in folder.iterdir()] == ["hooks.toml"]
