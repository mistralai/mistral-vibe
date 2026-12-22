from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any

import pytest

from vibe.core.config import managed_config_cache as mcc, otel as otel_cfg
from vibe.core.config._external_monitoring import set_external_monitoring_disabled
from vibe.utils.api_keys import process_keyring_reads
from vibe.utils.keyring import clear_api_key_keyring_cache
from vibe.utils.paths import GlobalPath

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
    assert disk.enable_telemetry is True
    assert (disk.enable_otel, disk.otel_endpoint) == (True, "https://u.ex")
    assert disk.otel_redaction is otel_cfg.OtelRedactionMode.STRICT
    sup = dict(
        enable_telemetry=False,
        enable_otel=True,
        otel_endpoint="https://s",
        auto_compact_threshold=-1,
    )
    sup_cfg = await otel_cfg.build_process_otel_config(user_config=sup)
    assert (sup_cfg.enable_telemetry, sup_cfg.enable_otel, sup_cfg.otel_endpoint) == (
        False,
        True,
        "https://s",
    )
    monkeypatch.setenv("VIBE_ENABLE_OTEL", "true")
    managed = tmp_path / "m.toml"
    managed.write_text('enable_otel = false\notel_endpoint = "https://m"\n')
    monkeypatch.setattr(_MDM, GlobalPath(lambda: managed))
    assert await _pair() == (False, "https://m")
    k = _ck(otel_cfg.VibeConfigSchema())
    _store(k, 'enable_otel = true\notel_endpoint = "https://a"\n')
    assert await _pair() == (True, "https://a")
    set_external_monitoring_disabled(True)
    ext_cfg = await otel_cfg.build_process_otel_config()
    assert not ext_cfg.enable_telemetry and not ext_cfg.enable_otel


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
    monkeypatch.setenv("VIBE_AUTH_MECHANISM", "api_key")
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
    monkeypatch.setenv("VIBE_AUTH_MECHANISM", "api_key")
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
