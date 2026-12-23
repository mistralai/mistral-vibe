"""Host reads without a session report a fixable config as a configuration error.

Regression: ``config/read`` without a session, ``agents/list`` and ``skills/list``
answered ``internal_error`` when strict_config refused the config or the config
did not parse, while session reads and session starts answered ``invalid_params``
of kind configuration.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vibe.app_server._connection_protocol import ClientInfo
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.config.harness_files import HarnessFilesManager

_SESSIONLESS_READS = ["config/read", "agents/list", "skills/list"]


async def _sessionless_read_error(
    method: str, *, process_services: ProcessServices
) -> RequestFailure:
    handler = HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )
    with pytest.raises(RequestFailure) as raised:
        await handler.dispatch(
            method, {}, client_info=ClientInfo(name="test", version="0")
        )
    return raised.value


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _SESSIONLESS_READS)
async def test_a_strict_config_refusal_is_a_configuration_error(
    config_dir: Path, method: str, process_services: ProcessServices
) -> None:
    """*Prepare*: A user config with strict_config on and a misspelt setting.
    *Do*: Make a read without a session.
    *Assert*: Invalid params of kind configuration, naming the setting.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config_file.write_text(
        'strict_config = true\nthemee = "dark"\n'
        + config_file.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # Do
    error = await _sessionless_read_error(method, process_services=process_services)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert "`themee`" in str(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _SESSIONLESS_READS)
async def test_an_unparsable_config_is_a_configuration_error(
    config_dir: Path, method: str, process_services: ProcessServices
) -> None:
    """*Prepare*: A user config that is not valid TOML.
    *Do*: Make a read without a session.
    *Assert*: Invalid params of kind configuration, as a session start reports.
    """
    # Prepare
    (config_dir / "config.toml").write_text("active_model = [\n", encoding="utf-8")

    # Do
    error = await _sessionless_read_error(method, process_services=process_services)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert str(error).startswith("Cannot load the Vibe config.")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _SESSIONLESS_READS)
async def test_an_unparsable_config_fragment_is_a_configuration_error(
    config_dir: Path, method: str, process_services: ProcessServices
) -> None:
    """*Prepare*: A ``config.d`` fragment that is not valid TOML.
    *Do*: Make a read without a session.
    *Assert*: Invalid params of kind configuration, naming the fragment, as a
    broken config.toml reports.
    """
    # Prepare
    fragment = config_dir / "config.d" / "broken.toml"
    fragment.parent.mkdir()
    fragment.write_text("active_model = [\n", encoding="utf-8")

    # Do
    error = await _sessionless_read_error(method, process_services=process_services)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert str(error).startswith("Cannot load the Vibe config.")
    assert str(fragment) in str(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _SESSIONLESS_READS)
async def test_a_value_the_schema_refuses_is_a_configuration_error(
    config_dir: Path, method: str, process_services: ProcessServices
) -> None:
    """*Prepare*: A user config with a value the Vibe schema refuses.
    *Do*: Make a read without a session.
    *Assert*: Invalid params of kind configuration, naming the setting, as a
    session start reports.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config_file.write_text(
        "auto_compact_threshold = 0\n" + config_file.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # Do
    error = await _sessionless_read_error(method, process_services=process_services)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert str(error).startswith(
        "Cannot load the Vibe config. auto_compact_threshold: 0 is not allowed."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _SESSIONLESS_READS)
async def test_an_mcp_server_without_a_name_is_a_configuration_error(
    config_dir: Path, method: str, process_services: ProcessServices
) -> None:
    # Prepare
    config_file = config_dir / "config.toml"
    config_file.write_text(
        config_file.read_text(encoding="utf-8") + "\n[[mcp_servers]]\n",
        encoding="utf-8",
    )

    # Do
    error = await _sessionless_read_error(method, process_services=process_services)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert str(error) == (
        "Cannot load the Vibe config. Invalid configuration: an entry of"
        " mcp_servers from user-toml has no 'name'. Add 'name' to every"
        " [[mcp_servers]] entry."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _SESSIONLESS_READS)
async def test_config_fragments_that_cannot_combine_are_a_configuration_error(
    config_dir: Path, method: str, process_services: ProcessServices
) -> None:
    """*Prepare*: Two ``config.d`` fragments, one listing providers and a later
    one setting ``providers`` to a string.
    *Do*: Make a read without a session.
    *Assert*: Invalid params of kind configuration, naming the later file, as
    the same clash between config.toml and another layer reports.
    """
    # Prepare
    fragments = config_dir / "config.d"
    fragments.mkdir()
    (fragments / "10-providers.toml").write_text(
        '[[providers]]\nname = "ollama"\napi_base = "http://localhost:11434/v1"\n',
        encoding="utf-8",
    )
    (fragments / "20-typo.toml").write_text('providers = "ollama"\n', encoding="utf-8")

    # Do
    error = await _sessionless_read_error(method, process_services=process_services)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert str(error).startswith("Cannot load the Vibe config.")
    assert str(fragments) in str(error)
    assert "'providers' in the 20-typo.toml layer" in str(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", _SESSIONLESS_READS)
@pytest.mark.parametrize(
    ("table", "message"),
    [
        (
            "[mcp_servers.docs]",
            "Invalid configuration: mcp_servers from user-toml must be a list, not"
            " a dictionary. Use [[mcp_servers]] instead of [mcp_servers.<name>].",
        ),
        (
            "[connectors.docs]",
            "Invalid configuration for 'connectors' in the user-toml layer: it is a"
            " dict, which cannot be combined with the value another layer provides."
            " Fix or remove that setting.",
        ),
    ],
)
async def test_a_list_setting_written_as_a_table_is_a_configuration_error(
    config_dir: Path,
    method: str,
    table: str,
    message: str,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A user config that writes a list setting as a TOML table.
    *Do*: Make a read without a session.
    *Assert*: Invalid params of kind configuration, not an internal error.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config_file.write_text(
        config_file.read_text(encoding="utf-8") + f"\n{table}\nenabled = true\n",
        encoding="utf-8",
    )

    # Do
    error = await _sessionless_read_error(method, process_services=process_services)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert str(error) == f"Cannot load the Vibe config. {message}"
