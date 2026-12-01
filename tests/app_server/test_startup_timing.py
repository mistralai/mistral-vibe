from __future__ import annotations

import asyncio
import time

import pytest

from scripts.benchmark_app_server_startup import fixture_request, sample
from vibe.app_server._process_services import StartupTiming


def test_first_successful_initialize_keeps_process_timing(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    timing = StartupTiming(9.0, "multiplex")
    assert timing.take_ready_properties() == {}
    timing.initialized()
    clock[0] = 20.0
    timing.initialized()
    assert timing.take_ready_properties() == {
        "app_server_entrypoint_to_initialize_ms": 1000,
        "app_server_entrypoint": "multiplex",
    }
    assert timing.take_ready_properties() == {}


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("enabled", "credentials"), [(True, True), (False, True), (True, False)]
)
async def test_real_process_ready_exports_startup_timing_only_when_enabled(
    enabled, credentials
):
    from pathlib import Path

    events = []
    server = await asyncio.start_server(
        lambda r, w: fixture_request(r, w, events), "127.0.0.1", 0
    )
    async with server:
        await sample(
            Path(__file__).resolve().parents[2],
            server.sockets[0].getsockname()[1],
            enabled,
            credentials=credentials,
        )
    ready = [event for event in events if event["event"] == "vibe.ready"]
    if not enabled or not credentials:
        assert events == []
        return
    assert len(ready) == 1
    properties = ready[0]["properties"]
    assert properties["app_server_entrypoint"] == "stdio"
    assert properties["app_server_entrypoint_to_initialize_ms"] > 0
    assert properties["init_duration_ms"] >= 0
    assert properties["client_name"] == "benchmark"
    assert properties["session_id"]
    assert properties["harness_backend"] == "unified"
    assert properties["version"]


@pytest.mark.asyncio
async def test_offline_factory_registers_service_callbacks_once(monkeypatch):
    from vibe.app_server._model_catalog_service import ModelCatalogService
    from vibe.app_server._org_config_service import OrgConfigService
    from vibe.app_server._process_services import ProcessServices

    registrations = {"org": 0, "models": 0}

    def record(service_type, name):
        original = service_type.on_changed

        def on_changed(self, callback):
            registrations[name] += 1
            return original(self, callback)

        monkeypatch.setattr(service_type, "on_changed", on_changed)

    record(OrgConfigService, "org")
    record(ModelCatalogService, "models")
    timing = StartupTiming(time.monotonic(), "stdio")
    services = ProcessServices.create(startup_timing=timing)
    try:
        assert services.startup_timing is timing
        assert registrations == {"org": 1, "models": 1}
    finally:
        await services.close()
