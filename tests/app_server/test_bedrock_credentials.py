"""Credentials for a ``bedrock-anthropic`` provider: AWS keys or a Bedrock API key."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.core.config import ModelConfig, ProviderConfig

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.vibe import (
    ProviderAuthRequired,
    ProviderCredentialSnapshot,
)
from vibe.app_server._credential_command import CREDENTIAL_COMMANDS
from vibe.app_server._provider_auth import build_provider_auth_view
from vibe.app_server._provider_credentials import ProviderCredentialService
from vibe.app_server.provider_auth import ProviderAuthKind

_AWS_VARIABLES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

# Prints AWS credential_process JSON whose keys count the runs: AKID1, AKID2...
_COUNTING_AWS_SCRIPT = """
import json, pathlib, sys
counter = pathlib.Path(sys.argv[1])
runs = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(runs))
print(json.dumps({
    "Version": 1,
    "AccessKeyId": f"AKID{runs}",
    "SecretAccessKey": f"secret{runs}",
    "SessionToken": f"session{runs}",
    "Expiration": "2999-01-01T00:00:00Z",
}))
"""


def _aws_command(tmp_path: Path) -> list[str]:
    return [sys.executable, "-c", _COUNTING_AWS_SCRIPT, str(tmp_path / "runs")]


def _provider(**kwargs: Any) -> ProviderConfig:
    return ProviderConfig(
        name="bedrock",
        api_base="https://bedrock-runtime.eu-west-3.amazonaws.com/anthropic",
        api_style="bedrock-anthropic",
        region="eu-west-3",
        **kwargs,
    )


def _config(provider: ProviderConfig) -> VibeConfigSchema:
    return build_test_vibe_config(
        providers=[provider],
        models=[
            ModelConfig(
                name="eu.anthropic.claude-sonnet-5-5",
                provider=provider.name,
                alias="sonnet",
            )
        ],
        active_model="sonnet",
    )


def _service(provider: ProviderConfig) -> ProviderCredentialService:
    return ProviderCredentialService(FakeConfigOrchestrator(_config(provider)))


@pytest.fixture(autouse=True)
def _no_ambient_aws(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in _AWS_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    CREDENTIAL_COMMANDS.invalidate(_aws_command(tmp_path))


@pytest.mark.asyncio
async def test_a_command_printing_aws_process_json_gives_signing_keys(
    tmp_path: Path,
) -> None:
    """*Prepare*: A Bedrock provider whose command prints credential_process
      JSON, as ``aws configure export-credentials --format process`` does.
    *Do*: Resolve.
    *Assert*: A snapshot carrying the AWS keys and no token or header.
    """
    # Prepare
    service = _service(_provider(credential_command=_aws_command(tmp_path)))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.aws is not None
    assert result.aws.access_key_id == "AKID1"
    assert result.aws.session_token == "session1"
    assert result.token is None
    assert dict(result.headers) == {}


@pytest.mark.asyncio
async def test_an_expired_aws_credential_runs_the_command_again(tmp_path: Path) -> None:
    """*Prepare*: Resolved AWS keys from the command.
    *Do*: Report the refusal the Harness derives from AWS's 403 for an
      expired token (``http_unauthorized``), and resolve again.
    *Assert*: New keys, with a new revision so the Harness replays the call.
    """
    # Prepare
    service = _service(_provider(credential_command=_aws_command(tmp_path)))
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    # Do
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    fresh = await service.resolve()

    # Assert
    assert isinstance(fresh, ProviderCredentialSnapshot)
    assert fresh.aws is not None
    assert fresh.aws.access_key_id == "AKID2"
    assert fresh.revision != sent.revision


@pytest.mark.asyncio
async def test_the_aws_environment_variables_are_the_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Bedrock provider with no command and no key variable, and
      the AWS variables set.
    *Do*: Resolve, re-export new keys, resolve again.
    *Assert*: Each resolution signs with the keys exported at the time.
    """
    # Prepare
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDENV1")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    service = _service(_provider())

    # Do
    first = await service.resolve()
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDENV2")
    second = await service.resolve()

    # Assert
    assert isinstance(first, ProviderCredentialSnapshot)
    assert isinstance(second, ProviderCredentialSnapshot)
    assert first.aws is not None and first.aws.access_key_id == "AKIDENV1"
    assert first.aws.session_token is None
    assert second.aws is not None and second.aws.access_key_id == "AKIDENV2"
    assert first.revision != second.revision


@pytest.mark.asyncio
async def test_refused_aws_environment_keys_ask_to_update_the_aws_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Bedrock provider signing with the AWS variables, whose
      keys Bedrock answered with a 401.
    *Do*: Resolve again with the same keys exported.
    *Assert*: A rejected state naming the AWS variables, not an API key the
      provider does not have.
    """
    # Prepare
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDENV")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    service = _service(_provider())
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "rejected"
    assert "AWS_ACCESS_KEY_ID" in result.message
    assert "AWS_SECRET_ACCESS_KEY" in result.message
    assert "API key" not in result.message


@pytest.mark.asyncio
async def test_no_aws_credentials_is_a_state_that_says_how_to_add_them() -> None:
    """*Prepare*: A Bedrock provider and no credential of any kind.
    *Do*: Resolve.
    *Assert*: A missing state naming the three ways to give one.
    """
    # Do
    result = await _service(_provider()).resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert "credential_command" in result.message
    assert "api_key_env_var" in result.message
    assert "AWS_ACCESS_KEY_ID" in result.message


@pytest.mark.asyncio
async def test_a_bedrock_api_key_is_sent_in_x_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Bedrock provider whose key variable holds a Bedrock API key,
      with AWS variables also set.
    *Do*: Resolve.
    *Assert*: The key is sent in ``x-api-key``; no AWS keys.
    """
    # Prepare
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-key")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDENV")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    service = _service(_provider(api_key_env_var="AWS_BEARER_TOKEN_BEDROCK"))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "bedrock-key"
    assert dict(result.headers) == {"x-api-key": "bedrock-key"}
    assert result.aws is None


@pytest.mark.parametrize(
    ("settings", "kind"),
    [
        ({}, ProviderAuthKind.AWS_ENVIRONMENT),
        ({"api_key_env_var": "AWS_BEARER_TOKEN_BEDROCK"}, ProviderAuthKind.API_KEY),
        (
            {"credential_command": ["aws", "configure", "export-credentials"]},
            ProviderAuthKind.CREDENTIAL_COMMAND,
        ),
    ],
)
def test_status_names_where_bedrock_credentials_come_from(
    settings: dict[str, Any], kind: ProviderAuthKind
) -> None:
    """*Prepare*: A Bedrock provider configured each of three ways.
    *Do*: Build its ``/status`` view.
    *Assert*: The auth kind names the source used.
    """
    # Prepare
    provider = _provider(**settings)
    model = ModelConfig(name="m", provider=provider.name, alias="m")

    # Do
    view = build_provider_auth_view(model, provider, environ={})

    # Assert
    assert view.auth_kind is kind
