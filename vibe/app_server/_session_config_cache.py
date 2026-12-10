"""Session config builds, reused while what they read is unchanged.

A build reads the user config file and its ``config.d`` fragments, the project
config file, the trust store, the environment, the org config the process
holds, and the cached experiment variants and model catalog. Every session read
builds one, and Desktop reads once per sidebar query, so without reuse a single
refresh repeats the same build several times.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable, Mapping
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import time

from vibe.app_server._experiments_service import ExperimentsService
from vibe.app_server._model_catalog_service import ModelCatalogService
from vibe.app_server._org_config_service import OrgConfigKey, OrgConfigService
from vibe.app_server._remote_value_service import PrincipalVersionSnapshot
from vibe.app_server._sign_in_endpoints import sign_in_endpoints
from vibe.core.config import VibeConfigSchema
from vibe.core.config.admin_config import AdminConfigApplyResult
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layers.fragments import list_config_fragments
from vibe.core.config.layers.project import (
    ProjectConfigLayer,
    project_config_candidates,
)
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.paths import EXPERIMENT_EVAL_CACHE_FILE, MODEL_CATALOG_CACHE_FILE
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    CachedPrincipal,
    PlatformCredentialFactory,
)
from vibe.core.platform_auth._mistral import default_platform_credentials
from vibe.core.telemetry.send import mistral_credential_cache_key
from vibe.utils.io import file_signature
from vibe.utils.session_environment import (
    current_session_environment,
    fallback_cwd,
    session_environ,
    session_variables,
)

# A backstop for what the inputs cannot see change: the cached variants and
# catalog expire after days, which no file signature shows.
_MAX_AGE_S = 5 * 60
_MAX_ENTRIES = 64


@dataclass(frozen=True, slots=True)
class SessionConfigKey:
    cwd: Path
    principal: str | None
    sources: tuple[str, ...]
    trust_fingerprint: str
    overrides_json: str
    org_config: bool
    user_config_hash: str
    # The server the connection signed in to: it moves the endpoints, and its
    # principal is not known before the first request.
    sign_in_audience: str | None = None
    # The client environment the config is built with (a shared server):
    # clients with different ones keep their own entries instead of
    # invalidating each other's. ``""``: the process's environment.
    environment_hash: str = ""

    @classmethod
    def of(
        cls,
        cwd: Path,
        overrides: dict[str, object],
        *,
        org_config: bool,
        harness_files: HarnessFilesManager | None = None,
        credentials: PlatformCredentialFactory | None = None,
    ) -> SessionConfigKey:
        resolved_cwd = cwd.expanduser().resolve()
        return cls(
            cwd=resolved_cwd,
            principal=principal_for_credentials(credentials),
            sources=tuple(harness_files.sources) if harness_files is not None else (),
            trust_fingerprint=_trust_fingerprint(resolved_cwd, harness_files),
            overrides_json=json.dumps(overrides, sort_keys=True),
            org_config=org_config,
            user_config_hash=_user_config_hash(harness_files),
            sign_in_audience=_sign_in_audience(credentials),
            environment_hash=_environment_hash(),
        )


def _environment_hash() -> str:
    """A digest of the client environment in effect, ``""`` without one."""
    if current_session_environment() is None:
        return ""
    items = sorted(session_environ().items())
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class BuiltSessionConfig:
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema]
    # The config before the org config applied: the org config can change the
    # provider and endpoint its own key is made of.
    pre_org_config: VibeConfigSchema
    org_config_key: OrgConfigKey | None
    org_config_tried: str | None
    org_config_failure: AdminConfigApplyResult | None


@dataclass(frozen=True, slots=True)
class _Entry:
    inputs: Hashable
    credential: str | None
    layers_version: tuple[int, int]
    built: BuiltSessionConfig
    built_at: float


_LayersSnapshot = tuple[
    PrincipalVersionSnapshot | None, PrincipalVersionSnapshot | None
]


@dataclass(frozen=True, slots=True)
class BuildSnapshot:
    inputs: Hashable
    layers_snapshot: _LayersSnapshot
    built_at: float
    started_seq: int


@dataclass(frozen=True, slots=True)
class _Flight:
    inputs: Hashable
    layers_snapshot: _LayersSnapshot
    started_seq: int
    credentials: PlatformCredentialFactory | None
    task: asyncio.Task[_Entry]


class SessionConfigCache:
    """Hands out copies, never the build it keeps: a session writes its
    orchestrator, and a read restoring pins writes the read's.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: OrderedDict[SessionConfigKey, _Entry] = OrderedDict()
        # Desktop opens with a burst of reads for the same folder, all arriving
        # before the first build is done; they share it.
        self._flights: dict[SessionConfigKey, _Flight] = {}
        self._tasks: set[asyncio.Task[_Entry]] = set()
        self._invalidation_seq = 0
        self._invalidated_all_seq = 0
        self._principal_invalidated_seq: dict[str, int] = {}

    async def close(self) -> None:
        tasks = tuple(self._tasks)
        self._tasks.clear()
        self._flights.clear()
        self._entries.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def begin_build(
        self,
        harness_files: HarnessFilesManager,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> BuildSnapshot:
        return BuildSnapshot(
            inputs=session_config_inputs(harness_files),
            layers_snapshot=_layers_snapshot(experiments, model_catalog),
            built_at=self._clock(),
            started_seq=self._invalidation_seq,
        )

    def invalidate_principal(self, principal: str | None) -> None:
        self._invalidation_seq += 1
        if principal is None:
            self._invalidated_all_seq = self._invalidation_seq
            self._principal_invalidated_seq.clear()
            self._entries.clear()
            self._flights.clear()
            return
        self._principal_invalidated_seq[principal] = self._invalidation_seq
        for key in [k for k in list(self._flights) if k.principal in {principal, None}]:
            del self._flights[key]
        for key in [
            k
            for k, entry in self._entries.items()
            if _entry_matches_principal(k, entry, principal)
        ]:
            del self._entries[key]

    def _was_invalidated(
        self, key: SessionConfigKey, entry: _Entry, started_seq: int
    ) -> bool:
        if self._invalidated_all_seq > started_seq:
            return True
        candidates = (
            key.principal,
            entry.credential,
            entry.built.org_config_key.cache_key
            if entry.built.org_config_key is not None
            else None,
        )
        return any(
            p is not None and self._principal_invalidated_seq.get(p, 0) > started_seq
            for p in candidates
        )

    async def peek(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        org_config: OrgConfigService | None,
        credentials: PlatformCredentialFactory | None = None,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> BuiltSessionConfig | None:
        inputs = session_config_inputs(harness_files)
        now = self._clock()
        entry = self._entries.get(key)
        if entry is None or not await self._is_current(
            entry,
            inputs,
            now,
            org_config,
            credentials,
            experiments=experiments,
            model_catalog=model_catalog,
        ):
            return None
        self._entries.move_to_end(key)
        return _copy_built(entry.built, harness_files)

    def store(
        self,
        key: SessionConfigKey,
        snapshot: BuildSnapshot,
        built: BuiltSessionConfig,
        credentials: PlatformCredentialFactory | None = None,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> None:
        credential = _credential(built, credentials)
        store_key = _store_key(key, credential, credentials)
        current_layers = _layers_version(credential, experiments, model_catalog)
        if current_layers != _snapshot_layers_version(
            snapshot.layers_snapshot, credential
        ):
            return
        entry = _Entry(
            inputs=snapshot.inputs,
            credential=credential,
            layers_version=current_layers,
            built=built,
            built_at=snapshot.built_at,
        )
        if self._was_invalidated(store_key, entry, snapshot.started_seq):
            return
        self._remember_entry(store_key, entry)

    def _remember_entry(self, key: SessionConfigKey, entry: _Entry) -> None:
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > _MAX_ENTRIES:
            self._entries.popitem(last=False)

    async def get(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        org_config: OrgConfigService | None,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
        credentials: PlatformCredentialFactory | None = None,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> BuiltSessionConfig:
        entry = await self._current(
            key,
            harness_files,
            org_config,
            build,
            credentials,
            experiments=experiments,
            model_catalog=model_catalog,
        )
        return _copy_built(entry.built, harness_files)

    async def config(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        org_config: OrgConfigService | None,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
        credentials: PlatformCredentialFactory | None = None,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> VibeConfigSchema:
        """The config alone, for a read: no copy of the orchestrator to pay for.
        The caller must not change it.
        """
        entry = await self._current(
            key,
            harness_files,
            org_config,
            build,
            credentials,
            experiments=experiments,
            model_catalog=model_catalog,
        )
        return entry.built.config_orchestrator.config

    async def _current(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        org_config: OrgConfigService | None,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
        credentials: PlatformCredentialFactory | None,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> _Entry:
        # Taken before the build, so a change landing during it rebuilds next
        # time rather than being taken as built.
        inputs = session_config_inputs(harness_files)
        now = self._clock()
        entry = self._entries.get(key)
        if entry is None or not await self._is_current(
            entry,
            inputs,
            now,
            org_config,
            credentials,
            experiments=experiments,
            model_catalog=model_catalog,
        ):
            entry = await self._join_or_build(
                key,
                harness_files,
                inputs,
                now,
                build,
                credentials,
                experiments=experiments,
                model_catalog=model_catalog,
            )
        if key in self._entries:
            self._entries.move_to_end(key)
        return entry

    async def _join_or_build(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        inputs: Hashable,
        now: float,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
        credentials: PlatformCredentialFactory | None = None,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> _Entry:
        while True:
            layers_snapshot = _layers_snapshot(experiments, model_catalog)
            caller_started_seq = self._invalidation_seq
            flight = self._flights.get(key)
            if (
                flight is not None
                and key.principal is None
                and flight.credentials is not credentials
            ):
                return await self._build(
                    key,
                    inputs,
                    now,
                    build,
                    credentials,
                    experiments=experiments,
                    model_catalog=model_catalog,
                    layers_snapshot=layers_snapshot,
                    started_seq=caller_started_seq,
                    track_flight=False,
                )
            # A build that started before an input or layer version changed is not this one's.
            stale_flight = (
                flight is None
                or flight.inputs != inputs
                or _snapshot_layers_version(flight.layers_snapshot, key.principal)
                != _snapshot_layers_version(layers_snapshot, key.principal)
            )
            joined_existing = not stale_flight
            if stale_flight:
                task = asyncio.create_task(
                    self._build(
                        key,
                        inputs,
                        now,
                        build,
                        credentials,
                        experiments=experiments,
                        model_catalog=model_catalog,
                        layers_snapshot=layers_snapshot,
                        started_seq=caller_started_seq,
                        track_flight=True,
                    )
                )
                self._tasks.add(task)
                # Retrieved here too, for when every caller stopped waiting.
                task.add_done_callback(self._on_flight_done)
                flight = _Flight(
                    inputs, layers_snapshot, caller_started_seq, credentials, task
                )
                self._flights[key] = flight
            assert flight is not None
            # Shielded: a caller that stops waiting does not cancel the others'.
            try:
                entry = await asyncio.shield(flight.task)
            except Exception:
                if joined_existing and (
                    flight.started_seq < caller_started_seq
                    or flight.layers_snapshot != layers_snapshot
                ):
                    inputs = session_config_inputs(harness_files)
                    now = self._clock()
                    continue
                raise
            if joined_existing:
                if flight.started_seq < caller_started_seq and self._was_invalidated(
                    key, entry, flight.started_seq
                ):
                    inputs = session_config_inputs(harness_files)
                    now = self._clock()
                    continue
                if _snapshot_layers_version(
                    flight.layers_snapshot, entry.credential
                ) != _snapshot_layers_version(layers_snapshot, entry.credential):
                    inputs = session_config_inputs(harness_files)
                    now = self._clock()
                    continue
            return entry

    def _on_flight_done(self, done: asyncio.Task[_Entry]) -> None:
        self._tasks.discard(done)
        if not done.cancelled():
            done.exception()

    async def _build(
        self,
        key: SessionConfigKey,
        inputs: Hashable,
        now: float,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
        credentials: PlatformCredentialFactory | None = None,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
        layers_snapshot: _LayersSnapshot = (None, None),
        started_seq: int = 0,
        track_flight: bool = True,
    ) -> _Entry:
        this = asyncio.current_task()
        try:
            built = await build()
            credential = _credential(built, credentials)
            store_key = _store_key(key, credential, credentials)
            current_layers = _layers_version(credential, experiments, model_catalog)
            layers_moved = current_layers != _snapshot_layers_version(
                layers_snapshot, credential
            )
            entry = _Entry(
                inputs=inputs,
                credential=credential,
                layers_version=current_layers,
                built=built,
                built_at=now,
            )
            can_store = (
                not layers_moved
                and not self._was_invalidated(store_key, entry, started_seq)
                and (
                    (not track_flight and store_key.principal is not None)
                    or (
                        track_flight
                        and (flight := self._flights.get(key)) is not None
                        and flight.task is this
                    )
                )
            )
            if can_store:
                self._remember_entry(store_key, entry)
            return entry
        finally:
            if (
                track_flight
                and (flight := self._flights.get(key)) is not None
                and flight.task is this
            ):
                del self._flights[key]

    async def _is_current(
        self,
        entry: _Entry,
        inputs: Hashable,
        now: float,
        org_config: OrgConfigService | None,
        credentials: PlatformCredentialFactory | None = None,
        *,
        experiments: ExperimentsService | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> bool:
        if (
            entry.inputs != inputs
            or entry.layers_version
            != _layers_version(entry.credential, experiments, model_catalog)
            or now - entry.built_at >= _MAX_AGE_S
            # The variants and catalog are keyed by the Mistral credential,
            # which can come from the keyring or the running session's
            # credentials as well as the environment.
            or _credential(entry.built, credentials) != entry.credential
        ):
            return False
        built = entry.built
        # The org config key is made of the same credential, before the org
        # config applied, and of the endpoint.
        key = OrgConfigService.key_for_config(built.pre_org_config, credentials)
        if key != built.org_config_key:
            return False
        # The process refreshes the org config it holds in the background.
        held = await org_config.load(key) if org_config is not None else None
        # ``""``, an org that enforces nothing, is tried as no org config.
        return (held or None) == built.org_config_tried


def _layers_version(
    principal: str | None,
    experiments: ExperimentsService | None,
    model_catalog: ModelCatalogService | None,
) -> tuple[int, int]:
    return (
        experiments.version_for(principal) if experiments is not None else 0,
        model_catalog.version_for(principal) if model_catalog is not None else 0,
    )


def _layers_snapshot(
    experiments: ExperimentsService | None, model_catalog: ModelCatalogService | None
) -> _LayersSnapshot:
    return (
        experiments.version_snapshot() if experiments is not None else None,
        model_catalog.version_snapshot() if model_catalog is not None else None,
    )


def _snapshot_layers_version(
    snapshot: _LayersSnapshot, principal: str | None
) -> tuple[int, int]:
    return (
        snapshot[0].version_for(principal) if snapshot[0] is not None else 0,
        snapshot[1].version_for(principal) if snapshot[1] is not None else 0,
    )


def _store_key(
    key: SessionConfigKey,
    credential: str | None,
    credentials: PlatformCredentialFactory | None,
) -> SessionConfigKey:
    if (
        key.principal is None
        and credential is not None
        and principal_for_credentials(credentials) == credential
    ):
        return replace(key, principal=credential)
    return key


def _copy_built(
    built: BuiltSessionConfig, harness_files: HarnessFilesManager
) -> BuiltSessionConfig:
    orchestrator = built.config_orchestrator.copy()
    for layer in orchestrator.layers:
        if isinstance(layer, ProjectConfigLayer):
            layer.rebind_trust_store(harness_files.trust_store)
    return replace(built, config_orchestrator=orchestrator)


def _entry_matches_principal(
    key: SessionConfigKey, entry: _Entry, principal: str
) -> bool:
    org_principal = (
        entry.built.org_config_key.cache_key
        if entry.built.org_config_key is not None
        else None
    )
    return principal in {key.principal, entry.credential, org_principal}


def principal_for_credentials(
    credentials: PlatformCredentialFactory | None,
) -> str | None:
    try:
        selected = (credentials or default_platform_credentials)("MISTRAL_API_KEY")
        if isinstance(selected, CachedPrincipal):
            return selected.cached_principal()
    except Exception:
        return None
    return None


def _sign_in_audience(credentials: PlatformCredentialFactory | None) -> str | None:
    endpoints = sign_in_endpoints(credentials)
    return endpoints.audience if endpoints is not None else None


def api_key_principal_for_credentials(
    credentials: PlatformCredentialFactory | None,
) -> str | None:
    """``principal_for_credentials`` for an API-key credential; ``None``
    without reading anything for any other (an OIDC session).

    For a warm-up that awaits the keyring reads the loop leaves to a thread
    (``after_keyring_reads``): only an API key's read is left to one. An OIDC
    session's read stays on the loop, and one that fails is not cached, so
    reading it here too would block the loop a second time.
    """
    try:
        selected = (credentials or default_platform_credentials)("MISTRAL_API_KEY")
        if isinstance(selected, ApiKeyPlatformCredentialProvider):
            return selected.cached_principal()
    except Exception:
        return None
    return None


def _trust_fingerprint(
    resolved_cwd: Path, harness_files: HarnessFilesManager | None
) -> str:
    if harness_files is None or not harness_files.project_source_enabled:
        return ""
    candidates = project_config_candidates(resolved_cwd)
    project_file = next((path for path in candidates if path.is_file()), None)
    trust_store = harness_files.trust_store
    target = project_file.parent if project_file is not None else resolved_cwd
    decision = trust_store.is_trusted(target)
    project_parent = project_file.parent.resolve() if project_file is not None else None
    session_grants = tuple(
        grant
        for grant in trust_store.session_trusted_paths()
        if resolved_cwd.is_relative_to(Path(grant))
        or (project_parent is not None and project_parent.is_relative_to(Path(grant)))
    )
    if not session_grants:
        return f"project:{decision}"
    grants_hash = hashlib.sha256("\0".join(session_grants).encode("utf-8")).hexdigest()[
        :16
    ]
    return f"project:{decision}:session:{grants_hash}"


def _user_config_hash(harness_files: HarnessFilesManager | None) -> str:
    if harness_files is None or harness_files.user_config is None:
        return ""
    encoded = json.dumps(
        dict(harness_files.user_config), sort_keys=True, default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def session_config_inputs(harness_files: HarnessFilesManager) -> Hashable:
    """Everything ``build_default_orchestrator`` and ``apply_cached_layers``
    read, cheaply, except the org config, which the process holds: file
    signatures, the project config's trust, and the environment. Keep it in
    step with them.
    """
    files = [EXPERIMENT_EVAL_CACHE_FILE.path, MODEL_CATALOG_CACHE_FILE.path]
    if "user" in harness_files.sources and harness_files.user_config is None:
        files.append(harness_files.user_config_file)
        files.extend(_config_fragment_files(harness_files.user_config_fragments_dir))
    project_trust: bool | None = None
    if harness_files.project_source_enabled:
        candidates = project_config_candidates(harness_files.cwd or fallback_cwd())
        files.extend(candidates)
        project_file = next((path for path in candidates if path.is_file()), None)
        if project_file is not None:
            project_trust = harness_files.trust_store.is_trusted(project_file.parent)
    return (
        tuple((str(path), file_signature(path)) for path in files),
        project_trust,
        # What the ``VIBE_*`` settings layer reads: a client's variables, with
        # the process-wide settings (TLS, log level) the process's.
        frozenset(_settings_variables().items()),
    )


def _config_fragment_files(directory: Path) -> list[Path]:
    """``config.d`` and every fragment the user config fragments layer reads.

    The directory's own signature tells an absent directory from an unreadable
    one, which the build reports as an error instead of reading no fragments.
    """
    try:
        return [directory, *list_config_fragments(directory)]
    except OSError:
        return [directory]


def _settings_variables() -> Mapping[str, str]:
    environment = current_session_environment()
    if environment is None:
        return session_variables()
    return environment.settings_variables()


def _credential(
    built: BuiltSessionConfig, credentials: PlatformCredentialFactory | None
) -> str | None:
    return mistral_credential_cache_key(built.config_orchestrator.config, credentials)
