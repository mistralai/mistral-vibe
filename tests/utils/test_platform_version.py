from __future__ import annotations

from collections.abc import Iterator

import pytest

from vibe.utils import platform as vibe_platform


@pytest.fixture(autouse=True)
def _fresh_version() -> Iterator[None]:
    vibe_platform.get_platform_version.cache_clear()
    yield
    vibe_platform.get_platform_version.cache_clear()


def test_the_os_version_is_read_once_per_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []
    monkeypatch.setattr(vibe_platform, "get_platform_id", lambda: "plan9")

    def release() -> str:
        reads.append("release")
        return "4"

    monkeypatch.setattr(vibe_platform.platform, "release", release)

    versions = [vibe_platform.get_platform_version() for _ in range(3)]

    assert versions == ["4", "4", "4"]
    assert reads == ["release"]
