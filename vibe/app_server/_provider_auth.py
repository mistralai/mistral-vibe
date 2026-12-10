"""Builds the redacted provider-auth snapshot behind ``providerAuth/read``.

A read-only view for ``/status``: it inspects credential *sources* — never
sends a provider request, never resolves Google ADC, and never lets credential
material or a raw storage error into the view. The precedence itself lives in
``api_key_sources``, which resolution also consumes; this module renders it
without restating it. Where the CLI OIDC sign-in replaces the API key
(``uses_cli_oidc_credential``), no API-key source is inspected: the sign-in is
the only source resolution reads. The predicate is resolution's own, not the
connection's (``uses_cli_oidc``): in OIDC mode no connection ever reads an
API-key source for ``MISTRAL_API_KEY``, so none is ever reported as in use.
The view describes a CLI connection (``/status``, ``/whoami``, ``--setup``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping
import concurrent.futures
from dataclasses import dataclass
import hmac
from pathlib import Path
import re
import threading
from typing import Final
import unicodedata
from urllib.parse import urlsplit

from keyring.errors import KeyringError

from vibe.app_server.provider_auth import (
    ProviderAuthKind,
    ProviderAuthView,
    ProviderCredentialSourceKind,
    ProviderCredentialSourceState,
    ProviderCredentialSourceView,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config.models import ModelConfig, ProviderConfig
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.observability.logging import logger
from vibe.utils.api_keys import (
    ApiKeySource,
    api_key_sources,
    env_file_value_in,
    env_file_values,
    environment_api_key,
    held_process_api_key,
    uses_cli_oidc_credential,
)
from vibe.utils.keyring import probe_api_key_from_keyring
from vibe.utils.session_environment import session_variables
from vibe.utils.url import display_url

__all__ = [
    "SourceProbe",
    "active_credential_source",
    "build_provider_auth_view",
    "exports_same_key",
    "read_provider_auth",
    "sanitize_api_base",
]

# A hanging source (blocking FIFO, wedged keychain) must not hold the command
# open: each probe gets its own deadline, and the two run concurrently.
_SOURCE_DEADLINE_SECONDS = 1.0

# Daemon threads, not ``asyncio.to_thread``'s shared executor: a timed-out
# probe is abandoned, and only a daemon can be abandoned without hanging
# interpreter shutdown. The permits bound the leak: once all are held by
# wedged probes, further probes report unavailable without waiting.
_PROBE_PERMITS = threading.BoundedSemaphore(4)
_PROBE_THREAD_NAME = "vibe-credential-probe"

_REDACTED = "[redacted]"


def _has_control_characters(value: str) -> bool:
    # Control characters (C0, DEL, and the C1 range) can move a cursor or
    # clear a screen; they have no business in a URL the user reads.
    return any(unicodedata.category(char) == "Cc" for char in value)


def _secret_pattern(secret: str) -> str:
    """A pattern matching ``secret`` raw or in any percent-encoded spelling.

    A pasted base can encode the credential with any hex case and can
    percent-encode characters ``quote`` leaves bare (RFC 3986 unreserved), so
    each character matches its raw form or its UTF-8 percent encoding. A space
    also matches ``+``, the form-style spelling a pasted value can carry. A
    secret from a shell value that is not valid UTF-8 carries surrogate
    escapes: each matches the byte it stands for.
    """
    parts = []
    for char in secret:
        raw = char.encode("utf-8", "surrogateescape")
        encoded = "".join(f"%{byte:02x}" for byte in raw)
        alternatives = [re.escape(char), encoded]
        if char == " ":
            alternatives.append(r"\+")
        parts.append(f"(?:{'|'.join(alternatives)})")
    return "".join(parts)


def _redact_secrets(value: str, secrets: Collection[str]) -> str:
    # Longest first: a secret that contains another secret as a substring must
    # redact whole, or the shorter one would split its occurrences and leave
    # the remainder on screen.
    for secret in sorted(secrets, key=len, reverse=True):
        if not secret:
            continue
        # Case-insensitive so a lookalike credential redacts too — the safe
        # direction for a display path.
        value = re.sub(_secret_pattern(secret), _REDACTED, value, flags=re.IGNORECASE)
    return value


def sanitize_api_base(api_base: str, secrets: Collection[str]) -> str | None:
    """The displayable API base, or ``None`` when it is not displayable.

    Keeps the HTTP or HTTPS scheme, host, optional port, and path. Usernames,
    passwords, query parameters, and fragments are dropped, and any known
    credential value is redacted in raw or URL-encoded form.
    """
    try:
        parsed = urlsplit(api_base)
        destination = display_url(parsed)
    except ValueError:
        # ``display_url`` re-reads the port, so an invalid one lands here.
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    destination = _redact_secrets(destination, secrets)
    if _has_control_characters(destination):
        return None
    return destination


@dataclass(frozen=True, slots=True)
class SourceProbe:
    """One source's inspection result.

    ``value`` is the credential resolution would read from the source
    (``None`` when none); ``unavailable`` means the source could not be
    inspected now. Both can hold: a ``.env`` file that cannot be read again
    still serves the value loaded from it at start. The value never leaves
    this module: only presence, and whether it equals the in-use key, feed
    the view.
    """

    value: str | None = None
    unavailable: bool = False


# A checked-and-empty probe: the builder's default for callers that inspect no
# sources (the non-API-key kinds).
_EMPTY_PROBE = SourceProbe()
_UNAVAILABLE_PROBE = SourceProbe(unavailable=True)


def probe_env_file(path: Path, env_var: str) -> SourceProbe:
    """Inspect a ``.env`` file for ``env_var`` without touching the process.

    It reads through ``env_file_values`` and ``env_file_value_in``, as
    resolution does, so the in-use source cannot drift from what a model call
    sends. A file whose values cannot be read is unavailable: one that is not
    a regular file (a FIFO, never read again) or cannot be parsed or opened;
    the value loaded from it at start, which resolution then serves, is its
    value. A missing file, or one inside a directory that cannot be listed,
    reads as checked-and-empty.
    """
    values = env_file_values(path)
    return SourceProbe(
        value=env_file_value_in(values, env_var), unavailable=values is None
    )


def probe_keyring(env_var: str) -> SourceProbe:
    """Inspect the OS keyring for ``env_var``, distinguishing absent from unreadable.

    The cache-answer semantics (a cached value serves without touching the
    backend, so the probe reports the view resolution would act on) live on
    ``probe_api_key_from_keyring`` — the one place that owns them.
    """
    try:
        return SourceProbe(value=probe_api_key_from_keyring(env_var))
    except KeyringError:
        return SourceProbe(unavailable=True)


def probe_cli_oidc() -> SourceProbe:
    """Inspect the CLI OIDC sign-in, distinguishing signed out from unreadable.

    ``read_stored_oidc_tokens`` answers the matching stored session when one
    exists for the configured issuer, client, and audience, and ``None`` when
    none is stored. Unreadable storage and an invalid OIDC configuration
    report the sign-in unavailable: signing in would hit the same error, so it
    is not "signed out". Resolution reads the same session but treats either
    error as no credential.
    """
    from vibe.setup.auth._oidc_config import OidcError
    from vibe.setup.auth._oidc_credentials import OidcStorageError
    from vibe.setup.auth._oidc_runtime import read_stored_oidc_tokens

    try:
        tokens = read_stored_oidc_tokens()
    except (OidcError, OidcStorageError):
        return SourceProbe(unavailable=True)
    return SourceProbe(value="cli_oidc" if tokens is not None else None)


def _auth_kind(provider: ProviderConfig) -> ProviderAuthKind:
    if provider.uses_vertex:
        return ProviderAuthKind.GOOGLE_ADC
    if provider.uses_credential_command:
        return ProviderAuthKind.CREDENTIAL_COMMAND
    if provider.uses_bedrock and not provider.api_key_env_var:
        return ProviderAuthKind.AWS_ENVIRONMENT
    if not provider.api_key_env_var:
        return ProviderAuthKind.NONE
    return ProviderAuthKind.API_KEY


def _same_key(left: str, right: str) -> bool:
    """Whether two credential values are the same key, in constant time.

    A shell value that is not valid UTF-8 reaches ``os.environ`` with
    surrogate escapes; ``surrogateescape`` encodes it back to its bytes
    instead of raising.
    """
    return hmac.compare_digest(
        left.encode("utf-8", "surrogateescape"),
        right.encode("utf-8", "surrogateescape"),
    )


def exports_same_key(env_var: str, value: str) -> bool:
    """Whether the shell exports ``value`` as ``env_var``: the session
    environment in effect (a client's, on a shared server), else the
    process's.

    A key setup stores while the shell exports the same one is not shadowed
    by it: unsetting the export would send the same key. A client's export
    counts even when this process loaded the same variable from ``.env`` at
    start (``environment_api_key``).
    """
    exported = environment_api_key(env_var, _environ())
    return exported is not None and _same_key(exported, value)


def _shadowed_sources(
    probe: SourceProbe,
    kind: ProviderCredentialSourceKind,
    in_use_value: str | None = None,
) -> list[ProviderCredentialSourceView]:
    """A source that is not the active one: listed when it holds a credential
    or cannot be inspected. A checked, empty source is omitted. It is marked
    ``same_as_in_use`` when it holds ``in_use_value``; only the flag leaves.
    """
    if probe.unavailable:
        return [
            ProviderCredentialSourceView(
                kind=kind, state=ProviderCredentialSourceState.UNAVAILABLE
            )
        ]
    if probe.value is not None:
        same = in_use_value is not None and _same_key(probe.value, in_use_value)
        return [ProviderCredentialSourceView(kind=kind, same_as_in_use=same)]
    return []


def _cli_oidc_sources(probe: SourceProbe) -> list[ProviderCredentialSourceView]:
    """The source list while the CLI OIDC sign-in replaces the API key.

    Resolution reads no API-key source then, so none is listed: the sign-in is
    in use, could not be inspected (unreadable storage, invalid configuration,
    or a probe past its deadline), or the list is empty (signed out).
    """
    if probe.unavailable:
        return [
            ProviderCredentialSourceView(
                kind=ProviderCredentialSourceKind.CLI_OIDC,
                state=ProviderCredentialSourceState.UNAVAILABLE,
            )
        ]
    if probe.value is None:
        return []
    return [
        ProviderCredentialSourceView(
            kind=ProviderCredentialSourceKind.CLI_OIDC,
            state=ProviderCredentialSourceState.IN_USE,
        )
    ]


_SOURCE_KINDS: Final = {
    ApiKeySource.ENVIRONMENT: ProviderCredentialSourceKind.PROCESS_ENV,
    # The wire has no kind for a key setup holds in this process: it is the
    # process's own, as telemetry reports it. ``/status`` marks it
    # ``held_by_setup``.
    ApiKeySource.HELD: ProviderCredentialSourceKind.PROCESS_ENV,
    ApiKeySource.ENV_FILE: ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
    ApiKeySource.KEYRING: ProviderCredentialSourceKind.OS_KEYRING,
}


def _api_key_sources(
    *,
    env_var: str,
    environ: Mapping[str, str],
    env_file_probe: SourceProbe,
    keyring_probe: SourceProbe,
) -> list[ProviderCredentialSourceView]:
    """The ordered source list for an API-key provider.

    The in-use source is ``api_key_sources``' first, the precedence
    resolution consumes, fed the probed values: it cannot drift from what a
    model call sends. The sources it shadows follow in precedence order,
    including a key setup holds behind a shell export: unsetting the export
    sends that one, not a store's. An empty list is the "no source available"
    state.
    """
    found = api_key_sources(
        env_var,
        environ=environ,
        env_file=lambda: env_file_probe.value,
        keyring=lambda: keyring_probe.value,
    )
    first = next(found, None)
    active = None if first is None else _SOURCE_KINDS[first[0]]
    held = first is not None and first[0] is ApiKeySource.HELD
    in_use_value = None if first is None else first[1]

    shadowed: list[ProviderCredentialSourceView] = []
    if first is not None and first[0] is ApiKeySource.ENVIRONMENT:
        second = next(found, None)
        if second is not None and second[0] is ApiKeySource.HELD:
            shadowed.append(
                ProviderCredentialSourceView(
                    kind=ProviderCredentialSourceKind.PROCESS_ENV,
                    held_by_setup=True,
                    same_as_in_use=_same_key(second[1], first[1]),
                )
            )
    if active is not ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE:
        shadowed.extend(
            _shadowed_sources(
                env_file_probe,
                ProviderCredentialSourceKind.VIBE_HOME_ENV_FILE,
                in_use_value,
            )
        )
    if active is not ProviderCredentialSourceKind.OS_KEYRING:
        shadowed.extend(
            _shadowed_sources(
                keyring_probe, ProviderCredentialSourceKind.OS_KEYRING, in_use_value
            )
        )
    if active is None:
        return shadowed
    return [
        ProviderCredentialSourceView(
            kind=active, state=ProviderCredentialSourceState.IN_USE, held_by_setup=held
        ),
        *shadowed,
    ]


def _sources(
    *,
    env_var: str,
    environ: Mapping[str, str],
    env_file_probe: SourceProbe,
    keyring_probe: SourceProbe,
    cli_oidc_probe: SourceProbe | None,
) -> list[ProviderCredentialSourceView]:
    """The source list for an API-key provider: the CLI OIDC sign-in alone
    when it was probed (it replaces the API key), the API-key sources otherwise.
    """
    if cli_oidc_probe is not None:
        return _cli_oidc_sources(cli_oidc_probe)
    return _api_key_sources(
        env_var=env_var,
        environ=environ,
        env_file_probe=env_file_probe,
        keyring_probe=keyring_probe,
    )


def build_provider_auth_view(
    model: ModelConfig,
    provider: ProviderConfig,
    *,
    environ: Mapping[str, str],
    env_file_probe: SourceProbe = _EMPTY_PROBE,
    keyring_probe: SourceProbe = _EMPTY_PROBE,
    cli_oidc_probe: SourceProbe | None = None,
    shell_api_key_ignored: bool = False,
) -> ProviderAuthView:
    """Project one active provider into the redacted public view.

    The probes must describe ``provider``'s own ``api_key_env_var``: the
    caller resolves the provider once and passes it here, so the source list
    and the redaction set cannot be built against a provider other than the
    one that was probed. ``_probe_provider_sources`` returns them in the
    shape this expects.
    """
    kind = (
        ProviderAuthKind.API_KEY if cli_oidc_probe is not None else _auth_kind(provider)
    )
    env_var = provider.api_key_env_var

    # The environment credential and the key setup holds are redacted for
    # every kind: an ADC provider never sends the configured key, but a base
    # pasted with it still shows credential material. The file and keyring
    # values join the set only where they were probed.
    secrets: list[str] = []
    if env_var and (value := environ.get(env_var)):
        secrets.append(value)
    if env_var and (held := held_process_api_key(env_var)):
        secrets.append(held)
    sources: list[ProviderCredentialSourceView] = []
    if kind is ProviderAuthKind.API_KEY:
        if env_file_probe.value is not None:
            secrets.append(env_file_probe.value)
        if keyring_probe.value is not None:
            secrets.append(keyring_probe.value)
        sources = _sources(
            env_var=env_var,
            environ=environ,
            env_file_probe=env_file_probe,
            keyring_probe=keyring_probe,
            cli_oidc_probe=cli_oidc_probe,
        )

    return ProviderAuthView(
        model_display_name=model.display_name or model.alias,
        provider_name=provider.name,
        api_base=sanitize_api_base(provider.api_base, secrets),
        auth_kind=kind,
        api_key_env_var=env_var or None,
        env_file_path=(
            str(GLOBAL_ENV_FILE.path) if kind is ProviderAuthKind.API_KEY else None
        ),
        sources=sources,
        shell_api_key_ignored=shell_api_key_ignored and cli_oidc_probe is not None,
    )


async def _probe_with_deadline(
    probe: Callable[[], SourceProbe],
    permits: threading.BoundedSemaphore | None = None,
    *,
    unavailable: SourceProbe = _UNAVAILABLE_PROBE,
) -> SourceProbe:
    """``probe``'s answer, or ``unavailable`` when it cannot answer in time."""
    # A timed-out thread cannot be cancelled and is abandoned: a wedged
    # source leaks one blocked daemon thread per read. Accepted — holding
    # the command open instead is worse, and a daemon cannot block exit.
    if permits is None:
        permits = _PROBE_PERMITS
    if not permits.acquire(blocking=False):
        return unavailable
    result: concurrent.futures.Future[SourceProbe] = concurrent.futures.Future()
    threading.Thread(
        target=_run_probe,
        args=(probe, result, permits),
        name=_PROBE_THREAD_NAME,
        daemon=True,
    ).start()
    try:
        # ``wrap_future`` moves the answer to the loop and swallows the two
        # late-arrival cases itself: a loop already closed at interpreter
        # exit, and a deadline that already cancelled the future.
        return await asyncio.wait_for(
            asyncio.wrap_future(result), timeout=_SOURCE_DEADLINE_SECONDS
        )
    except TimeoutError:
        return unavailable
    except Exception as exc:
        # The exception type is all the log gets: a storage error's text is not
        # ours to republish, and it must never reach output or telemetry.
        logger.debug(
            "Provider credential source inspection failed (%s)", type(exc).__name__
        )
        return unavailable


def _run_probe(
    probe: Callable[[], SourceProbe],
    result: concurrent.futures.Future[SourceProbe],
    permits: threading.BoundedSemaphore,
) -> None:
    try:
        if not result.set_running_or_notify_cancel():
            return
        try:
            result.set_result(probe())
        except Exception as exc:
            result.set_exception(exc)
    finally:
        # A wedged probe never releases its permit — that is the bound on the
        # leak — so release happens only once the probe has answered.
        permits.release()


def _environ() -> Mapping[str, str]:
    """The variables ``/status`` reads and redacts: the session environment in
    effect (a client's, on a shared server) in place of the process's, else
    the process's.
    """
    return session_variables()


async def read_provider_auth(
    config: VibeConfigSchema, *, uses_cli_oidc: bool | None = None
) -> ProviderAuthView:
    """The ``/status`` snapshot: source inspection off the event loop, no network."""
    model = config.get_active_model()
    provider = config.get_provider_for_model(model)
    if (
        _auth_kind(provider) is not ProviderAuthKind.API_KEY
        and uses_cli_oidc is not True
    ):
        return build_provider_auth_view(model, provider, environ=_environ())
    env_file_probe, keyring_probe, cli_oidc_probe = await _probe_provider_sources(
        provider.api_key_env_var, uses_cli_oidc=uses_cli_oidc
    )
    shell_api_key_ignored = False
    if cli_oidc_probe is not None:
        from vibe.setup.auth._auth_mechanism import is_shell_api_key_ignored

        shell_api_key_ignored = is_shell_api_key_ignored(provider.api_key_env_var)
    return build_provider_auth_view(
        model,
        provider,
        environ=_environ(),
        env_file_probe=env_file_probe,
        keyring_probe=keyring_probe,
        cli_oidc_probe=cli_oidc_probe,
        shell_api_key_ignored=shell_api_key_ignored,
    )


async def active_credential_source(
    provider: ProviderConfig, *, uses_cli_oidc: bool | None = None
) -> ProviderCredentialSourceKind | None:
    """The source of ``provider``'s stored credential, for ``setup/status``.

    A key setup holds in this process is reported as the later store holding
    the same key, else the next store, never ``process_env``. Setup holds the
    key it just saved to the keyring when removing an older ``.env`` copy
    failed: that is the keyring's key, and the wizard reads ``process_env`` as
    "set in your shell", which nothing exported. ``/status``
    (``build_provider_auth_view``) still names the held key, as
    ``process_env``, as the one in use.
    """
    if (
        _auth_kind(provider) is not ProviderAuthKind.API_KEY
        and uses_cli_oidc is not True
    ):
        return None
    env_file_probe, keyring_probe, cli_oidc_probe = await _probe_provider_sources(
        provider.api_key_env_var, uses_cli_oidc=uses_cli_oidc
    )
    if cli_oidc_probe is not None:
        in_use = (
            source
            for source in _cli_oidc_sources(cli_oidc_probe)
            if source.state is ProviderCredentialSourceState.IN_USE
        )
        return next((source.kind for source in in_use), None)
    found = list(
        api_key_sources(
            provider.api_key_env_var,
            environ=_environ(),
            env_file=lambda: env_file_probe.value,
            keyring=lambda: keyring_probe.value,
        )
    )
    if not found:
        return None
    source, value = found[0]
    if source is ApiKeySource.HELD:
        later = found[1:]
        same = [later_source for later_source, v in later if v == value]
        candidates = same or [later_source for later_source, _ in later]
        if not candidates:
            return None
        source = candidates[0]
    return _SOURCE_KINDS[source]


async def _probe_provider_sources(
    env_var: str, *, uses_cli_oidc: bool | None = None
) -> tuple[SourceProbe, SourceProbe, SourceProbe | None]:
    """The ``.env``, keyring, and CLI OIDC probes for ``env_var``.

    Where the CLI OIDC sign-in replaces the API key, only the sign-in is
    inspected: resolution reads no API-key source then, so none is touched.
    When ``uses_cli_oidc`` is passed (from a connection's bound mechanism),
    it decides instead of global state so concurrent setup or flag changes
    cannot make ``/status`` disagree with what the connection actually sends.
    """
    cli_oidc = (
        uses_cli_oidc
        if uses_cli_oidc is not None
        else uses_cli_oidc_credential(env_var)
    )
    if cli_oidc:
        cli_oidc_probe = await _probe_with_deadline(probe_cli_oidc)
        return _EMPTY_PROBE, _EMPTY_PROBE, cli_oidc_probe
    env_file_probe, keyring_probe = await asyncio.gather(
        _probe_with_deadline(
            lambda: probe_env_file(GLOBAL_ENV_FILE.path, env_var),
            # A file past its deadline cannot be read now either: the value
            # loaded from it at start answers, as for a FIFO.
            unavailable=SourceProbe(
                value=env_file_value_in(None, env_var), unavailable=True
            ),
        ),
        _probe_with_deadline(lambda: probe_keyring(env_var)),
    )
    return env_file_probe, keyring_probe, None
