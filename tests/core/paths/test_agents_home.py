from __future__ import annotations

import os
from pathlib import Path

import pytest


class TestAgentsHomeOverride:
    def test_without_the_override_it_answers_the_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The suite's conftest redirects the default, so the invariant is
        # "the default, whatever it currently is", not ~/.agents literally.
        from vibe.core.paths import _agents_home

        monkeypatch.delenv("AGENTS_HOME", raising=False)
        assert _agents_home._get_agents_home() == _agents_home._DEFAULT_AGENTS_HOME

    def test_env_overrides_the_home(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from vibe.core.paths import _agents_home

        isolated = tmp_path / "agents"
        isolated.mkdir()
        monkeypatch.setenv("AGENTS_HOME", str(isolated))

        assert _agents_home._get_agents_home() == isolated
        assert _agents_home.AGENTS_HOME.path == isolated

    def test_env_wins_over_the_default_the_conftest_redirects(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # A harness that redirects the default (like pytest's conftest) and a
        # process-level override both apply: the override is for subprocesses
        # the monkeypatch cannot reach, and must take precedence.
        from vibe.core.paths import _agents_home

        monkeypatch.setattr(
            _agents_home, "_DEFAULT_AGENTS_HOME", tmp_path / "redirected"
        )
        monkeypatch.setenv("AGENTS_HOME", str(tmp_path / "from-env"))

        assert _agents_home._get_agents_home() == tmp_path / "from-env"

    def test_relative_override_is_kept_as_given(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.core.paths import _agents_home

        monkeypatch.setenv("AGENTS_HOME", "relative-agents-home")
        cwd = Path.cwd()

        assert _agents_home._get_agents_home() == cwd / "relative-agents-home"
        assert os.environ["AGENTS_HOME"] == "relative-agents-home"
