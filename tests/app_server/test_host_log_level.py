"""``diagnostics/logLevel/read`` answers the process's chain without a session.

The settings surface reads the chain before any session exists, so the Host
answers it for any connection — the chain is process state, not session state.
"""

from __future__ import annotations

from typing import cast

import pytest

from vibe.app_server._connection_protocol import ClientInfo
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_config_cache import SessionConfigCache
from vibe.app_server.protocol import LogLevelResponse
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.observability.logging import set_session_override

_CLIENT = ClientInfo(name="test-client", version="0.0.0")


@pytest.mark.asyncio
async def test_reads_the_chain_without_a_session(
    process_services: ProcessServices,
) -> None:
    handler = HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        builtin_plugin_roots=[],
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=SessionConfigCache(),
    )
    set_session_override(None)
    try:
        result = await handler.dispatch(
            "diagnostics/logLevel/read", {}, client_info=_CLIENT
        )
        chain = cast(LogLevelResponse, result.response)
        assert chain.session is None
        assert chain.effective

        set_session_override("DEBUG")
        result = await handler.dispatch(
            "diagnostics/logLevel/read", {}, client_info=_CLIENT
        )
        chain = cast(LogLevelResponse, result.response)
        assert chain.session == "DEBUG"
    finally:
        set_session_override(None)
