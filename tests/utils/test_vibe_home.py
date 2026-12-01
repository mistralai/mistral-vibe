from __future__ import annotations

from pathlib import Path

import pytest

from vibe.utils.vibe_home import get_vibe_home


def test_get_vibe_home_follows_vibe_home_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "one"))
    first = get_vibe_home()
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "two"))

    assert first == tmp_path.resolve() / "one"
    assert get_vibe_home() == tmp_path.resolve() / "two"
