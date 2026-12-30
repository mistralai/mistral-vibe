"""The launcher's `VIBE_APP_SERVER_BUILD`: set only for a launch that may share."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import vibe.cli.launcher as launcher

BUILD = "3.2.0+r.3fa9c1d2e4b5"


@pytest.fixture(autouse=True)
def _fixed_build(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    roots: list[Path] = []

    def _compute(package_root: Path, version: str) -> str:
        roots.append(package_root)
        return BUILD

    monkeypatch.setattr("vibe.core.build_id.compute_build_id", _compute)
    return roots


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"VIBE_HOME": str(tmp_path), **extra}


def _cache(tmp_path: Path, **values: object) -> None:
    body = {"schemaVersion": 1, **values}
    # Pretty, as `vibe-rs` writes it.
    (tmp_path / "ui_startup_config.json").write_text(json.dumps(body, indent=2))


def test_bundled_install_with_the_variable_gets_the_build(tmp_path: Path) -> None:
    env = _env(tmp_path, VIBE_EXPERIMENTAL_SHARED_APP_SERVER="1")
    assert launcher._shared_build_env(env, bundled=True) == {
        "VIBE_APP_SERVER_BUILD": BUILD
    }


def test_bundled_install_with_the_cached_flag_gets_the_build(tmp_path: Path) -> None:
    _cache(tmp_path, sharedAppServer=True)
    assert launcher._shared_build_env(_env(tmp_path), bundled=True) == {
        "VIBE_APP_SERVER_BUILD": BUILD
    }


def test_another_accounts_cached_flag_still_gets_the_build(tmp_path: Path) -> None:
    # The last launch's account has it off; `vibe-rs` decides for this one.
    _cache(
        tmp_path,
        sharedAppServer=False,
        sharedAppServerEnforced=False,
        sharedAppServerAccounts=[
            {"account": "payg", "sharedAppServer": False},
            {"account": "mistral", "sharedAppServer": True},
        ],
    )
    assert launcher._shared_build_env(_env(tmp_path), bundled=True) == {
        "VIBE_APP_SERVER_BUILD": BUILD
    }


def test_flag_off_skips_the_hash(tmp_path: Path, _fixed_build: list[Path]) -> None:
    _cache(tmp_path, sharedAppServer=False)
    assert launcher._shared_build_env(_env(tmp_path), bundled=True) == {}
    assert launcher._shared_build_env(_env(tmp_path / "missing"), bundled=True) == {}
    assert _fixed_build == []


@pytest.mark.parametrize(
    "name",
    [
        "VIBE_APP_SERVER_CMD",
        "VIBE_APP_SERVER_BIN",
        "VIBE_REPLAY_BIN",
        "VIBE_REPLAY_FIXTURE",
    ],
)
def test_an_override_set_by_hand_means_private(tmp_path: Path, name: str) -> None:
    env = _env(tmp_path, VIBE_EXPERIMENTAL_SHARED_APP_SERVER="1", **{name: "x"})
    assert launcher._shared_build_env(env, bundled=True) == {}


def test_external_harness_means_private(tmp_path: Path) -> None:
    env = _env(
        tmp_path, VIBE_EXPERIMENTAL_SHARED_APP_SERVER="1", VIBE_EXTERNAL_HARNESS="1"
    )
    assert launcher._shared_build_env(env, bundled=True) == {}


def test_source_checkout_needs_its_opt_in(tmp_path: Path) -> None:
    env = _env(tmp_path, VIBE_EXPERIMENTAL_SHARED_APP_SERVER="1")
    assert launcher._shared_build_env(env, bundled=False) == {}
    env["VIBE_SHARED_APP_SERVER_FROM_SOURCE"] = "1"
    assert launcher._shared_build_env(env, bundled=False) == {
        "VIBE_APP_SERVER_BUILD": BUILD
    }


def test_no_build_id_sets_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vibe.core.build_id.compute_build_id", lambda *_: None)
    env = _env(tmp_path, VIBE_EXPERIMENTAL_SHARED_APP_SERVER="1")
    assert launcher._shared_build_env(env, bundled=True) == {}


def test_exec_sets_the_build_and_drops_a_stale_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = tmp_path / "_bin" / "vibe-rs"
    bundled.parent.mkdir(parents=True)
    bundled.touch()
    calls: list[dict[str, str]] = []
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", bundled)
    monkeypatch.setattr("sys.argv", [str(tmp_path / "venv" / "bin" / "vibe")])
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(
        launcher.os, "execvpe", lambda _file, _argv, env: calls.append(env)
    )
    for name in (*launcher._MANUAL_OVERRIDES, "VIBE_EXTERNAL_HARNESS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv("VIBE_APP_SERVER_BUILD", "stale")
    monkeypatch.delenv("VIBE_EXPERIMENTAL_SHARED_APP_SERVER", raising=False)

    launcher.exec_rust_cli([])
    monkeypatch.setenv("VIBE_EXPERIMENTAL_SHARED_APP_SERVER", "1")
    launcher.exec_rust_cli([])

    assert "VIBE_APP_SERVER_BUILD" not in calls[0]
    assert calls[1]["VIBE_APP_SERVER_BUILD"] == BUILD
