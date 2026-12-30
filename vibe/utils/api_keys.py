from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
import os
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

from vibe.utils.dotenv_file import DotenvFile, expand_without_mistral_key
from vibe.utils.env_names import lookup, names_ignore_case, without
from vibe.utils.keyring import keyring_read_failure
from vibe.utils.keyring_reads import KeyringReads
from vibe.utils.secrets import holding_secrets
from vibe.utils.session_environment import (
    SessionEnvironment,
    current_session_environment,
    environ_snapshot,
    session_variables,
    using_session_environment,
)

if TYPE_CHECKING:
    from pathlib import Path


class ApiKeySource(StrEnum):
    """The places ``resolve_api_key`` looks, in the order it looks."""

    SESSION = "session"
    ENVIRONMENT = "environment"
    HELD = "held"
    ENV_FILE = "env_file"
    KEYRING = "keyring"


@dataclass(frozen=True, slots=True)
class ApiKeyOrigin:
    """Where one resolved key came from, and under which name.

    ``env_var`` names the key in every source, so it alone cannot say which
    answered. The pair can, and the difference is what a user acts on: an
    environment variable may hold a value they never set, while a ``.env`` or
    keyring key is replaced by running setup again.
    """

    source: ApiKeySource
    env_var: str

    def describe(self) -> str:
        match self.source:
            case ApiKeySource.SESSION:
                return f"the run's credential {self.env_var}"
            case ApiKeySource.ENVIRONMENT:
                return f"env var {self.env_var}"
            case ApiKeySource.HELD:
                return f"the {self.env_var} setup holds in this process"
            case ApiKeySource.ENV_FILE:
                return f"{self.env_var} in $VIBE_HOME/.env"
            case ApiKeySource.KEYRING:
                return "the keyring"


# The credentials of the code running in this context, by environment variable
# name. Asyncio tasks and to_thread workers inherit it, so one process can run
# sessions that each send their own key.
_session_credentials: ContextVar[Mapping[str, str] | None] = ContextVar(
    "session_credentials", default=None
)

# Whether this execution context may consult the CLI OIDC auth mechanism and
# keyring (``ai.mistral.vibe.oidc``). Desktop connections and CLI connections
# bound to API-key mode set this to False so helpers that call
# ``resolve_api_key`` or ``uses_cli_oidc_credential`` never touch the CLI OIDC
# keyring or trigger legacy CLI auth-mechanism inference.
_cli_oidc_allowed: ContextVar[bool] = ContextVar("cli_oidc_allowed", default=True)
_cli_oidc_bound: ContextVar[bool] = ContextVar("cli_oidc_bound", default=False)

# Whether this execution context may resolve ambient ``MISTRAL_API_KEY`` from
# the process environment or OS keyring. Desktop connections set this to False
# because Desktop uses its own sign-in via ``PlatformCredentialProvider`` and
# must never borrow a CLI Mistral API key; third-party provider env vars stay
# unaffected.
_ambient_mistral_api_key_allowed: ContextVar[bool] = ContextVar(
    "ambient_mistral_api_key_allowed", default=True
)


@contextmanager
def connection_api_key_policy(
    *,
    allow_cli_oidc: bool = True,
    cli_oidc_bound: bool = False,
    allow_ambient_mistral_api_key: bool = True,
    environment: SessionEnvironment | None = None,
) -> Iterator[None]:
    """Scope CLI OIDC and ambient ``MISTRAL_API_KEY`` access to one connection.

    Inherited by ``asyncio.create_task`` and ``asyncio.to_thread`` workers so
    multiplexed connections in a single ``vibe-app-server`` process stay
    isolated from one another. ``environment``, the one the connection sent,
    replaces the process environment for what runs inside.
    """
    oidc_token = _cli_oidc_allowed.set(allow_cli_oidc)
    bound_token = _cli_oidc_bound.set(cli_oidc_bound)
    mistral_token = _ambient_mistral_api_key_allowed.set(allow_ambient_mistral_api_key)
    try:
        with using_session_environment(environment):
            yield
    finally:
        _ambient_mistral_api_key_allowed.reset(mistral_token)
        _cli_oidc_bound.reset(bound_token)
        _cli_oidc_allowed.reset(oidc_token)


def _extension_key_fallback() -> bool:
    """Whether persisted keys serve despite an enabled-but-empty OIDC session.

    The VS Code extension's spawn opts its app-server in
    (``VIBE_EXTENSION_KEY_FALLBACK``): a console custom domain's sign-in
    persists plain keys, and with no stored OIDC session those keys are the
    credential, not a stale one to refuse. Every other process keeps the
    CLI's strict refusal contract.
    """
    return os.environ.get("VIBE_EXTENSION_KEY_FALLBACK", "").lower() in {"1", "true"}


@dataclass(frozen=True, slots=True)
class ApiKeyPolicy:
    """The ``connection_api_key_policy`` in effect in a context, kept to apply
    it again where that context is not inherited (a process-wide task).
    """

    allow_cli_oidc: bool
    allow_ambient_mistral_api_key: bool
    environment: SessionEnvironment | None
    cli_oidc_bound: bool = False


def current_api_key_policy() -> ApiKeyPolicy:
    """The API-key policy in effect here: the connection's, else the defaults."""
    return ApiKeyPolicy(
        allow_cli_oidc=_cli_oidc_allowed.get(),
        cli_oidc_bound=_cli_oidc_bound.get(),
        allow_ambient_mistral_api_key=_ambient_mistral_api_key_allowed.get(),
        environment=current_session_environment(),
    )


def using_api_key_policy(policy: ApiKeyPolicy) -> AbstractContextManager[None]:
    """Apply a policy ``current_api_key_policy`` kept, as its connection did."""
    return connection_api_key_policy(
        allow_cli_oidc=policy.allow_cli_oidc,
        cli_oidc_bound=policy.cli_oidc_bound,
        allow_ambient_mistral_api_key=policy.allow_ambient_mistral_api_key,
        environment=policy.environment,
    )


@contextmanager
def session_credentials(values: Mapping[str, str]) -> Iterator[None]:
    """Resolve API keys from ``values`` first, inside this context only.

    ``values`` maps an environment variable name, as a provider's
    ``api_key_env_var`` names it, to its value. They are never written to
    ``os.environ``, and the logs redact them while the context lasts. Must be
    entered and left in the same context, as a ``ContextVar`` is.
    """
    with holding_secrets(values.values()):
        token = _session_credentials.set(MappingProxyType(dict(values)))
        try:
            yield
        finally:
            _session_credentials.reset(token)


def has_session_credential(env_key: str) -> bool:
    """Whether the active ``session_credentials`` scope provides a non-blank
    value for ``env_key``.
    """
    if not env_key:
        return False
    credentials = _session_credentials.get()
    if credentials is None:
        return False
    value = credentials.get(env_key)
    return bool(value and value.strip())


@dataclass(slots=True)
class _ProcessApiKeys:
    """What setup keeps of API keys in one process, and its ``.env`` reader.

    Process-wide by nature: the process's own credentials and the one ``.env``
    of its Vibe home. One per process (``_keys``), the one exception to ADR
    0019. Setup never writes ``os.environ``, which every connection and
    command of the process would inherit. Read and written under ``lock``.
    """

    lock: Lock = field(default_factory=Lock)
    # Keys setup stored that the stores cannot serve, by environment variable
    # name: one nothing could persist, or one a stale ``$VIBE_HOME/.env`` copy
    # setup could not remove would shadow.
    held: dict[str, str] = field(default_factory=dict)
    # Names of the keys setup saved to ``$VIBE_HOME/.env``: a child starts with
    # what the file holds for them now (``child_process_environ``).
    env_file_names: set[str] = field(default_factory=set)
    # Keys setup saved to the keyring, for children only: resolution reads the
    # keyring itself, and a spawn never reads the keyring.
    keyring_for_children: dict[str, str] = field(default_factory=dict)
    dotenv: DotenvFile = field(default_factory=DotenvFile)
    raw_dotenv: DotenvFile = field(
        default_factory=lambda: DotenvFile(interpolate=False)
    )
    # Resolution's keyring reads, kept off an app server's event loop.
    keyring_reads: KeyringReads = field(default_factory=KeyringReads)


# One per process, not a ContextVar: a plain thread and an executor without
# ``copy_context`` read it too.
_keys = _ProcessApiKeys()


def process_keyring_reads() -> KeyringReads:
    """This process's keyring reads for resolution (``KeyringReads``)."""
    return _keys.keyring_reads


def hold_process_api_key(env_key: str, api_key: str) -> None:
    """Use ``api_key`` for ``env_key`` ahead of ``.env`` and the keyring, but
    after a key the parent environment exports, until the process ends or setup
    stores or removes the key again.
    """
    keys = _keys
    with keys.lock:
        keys.held[env_key] = api_key


def note_api_key_saved_to_env_file(env_key: str) -> None:
    """Setup saved ``env_key`` to ``$VIBE_HOME/.env``: children of this process
    get what the file holds for it from now on, unless the shell exports it.
    """
    keys = _keys
    with keys.lock:
        keys.env_file_names.add(env_key)


def note_api_key_saved_to_keyring(env_key: str, api_key: str) -> None:
    """Setup saved ``api_key`` to the keyring for ``env_key``: children of this
    process get it from now on, after a key the shell exports, the key setup
    holds and what ``.env`` holds now. Resolution never reads this copy.
    """
    keys = _keys
    with keys.lock:
        keys.keyring_for_children[env_key] = api_key


def forget_keyring_api_key_for_children(env_key: str) -> None:
    """Setup removed ``env_key`` from the keyring, or tried to: children stop
    getting the copy ``note_api_key_saved_to_keyring`` kept.
    """
    keys = _keys
    with keys.lock:
        keys.keyring_for_children.pop(env_key, None)


def release_process_api_key(env_key: str) -> bool:
    """Forget everything setup keeps in this process for ``env_key``: the key
    it holds, and what it saved for children. Whether a key was held.
    """
    keys = _keys
    with keys.lock:
        keys.env_file_names.discard(env_key)
        keys.keyring_for_children.pop(env_key, None)
        return keys.held.pop(env_key, None) is not None


def held_process_api_key(env_key: str) -> str | None:
    """The key ``hold_process_api_key`` holds for ``env_key``, if any."""
    keys = _keys
    with keys.lock:
        return keys.held.get(env_key)


def inherited_api_key(
    env_key: str, environ: Mapping[str, str] = os.environ
) -> str | None:
    """``env_key`` as the parent environment exported it.

    A value Vibe itself loaded from ``$VIBE_HOME/.env`` at start is not one:
    the file, as it is now, answers for it (``env_file_value``).
    """
    value = environ.get(env_key)
    if not value:
        return None
    # Lazy: ``vibe.core.config`` is too heavy for the startup import path.
    from vibe.core.config import EnvValueOrigin, env_value_origin

    if env_value_origin(env_key) is EnvValueOrigin.VIBE_HOME_ENV_FILE:
        return None
    return value


def env_file_values(path: Path) -> Mapping[str, str] | None:
    """``path``'s values through the one ``.env`` reader: ``None`` when they
    cannot be read (``env_file_value_in`` states what answers then).
    """
    return _keys.dotenv.values(path)


def env_file_value(name: str, environ: Mapping[str, str] = os.environ) -> str | None:
    """``name`` in ``$VIBE_HOME/.env`` as the file is now, under
    ``env_file_value_in``'s rule. Any variable the file sets, not only an API
    key: proxy settings go through here too.
    """
    from vibe.core.paths import GLOBAL_ENV_FILE

    return env_file_value_in(env_file_values(GLOBAL_ENV_FILE.path), name, environ)


def env_file_value_in(
    values: Mapping[str, str] | None, name: str, environ: Mapping[str, str] = os.environ
) -> str | None:
    """``name`` from ``$VIBE_HOME/.env``'s ``values`` as just read.

    The one rule for a file whose values cannot be read (``values`` is
    ``None``): the value loaded from it at start answers. A file that is not a
    regular file (a FIFO such as a 1Password environment file) is never read
    again, so nothing blocks on it or drains it; one that cannot be parsed is
    not parsed again until it changes. A missing file holds nothing.
    """
    if values is not None:
        # Matched as the environment matches names: on Windows a lowercase
        # ``mistral_api_key=`` line is the ``MISTRAL_API_KEY`` it set.
        return lookup(values, name) or None
    from vibe.core.config import EnvValueOrigin, env_value_origin

    if env_value_origin(name) is EnvValueOrigin.VIBE_HOME_ENV_FILE:
        return environ.get(name) or None
    return None


def child_process_environ() -> dict[str, str]:
    """The process environment to start a command or hook with.

    MCP stdio servers don't start from it: they start from the MCP SDK's
    allowlist environment (``get_default_environment``) plus their ``env``.

    ``os.environ`` with each value the ``.env`` loader put there at start
    replaced by what the file holds now: a key a sign-out removed, or one a
    new sign-in moved to the keyring, never reaches a child, and a variable
    edited in the file (a proxy setting) reaches it as edited. A key setup
    stored in this process reaches a child at once, in resolution's order: a
    key the shell exports stays, else the key setup holds, else what
    ``.env`` holds now, else the key setup saved to the keyring (its copy in
    memory: a spawn never reads the keyring). Like resolution, a context that
    may not use the ambient ``MISTRAL_API_KEY`` (a Desktop session) gives its
    children none at all, not setup's copy, the shell's export or the one the
    ``.env`` loader set: this context's policy
    (``connection_api_key_policy``). Never writes ``os.environ``.
    """
    from vibe.core.config import values_loaded_from_env_file
    from vibe.core.paths import GLOBAL_ENV_FILE

    # One read for every variable: a file another process rewrites meanwhile
    # never gives a child values from two versions of it.
    values = env_file_values(GLOBAL_ENV_FILE.path)
    loaded = values_loaded_from_env_file()
    env_file: dict[str, tuple[str | None, str | None]] = {
        name: (value, env_file_value_in(values, name)) for name, value in loaded.items()
    }
    # One version of what setup keeps, read under its lock: a concurrent store
    # or sign-out lands wholly before or after this start.
    keys = _keys
    with keys.lock:
        held = dict(keys.held)
        keyring_copies = dict(keys.keyring_for_children)
        setup_names = held.keys() | keys.env_file_names | keyring_copies.keys()
    ambient_mistral_allowed = _ambient_mistral_api_key_allowed.get()
    for name in setup_names:
        if inherited_api_key(name) is not None:
            continue
        if name == "MISTRAL_API_KEY" and not ambient_mistral_allowed:
            # As in resolution: a Desktop session never borrows the CLI's key.
            continue
        current = (
            held.get(name)
            or env_file_value_in(values, name)
            or keyring_copies.get(name)
        )
        env_file[name] = (loaded.get(name), current)
    environ = environ_with_env_file_now(
        environ_snapshot(), env_file, windows=names_ignore_case()
    )
    if not ambient_mistral_allowed:
        # As in resolution, whatever put it in the process environment: the
        # shell's export or the ``.env`` loader at start.
        return without(environ, "MISTRAL_API_KEY")
    return environ


def environ_with_env_file_now(
    environ: Mapping[str, str],
    env_file: Mapping[str, tuple[str | None, str | None]],
    *,
    windows: bool,
) -> dict[str, str]:
    """``environ`` with each ``.env`` variable (name: its value loaded at
    start, ``None`` if the loader did not set it, and the file's value now,
    ``None`` once removed) set to the file's value now, or dropped. On Windows a name matches whatever its case, as
    the environment there treats names: an ``https_proxy`` line still drops or
    replaces the ``HTTPS_PROXY`` the loader set.
    """
    result = dict(environ)
    for name, (loaded, current) in env_file.items():
        if current == loaded:
            continue
        if windows:
            folded = name.casefold()
            result = {
                key: value for key, value in result.items() if key.casefold() != folded
            }
        else:
            result.pop(name, None)
        if current is not None:
            result[name] = current
    return result


def environment_api_key(
    env_key: str, environ: Mapping[str, str] = os.environ
) -> str | None:
    """``env_key`` as the environment of the session running here exports it.

    With a session environment in effect (a client's, on a shared server):
    its value, which the client's shell set (its launcher leaves ``.env``
    values out); ``environ``, the process's own, another client's terminal,
    is never read. Without one: the parent environment's export
    (``inherited_api_key``).
    """
    environment = current_session_environment()
    if environment is None:
        return inherited_api_key(env_key, environ)
    return environment.get(env_key) or None


def _ambient_key_refused(env_key: str) -> bool:
    return env_key == "MISTRAL_API_KEY" and not _ambient_mistral_api_key_allowed.get()


def _mcp_key_refused(key: str) -> bool:
    return _ambient_key_refused(key) or (
        key == "MISTRAL_API_KEY" and _cli_oidc_bound.get()
    )


def _mcp_mistral_file_key_allowed() -> bool:
    if not is_cli_oidc_allowed() or _extension_key_fallback():
        return True
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        env_auth_mechanism_override,
        read_persisted_auth_mechanism,
        resolve_post_logout_auth_mechanism,
    )

    # With no recorded choice, use the default without probing the keyring.
    mechanism = env_auth_mechanism_override() or read_persisted_auth_mechanism()
    if mechanism is None:
        mechanism = resolve_post_logout_auth_mechanism().mechanism
    return mechanism is AuthMechanism.API_KEY


def mcp_api_key(name: str, *, mistral_endpoint: bool) -> str | None:
    """Resolve a static MCP token without consulting provider stores."""
    key = name.upper() if names_ignore_case() else name
    if _mcp_key_refused(key) or session_variables().get(name) == "":
        return None
    if exported := environment_api_key(name):
        return exported
    if key == "MISTRAL_API_KEY" and not _mcp_mistral_file_key_allowed():
        return None

    environment = current_session_environment()
    if environment is None and not _mcp_key_refused("MISTRAL_API_KEY"):
        return env_file_value(name)
    if (
        environment is not None
        and not key.startswith("MCP_")
        and not (key == "MISTRAL_API_KEY" and mistral_endpoint)
    ):
        return None
    return _scoped_mcp_file_value(name, environment)


def _scoped_mcp_file_value(
    name: str, environment: SessionEnvironment | None
) -> str | None:
    from dotenv.variables import parse_variables

    from vibe.core.paths import GLOBAL_ENV_FILE

    values = _keys.raw_dotenv.values(GLOBAL_ENV_FILE.path)
    if environment is None:
        return _private_mcp_file_value(name, values)
    if values is None or not (value := lookup(values, name)):
        return None
    variables = environment.vars
    if _mcp_key_refused("MISTRAL_API_KEY"):
        variables = SessionEnvironment.from_client(
            without(variables, "MISTRAL_API_KEY")
        ).vars
    return "".join(atom.resolve(variables) for atom in parse_variables(value)) or None


def _private_mcp_file_value(name: str, values: Mapping[str, str] | None) -> str | None:
    from vibe.core.config import values_loaded_from_env_file

    if values is None:
        return (
            lookup(values_loaded_from_env_file(without_mistral_key=True), name) or None
        )
    value = lookup(values, name)
    if not value or "${" not in value:
        return value or None

    loaded = values_loaded_from_env_file()
    shell = {
        key: val
        for key, val in environ_snapshot().items()
        if lookup(loaded, key) is None
    }
    return lookup(expand_without_mistral_key(values.items(), shell), name) or None


def api_key_sources(
    env_key: str,
    *,
    env_file: Callable[[], str | None],
    keyring: Callable[[], str | None],
    environ: Mapping[str, str] = os.environ,
) -> Iterator[tuple[ApiKeySource, str]]:
    """Every source outside a session that holds ``env_key``, in precedence
    order: the environment's export (``environment_api_key``: a client's on a
    shared server, else the parent's), the key setup holds in this process,
    ``$VIBE_HOME/.env`` as it is now (``env_file``), then the keyring
    (``keyring``).

    The one statement of the precedence. Resolution sends the first source;
    ``/status``, ``setup/status`` and sign-out render the list. Lazy: a source
    is read only when the caller asks past the ones before it, so resolution
    touches neither the file nor the keyring while an earlier source answers,
    and a caller that probed them already passes what it found.
    """
    for source, read in _source_readers(
        env_key, env_file=env_file, keyring=keyring, environ=environ
    ):
        if value := read():
            yield source, value


def credential_set(
    required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> dict[str, str] | None:
    """Variables that make one credential together (an AWS key pair and its
    session token), all from one source: the first, in ``api_key_sources``'
    order, that holds every ``required`` name. ``optional`` names are read
    from that source only: mixing sources would send one source's key with
    another's secret or token. ``None`` when no source holds them all.
    """
    names = (*required, *optional)
    readers = [
        _source_readers(
            name,
            env_file=partial(env_file_value, name),
            keyring=partial(process_keyring_reads().read, name),
        )
        for name in names
    ]
    for position in range(len(readers[0])):
        found: dict[str, str] = {}
        for index, name in enumerate(names):
            value = readers[index][position][1]()
            if value:
                found[name] = value
            elif index < len(required):
                break
        else:
            return found
    return None


def _source_readers(
    env_key: str,
    *,
    env_file: Callable[[], str | None],
    keyring: Callable[[], str | None],
    environ: Mapping[str, str] = os.environ,
) -> tuple[tuple[ApiKeySource, Callable[[], str | None]], ...]:
    """Each source outside a session that may hold ``env_key``, in precedence
    order, with how to read it there.
    """
    return (
        (ApiKeySource.ENVIRONMENT, lambda: environment_api_key(env_key, environ)),
        (ApiKeySource.HELD, lambda: held_process_api_key(env_key)),
        (ApiKeySource.ENV_FILE, env_file),
        (ApiKeySource.KEYRING, keyring),
    )


def is_cli_oidc_allowed() -> bool:
    """Whether the current execution context may consult the CLI OIDC session."""
    return _cli_oidc_allowed.get()


def uses_cli_oidc_credential(env_key: str, *, entrypoint: str | None = None) -> bool:
    """Whether ``env_key`` resolves from the CLI OIDC session, never an API key.

    Shared by resolution and ``/status``, so the reported source cannot claim
    an API-key source that resolution never reads. Respects the persisted
    setup auth mechanism over the rollout flag.
    """
    if env_key != "MISTRAL_API_KEY" or not _cli_oidc_allowed.get():
        return False
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        effective_cli_auth_mechanism,
    )

    return effective_cli_auth_mechanism(entrypoint=entrypoint) is AuthMechanism.OIDC


def resolve_api_key_with_origin(
    env_key: str, *, allow_oidc: bool = True
) -> tuple[str, ApiKeyOrigin] | None:
    """The key for ``env_key`` and where it was read from, or ``None``.

    The session's credentials, then ``api_key_sources``' first source, so a
    key and its reported origin can never disagree. The ``.env`` and keyring
    reads go through process-wide caches, and each happens only when the
    sources before it hold nothing: ``.env`` is parsed again only when it
    changes, but an I/O error reading it is retried on every call, and a
    failed keyring read is kept until its failure entry expires. A key setup
    stores or removes is seen at the next call, in every connection of the
    process.

    When ``allow_oidc`` is ``False``, the CLI OIDC session is bypassed and
    API-key sources are resolved directly (used by connections explicitly
    bound to API-key mode).
    """
    if not env_key:
        return None
    if (
        allow_oidc
        and uses_cli_oidc_credential(env_key)
        and not _extension_key_fallback()
    ):
        return None
    credentials = _session_credentials.get()
    if credentials is not None and (token := credentials.get(env_key)):
        return token, ApiKeyOrigin(ApiKeySource.SESSION, env_key)
    if _ambient_key_refused(env_key):
        return None
    first = next(
        api_key_sources(
            env_key,
            env_file=lambda: env_file_value(env_key),
            keyring=lambda: process_keyring_reads().read(env_key),
        ),
        None,
    )
    if first is None:
        return None
    source, token = first
    return token, ApiKeyOrigin(source, env_key)


def keyring_read_problem(env_key: str) -> str | None:
    """Why the keyring gave no answer for ``env_key`` that it may yet give:
    its read failed, or a read the event loop left to a thread
    (``KeyringReads``) has not answered yet. ``None`` once it answered.
    """
    if (failure := keyring_read_failure(env_key)) is not None:
        return failure
    if process_keyring_reads().pending(env_key):
        return "it has not answered yet"
    return None


def resolve_api_key(env_key: str, *, allow_oidc: bool = True) -> str | None:
    resolved = resolve_api_key_with_origin(env_key, allow_oidc=allow_oidc)
    return resolved[0] if resolved else None


def has_resolved_credential(env_key: str) -> bool:
    """Whether ``env_key`` has a credential to send: a stored CLI OIDC
    session when CLI OIDC is active for ``env_key``, otherwise an API key.
    """
    if not env_key:
        return False
    if uses_cli_oidc_credential(env_key):
        from vibe.setup.auth._oidc_runtime import has_stored_oidc_session

        return has_stored_oidc_session()
    return resolve_api_key(env_key) is not None


class _CredentialProvider(Protocol):
    @property
    def api_key_env_var(self) -> str: ...

    @property
    def uses_mistral_connection(self) -> bool: ...


def provider_uses_cli_oidc(provider: _CredentialProvider) -> bool:
    """Whether ``provider`` resolves its credential from the CLI OIDC session."""
    return provider.uses_mistral_connection and uses_cli_oidc_credential(
        provider.api_key_env_var
    )


def has_provider_credential(provider: _CredentialProvider) -> bool:
    """Whether ``provider`` has a usable credential.

    An empty ``api_key_env_var`` names no secret to resolve (returns ``True``).
    CLI OIDC is consulted only for Mistral-connection providers; all other
    providers (including generic proxies reusing ``MISTRAL_API_KEY``) resolve
    an API key directly with ``allow_oidc=False``.
    """
    env_var = provider.api_key_env_var
    if not env_var:
        return True
    if provider_uses_cli_oidc(provider):
        return has_resolved_credential(env_var)
    return resolve_api_key(env_var, allow_oidc=False) is not None
