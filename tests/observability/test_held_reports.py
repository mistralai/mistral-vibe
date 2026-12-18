from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import time

import pytest

from vibe.observability import held_reports


def test_a_full_folder_drops_its_oldest_report_for_the_newest(tmp_path: Path):
    for index in range(held_reports.MAX_HELD + 1):
        held_reports.hold(tmp_path, f"report {index}".encode())

    sent: list[bytes] = []
    held_reports.release(tmp_path, send=sent.append)

    assert len(sent) == held_reports.MAX_HELD
    assert sent[0] == b"report 1"
    assert sent[-1] == f"report {held_reports.MAX_HELD}".encode()


def test_a_report_another_launch_already_claimed_is_not_sent_twice(tmp_path: Path):
    held_reports.hold(tmp_path, b"report")
    [path] = held_reports.held_files(tmp_path)
    path.rename(path.with_suffix(".sending"))

    sent: list[bytes] = []
    held_reports.release(tmp_path, send=sent.append)

    assert sent == []


def test_a_release_deletes_other_folders_untouched_for_thirty_days(tmp_path: Path):
    current = tmp_path / "current"
    stale = tmp_path / "stale"
    recent = tmp_path / "recent"
    for folder in (current, stale, recent):
        folder.mkdir()
    month_ago = time.time() - 31 * 24 * 60 * 60
    os.utime(stale, (month_ago, month_ago))

    held_reports.release(current, send=lambda _data: None)

    assert not stale.exists()
    assert recent.exists()


def test_a_launch_with_another_vibe_env_never_sends_what_this_one_held(tmp_path: Path):
    default = held_reports.held_reports_dir(tmp_path, "/repo", {"HOME": "/home"})
    opted_out = held_reports.held_reports_dir(
        tmp_path, "/repo", {"HOME": "/home", "VIBE_ENABLE_TELEMETRY": "false"}
    )

    assert opted_out != default
    assert default == held_reports.held_reports_dir(tmp_path, "/repo", {"HOME": "/x"})


def test_a_value_that_is_not_utf8_still_keys_a_folder(tmp_path: Path):
    environ = {"VIBE_LATIN1": b"\xe9".decode("utf-8", "surrogateescape")}

    assert held_reports.held_reports_dir(tmp_path, "/repo", environ).parent == tmp_path


def test_a_discard_deletes_the_reports_every_folder_held(tmp_path: Path):
    root = tmp_path / "crash-reports"
    held_reports.hold(root / "vibe-acp" / "one", b"report")
    held_reports.hold(root / "vibe-rs" / "other", b"report")

    held_reports.discard(root)

    assert not root.exists()
    assert tmp_path.exists()


def test_a_report_held_over_thirty_days_ago_is_deleted_unsent(tmp_path: Path):
    held_reports.hold(tmp_path, b"old")
    held_reports.hold(tmp_path, b"new")
    old = held_reports.held_files(tmp_path)[0]
    month_ago = time.time() - 31 * 24 * 60 * 60
    os.utime(old, (month_ago, month_ago))

    sent: list[bytes] = []
    held_reports.release(tmp_path, send=sent.append)

    assert sent == [b"new"]
    assert held_reports.held_files(tmp_path) == []


def test_a_launch_differing_only_by_launcher_env_sends_what_the_other_held(
    tmp_path: Path,
):
    plain = held_reports.held_reports_dir(tmp_path, "/repo", {"VIBE_THEME": "dark"})
    launched = held_reports.held_reports_dir(
        tmp_path,
        "/repo",
        {
            "VIBE_THEME": "dark",
            "VIBE_SETUP_ENTRYPOINT": "acp",
            "VIBE_APP_SERVER_BUILD": "1.2.3",
            "VIBE_APP_SERVER_CMD": "/bin/vibe-acp",
            "VIBE_INVOCATION_BIN": "/bin/vibe",
            "VIBE_CRASH_REPORT_DSN": "https://key@sentry.example/1",
        },
    )

    assert launched == plain


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_held_reports_are_readable_by_their_owner_only(tmp_path: Path):
    root = tmp_path / "crash-reports"
    held_reports.hold(root / "vibe-acp" / "key", b"report")

    [path] = held_reports.held_files(root / "vibe-acp" / "key")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for folder in (root, root / "vibe-acp", path.parent):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
