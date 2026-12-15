"""Resolves the active provider's credential for a live Unified session.

The Harness is forbidden to read a keyring, a ``.env`` file, or a
``ProviderConfig``, so it holds a port and Vibe holds this service. Resolution
happens at the point of a model call rather than at session open, because a
credential that can expire mid-session cannot be a value frozen into a
derivation: a Google ADC token outlives its session by roughly an hour, and a
re-exported environment variable or a ``/config`` provider switch has no
derivation to ride in on.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING

from mistralai_vibe_local_harness.vibe import (
    AwsCredentials,
    ProviderAuthRequired,
    ProviderCredentialResult,
    ProviderCredentialSnapshot,
    invalid_api_key_message,
)
from mistralai_vibe_local_harness.vibe.completion_profile import ANTHROPIC_VERSION
from vibe.app_server._credential_command import (
    CREDENTIAL_COMMANDS,
    CredentialCommandError,
    CredentialCommandUnavailable,
)
from vibe.core.config.models import (
    CLI_OIDC_SIGN_IN_EXPIRED_MESSAGE,
    CLI_OIDC_SIGN_IN_EXPIRED_SHELL_IGNORED_MESSAGE,
    MissingAPIKeyError,
)
from vibe.core.platform_auth import (
    UNAUTHORIZED_AFTER_REFRESH_MESSAGE,
    ApiKeyPlatformCredentialProvider,
    ConflictingAuthMechanismError,
    PlatformCredentialFactory,
    PlatformCredentialIdentity,
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
    conflicting_oidc_api_key,
    is_mistral_platform_host,
)
from vibe.core.platform_auth._mistral import platform_target, resolve_snapshot
from vibe.core.types import Backend
from vibe.observability.logging import logger
from vibe.utils.api_keys import (
    credential_set,
    resolve_api_key_with_origin,
    session_credentials,
)
from vibe.utils.keyring import keyring_read_failure
from vibe.utils.session_environment import (
    SessionEnvironment,
    current_session_environment,
    using_session_environment,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from mistralai_vibe_local_harness.vibe import (
        ProviderAuthReason,
        ProviderRejectionReason,
    )
    from vibe.core.config import ProviderConfig, VibeConfigSchema
    from vibe.core.config.orchestrator import ConfigOrchestrator

    ProviderSelector = Callable[[VibeConfigSchema], ProviderConfig]

__all__ = ["ProviderCredentialService"]

_BEARER_STYLES = frozenset({"openai", "openai-responses", "reasoning"})
# Bounded history of recently issued platform snapshots so delayed 401s after a
# rotation or provider switch still correlate with the exact owner and target.
_MAX_ISSUED_PLATFORM_SOURCES = 64


@dataclass(frozen=True, slots=True)
class _IssuedPlatformSource:
    provider_name: str
    owner: PlatformCredentialProvider
    target: PlatformCredentialTarget
    identity: PlatformCredentialIdentity
    api_key_source: str | None = None


# The standard AWS variables, read for a Bedrock provider with neither a
# command nor a key variable.
_AWS_ACCESS_KEY_ID = "AWS_ACCESS_KEY_ID"
_AWS_SECRET_ACCESS_KEY = "AWS_SECRET_ACCESS_KEY"
_AWS_SESSION_TOKEN = "AWS_SESSION_TOKEN"

# Read by clients that do not word the ``credential_unavailable`` turn error
# themselves: the CLI, ACP, and older Desktop builds.
CREDENTIAL_UNAVAILABLE_MESSAGE = (
    "Your Mistral sign-in couldn't be checked right now (the computer may be "
    "asleep or offline). Nothing was sent to the model; retry in a moment."
)


class ProviderCredentialService:
    """Vibe's implementation of the Harness provider credential port.

    Reads the orchestrator on every resolution, so a provider switch, a
    re-exported environment variable and a Google ADC refresh are all picked up
    at the next model call without reopening the session.
    """

    def __init__(
        self,
        orchestrator: ConfigOrchestrator[VibeConfigSchema],
        *,
        select_provider: ProviderSelector | None = None,
        credentials: Mapping[str, str] | None = None,
        platform_credentials: PlatformCredentialFactory | None = None,
        environment: SessionEnvironment | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        # The connection's first-party credential, for a Mistral provider only:
        # a third-party provider keeps its own key.
        self._platform_credentials = platform_credentials
        self._cli_oidc_fallback: PlatformCredentialProvider | None = None
        # The session's own keys, by environment variable name, ahead of the
        # process's: one process may serve runs that each bring a key.
        self._credentials = credentials
        # The environment of the client that opened the session, where its
        # keys are read: model calls run outside that client's requests.
        # Defaults to the one in effect where the service is made.
        self._environment = environment or current_session_environment()
        # Which provider a resolution targets. A route (a model's endpoint)
        # always names its provider: a model picked mid-turn becomes the active
        # one while the turn still runs on the route it was derived with. Only
        # a caller that holds no route, such as a test, lets it default to the
        # session's active provider.
        self._select_provider = select_provider or _active_provider
        # The service caches no material of its own — ``resolve_api_key`` and
        # ``VertexCredentials`` already own whatever caching exists. All it
        # remembers is which revision a provider refused, so the same rejected
        # key is not re-sent on the next turn.
        self._rejected: dict[str, str] = {}
        # Bounded map from issued provider snapshot revision to the exact
        # platform credential owner, target, and identity that minted it: a
        # delayed 401 always reports back to the exact owner that issued that
        # snapshot, even after rotation or a provider change.
        self._platform_sources: OrderedDict[str, _IssuedPlatformSource] = OrderedDict()
        # The latest revision issued per provider name, used to ignore stale
        # delayed rejections when a newer snapshot has already been minted.
        self._latest_platform_revisions: dict[str, str] = {}
        # Revisions refused right after a successful refresh: their rejection
        # asks to update Vibe or sign in again.
        self._refused_after_refresh: set[str] = set()
        self._lock = asyncio.Lock()

    @property
    def session_environment(self) -> SessionEnvironment | None:
        return self._environment

    def _in_environment(self) -> AbstractContextManager[None]:
        """Run inside the environment of the client that opened the session:
        model calls, and the 401s they get back, arrive outside its requests.
        """
        if self._environment is None:
            return nullcontext()
        return using_session_environment(self._environment)

    async def resolve(self) -> ProviderCredentialResult:
        try:
            with self._in_environment():
                return await self._resolve()
        except CredentialCommandUnavailable as exc:
            # The helper failed or timed out, which may pass on its own. The
            # Harness waits for it, then fails the turn as one worth retrying.
            return ProviderAuthRequired(
                reason="unavailable", provider=self._provider_name(), message=str(exc)
            )
        except Exception as exc:
            # Never propagate: an exception out of here reaches the action
            # executor and fails the turn with an untyped error instead of the
            # typed "sign in" state the client knows how to act on.
            provider_name = self._provider_name()
            return ProviderAuthRequired(
                reason="missing", provider=provider_name, message=str(exc)
            )

    async def _resolve(self) -> ProviderCredentialResult:
        config = self._orchestrator.config
        try:
            provider = self._select_provider(config)
        except ValueError as exc:
            return ProviderAuthRequired(reason="missing", provider="", message=str(exc))

        if (
            not provider.api_key_env_var
            and not provider.uses_vertex
            and not provider.uses_credential_command
            and not provider.uses_bedrock
        ):
            return await self._keyless_snapshot(provider)

        snapshot = await self._current_snapshot(provider)
        if isinstance(snapshot, ProviderAuthRequired):
            return snapshot
        if snapshot is None:
            return _missing_credential(provider)

        async with self._lock:
            withheld = self._rejected.get(provider.name) == snapshot.revision
        if not withheld:
            return snapshot
        # The provider refused exactly this material and nothing has changed
        # since. Re-sending it would only spend another turn, and some
        # providers count a repeat against a lockout.
        if provider.uses_credential_command:
            # No request carries the withheld output, so nothing else would
            # drop it from the cache: the next resolution runs the command
            # again and picks up a credential its user has renewed since.
            await asyncio.to_thread(
                CREDENTIAL_COMMANDS.invalidate, provider.credential_command
            )
        return ProviderAuthRequired(
            reason="rejected",
            provider=provider.name,
            message=self._rejected_message(
                provider, snapshot.revision, api_key_source=snapshot.api_key_source
            ),
        )

    def _rejected_message(
        self,
        provider: ProviderConfig,
        revision: str,
        *,
        api_key_source: str | None = None,
    ) -> str:
        """What to change after ``provider`` refused ``revision``, named after
        where that credential came from.
        """
        if revision in self._refused_after_refresh:
            return UNAUTHORIZED_AFTER_REFRESH_MESSAGE
        if provider.uses_credential_command:
            return (
                f"The {provider.name} credential printed by its credential "
                "command was rejected, and the command printed it again. "
                "Check the command and retry."
            )
        if _uses_aws_environment(provider):
            return (
                f"The {provider.name} AWS credentials were rejected. Update "
                f"{_AWS_ACCESS_KEY_ID} and {_AWS_SECRET_ACCESS_KEY} (and "
                f"{_AWS_SESSION_TOKEN} for temporary credentials), and retry."
            )
        if self._is_user_token(provider.name, revision):
            cli_oidc = self._is_cli_oidc_token(provider.name, revision)
            return _rejected_user_token_message(
                cli_oidc=cli_oidc,
                shell_api_key_ignored=(
                    cli_oidc
                    and self._shell_api_key_ignored(
                        provider.api_key_env_var or "MISTRAL_API_KEY"
                    )
                ),
                env_var=provider.api_key_env_var or "MISTRAL_API_KEY",
            )
        return invalid_api_key_message(api_key_source)

    def _shell_api_key_ignored(self, env_var: str) -> bool:
        from vibe.setup.auth._auth_mechanism import is_shell_api_key_ignored

        environ = None if self._environment is None else self._environment.vars
        return is_shell_api_key_ignored(env_var, environ=environ)

    async def _keyless_snapshot(
        self, provider: ProviderConfig
    ) -> ProviderCredentialResult:
        if (
            self._platform_credentials is not None
            and provider.uses_mistral_connection
            and is_mistral_platform_host(provider.api_base)
        ):
            selected = self._platform_credentials(provider.api_key_env_var)
            if not isinstance(selected, ApiKeyPlatformCredentialProvider):
                conflict = _conflicting_mistral_key(
                    provider, selected=selected, run_keys=self._credentials
                )
                if conflict is not None:
                    return conflict
                snapshot = await self._platform_snapshot(provider, credentials=selected)
                if snapshot is not None:
                    return snapshot
        return _snapshot(provider, None, {}, api_key_source=None)

    def _is_user_token(self, provider_name: str, revision: str) -> bool:
        source = self._platform_sources.get(revision)
        return (
            source is not None
            and source.provider_name == provider_name
            and source.identity.kind != "api_key"
        )

    def _is_cli_oidc_token(self, provider_name: str, revision: str) -> bool:
        source = self._platform_sources.get(revision)
        return (
            source is not None
            and source.provider_name == provider_name
            and _is_cli_oidc_provider(source.owner)
        )

    async def reject(
        self, *, observed_revision: str, reason: ProviderRejectionReason
    ) -> None:
        if reason != "http_unauthorized":
            # Only a 401 refuses the credential. A 403 refuses the account or
            # the request (a model outside the subscription tier, a key
            # scope): another model or request may pass with the same
            # credential, and withholding it would fail every later call.
            return
        # The credential it names was resolved in the client's environment:
        # read the current one there too, or another terminal's key would look
        # like a replacement and the refused one would be sent again.
        with self._in_environment():
            await self._reject(observed_revision)

    async def _reject(self, observed_revision: str) -> None:
        async with self._lock:
            issued_source = self._platform_sources.get(observed_revision)

        if issued_source is not None:
            await self._reject_platform_source(issued_source, observed_revision)
            return

        config = self._orchestrator.config
        try:
            provider = self._select_provider(config)
        except ValueError:
            return

        try:
            current = await self._current_snapshot(provider)
        except Exception:
            # Rejection bookkeeping must not hide the original typed HTTP failure.
            current = None
        if (
            isinstance(current, ProviderCredentialSnapshot)
            and current.revision != observed_revision
        ):
            # A refresh already replaced the material this rejection names.
            # Discarding the new credential would force a re-authentication
            # nobody asked for — a plausible race on Vertex, where a token can
            # expire between resolution and send.
            return

        if provider.uses_vertex:
            # Vertex mints its own tokens, so recovery is a fresh mint rather
            # than a new configuration. Clearing the shared credentials makes
            # the next resolution produce a different revision on its own, so
            # there is nothing to record.
            await asyncio.to_thread(_clear_vertex_credentials)
        elif provider.uses_credential_command:
            # The next resolution runs the command again. The revision is
            # withheld too, so a command that prints the refused credential
            # again does not send it again.
            await asyncio.to_thread(
                CREDENTIAL_COMMANDS.invalidate, provider.credential_command
            )
            async with self._lock:
                self._rejected[provider.name] = observed_revision
        else:
            async with self._lock:
                self._rejected[provider.name] = observed_revision
        logger.info("Provider %s rejected the active credential", provider.name)

    async def _reject_platform_source(
        self, source: _IssuedPlatformSource, observed_revision: str
    ) -> None:
        """Report a 401 to the exact platform owner that minted
        ``observed_revision``; withhold locally only if that revision is still
        current and its owner did not replace it.
        """
        try:
            replacement = await source.owner.reject(
                source.target, observed=source.identity, reason="http_unauthorized"
            )
        except Exception:
            # Rejection bookkeeping must not hide the original typed HTTP failure.
            replacement = None

        if (
            isinstance(replacement, PlatformCredentialSnapshot)
            and replacement.identity != source.identity
        ):
            # Either the owner refreshed into a new credential or a rotation had
            # already superseded this revision; never withhold the newer one.
            return

        if (
            isinstance(replacement, PlatformCredentialRequired)
            and replacement.reason == "transient"
        ):
            # The owner could not process the rejection or refresh right now
            # (sleep / offline / disconnected Desktop channel): leave the
            # revision out of ``_rejected`` so the next ``resolve()`` lets the
            # owner answer ``unavailable`` while offline or retry/recover once
            # reachable instead of permanently withholding the revision.
            return

        withheld = False
        async with self._lock:
            if (
                isinstance(replacement, PlatformCredentialRequired)
                and replacement.reason == "unauthorized_after_refresh"
            ):
                self._refused_after_refresh.add(observed_revision)
            # Only withhold locally if this revision is still the latest
            # issued for the provider: a delayed 401 for an older revision
            # must not overwrite the rejection state for a newer one.
            latest = self._latest_platform_revisions.get(source.provider_name)
            if latest in {None, observed_revision}:
                self._rejected[source.provider_name] = observed_revision
                withheld = True
        if withheld:
            logger.info(
                "Provider %s rejected the active credential (withheld; owner=%s)",
                source.provider_name,
                (
                    replacement.reason
                    if isinstance(replacement, PlatformCredentialRequired)
                    else "unchanged"
                ),
            )
        else:
            logger.debug(
                "Ignored stale 401 for provider %s (revision already superseded)",
                source.provider_name,
            )

    async def _current_snapshot(
        self, provider: ProviderConfig
    ) -> ProviderCredentialSnapshot | ProviderAuthRequired | None:
        env_var = provider.api_key_env_var
        conflict_env_var = env_var or "MISTRAL_API_KEY"
        run_key = bool(self._credentials and self._credentials.get(conflict_env_var))
        if self._platform_credentials is not None and provider.uses_mistral_connection:
            return await self._mistral_connection_snapshot(
                provider, env_var=env_var, run_key=run_key
            )
        if provider.uses_mistral_connection and _uses_cli_oidc_without_connection(
            conflict_env_var
        ):
            if run_key:
                return ProviderAuthRequired(
                    reason="rejected",
                    provider=provider.name,
                    message=str(ConflictingAuthMechanismError(conflict_env_var)),
                )
            if self._cli_oidc_fallback is None:
                from vibe.setup.auth._cli_oidc_platform_credentials import (
                    CliOidcPlatformCredentialProvider,
                    default_cli_tenant_resolver,
                )

                self._cli_oidc_fallback = CliOidcPlatformCredentialProvider(
                    default_cli_tenant_resolver()
                )
            return await self._platform_snapshot(
                provider, credentials=self._cli_oidc_fallback
            )
        return await asyncio.to_thread(
            _resolve_snapshot, provider, self._credentials, allow_oidc=False
        )

    async def _mistral_connection_snapshot(
        self, provider: ProviderConfig, *, env_var: str, run_key: bool
    ) -> ProviderCredentialSnapshot | ProviderAuthRequired | None:
        assert self._platform_credentials is not None
        credentials = self._platform_credentials(env_var)
        if not isinstance(credentials, ApiKeyPlatformCredentialProvider):
            conflict = _conflicting_mistral_key(
                provider, selected=credentials, run_keys=self._credentials
            )
            if conflict is not None:
                return conflict
            return await self._platform_snapshot(provider, credentials=credentials)
        if not run_key:
            return await self._platform_snapshot(provider, credentials=credentials)
        # API-key connection with a per-run key: resolve the run key without
        # consulting the ambient CLI OIDC session.
        return await asyncio.to_thread(
            _resolve_snapshot, provider, self._credentials, allow_oidc=False
        )

    async def _platform_snapshot(
        self,
        provider: ProviderConfig,
        *,
        credentials: PlatformCredentialProvider | None = None,
    ) -> ProviderCredentialSnapshot | ProviderAuthRequired | None:
        """The connection's credential for the provider's endpoint, never a
        fall back to an API key. ``None`` reads as a missing API key.
        """
        if credentials is not None:
            selected = credentials
        else:
            assert self._platform_credentials is not None
            selected = self._platform_credentials(provider.api_key_env_var)
        target = platform_target(provider.api_base)
        resolved = await resolve_snapshot(selected, provider.api_base)
        if isinstance(resolved, PlatformCredentialRequired):
            issued = (
                await self._issued_platform_source(
                    provider.name, resolved.observed_revision
                )
                if isinstance(selected, ApiKeyPlatformCredentialProvider)
                and resolved.reason == "rejected"
                else None
            )
            cli_oidc = _is_cli_oidc_provider(selected)
            return _credential_required(
                provider,
                resolved,
                user_token=not isinstance(selected, ApiKeyPlatformCredentialProvider),
                cli_oidc=cli_oidc,
                shell_api_key_ignored=(
                    cli_oidc
                    and self._shell_api_key_ignored(
                        provider.api_key_env_var or "MISTRAL_API_KEY"
                    )
                ),
                rejected_after_send=issued is not None,
                api_key_source=issued.api_key_source if issued is not None else None,
            )
        bearer = resolved.headers.get("Authorization", "").removeprefix("Bearer ")
        revision = _platform_revision(provider.name, resolved.revision)
        if target is not None:
            async with self._lock:
                self._latest_platform_revisions[provider.name] = revision
                self._platform_sources[revision] = _IssuedPlatformSource(
                    provider_name=provider.name,
                    owner=selected,
                    target=target,
                    identity=resolved.identity,
                    api_key_source=resolved.source,
                )
                self._platform_sources.move_to_end(revision)
                while len(self._platform_sources) > _MAX_ISSUED_PLATFORM_SOURCES:
                    evicted_rev, _ = self._platform_sources.popitem(last=False)
                    self._refused_after_refresh.discard(evicted_rev)
        return ProviderCredentialSnapshot(
            token=bearer or None,
            headers=resolved.headers,
            revision=revision,
            api_key_source=resolved.source,
            follow_redirects=resolved.follows_redirects,
        )

    async def _issued_platform_source(
        self, provider_name: str, observed_revision: str | None
    ) -> _IssuedPlatformSource | None:
        if observed_revision is None:
            return None
        revision = _platform_revision(provider_name, observed_revision)
        async with self._lock:
            issued = self._platform_sources.get(revision)
        if issued is None or issued.provider_name != provider_name:
            return None
        return issued

    def _provider_name(self) -> str:
        try:
            return self._select_provider(self._orchestrator.config).name
        except Exception:
            return ""


def _platform_revision(provider_name: str, revision: str) -> str:
    return f"{provider_name}:{revision[:16]}"


def _rejected_user_token_message(
    *,
    cli_oidc: bool,
    shell_api_key_ignored: bool = False,
    env_var: str = "MISTRAL_API_KEY",
) -> str:
    if cli_oidc:
        if shell_api_key_ignored:
            return (
                "Your Mistral sign-in was rejected. "
                "Run `vibe --setup` to sign in again, then retry "
                f"(or use your shell {env_var} with `VIBE_AUTH_MECHANISM=api_key` "
                "for one run or `/logout`)."
            )
        return (
            "Your Mistral sign-in was rejected. "
            "Run `vibe --setup` to sign in again, then retry."
        )
    return "Your Mistral sign-in was rejected. Sign in again and retry."


def _is_cli_oidc_provider(provider: PlatformCredentialProvider) -> bool:
    if isinstance(provider, ApiKeyPlatformCredentialProvider):
        return False
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )

    return isinstance(provider, CliOidcPlatformCredentialProvider)


def _credential_required(
    provider: ProviderConfig,
    required: PlatformCredentialRequired,
    *,
    user_token: bool,
    cli_oidc: bool = False,
    shell_api_key_ignored: bool = False,
    rejected_after_send: bool = False,
    api_key_source: str | None = None,
) -> ProviderAuthRequired | None:
    """Why no platform credential can be sent, in the user's terms.

    A user token (Desktop or CLI sign-in) always asks to sign in again: an API
    key would not help. For an API key, ``None`` keeps the missing-key message.
    """
    reason = required.reason
    if reason == "unauthorized_after_refresh":
        return ProviderAuthRequired(
            reason="rejected",
            provider=provider.name,
            message=UNAUTHORIZED_AFTER_REFRESH_MESSAGE,
        )
    if not user_token and reason == "rejected":
        return ProviderAuthRequired(
            reason="rejected",
            provider=provider.name,
            message=(
                invalid_api_key_message(api_key_source)
                if rejected_after_send
                else (
                    f"The {provider.name} credential was rejected. "
                    "Update the API key and retry."
                )
            ),
        )
    if not user_token and reason not in {"expired", "reauthentication_required"}:
        return None
    auth_reason: ProviderAuthReason = "missing"
    env_var = provider.api_key_env_var or "MISTRAL_API_KEY"
    match reason:
        case "rejected":
            return ProviderAuthRequired(
                reason="rejected",
                provider=provider.name,
                message=_rejected_user_token_message(
                    cli_oidc=cli_oidc,
                    shell_api_key_ignored=shell_api_key_ignored,
                    env_var=env_var,
                ),
            )
        case "expired" | "reauthentication_required":
            if cli_oidc:
                message = (
                    CLI_OIDC_SIGN_IN_EXPIRED_SHELL_IGNORED_MESSAGE
                    if shell_api_key_ignored
                    else CLI_OIDC_SIGN_IN_EXPIRED_MESSAGE
                )
            else:
                message = "Your Mistral sign-in has expired. Sign in again and retry."
            return ProviderAuthRequired(
                reason="expired", provider=provider.name, message=message
            )
        case "transient":
            # Nothing says the sign-in is bad: the credential's owner could
            # not answer, as while the computer sleeps. The Harness waits a
            # while for it before failing the turn as one worth retrying.
            auth_reason = "unavailable"
            message = CREDENTIAL_UNAVAILABLE_MESSAGE
        case "invalid":
            if cli_oidc and shell_api_key_ignored:
                message = (
                    f"Your Mistral sign-in cannot be used for {provider.api_base}. "
                    "Run `vibe --setup` to configure an API key, or use your shell "
                    f"{env_var} with `VIBE_AUTH_MECHANISM=api_key` for one run or "
                    "`/logout`, then retry."
                )
            elif cli_oidc:
                message = (
                    f"Your Mistral sign-in cannot be used for {provider.api_base}. "
                    f"Run `vibe --setup` to configure an API key or set {env_var}, "
                    "then retry."
                )
            else:
                message = (
                    f"Your Mistral sign-in cannot be used for {provider.api_base}. "
                    "Sign in again and retry."
                )
        case "missing":
            message = (
                "You are not signed in to Mistral. "
                "Run `vibe --setup` to sign in, then retry."
                if cli_oidc
                else "You are not signed in to Mistral. Sign in and retry."
            )
        case "credential_unavailable":
            message = (
                "Vibe Desktop has no Mistral sign-in for this session. "
                "Sign in to Vibe Desktop and retry."
            )
    return ProviderAuthRequired(
        reason=auth_reason, provider=provider.name, message=message
    )


def _uses_aws_environment(provider: ProviderConfig) -> bool:
    """Whether ``provider`` signs with the standard AWS variables: a Bedrock
    provider with neither a command nor a key variable.
    """
    return (
        provider.uses_bedrock
        and not provider.uses_credential_command
        and not provider.api_key_env_var
    )


def _missing_credential(provider: ProviderConfig) -> ProviderAuthRequired:
    """Why ``provider`` has no credential, in terms of what it can be given."""
    if _uses_aws_environment(provider):
        message = (
            f"No AWS credentials for {provider.name}. Set credential_command "
            "(for example aws configure export-credentials --profile <name> "
            "--format process), api_key_env_var for a Bedrock API key, or the "
            f"{_AWS_ACCESS_KEY_ID} and {_AWS_SECRET_ACCESS_KEY} environment "
            "variables."
        )
    else:
        env_var = provider.api_key_env_var or "MISTRAL_API_KEY"
        message = str(
            MissingAPIKeyError(
                env_var, provider.name, keyring_error=keyring_read_failure(env_var)
            )
        )
    return ProviderAuthRequired(
        reason="missing", provider=provider.name, message=message
    )


def _conflicting_mistral_key(
    provider: ProviderConfig,
    *,
    selected: PlatformCredentialProvider,
    run_keys: Mapping[str, str] | None,
) -> ProviderAuthRequired | None:
    """Return a clear auth-required error when an explicit per-run Mistral key
    conflicts with an OIDC-configured connection, else ``None``.
    """
    conflict = conflicting_oidc_api_key(
        provider.api_key_env_var, selected=selected, run_keys=run_keys
    )
    if conflict is None:
        return None
    return ProviderAuthRequired(
        reason="rejected", provider=provider.name, message=str(conflict)
    )


def _uses_cli_oidc_without_connection(env_var: str) -> bool:
    from vibe.utils.api_keys import uses_cli_oidc_credential

    return uses_cli_oidc_credential(env_var)


def _active_provider(config: VibeConfigSchema) -> ProviderConfig:
    return config.get_provider_for_model(config.get_active_model())


def _resolve_snapshot(
    provider: ProviderConfig,
    credentials: Mapping[str, str] | None = None,
    *,
    allow_oidc: bool = True,
) -> ProviderCredentialSnapshot | None:
    """Resolve one credential for ``provider``, or ``None`` when none exists.

    ``credentials``, when given, resolve before the process's own keys.

    Runs in a thread: key resolution touches the keyring and the filesystem,
    the Vertex path performs a blocking token refresh, and a credential
    command runs a process.
    """
    if credentials:
        with session_credentials(credentials):
            return _resolve_snapshot(provider, allow_oidc=allow_oidc)
    if provider.uses_vertex:
        # Vertex ignores the configured key and mints a Google ADC token,
        # refreshed process-wide, so "no key configured" is never the answer
        # here — a failure to mint raises and becomes ``ProviderAuthRequired``.
        #
        # Bearer alone: Vertex carries the Anthropic version in the request
        # body, not in a header.
        token = _vertex_access_token()
        return _snapshot(
            provider, token, {"Authorization": f"Bearer {token}"}, api_key_source=None
        )
    if provider.uses_credential_command:
        # The command replaces the key variable. A failed or timed-out run
        # becomes ``ProviderAuthRequired`` ``unavailable``, a command that
        # cannot start or prints no credential ``missing``, both with the
        # command's own message.
        return _command_snapshot(provider)
    if _uses_aws_environment(provider):
        aws = _aws_environment()
        return (
            None
            if aws is None
            else _aws_snapshot(
                provider, aws, api_key_source=f"env var {_AWS_ACCESS_KEY_ID}"
            )
        )

    resolved = resolve_api_key_with_origin(
        provider.api_key_env_var, allow_oidc=allow_oidc
    )
    if not resolved:
        return None
    token, origin = resolved
    # Described here rather than sent as a pair: the Harness owns the sentence,
    # the Host owns what counts as a source.
    return _snapshot(
        provider, token, _headers(provider, token), api_key_source=origin.describe()
    )


def _headers(provider: ProviderConfig, token: str) -> Mapping[str, str]:
    """The scheme-correct authorization headers for ``provider``.

    Mistral and the bearer styles send ``Authorization``, ``anthropic`` sends
    ``x-api-key`` alongside the version it pins, and ``bedrock-anthropic``
    sends a Bedrock API key in ``x-api-key``.
    """
    if provider.backend == Backend.MISTRAL or provider.api_style in _BEARER_STYLES:
        return {"Authorization": f"Bearer {token}"}
    if provider.api_style == "anthropic":
        return {"x-api-key": token, "anthropic-version": ANTHROPIC_VERSION}
    if provider.api_style == "bedrock-anthropic":
        # AWS shows a Bedrock API key in ``x-api-key`` on the /anthropic route.
        return {"x-api-key": token}
    # An unknown style is an OpenAI-compatible endpoint, which takes bearer.
    return {"Authorization": f"Bearer {token}"}


def _snapshot(
    provider: ProviderConfig,
    token: str | None,
    headers: Mapping[str, str],
    *,
    api_key_source: str | None,
    follow_redirects: bool = True,
) -> ProviderCredentialSnapshot:
    return ProviderCredentialSnapshot(
        token=token,
        headers=headers,
        revision=_revision(provider.name, token),
        api_key_source=api_key_source,
        follow_redirects=follow_redirects,
    )


def _command_snapshot(provider: ProviderConfig) -> ProviderCredentialSnapshot:
    """What ``provider``'s credential command printed: a token, or AWS keys."""
    printed = CREDENTIAL_COMMANDS.read(provider.credential_command)
    source = "the provider's credential_command"
    if printed.aws is None:
        token = printed.token or ""
        return _snapshot(
            provider, token, _headers(provider, token), api_key_source=source
        )
    if not provider.uses_bedrock:
        # No adapter of this provider's api_style signs requests, so AWS keys
        # would be sent nowhere and the call would go out unauthenticated.
        raise CredentialCommandError(
            "The credential command printed AWS credentials, which the "
            f"{provider.api_style!r} api_style cannot use. Print a bearer "
            "token, or use the bedrock-anthropic api_style."
        )
    return _aws_snapshot(provider, printed.aws, api_key_source=source)


def _aws_snapshot(
    provider: ProviderConfig, aws: AwsCredentials, *, api_key_source: str
) -> ProviderCredentialSnapshot:
    """AWS credentials the Bedrock adapter signs each request with."""
    material = "\0".join((
        aws.access_key_id,
        aws.secret_access_key,
        aws.session_token or "",
    ))
    return ProviderCredentialSnapshot(
        token=None,
        headers={},
        revision=_revision(provider.name, material),
        api_key_source=api_key_source,
        aws=aws,
    )


def _aws_environment() -> AwsCredentials | None:
    """The standard AWS variables, or ``None`` when the key pair is not set.

    Read on every resolution, so credentials a wrapper re-exports are picked up
    at the next model call.
    """
    values = credential_set(
        (_AWS_ACCESS_KEY_ID, _AWS_SECRET_ACCESS_KEY), (_AWS_SESSION_TOKEN,)
    )
    if values is None:
        return None
    return AwsCredentials(
        access_key_id=values[_AWS_ACCESS_KEY_ID],
        secret_access_key=values[_AWS_SECRET_ACCESS_KEY],
        session_token=values.get(_AWS_SESSION_TOKEN),
    )


def _revision(provider_name: str, token: str | None) -> str:
    """An opaque identifier that changes when the material does.

    A truncated digest: stable while the credential is, and carrying nothing
    from which the credential could be recovered.
    """
    material = token or ""
    return f"{provider_name}:{sha256(material.encode()).hexdigest()[:16]}"


def _vertex_access_token() -> str:
    # Imported lazily so ``google.auth`` stays off the CLI startup path for the
    # users who have no Vertex provider configured. The Harness adapter sends
    # this same process-wide token, so clearing it here is what it sends next.
    from mistralai_vibe_local_harness.vibe.adapters.generic._vertex import (
        VERTEX_CREDENTIALS,
    )

    return VERTEX_CREDENTIALS.access_token


def _clear_vertex_credentials() -> None:
    from mistralai_vibe_local_harness.vibe.adapters.generic._vertex import (
        VERTEX_CREDENTIALS,
    )

    VERTEX_CREDENTIALS.invalidate()
