from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any

import pytest

from tests.constants import ANTHROPIC_BASE_URL
from vibe.core.config import (
    OtelSpanExporterConfig,
    ProviderConfig,
    VibeConfigSchema,
    managed_config_cache as mcc,
    otel as otel_cfg,
)
from vibe.core.config._external_monitoring import set_external_monitoring_disabled
from vibe.core.tracing import build_otel_span_exporter_config
from vibe.core.types import Backend
from vibe.utils.api_keys import process_keyring_reads
from vibe.utils.keyring import clear_api_key_keyring_cache
from vibe.utils.paths import GlobalPath


def _exporter_config(config: VibeConfigSchema) -> OtelSpanExporterConfig | None:
    return build_otel_span_exporter_config(
        config.otel_endpoint, config.get_mistral_provider()
    )


class TestOtelSpanExporterConfig:
    def test_derives_endpoint_from_mistral_provider(
        self, vibe_config: VibeConfigSchema, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-test")
        config = vibe_config.model_copy(
            update={
                "providers": [
                    ProviderConfig(
                        name="mistral",
                        api_base="https://customer.mistral.ai/v1",
                        backend=Backend.MISTRAL,
                    )
                ]
            }
        )
        result = _exporter_config(config)
        assert result is not None
        assert result.endpoint == "https://customer.mistral.ai/telemetry/v1/traces"
        assert result.headers == {"Authorization": "Bearer sk-test"}

    @pytest.mark.parametrize(
        ("api_base", "api_key_env_var", "api_key"),
        [
            ("https://api.eu.mistral.ai/v1", "EU_KEY", "sk-eu"),
            ("https://api.us.mistral.ai/v1", "US_KEY", "sk-us"),
            ("https://private.corp", "PC_KEY", "sk-private"),
        ],
    )
    def test_provider_fallback_to_global_endpoint_uses_default_key(
        self,
        api_base: str,
        api_key_env_var: str,
        api_key: str,
        vibe_config: VibeConfigSchema,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setenv(api_key_env_var, api_key)
        config = vibe_config.model_copy(
            update={
                "providers": [
                    ProviderConfig(
                        name="mistral-fallback",
                        api_base=api_base,
                        api_key_env_var=api_key_env_var,
                        backend=Backend.MISTRAL,
                    )
                ]
            }
        )
        assert _exporter_config(config) is None

        global_key = "global-test-key"
        monkeypatch.setenv("MISTRAL_API_KEY", global_key)
        result = _exporter_config(config)
        assert result is not None
        assert result.endpoint == "https://api.mistral.ai/telemetry/v1/traces"
        assert result.headers == {"Authorization": f"Bearer {global_key}"}

    def test_falls_back_to_default_when_no_mistral_provider(
        self, vibe_config: VibeConfigSchema, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-fallback")
        config = vibe_config.model_copy(
            update={
                "providers": [
                    ProviderConfig(
                        name="anthropic", api_base=f"{ANTHROPIC_BASE_URL}/v1"
                    )
                ]
            }
        )
        result = _exporter_config(config)
        assert result is not None
        assert result.endpoint == "https://api.mistral.ai/telemetry/v1/traces"
        assert result.headers == {"Authorization": "Bearer sk-fallback"}

    def test_default_providers(
        self, vibe_config: VibeConfigSchema, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-default")
        result = _exporter_config(vibe_config)
        assert result is not None
        assert result.endpoint == "https://api.mistral.ai/telemetry/v1/traces"

    def test_resolves_api_key_from_keyring(
        self, vibe_config: VibeConfigSchema, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Key stored only in the OS keyring (no env var) must still authenticate OTEL.
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setattr(
            "keyring.get_password", lambda service, username: "sk-keyring"
        )
        result = _exporter_config(vibe_config)
        assert result is not None
        assert result.headers == {"Authorization": "Bearer sk-keyring"}

    def test_returns_none_and_warns_when_credential_missing(
        self,
        vibe_config: VibeConfigSchema,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        with caplog.at_level("WARNING"):
            assert _exporter_config(vibe_config) is None
        assert "OTEL tracing enabled but CLI OIDC session is missing" in caplog.text

        caplog.clear()
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
        with caplog.at_level("WARNING"):
            assert _exporter_config(vibe_config) is None
        assert "OTEL tracing enabled but MISTRAL_API_KEY is not set" in caplog.text

    def test_custom_api_key_env_var(
        self, vibe_config: VibeConfigSchema, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setenv("MY_CUSTOM_KEY", "sk-custom")
        config = vibe_config.model_copy(
            update={
                "providers": [
                    ProviderConfig(
                        name="mistral-onprem",
                        api_base="https://onprem.corp.com/v1",
                        api_key_env_var="MY_CUSTOM_KEY",
                        backend=Backend.MISTRAL,
                    )
                ]
            }
        )
        result = _exporter_config(config)
        assert result is not None
        assert result.endpoint == "https://onprem.corp.com/telemetry/v1/traces"
        assert result.headers == {"Authorization": "Bearer sk-custom"}

    def test_explicit_otel_endpoint_appends_default_traces_path(
        self, vibe_config: VibeConfigSchema
    ) -> None:
        config = vibe_config.model_copy(
            update={"otel_endpoint": "https://my-collector:4318"}
        )
        result = _exporter_config(config)
        assert result is not None
        assert result == OtelSpanExporterConfig(
            endpoint="https://my-collector:4318/v1/traces"
        )
        assert result.headers is None

    def test_explicit_otel_endpoint_preserves_path_prefix(
        self, vibe_config: VibeConfigSchema
    ) -> None:
        config = vibe_config.model_copy(
            update={"otel_endpoint": "https://my-collector:4318/api/public/otel"}
        )
        result = _exporter_config(config)
        assert result is not None
        assert result == OtelSpanExporterConfig(
            endpoint="https://my-collector:4318/api/public/otel/v1/traces"
        )
        assert result.headers is None


_MDM = "vibe.core.config.layers.managed.LOCAL_MANAGED_CONFIG_FILE"
_ck, _store = mcc.managed_config_cache_key, mcc.store_cached_managed_config


async def _pair(**kw: Any) -> tuple[bool, str]:
    c = await otel_cfg.build_process_otel_config(**kw)
    return c.enable_otel, c.otel_endpoint


@pytest.mark.asyncio
async def test_process_layer_precedence(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (d := config_dir / "config.d").mkdir()
    frag = 'enable_otel = true\notel_endpoint = "https://f"\notel_redaction = "none"\n'
    (d / "10-otel.toml").write_text(frag)
    cfg_file = config_dir / "config.toml"
    cfg_file.write_text(
        'otel_endpoint = "https://u.ex"\n'
        "auto_compact_threshold = -1\n[tools.bash]\ndefault_timeout = 300\n"
    )
    monkeypatch.setenv("VIBE_OTEL_REDACTION", "strict")
    disk = await otel_cfg.build_process_otel_config()
    assert (disk.enable_otel, disk.otel_endpoint) == (True, "https://u.ex")
    assert disk.otel_redaction is otel_cfg.OtelRedactionMode.STRICT
    sup = dict(enable_otel=False, otel_endpoint="https://s", auto_compact_threshold=-1)
    assert await _pair(user_config=sup) == (False, "https://s")
    monkeypatch.setenv("VIBE_ENABLE_OTEL", "true")
    managed = tmp_path / "m.toml"
    managed.write_text('enable_otel = false\notel_endpoint = "https://m"\n')
    monkeypatch.setattr(_MDM, GlobalPath(lambda: managed))
    assert await _pair() == (False, "https://m")
    k = _ck(otel_cfg.VibeConfigSchema())
    _store(k, 'enable_otel = true\notel_endpoint = "https://a"\n')
    assert await _pair() == (True, "https://a")
    set_external_monitoring_disabled(True)
    assert not (await _pair())[0]


@pytest.mark.asyncio
async def test_process_otel_config_migrates_legacy_user_config_in_memory(
    config_dir: Path,
) -> None:
    cfg_file = config_dir / "config.toml"
    cfg_file.write_text(
        'enable_otel = true\notel_endpoint = "https://u.ex"\n'
        "auto_compact_threshold = -1\n[tools.bash]\ndefault_timeout = 300\n"
    )
    original = cfg_file.read_bytes()
    cfg_file.chmod(0o444)
    config_dir.chmod(0o555)
    try:
        cfg = await otel_cfg.build_process_otel_config()
    finally:
        config_dir.chmod(0o755)
        cfg_file.chmod(0o644)
    assert (cfg.enable_otel, cfg.otel_endpoint) == (True, "https://u.ex")
    assert cfg_file.read_bytes() == original


@pytest.mark.asyncio
async def test_project_cache_and_keyring(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    kr = process_keyring_reads()
    with monkeypatch.context() as mp:
        proj_dir = tmp_path / ".vibe"
        proj_dir.mkdir()
        (proj_dir / "config.toml").write_text(
            'enable_otel = true\notel_endpoint = "https://e"\n'
        )
        mp.chdir(tmp_path)
        mp.setattr(kr, "read_entry", lambda *_a, **_k: pytest.fail("keyring"))
        assert await _pair() == (False, "")
        _store(_ck(otel_cfg.VibeConfigSchema()), "enable_otel = [\n")
        with caplog.at_level("WARNING"):
            assert not (await _pair())[0]
        assert "Could not parse cached admin config" in caplog.text
    (config_dir / "managed_config_cache.json").write_text("{}")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("VIBE_ENABLE_OTEL", "true")
    entered, release = threading.Event(), threading.Event()
    fill = "vibe.utils.keyring_reads.fill_api_key_cache"

    def slow_fill(_k: str) -> bool:
        entered.set()
        release.wait(timeout=5.0)
        return False

    monkeypatch.setattr(fill, slow_fill)
    monkeypatch.setattr(otel_cfg, "_STARTUP_KEYRING_TIMEOUT_SECONDS", 0.05)
    caplog.clear()
    started = time.monotonic()
    try:
        with caplog.at_level("WARNING"), kr.off_loop(on_read=lambda: None):
            enabled, _ = await _pair()
        elapsed = time.monotonic() - started
        entered.wait(timeout=1.0)
    finally:
        release.set()
        kr.wait_for_reads(timeout=2.0)
    assert entered.is_set()
    assert not enabled and elapsed < 1.0
    assert "Could not resolve cached admin config" in caplog.text


@pytest.mark.asyncio
async def test_cached_admin_unavailable_key_fails_closed(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    monkeypatch.setenv("VIBE_ENABLE_OTEL", "true")
    assert (await _pair())[0]

    (config_dir / "managed_config_cache.json").write_text("{}")
    kr = process_keyring_reads()
    with caplog.at_level("WARNING"):
        assert not (await _pair())[0]
    assert "Could not resolve cached admin config" in caplog.text

    caplog.clear()
    clear_api_key_keyring_cache()
    monkeypatch.setattr(
        "keyring.get_password",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("keychain locked")),
    )
    with caplog.at_level("WARNING"):
        assert not (await _pair())[0]
    assert "Could not resolve cached admin config" in caplog.text

    caplog.clear()
    clear_api_key_keyring_cache()
    monkeypatch.setattr("keyring.get_password", lambda *_a, **_k: None)
    with caplog.at_level("WARNING"), kr.off_loop(on_read=lambda: None):
        assert not (await _pair())[0]
    assert "Could not resolve cached admin config" in caplog.text
