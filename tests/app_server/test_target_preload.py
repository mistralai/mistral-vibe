from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest
import tomli_w

from vibe.app_server._target_preload import expects_target_sessions
from vibe.core.config._external_monitoring import set_external_monitoring_disabled
from vibe.core.experiments._constants import EVAL_CACHE_TTL_SECONDS
from vibe.core.experiments.active import ExperimentName
from vibe.core.paths import EXPERIMENT_EVAL_CACHE_FILE
from vibe.core.utils.keyed_json_cache import store_keyed_entry

_TARGET_ON = {
    "features": {
        ExperimentName.TARGET_RUNTIME.value: {
            "defaultValue": False,
            "rules": [{"force": True}],
        }
    }
}


def _write_user_config(config_dir: Path, **values: object) -> None:
    (config_dir / "config.toml").write_text(tomli_w.dumps(values), encoding="utf-8")


def _cache_eval(payload: Mapping[str, Any], *, age_s: int = 0) -> None:
    store_keyed_entry(
        EXPERIMENT_EVAL_CACHE_FILE.path,
        "principal-hash",
        payload,
        stored_at=int(time.time()) - age_s,
    )


def test_nothing_turns_it_on_by_default(config_dir: Path) -> None:
    _write_user_config(config_dir)

    assert expects_target_sessions() is False


@pytest.mark.parametrize(
    ("value", "expected"), [("true", True), ("1", True), ("false", False)]
)
def test_the_environment_decides_over_the_user_config(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    _write_user_config(config_dir, experimental_target_runtime=not expected)
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", value)

    assert expects_target_sessions() is expected


def test_an_unreadable_environment_value_falls_back_to_the_user_config(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_config(config_dir, experimental_target_runtime=True)
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "maybe")

    assert expects_target_sessions() is True


def test_the_user_config_turns_it_on(config_dir: Path) -> None:
    _write_user_config(config_dir, experimental_target_runtime=True)

    assert expects_target_sessions() is True


def test_the_user_config_turns_off_what_a_cached_eval_turns_on(
    config_dir: Path,
) -> None:
    _write_user_config(config_dir, experimental_target_runtime=False)
    _cache_eval(_TARGET_ON)

    assert expects_target_sessions() is False


def test_a_fresh_cached_eval_turns_it_on(config_dir: Path) -> None:
    _write_user_config(config_dir)
    _cache_eval(_TARGET_ON)

    assert expects_target_sessions() is True


def test_a_cached_eval_without_the_flag_does_not(config_dir: Path) -> None:
    _write_user_config(config_dir)
    _cache_eval({"features": {"vibe_cli_system_prompt": {"defaultValue": "a"}}})

    assert expects_target_sessions() is False


def test_a_stale_cached_eval_does_not(config_dir: Path) -> None:
    _write_user_config(config_dir)
    _cache_eval(_TARGET_ON, age_s=EVAL_CACHE_TTL_SECONDS + 60)

    assert expects_target_sessions() is False


@pytest.mark.parametrize(
    "opt_out", [{"enable_telemetry": False}, {"experiments": {"enable": False}}]
)
def test_a_cached_eval_does_not_count_once_the_user_opted_out_of_experiments(
    config_dir: Path, opt_out: dict[str, object]
) -> None:
    _write_user_config(config_dir, **opt_out)
    _cache_eval(_TARGET_ON)

    assert expects_target_sessions() is False


@pytest.mark.parametrize(
    "variable", ["VIBE_ENABLE_TELEMETRY", "vibe_experiments__enable"]
)
def test_a_cached_eval_does_not_count_once_a_variable_opted_out_of_experiments(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    _write_user_config(config_dir)
    _cache_eval(_TARGET_ON)
    monkeypatch.setenv(variable, "false")

    assert expects_target_sessions() is False


def test_a_cached_eval_does_not_count_once_the_host_disabled_external_monitoring(
    config_dir: Path,
) -> None:
    _write_user_config(config_dir)
    _cache_eval(_TARGET_ON)
    set_external_monitoring_disabled(True)

    assert expects_target_sessions() is False


def test_the_user_config_still_decides_once_the_host_disabled_external_monitoring(
    config_dir: Path,
) -> None:
    _write_user_config(config_dir, experimental_target_runtime=True)
    set_external_monitoring_disabled(True)

    assert expects_target_sessions() is True


def test_a_variable_opts_back_in_over_the_user_config(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_config(config_dir, enable_telemetry=False)
    _cache_eval(_TARGET_ON)
    monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "true")

    assert expects_target_sessions() is True


def test_an_empty_variable_is_ignored(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_config(config_dir, experimental_target_runtime=True)
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "")

    assert expects_target_sessions() is True


def test_an_unreadable_user_config_counts_as_empty(config_dir: Path) -> None:
    (config_dir / "config.toml").write_text(
        "experimental_target_runtime = [", encoding="utf-8"
    )
    _cache_eval(_TARGET_ON)

    assert expects_target_sessions() is True


@pytest.mark.timeout(120)
def test_preload_loads_every_target_runtime_not_eager_module() -> None:
    script = (
        "import sys\n"
        "from vibe.app_server._eager_imports import NOT_EAGER, _TARGET_RUNTIME\n"
        "from vibe.app_server._target_preload import preload_target_runtime\n"
        "expected = [n for n, r in NOT_EAGER.items() if r == _TARGET_RUNTIME]\n"
        "assert expected\n"
        "preload_target_runtime()\n"
        "print('\\n'.join(n for n in expected if n not in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "VIBE_TEST_DISABLE_KEYRING": "1"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", f"Not preloaded:\n{result.stdout}"
