from __future__ import annotations

from pathlib import Path
import tomllib

import pytest
import tomli_w

from tests.conftest import get_base_config
from vibe.core.config import build_default_orchestrator
from vibe.core.config._migration import BASH_READ_ONLY_MIGRATION
from vibe.core.config._setting_keys import UnusedConfigKeysError
from vibe.core.config.default_orchestrator import build_user_config_orchestrator
from vibe.core.config.harness_files import (
    init_harness_files_manager,
    reset_harness_files_manager,
)
from vibe.core.config.layer import ConfigLayerError, ConfigStorageError
from vibe.core.config.layers.fragments import (
    UserConfigFragmentsLayer,
    list_config_fragments,
)
from vibe.core.config.layers.growthbook import GrowthbookLayer
from vibe.core.config.layers.user import UserConfigLayer
from vibe.core.config.vibe_schema import DEFAULT_ACTIVE_MODEL_CONFIG, VibeConfigSchema
from vibe.core.experiments.active import ExperimentName
from vibe.core.tools.builtins.bash import _get_default_allowlist

OLLAMA_PROVIDER = {"name": "ollama", "api_base": "http://localhost:11434/v1"}
QWEN_MODEL = {"alias": "qwen-local", "name": "qwen3-coder", "provider": "ollama"}
DEVSTRAL_SMALL_MODEL = {"name": "devstral-small-latest", "provider": "mistral"}


def _write_toml(path: Path, data: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(tomli_w.dumps(data).encode())
    return path


def _fragments_dir(config_dir: Path) -> Path:
    return config_dir / "config.d"


def _layer_names(layers: object) -> list[str]:
    assert isinstance(layers, tuple)
    return [layer.name for layer in layers]


class TestExistingSetupUnchanged:
    @pytest.mark.asyncio
    async def test_no_fragments_dir_yields_identical_config(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            config_dir / "config.toml",
            {**get_base_config(), "theme": "user-theme", "disabled_tools": ["x"]},
        )
        assert not _fragments_dir(config_dir).exists()

        orch = await build_default_orchestrator()
        baseline = await _orchestrator_without_fragments_layer()

        assert orch.config.model_dump() == baseline.config.model_dump()
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    async def test_empty_fragments_dir_yields_identical_config(
        self, config_dir: Path
    ) -> None:
        _write_toml(config_dir / "config.toml", {**get_base_config(), "theme": "t"})
        _fragments_dir(config_dir).mkdir()

        orch = await build_default_orchestrator()
        baseline = await _orchestrator_without_fragments_layer()

        assert orch.config.model_dump() == baseline.config.model_dump()

    @pytest.mark.asyncio
    async def test_writes_still_target_config_toml(self, config_dir: Path) -> None:
        fragment = _write_toml(
            _fragments_dir(config_dir) / "ollama.toml",
            {"providers": [OLLAMA_PROVIDER], "models": [QWEN_MODEL]},
        )
        before = fragment.read_bytes()

        orch = await build_default_orchestrator()
        assert await orch.set_field("/theme", "persisted") == []

        assert fragment.read_bytes() == before
        with (config_dir / "config.toml").open("rb") as f:
            assert tomllib.load(f)["theme"] == "persisted"

    @pytest.mark.asyncio
    async def test_fragments_layer_sits_between_growthbook_and_user(
        self, config_dir: Path
    ) -> None:
        orch = await build_default_orchestrator()

        names = _layer_names(orch.layers)
        assert names.index(GrowthbookLayer.NAME) < names.index(
            UserConfigFragmentsLayer.NAME
        )
        assert names.index(UserConfigFragmentsLayer.NAME) < names.index("user-toml")

    @pytest.mark.asyncio
    async def test_no_user_source_skips_fragments(self, config_dir: Path) -> None:
        _write_toml(_fragments_dir(config_dir) / "a.toml", {"theme": "fragment"})
        reset_harness_files_manager()
        init_harness_files_manager("project")
        try:
            orch = await build_default_orchestrator()
            assert UserConfigFragmentsLayer.NAME not in _layer_names(orch.layers)
            assert orch.config.theme != "fragment"
        finally:
            reset_harness_files_manager()
            init_harness_files_manager("user", "project")


class TestFragmentsMerge:
    @pytest.mark.asyncio
    async def test_provider_and_models_from_fragment_are_available(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "ollama.toml",
            {"providers": [OLLAMA_PROVIDER], "models": [QWEN_MODEL]},
        )

        orch = await build_default_orchestrator()

        assert {p.name for p in orch.config.providers} >= {"mistral", "ollama"}
        assert orch.config.models["qwen-local"].provider == "ollama"
        assert "devstral-latest" in orch.config.models

    @pytest.mark.asyncio
    async def test_config_toml_overrides_fragment(self, config_dir: Path) -> None:
        _write_toml(_fragments_dir(config_dir) / "ui.toml", {"theme": "fragment"})
        _write_toml(
            config_dir / "config.toml", {**get_base_config(), "theme": "config"}
        )

        orch = await build_default_orchestrator()

        assert orch.config.theme == "config"

    @pytest.mark.asyncio
    async def test_sparse_config_toml_model_refines_fragment_model(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "ollama.toml",
            {"providers": [OLLAMA_PROVIDER], "models": [QWEN_MODEL]},
        )
        _write_toml(
            config_dir / "config.toml",
            {
                **get_base_config(),
                "models": [
                    *get_base_config()["models"],
                    {"alias": "qwen-local", "temperature": 0.7},
                ],
            },
        )

        orch = await build_default_orchestrator()

        model = orch.config.models["qwen-local"]
        assert model.name == "qwen3-coder"
        assert model.temperature == 0.7

    @pytest.mark.asyncio
    async def test_later_file_wins_and_lists_combine(self, config_dir: Path) -> None:
        fragments = _fragments_dir(config_dir)
        _write_toml(
            fragments / "10-base.toml", {"theme": "first", "disabled_tools": ["a"]}
        )
        _write_toml(
            fragments / "20-extra.toml", {"theme": "second", "disabled_tools": ["b"]}
        )

        orch = await build_default_orchestrator()

        assert orch.config.theme == "second"
        assert orch.config.disabled_tools[:2] == ["a", "b"]

    @pytest.mark.asyncio
    async def test_hidden_and_non_toml_files_are_ignored(
        self, config_dir: Path
    ) -> None:
        fragments = _fragments_dir(config_dir)
        _write_toml(fragments / ".hidden.toml", {"theme": "hidden"})
        (fragments / "notes.toml.bak").write_text('theme = "backup"\n')
        (fragments / "README.md").write_text("not config\n")

        orch = await build_default_orchestrator()

        assert orch.config.theme not in {"hidden", "backup"}

    @pytest.mark.asyncio
    async def test_fragment_wins_over_growthbook(self, config_dir: Path) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "prompt.toml", {"system_prompt_id": "minimal"}
        )
        orch = await build_default_orchestrator()
        layer = orch.get_layer(GrowthbookLayer.NAME)
        assert isinstance(layer, GrowthbookLayer)
        layer.set_variants({ExperimentName.SYSTEM_PROMPT.value: "tests"})

        await orch.reload()

        assert orch.config.system_prompt_id == "minimal"

    @pytest.mark.asyncio
    async def test_reload_picks_up_new_fragment(self, config_dir: Path) -> None:
        orch = await build_default_orchestrator()
        assert "qwen-local" not in orch.config.models

        _write_toml(
            _fragments_dir(config_dir) / "ollama.toml",
            {"providers": [OLLAMA_PROVIDER], "models": [QWEN_MODEL]},
        )
        await orch.reload()

        assert "qwen-local" in orch.config.models

    @pytest.mark.asyncio
    async def test_fragment_models_count_as_durable(self, config_dir: Path) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "ollama.toml",
            {"providers": [OLLAMA_PROVIDER], "models": [QWEN_MODEL]},
        )

        orch = await build_default_orchestrator()

        assert "qwen-local" in await orch.sparse_override_model_aliases()

    @pytest.mark.asyncio
    async def test_models_each_file_defines_count_as_the_layers(
        self, config_dir: Path
    ) -> None:
        other = {**QWEN_MODEL, "alias": "qwen-other", "name": "qwen3"}
        _write_toml(
            _fragments_dir(config_dir) / "10-qwen.toml",
            {"providers": [OLLAMA_PROVIDER], "models": [QWEN_MODEL]},
        )
        _write_toml(_fragments_dir(config_dir) / "20-other.toml", {"models": [other]})

        orch = await build_default_orchestrator()

        defined = orch.config.defined_entries_by_layer("models")
        assert defined[UserConfigFragmentsLayer.NAME] == ("qwen-local", "qwen-other")

    @pytest.mark.asyncio
    async def test_user_config_orchestrator_sees_fragments(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "ollama.toml",
            {"providers": [OLLAMA_PROVIDER], "models": [QWEN_MODEL]},
        )

        orch = await build_user_config_orchestrator()

        assert "qwen-local" in orch.config.models
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("location", ["fragment", "config.toml"])
    async def test_user_config_orchestrator_accepts_sparse_builtin_tweak(
        self, config_dir: Path, location: str
    ) -> None:
        builtin = DEFAULT_ACTIVE_MODEL_CONFIG
        tweak: dict[str, object] = {
            "models": [{"alias": builtin.alias, "temperature": 0.3}]
        }
        if location == "fragment":
            _write_toml(_fragments_dir(config_dir) / "tweak.toml", tweak)
        else:
            _write_toml(config_dir / "config.toml", tweak)

        orch = await build_user_config_orchestrator()

        model = orch.config.models[builtin.alias]
        assert model.name == builtin.name
        assert model.temperature == 0.3


class TestFragmentsSafety:
    @pytest.mark.asyncio
    async def test_layer_is_read_only(self, config_dir: Path) -> None:
        _write_toml(_fragments_dir(config_dir) / "ui.toml", {"theme": "fragment"})
        orch = await build_default_orchestrator()

        failures = await orch.set_field(
            "/theme", "x", target_layer=UserConfigFragmentsLayer.NAME
        )

        assert len(failures) == 1
        assert isinstance(failures[0], NotImplementedError)
        assert orch.config.theme == "fragment"

    @pytest.mark.asyncio
    async def test_invalid_fragment_names_the_file(self, config_dir: Path) -> None:
        bad = _fragments_dir(config_dir) / "broken.toml"
        bad.parent.mkdir(parents=True)
        bad.write_text("theme = \n")
        layer = UserConfigFragmentsLayer(
            path=_fragments_dir(config_dir), schema=VibeConfigSchema
        )

        with pytest.raises(ConfigLayerError) as exc_info:
            await layer.load()

        assert "broken.toml" in str(exc_info.value.__cause__)

    @pytest.mark.asyncio
    async def test_config_d_as_a_file_is_treated_as_absent(
        self, config_dir: Path
    ) -> None:
        _fragments_dir(config_dir).write_text('theme = "not a directory"\n')

        orch = await build_default_orchestrator()

        assert orch.config.theme != "not a directory"

    def test_an_absent_directory_is_not_listed(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def listed(self: Path) -> object:
            raise AssertionError(f"listed {self}")

        monkeypatch.setattr(Path, "iterdir", listed)

        assert list_config_fragments(_fragments_dir(config_dir)) == []

    @pytest.mark.asyncio
    async def test_unreadable_fragments_dir_raises_storage_error(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fragments = _fragments_dir(config_dir)
        fragments.mkdir()

        def deny(self: Path) -> object:
            raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(Path, "iterdir", deny)
        layer = UserConfigFragmentsLayer(path=fragments, schema=VibeConfigSchema)

        with pytest.raises(ConfigStorageError) as exc_info:
            await layer.load()

        assert exc_info.value.path == fragments
        assert exc_info.value.operation == "read"

    @pytest.mark.asyncio
    async def test_a_fragment_that_cannot_be_stat_ed_raises_storage_error(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fragments = _fragments_dir(config_dir)
        _write_toml(fragments / "ui.toml", {"theme": "fragment"})
        real_stat = Path.stat

        def deny_fragments(self: Path, **kwargs: bool) -> object:
            if self.suffix == ".toml":
                raise PermissionError(13, "Permission denied", str(self))
            return real_stat(self, **kwargs)

        monkeypatch.setattr(Path, "stat", deny_fragments)
        # As from Python 3.13: ``is_file`` takes a permission error for "no".
        monkeypatch.setattr(Path, "is_file", lambda self: False)
        layer = UserConfigFragmentsLayer(path=fragments, schema=VibeConfigSchema)

        with pytest.raises(ConfigStorageError) as exc_info:
            await layer.load()

        assert exc_info.value.path == fragments
        assert layer.store_stamp() is None

    @pytest.mark.asyncio
    async def test_a_fragments_dir_that_cannot_be_stat_ed_raises_storage_error(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fragments = _fragments_dir(config_dir)
        _write_toml(fragments / "ui.toml", {"theme": "fragment"})
        real_stat = Path.stat

        def deny_dir(self: Path, **kwargs: bool) -> object:
            if self == fragments:
                raise PermissionError(13, "Permission denied", str(self))
            return real_stat(self, **kwargs)

        monkeypatch.setattr(Path, "stat", deny_dir)
        # As from Python 3.13: ``is_dir`` takes a permission error for "no".
        monkeypatch.setattr(Path, "is_dir", lambda self: False)
        layer = UserConfigFragmentsLayer(path=fragments, schema=VibeConfigSchema)

        with pytest.raises(ConfigStorageError) as exc_info:
            await layer.load()

        assert exc_info.value.path == fragments

    @pytest.mark.asyncio
    async def test_migrations_never_rewrite_fragments(
        self, config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fragment = _fragments_dir(config_dir) / "legacy.toml"
        fragment.parent.mkdir(parents=True)
        legacy = '# keep me\ndisabled_tools = ["search_replace"]\n'
        fragment.write_text(legacy)

        with caplog.at_level("WARNING"):
            await build_default_orchestrator()

        assert fragment.read_text() == legacy
        assert any("outdated settings" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_stale_sparse_local_fragment_is_completed_in_memory(
        self, config_dir: Path
    ) -> None:
        fragment = _fragments_dir(config_dir) / "local.toml"
        fragment.parent.mkdir(parents=True)
        legacy = '[models.local]\nthinking = "low"\n'
        fragment.write_text(legacy)

        orch = await build_default_orchestrator()
        await orch.reload()

        local = orch.config.models["local"]
        assert (local.name, local.provider, local.thinking) == (
            "devstral",
            "llamacpp",
            "low",
        )
        assert fragment.read_text() == legacy

    @pytest.mark.asyncio
    async def test_stale_sparse_devstral_small_fragment_is_dropped_in_memory(
        self, config_dir: Path
    ) -> None:
        fragment = _fragments_dir(config_dir) / "legacy.toml"
        fragment.parent.mkdir(parents=True)
        legacy = '[models."devstral-small"]\nthinking = "low"\n'
        fragment.write_text(legacy)

        orch = await build_default_orchestrator()
        assert await orch.set_field("/theme", "after-write") == []

        assert "devstral-small" not in orch.config.models
        assert orch.config.theme == "after-write"
        assert fragment.read_text() == legacy

    @pytest.mark.asyncio
    async def test_local_completed_across_fragments_is_not_stamped(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "10-name.toml",
            {"models": {"local": {"name": "my-local"}}},
        )
        _write_toml(
            _fragments_dir(config_dir) / "20-provider.toml",
            {"models": {"local": {"provider": "mistral"}}},
        )

        orch = await build_default_orchestrator()

        local = orch.config.models["local"]
        assert (local.name, local.provider) == ("my-local", "mistral")

    @pytest.mark.asyncio
    async def test_a_later_sparse_local_keeps_an_earlier_fragments_name(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "10-name.toml",
            {"models": {"local": {"name": "my-local"}}},
        )
        _write_toml(
            _fragments_dir(config_dir) / "20-tweak.toml",
            {"models": {"local": {"thinking": "low"}}},
        )

        orch = await build_default_orchestrator()

        local = orch.config.models["local"]
        assert (local.name, local.provider, local.thinking) == (
            "my-local",
            "llamacpp",
            "low",
        )

    @pytest.mark.asyncio
    async def test_a_sparse_devstral_small_another_fragment_completes_is_kept(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "10-model.toml",
            {"models": {"devstral-small": DEVSTRAL_SMALL_MODEL}},
        )
        _write_toml(
            _fragments_dir(config_dir) / "20-tweak.toml",
            {"models": {"devstral-small": {"temperature": 0.3}}},
        )

        orch = await build_default_orchestrator()

        model = orch.config.models["devstral-small"]
        assert (model.name, model.temperature) == ("devstral-small-latest", 0.3)

    @pytest.mark.asyncio
    async def test_config_toml_keeps_a_devstral_small_tweak_a_fragment_completes(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "model.toml",
            {"models": {"devstral-small": DEVSTRAL_SMALL_MODEL}},
        )
        tweak = {"alias": "devstral-small", "temperature": 0.3}
        config_file = _write_toml(
            config_dir / "config.toml",
            {**get_base_config(), "models": [*get_base_config()["models"], tweak]},
        )

        orch = await build_default_orchestrator()

        assert orch.config.models["devstral-small"].temperature == 0.3
        persisted = tomllib.loads(config_file.read_text())["models"]
        assert tweak in persisted

    @pytest.mark.asyncio
    async def test_a_fragment_devstral_small_tweak_applies_to_config_tomls_model(
        self, config_dir: Path
    ) -> None:
        model = {"alias": "devstral-small", **DEVSTRAL_SMALL_MODEL}
        _write_toml(
            config_dir / "config.toml",
            {**get_base_config(), "models": [*get_base_config()["models"], model]},
        )
        _write_toml(
            _fragments_dir(config_dir) / "tweak.toml",
            {"models": {"devstral-small": {"temperature": 0.3}}},
        )

        orch = await build_default_orchestrator()

        assert orch.config.models["devstral-small"].temperature == 0.3

    @pytest.mark.asyncio
    async def test_complete_local_in_config_toml_wins_over_stale_fragment(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "local.toml",
            {"models": {"local": {"thinking": "low"}}},
        )
        _write_toml(
            config_dir / "config.toml",
            {
                **get_base_config(),
                "models": [
                    *get_base_config()["models"],
                    {"alias": "local", "name": "my-local", "provider": "mistral"},
                ],
            },
        )

        orch = await build_default_orchestrator()

        local = orch.config.models["local"]
        assert (local.name, local.provider, local.thinking) == (
            "my-local",
            "mistral",
            "low",
        )

    @pytest.mark.asyncio
    async def test_one_shot_migrations_do_not_touch_fragment_allowlist(
        self, config_dir: Path
    ) -> None:
        fragment = _fragments_dir(config_dir) / "bash.toml"
        _write_toml(fragment, {"tools": {"bash": {"allowlist": ["grep"]}}})

        orch = await build_default_orchestrator()
        await orch.reload()

        # The one-shot default-read-only-commands sync is skipped (its
        # ``applied_migrations`` flag cannot persist for a read-only file);
        # the permanent ``find`` migration still applies in memory. The flag
        # itself never leaks into the effective config.
        assert orch.config.tools["bash"]["allowlist"] == ["find", "grep"]
        assert BASH_READ_ONLY_MIGRATION not in orch.config.applied_migrations
        assert tomllib.loads(fragment.read_text()) == {
            "tools": {"bash": {"allowlist": ["grep"]}}
        }

    @pytest.mark.asyncio
    async def test_reading_the_files_again_leaves_the_loaded_config_alone(
        self, config_dir: Path
    ) -> None:
        fragment = _write_toml(
            _fragments_dir(config_dir) / "ui.toml", {"theme": "first"}
        )
        orch = await build_default_orchestrator()
        _write_toml(fragment, {"theme": "second"})

        assert (await orch.read_shared_stores()).theme == "second"
        await orch.reload_layer(UserConfigLayer.NAME)

        assert orch.config.theme == "first"

    @pytest.mark.asyncio
    async def test_a_frozen_fragment_allowlist_is_unfrozen_in_memory(
        self, config_dir: Path
    ) -> None:
        fragment = _write_toml(
            _fragments_dir(config_dir) / "bash.toml",
            {"tools": {"bash": {"allowlist": [*_get_default_allowlist(), "make"]}}},
        )
        written = fragment.read_bytes()

        orch = await build_default_orchestrator()

        assert "allowlist" not in orch.config.tools["bash"]
        assert orch.config.tools["bash"]["allowlist_extra"] == ["make"]
        assert fragment.read_bytes() == written

    @pytest.mark.asyncio
    async def test_a_seeded_fragment_bash_default_timeout_is_dropped(
        self, config_dir: Path
    ) -> None:
        fragment = _write_toml(
            _fragments_dir(config_dir) / "bash.toml",
            {"tools": {"bash": {"default_timeout": 300, "allowlist": ["echo"]}}},
        )
        written = fragment.read_bytes()

        orch = await build_default_orchestrator()

        assert "default_timeout" not in orch.config.tools["bash"]
        assert fragment.read_bytes() == written

    @pytest.mark.asyncio
    async def test_a_300_default_another_fragment_pairs_with_a_maximum_is_kept(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "10-default.toml",
            {"tools": {"bash": {"default_timeout": 300}}},
        )
        _write_toml(
            _fragments_dir(config_dir) / "20-maximum.toml",
            {"tools": {"bash": {"max_timeout_seconds": 600}}},
        )

        orch = await build_default_orchestrator()

        tool = orch.config.tools["bash"]
        assert (tool["default_timeout"], tool["max_timeout_seconds"]) == (300, 600)

    @pytest.mark.asyncio
    async def test_outdated_fragment_warning_is_logged_once_per_content(
        self, config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fragment = _fragments_dir(config_dir) / "legacy.toml"
        fragment.parent.mkdir(parents=True)
        fragment.write_text('disabled_tools = ["search_replace"]\n')

        with caplog.at_level("WARNING"):
            orch = await build_default_orchestrator()
            await orch.reload()
            await orch.reload()

        warnings = [r for r in caplog.records if "outdated" in r.getMessage()]
        assert len(warnings) == 1
        assert orch.config.disabled_tools[-1] == "edit"


class TestFragmentsKeyCheck:
    @pytest.mark.asyncio
    async def test_misspelt_key_warns_and_names_the_fragment(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "10-tools.toml",
            {"disabled_tool": ["bash"], "api_timeout": 12.0},
        )

        orch = await build_default_orchestrator()

        assert orch.config.api_timeout == 12.0
        [warning] = _ignored_settings_warnings(orch.config)
        assert warning.startswith("Settings in your config.d/10-tools.toml")
        assert (
            "`disabled_tool` is not a Vibe setting (did you mean `disabled_tools`?)"
            in warning
        )

    @pytest.mark.asyncio
    async def test_fragment_holding_only_a_misspelt_key_warns(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            _fragments_dir(config_dir) / "10-tools.toml", {"disabled_tool": ["bash"]}
        )

        orch = await build_default_orchestrator()

        [warning] = _ignored_settings_warnings(orch.config)
        assert warning.startswith("Settings in your config.d/10-tools.toml")

    @pytest.mark.asyncio
    async def test_each_fragment_is_checked_on_its_own(self, config_dir: Path) -> None:
        _write_toml(_fragments_dir(config_dir) / "10-ui.toml", {"them": "dark"})
        _write_toml(
            _fragments_dir(config_dir) / "20-ollama.toml",
            {"providers": [OLLAMA_PROVIDER], "models": [QWEN_MODEL]},
        )

        orch = await build_default_orchestrator()

        [warning] = _ignored_settings_warnings(orch.config)
        assert warning.startswith("Settings in your config.d/10-ui.toml")
        assert "`them`" in warning

    @pytest.mark.asyncio
    async def test_strict_config_refuses_a_misspelt_fragment_key(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            config_dir / "config.toml", {**get_base_config(), "strict_config": True}
        )
        _write_toml(
            _fragments_dir(config_dir) / "10-tools.toml", {"disabled_tool": ["bash"]}
        )

        with pytest.raises(UnusedConfigKeysError) as raised:
            await build_default_orchestrator()

        assert "`disabled_tool`" in str(raised.value)
        assert "in your config.d/10-tools.toml" in str(raised.value)

    @pytest.mark.asyncio
    async def test_renamed_setting_is_migrated_not_reported(
        self, config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        fragment = _fragments_dir(config_dir) / "legacy.toml"
        fragment.parent.mkdir(parents=True)
        legacy = "experimental_worktree_copy_on_write = false\n"
        fragment.write_text(legacy)

        with caplog.at_level("WARNING"):
            orch = await build_default_orchestrator()

        assert orch.config.worktree_copy_on_write is False
        assert _ignored_settings_warnings(orch.config) == []
        assert any("outdated settings" in r.getMessage() for r in caplog.records)
        assert fragment.read_text() == legacy


class TestUserOnlySettings:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("experimental_shared_app_server", True),
            ("vibe_bot_local_tool_max_bytes", 1024),
            ("vibe_bot_max_approval_policy", "ask"),
        ],
    )
    async def test_a_fragment_sets_what_only_the_user_config_may(
        self, config_dir: Path, key: str, value: object
    ) -> None:
        _write_toml(_fragments_dir(config_dir) / "user-only.toml", {key: value})

        orch = await build_default_orchestrator()

        assert getattr(orch.config, key) == value
        assert orch.config.origin_of(key) == UserConfigFragmentsLayer.NAME


def _ignored_settings_warnings(config: VibeConfigSchema) -> list[str]:
    return [
        warning
        for warning in config.validation_warnings
        if "that Vibe ignores" in warning
    ]


async def _orchestrator_without_fragments_layer():
    from vibe.core.config.orchestrator import ConfigOrchestrator

    orch = await build_default_orchestrator()
    layers = [
        layer
        for layer in orch.layers
        if not isinstance(layer, UserConfigFragmentsLayer)
    ]
    user = next(layer for layer in layers if isinstance(layer, UserConfigLayer))
    return await ConfigOrchestrator.create(
        schema=VibeConfigSchema, layers=layers, default_layer_resolver=lambda: user
    )
