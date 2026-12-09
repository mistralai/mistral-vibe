from __future__ import annotations

from pathlib import Path
import socket
from unittest.mock import Mock

import pytest

from tests.constants import CONNECTORS_BOOTSTRAP_PATH, MISTRAL_BASE_URL
from tests.stubs.process_services import fake_process_services
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server.connector_catalog import ConnectorCatalogUnavailableError
from vibe.app_server.protocol import SessionOptions
from vibe.core.config.harness_files import FileSource, HarnessFilesManager


@pytest.mark.parametrize("sources", [(), ("project",)], ids=["empty", "project"])
@pytest.mark.parametrize("mock_bootstrap", [False, True], ids=["offline", "mocked"])
@pytest.mark.asyncio
async def test_connector_bootstrap_stays_off_network_with_custom_config_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    sources: tuple[FileSource, ...],
    mock_bootstrap: bool,
) -> None:
    # Catch DNS before the OS sees it, even if the pytest guard is missing.
    monkeypatch.setenv("NO_PROXY", "*")
    getaddrinfo = Mock(side_effect=socket.gaierror("unexpected DNS lookup"))
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    route = None
    if mock_bootstrap:
        router = request.getfixturevalue("respx_mock")
        route = router.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").respond(
            200, json={"connectors": []}
        )

    services = fake_process_services()
    process = HarnessProcess(
        HarnessFilesManager(sources=sources, cwd=tmp_path), services=services
    )
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path))
        )
        # Join the initial fetch so teardown cannot cancel it before it tries to dial.
        catalog_service = process.connector_catalog
        if route is None:
            with pytest.raises(ConnectorCatalogUnavailableError):
                await catalog_service.resolve_catalog(context.config_orchestrator)
        else:
            assert (
                await catalog_service.resolve_catalog(context.config_orchestrator)
                is not None
            )
            assert route.called
        getaddrinfo.assert_not_called()
    finally:
        await process.close()
        await services.close()
