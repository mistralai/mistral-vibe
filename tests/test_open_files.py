from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from vibe import _open_files, _thread_stack
from vibe.app_server import stdio


class _FakeResource:
    RLIMIT_NOFILE = 7
    RLIM_INFINITY = -1

    def __init__(
        self, soft: int, hard: int, *, reject: dict[int, Exception] | None = None
    ) -> None:
        self.soft = soft
        self.hard = hard
        self.reject = reject or {}
        self.tried: list[tuple[int, int]] = []

    def getrlimit(self, kind: int) -> tuple[int, int]:
        assert kind == self.RLIMIT_NOFILE
        return (self.soft, self.hard)

    def setrlimit(self, kind: int, value: tuple[int, int]) -> None:
        assert kind == self.RLIMIT_NOFILE
        self.tried.append(value)
        if value[0] in self.reject:
            raise self.reject[value[0]]
        self.soft, self.hard = value


def test_raises_low_soft_limit_to_cap_under_unlimited_hard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeResource(256, _FakeResource.RLIM_INFINITY)
    monkeypatch.setitem(sys.modules, "resource", fake)

    result = _open_files.raise_open_file_limit()

    assert result == (_open_files.OPEN_FILES_CAP, _FakeResource.RLIM_INFINITY)
    assert fake.tried == [(_open_files.OPEN_FILES_CAP, _FakeResource.RLIM_INFINITY)]
    # Idempotent on repeated calls: no second setrlimit call.
    assert _open_files.raise_open_file_limit() == result
    assert len(fake.tried) == 1


@pytest.mark.parametrize(
    "error",
    [
        ValueError("current limit exceeds maximum limit"),
        OSError(22, "Invalid argument"),
    ],
)
def test_falls_back_to_10240_when_cap_is_rejected(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    fake = _FakeResource(
        256, _FakeResource.RLIM_INFINITY, reject={_open_files.OPEN_FILES_CAP: error}
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    result = _open_files.raise_open_file_limit()

    assert result == (_open_files.OPEN_FILES_FALLBACK, _FakeResource.RLIM_INFINITY)
    assert fake.tried == [
        (_open_files.OPEN_FILES_CAP, _FakeResource.RLIM_INFINITY),
        (_open_files.OPEN_FILES_FALLBACK, _FakeResource.RLIM_INFINITY),
    ]


def test_caps_at_finite_hard_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeResource(256, 4096)
    monkeypatch.setitem(sys.modules, "resource", fake)

    result = _open_files.raise_open_file_limit()

    assert result == (4096, 4096)
    assert fake.tried == [(4096, 4096)]


def test_raises_to_cap_when_finite_hard_exceeds_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeResource(256, 1_048_576)
    monkeypatch.setitem(sys.modules, "resource", fake)

    result = _open_files.raise_open_file_limit()

    assert result == (_open_files.OPEN_FILES_CAP, 1_048_576)
    assert fake.tried == [(_open_files.OPEN_FILES_CAP, 1_048_576)]


@pytest.mark.parametrize(
    ("soft", "hard"),
    [
        (_open_files.OPEN_FILES_CAP, _FakeResource.RLIM_INFINITY),
        (184320, _FakeResource.RLIM_INFINITY),
        (_FakeResource.RLIM_INFINITY, _FakeResource.RLIM_INFINITY),
        (4096, 4096),
    ],
)
def test_leaves_sufficient_or_maxed_soft_limit_unchanged(
    monkeypatch: pytest.MonkeyPatch, soft: int, hard: int
) -> None:
    fake = _FakeResource(soft, hard)
    monkeypatch.setitem(sys.modules, "resource", fake)

    result = _open_files.raise_open_file_limit()

    assert result == (soft, hard)
    assert fake.tried == []


def test_never_lowers_soft_limit_above_fallback_when_cap_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeResource(
        16384,
        _FakeResource.RLIM_INFINITY,
        reject={_open_files.OPEN_FILES_CAP: ValueError("over kern.maxfilesperproc")},
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    result = _open_files.raise_open_file_limit()

    assert result == (16384, _FakeResource.RLIM_INFINITY)
    assert fake.tried == [(_open_files.OPEN_FILES_CAP, _FakeResource.RLIM_INFINITY)]


def test_all_setrlimit_failures_return_original_limits_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeResource(
        256,
        _FakeResource.RLIM_INFINITY,
        reject={
            _open_files.OPEN_FILES_CAP: ValueError("rejected"),
            _open_files.OPEN_FILES_FALLBACK: OSError(1, "Operation not permitted"),
        },
    )
    monkeypatch.setitem(sys.modules, "resource", fake)

    result = _open_files.raise_open_file_limit()

    assert result == (256, _FakeResource.RLIM_INFINITY)
    assert fake.tried == [
        (_open_files.OPEN_FILES_CAP, _FakeResource.RLIM_INFINITY),
        (_open_files.OPEN_FILES_FALLBACK, _FakeResource.RLIM_INFINITY),
    ]


def test_missing_resource_module_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "resource", None)  # type: ignore[arg-type]

    assert _open_files.raise_open_file_limit() is None


def test_missing_rlimit_nofile_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "resource", SimpleNamespace())  # type: ignore[arg-type]

    assert _open_files.raise_open_file_limit() is None


class _BeforeBootstrap(Exception):
    pass


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--multiplex"],
        ["--agent-socket", "unused"],
        ["--shared", "--build", "test", "--run-dir", "unused"],
    ],
)
def test_stdio_main_raises_open_file_limit_before_bootstrap_in_every_mode(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        _thread_stack, "configure_thread_stack", lambda: calls.append("stack")
    )
    monkeypatch.setattr(
        _open_files, "raise_open_file_limit", lambda: calls.append("open-files")
    )

    def stop() -> None:
        calls.append("bootstrap")
        raise _BeforeBootstrap

    monkeypatch.setattr("vibe.core.paths.bootstrap_vibe_home", stop)
    monkeypatch.setattr(
        stdio,
        "_refuse_another_users_vibe_home",
        lambda: calls.append("shared-home-gate"),
    )

    with pytest.raises(_BeforeBootstrap):
        stdio.main(arguments)

    assert calls[:2] == ["stack", "open-files"]
    assert calls[-1] == "bootstrap"
