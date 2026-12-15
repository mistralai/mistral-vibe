from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
import copy
from dataclasses import dataclass
from typing import Any

from jsonpatch import JsonPatchException, apply_patch
from jsonpointer import JsonPointer, JsonPointerException
from pydantic import ValidationError

from vibe.core.config._retry import retry_on_conflict
from vibe.core.config.builder import (
    ConfigBuilder,
    InvalidConfigError,
    MissingMergeKeyError,
)
from vibe.core.config.event_bus import EventBus
from vibe.core.config.layer import (
    ConfigLayer,
    ConfigLayerError,
    LayerNotLoadedError,
    RawConfig,
)
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.default import DefaultConfigLayer
from vibe.core.config.layers.fragments import UserConfigFragmentsLayer
from vibe.core.config.layers.managed import LocalManagedConfigLayer
from vibe.core.config.layers.model_catalog import ModelCatalogLayer
from vibe.core.config.layers.project import ProjectConfigLayer
from vibe.core.config.layers.user import UserConfigLayer
from vibe.core.config.patch import (
    AddOperationPatch,
    ConfigPatch,
    PatchOp,
    ensure_parent_paths,
    resolve_upsert_op,
)
from vibe.core.config.schema import ConfigSchema
from vibe.core.config.types import (
    ConcurrencyConflictError,
    ConfigChangeCallback,
    ConfigChangeEvent,
    ConflictStrategy,
)
from vibe.core.utils.concurrency import run_sync
from vibe.observability.logging import logger


@dataclass(frozen=True)
class FieldMutation:
    """What ``mutate_field`` read on its last attempt, and that attempt's failures."""

    previous: Any
    failures: list[BaseException]


@dataclass(frozen=True)
class FieldsMutation:
    """What ``mutate_fields`` read on its last attempt, by path, and its failures."""

    previous: Mapping[str, Any]
    failures: list[BaseException]


@dataclass(frozen=True)
class _PatchOutcome:
    failures: list[BaseException]
    conflicted_layers: frozenset[str] = frozenset()


class ConfigPatchValidationError(Exception):
    """Raised when the merged-config preflight rejects a patch.

    Its message is the schema's issues when the patched config breaks a rule,
    so the caller can say what to change.
    """

    def __init__(self, problems: InvalidConfigError | None = None) -> None:
        super().__init__(
            str(problems)
            if problems is not None
            else "Config patch failed preflight validation against the merged"
            " config; fix the patch payload and retry"
        )

    @classmethod
    def from_error(
        cls, error: JsonPatchException | JsonPointerException | ValidationError
    ) -> ConfigPatchValidationError:
        if isinstance(error, ValidationError):
            return cls(InvalidConfigError.from_validation_error(error))
        return cls()


class DefaultLayerResolutionError(Exception):
    """Raised when a patch needs implicit routing but no valid default is available."""


type DefaultLayerResolver = Callable[[], ConfigLayer[RawConfig]]

# A model alias any of these layers defines takes a field-only write: each
# layer defines its models again at the next launch (the admin layer from its
# cache or the server), and once one stops, the missing-model fallback drops
# the leftover fields with a warning (VIBE-4877). Copied identity fields would
# keep the model running instead. Models only a session override or an agent
# profile defines are written whole: nothing defines them again, so a
# field-only entry would be an orphan.
_SPARSE_OVERRIDE_LAYER_TYPES = (
    DefaultConfigLayer,
    UserConfigFragmentsLayer,
    UserConfigLayer,
    ProjectConfigLayer,
    ModelCatalogLayer,
    LocalManagedConfigLayer,
    AdminConfigLayer,
)


async def _sparse_override_model_aliases(
    layers: Iterable[ConfigLayer[RawConfig]],
) -> set[str]:
    aliases: set[str] = set()
    for layer in layers:
        if not isinstance(layer, _SPARSE_OVERRIDE_LAYER_TYPES):
            continue
        try:
            raw = await layer.load()
        except Exception:
            continue
        models = raw.model_dump().get("models")
        if isinstance(models, dict):
            aliases.update(models)
    return aliases


class ConfigOrchestrator[S: ConfigSchema]:  # noqa: PLR0904 - the one entry point for config
    """Single entry point for config management."""

    def __init__(
        self,
        builder: ConfigBuilder[S],
        config: S,
        default_layer_resolver: DefaultLayerResolver,
        bus: EventBus | None = None,
    ) -> None:
        self._builder = builder
        self._config = config
        self._default_layer_resolver = default_layer_resolver
        self._bus = bus if bus is not None else EventBus()
        self._mutation_lock = asyncio.Lock()

    def copy(self) -> ConfigOrchestrator[S]:
        """Return an independent in-memory copy of this orchestrator.

        The builder and its layers are deep-copied so writes on the copy never
        touch the original. The default-layer resolver is rebound to the copied
        layers, and the copy starts with a fresh event bus so it does not
        inherit the original's subscribers.
        """
        builder = self._builder.copy()
        default_layer_name = self._default_layer_resolver().name
        layers_by_name = {layer.name: layer for layer in builder.layers}
        return type(self)(
            builder,
            copy.deepcopy(self._config),
            lambda: layers_by_name[default_layer_name],
            bus=None,
        )

    @classmethod
    async def create(
        cls,
        *,
        schema: type[S],
        layers: list[ConfigLayer[RawConfig]],
        default_layer_resolver: DefaultLayerResolver,
        bus: EventBus | None = None,
    ) -> ConfigOrchestrator[S]:
        """Build an orchestrator from a schema and an ordered list of layers."""
        builder = ConfigBuilder[S](schema)
        builder.add_layers(layers)
        config = await builder.build()
        instance = cls(builder, config, default_layer_resolver, bus)
        return instance

    @property
    def config(self) -> S:
        return self._config

    def rebuild(self) -> None:
        """Re-merge the layer stack synchronously and install the result.

        Off the event loop only: on it, a reload holding the build would wait
        for the loop this call blocks. Code on the loop uses ``arebuild``.
        """
        self._config = run_sync(self._builder.build())

    async def arebuild(self) -> None:
        """Re-merge the layer stack and install the result, on the loop.

        Serialised with reloads and writes, so none of them installs a config
        it built before this one changed the layers.
        """
        async with self._mutation_lock:
            self._config = await self._builder.build()

    @property
    def layers(self) -> tuple[ConfigLayer[RawConfig], ...]:
        """Active layers, lowest to highest priority. Read-only view."""
        return tuple(self._builder.layers)

    @property
    def writable_layer_name(self) -> str:
        """Name of the layer that implicit writes are routed to."""
        return self._resolve_default_layer_name()

    def get_layer(self, name: str) -> ConfigLayer[RawConfig]:
        for layer in self._builder.layers:
            if layer.name == name:
                return layer
        raise KeyError(f"No layer named {name!r}")

    def insert_layer(self, layer: ConfigLayer[RawConfig], index: int) -> None:
        """Insert a layer at *index* (0 = lowest priority). Rebuild to apply."""
        self._builder.insert_layer(layer, index)

    def remove_layer(self, index: int) -> ConfigLayer[RawConfig]:
        """Remove and return the layer at *index*. Rebuild to apply."""
        return self._builder.remove_layer(index)

    def replace_or_append_layer(self, name: str, layer: ConfigLayer[RawConfig]) -> None:
        """Replace the layer named *name* in place, or append it when absent."""
        index = next(
            (i for i, existing in enumerate(self.layers) if existing.name == name), None
        )
        if index is None:
            self.insert_layer(layer, len(self.layers))
            return
        self.remove_layer(index)
        self.insert_layer(layer, index)

    async def load_persistence_layer(self) -> RawConfig:
        return await self._default_layer_resolver().load()

    async def sparse_override_model_aliases(self) -> set[str]:
        """Model aliases a sparse (field-only) write is safe for.

        Those that a layer rebuilding its models at launch defines (default,
        user, project, model catalog, admin). A field write to any other model
        must carry its identity fields.
        """
        return await _sparse_override_model_aliases(self.layers)

    def persisted_active_model(self) -> str:
        data = self._default_layer_resolver().cached_data
        if data is None:
            return ""
        value = getattr(data, "active_model", "")
        return value if isinstance(value, str) else ""

    async def reload(
        self, *, preflight: Callable[[S], Awaitable[None]] | None = None
    ) -> None:
        """Force-reload all layers and atomically replace the config snapshot."""
        async with self._mutation_lock:
            await self._reload_locked(preflight=preflight)

    async def reload_files(self) -> None:
        """Re-read the file layers other processes write, and re-merge without events."""
        async with self._mutation_lock:
            for layer in self._builder.layers:
                if layer.shared_store:
                    await layer.invalidate_cache()
            await self._rebuild_locked(force_load=False, preflight=None)

    async def read_shared_stores(self) -> S:
        """The config the shared stores, such as config files, make as they are now.

        Neither installed nor cached: this config and every layer keep what they
        last loaded, so nothing else sees the stores change until a reload.
        """
        overrides: dict[str, RawConfig] = {}
        for layer in self._builder.layers:
            if layer.shared_store and layer.cached_data is not None:
                overrides[layer.name] = await layer.read_store()
        return await self._builder.build(layer_overrides=overrides)

    async def reload_layer(
        self, name: str, *, preflight: Callable[[S], Awaitable[None]] | None = None
    ) -> None:
        """Re-read one layer and re-merge it with the others as last loaded."""
        async with self._mutation_lock:
            await self.get_layer(name).invalidate_cache()
            await self._rebuild_locked(force_load=False, preflight=preflight)

    async def _reload_locked(
        self, *, preflight: Callable[[S], Awaitable[None]] | None = None
    ) -> None:
        await self._rebuild_locked(force_load=True, preflight=preflight)

    async def _rebuild_locked(
        self, *, force_load: bool, preflight: Callable[[S], Awaitable[None]] | None
    ) -> None:
        try:
            candidate = await self._builder.build(force_load=force_load)
        except ValidationError as exc:
            # A config file edited by hand can break a schema rule; say what to fix.
            raise InvalidConfigError.from_validation_error(exc) from exc
        if preflight is not None:
            await preflight(candidate)
        self._config = candidate

    async def set_field(
        self,
        path: str,
        value: Any,
        reason: str = "No reason",
        *,
        target_layer: str | None = None,
        preflight: Callable[[S], Awaitable[None]] | None = None,
    ) -> list[BaseException]:
        return await self.apply_patch(
            [AddOperationPatch(path=path, value=value, target_layer_name=target_layer)],
            reason=reason,
            preflight=preflight,
        )

    async def set_field_or_warn(
        self,
        path: str,
        value: Any,
        reason: str = "No reason",
        *,
        target_layer: str | None = None,
        preflight: Callable[[S], Awaitable[None]] | None = None,
    ) -> None:
        """Write a field, logging rather than raising when it never reaches disk.

        `set_field` returns its errors instead of raising, so a caller that
        ignores the return value cannot tell a failed write from a successful
        one. Use this where the write is a durable copy of state that already
        holds in memory, and failing the caller would be worse than losing it.
        """
        failures = await self.set_field(
            path, value, reason, target_layer=target_layer, preflight=preflight
        )
        if failures:
            logger.warning("Failed to persist %s: %s", path, failures[0])

    async def mutate_field(
        self,
        path: str,
        mutate: Callable[[Any], Any],
        reason: str = "No reason",
        *,
        default: Any = None,
        target_layer: str | None = None,
        preflight: Callable[[S], Awaitable[None]] | None = None,
    ) -> FieldMutation:
        """Read, transform, and persist one field; an unchanged value writes nothing.

        A patch the config rejects comes back in ``failures``, where
        ``apply_patch`` and ``upsert_field`` raise ``ConfigPatchValidationError``.
        """
        mutation = await self.mutate_fields(
            {path: mutate},
            reason,
            default=default,
            target_layer=target_layer,
            preflight=preflight,
        )
        return FieldMutation(
            previous=mutation.previous.get(path), failures=mutation.failures
        )

    async def mutate_fields(
        self,
        mutations: Mapping[str, Callable[[Any], Any]],
        reason: str = "No reason",
        *,
        default: Any = None,
        target_layer: str | None = None,
        preflight: Callable[[S], Awaitable[None]] | None = None,
    ) -> FieldsMutation:
        """``mutate_field`` for several fields of one layer, written together or not at all."""
        previous: dict[str, Any] = {}

        async def write() -> list[BaseException]:
            layer_name = target_layer or self._resolve_default_layer_name()
            try:
                raw = await self._read_fresh_layer(layer_name)
            except (KeyError, ConfigLayerError) as exc:
                return [exc]
            operations: list[PatchOp] = []
            for path, mutate in mutations.items():
                current = JsonPointer(path).resolve(raw, default=copy.deepcopy(default))
                previous[path] = current
                value = mutate(copy.deepcopy(current))
                if value != current:
                    operations.append(
                        AddOperationPatch(
                            path=path, value=value, target_layer_name=layer_name
                        )
                    )
            if not operations:
                # Another session may have saved these values: adopt them without a write.
                before = self._config.model_dump(mode="json")
                await self._reload_locked(preflight=preflight)
                self._publish_changes(before, reason)
                return []
            try:
                self._validate_patch_shape(operations)
                outcome = await self._apply_patch_locked(
                    operations,
                    reason,
                    on_conflict=ConflictStrategy.CANCEL,
                    preflight=preflight,
                )
            except ConfigPatchValidationError as exc:
                return [exc]
            return outcome.failures

        async with self._mutation_lock:
            failures = await retry_on_conflict(
                write, description=f"writing {', '.join(mutations)}"
            )
        return FieldsMutation(previous=previous, failures=failures)

    async def upsert_field(
        self,
        path: str,
        *,
        key_field: str,
        value: dict[str, Any],
        reason: str = "No reason",
        target_layer: str | None = None,
    ) -> list[BaseException]:
        """Insert or replace one entry in a persisted config list section.

        *path* is a JSON Pointer to the list field (e.g. ``/providers``);
        *key_field* identifies an entry within that list (e.g. ``name``).
        When an entry with the same key already exists it is replaced in
        place, otherwise the value is appended (or the section is created
        when empty). A value the config rejects raises
        ``ConfigPatchValidationError``.
        """

        async def write() -> list[BaseException]:
            layer_name = target_layer or self._resolve_default_layer_name()
            try:
                raw = await self._read_fresh_layer(layer_name)
            except (KeyError, ConfigLayerError) as exc:
                return [exc]
            existing = JsonPointer(path).resolve(raw, default=[])
            operations: list[PatchOp] = [
                resolve_upsert_op(
                    existing, path, key_field, value, target_layer_name=layer_name
                )
            ]
            self._validate_patch_shape(operations)
            outcome = await self._apply_patch_locked(
                operations, reason, on_conflict=ConflictStrategy.CANCEL, preflight=None
            )
            return outcome.failures

        async with self._mutation_lock:
            return await retry_on_conflict(write, description=f"writing {path}")

    async def apply_patch(
        self,
        operations: list[PatchOp],
        reason: str,
        *,
        on_conflict: ConflictStrategy = ConflictStrategy.CANCEL,
        preflight: Callable[[S], Awaitable[None]] | None = None,
    ) -> list[BaseException]:
        """Apply patch operations layer by layer.

        The merged-config preflight is a cheap sanity check only. Once patching
        begins, writes are not atomic across layers. Invalid patch requests
        still raise, but per-layer write failures are returned in the result.
        """
        if not operations:
            return []

        async with self._mutation_lock:
            self._validate_patch_shape(operations)
            pending = operations

            async def write() -> list[BaseException]:
                nonlocal pending
                pending_by_layer = self._operations_by_layer(pending)
                try:
                    for layer_name in pending_by_layer:
                        await self.get_layer(layer_name).refresh()
                except (KeyError, ConfigLayerError) as exc:
                    return [exc]
                outcome = await self._apply_patch_locked(
                    pending, reason, on_conflict=on_conflict, preflight=preflight
                )
                # A layer raises a conflict before it saves, so only those layers rerun.
                pending = [
                    operation
                    for layer_name, layer_operations in pending_by_layer.items()
                    if layer_name in outcome.conflicted_layers
                    for operation in layer_operations
                ]
                return outcome.failures

            return await retry_on_conflict(write, description=reason)

    def _operations_by_layer(
        self, operations: list[PatchOp]
    ) -> dict[str, list[PatchOp]]:
        operations_by_layer: dict[str, list[PatchOp]] = defaultdict(list)
        default_layer_name: str | None = None
        for operation in operations:
            layer_name = operation.target_layer_name
            if layer_name is None:
                if default_layer_name is None:
                    default_layer_name = self._resolve_default_layer_name()
                layer_name = default_layer_name
            operations_by_layer[layer_name].append(operation)
        return operations_by_layer

    async def _read_fresh_layer(self, layer_name: str) -> dict[str, Any]:
        layer = self.get_layer(layer_name)
        await layer.refresh()
        return (await layer.load()).model_dump()

    async def _apply_patch_locked(
        self,
        operations: list[PatchOp],
        reason: str,
        *,
        on_conflict: ConflictStrategy,
        preflight: Callable[[S], Awaitable[None]] | None,
    ) -> _PatchOutcome:
        """Patch the layers as loaded; callers refresh and validate first."""
        try:
            candidate = await self._preview_patch(operations)
        except (KeyError, ConfigLayerError, MissingMergeKeyError) as exc:
            return _PatchOutcome(failures=[exc])
        if preflight is not None:
            await preflight(candidate)

        before = self._config.model_dump(mode="json")

        tasks = {
            layer_name: asyncio.create_task(
                self._apply_patch_to_layer(
                    layer_name=layer_name,
                    layer_operations=self._on_layer_keys(
                        layer_name, list(layer_operations)
                    ),
                    reason=reason,
                    on_conflict=on_conflict,
                )
            )
            for layer_name, layer_operations in self._operations_by_layer(
                operations
            ).items()
        }
        results = dict(
            zip(
                tasks,
                await asyncio.gather(*tasks.values(), return_exceptions=True),
                strict=True,
            )
        )
        failures = [r for r in results.values() if isinstance(r, BaseException)]
        has_success = any(not isinstance(r, BaseException) for r in results.values())

        await self._reload_locked()
        if has_success:
            self._publish_changes(before, reason)

        return _PatchOutcome(
            failures=failures,
            conflicted_layers=frozenset(
                layer_name
                for layer_name, result in results.items()
                if isinstance(result, ConcurrencyConflictError)
            ),
        )

    def _publish_changes(self, before: dict[str, Any], reason: str) -> None:
        after = self._config.model_dump(mode="json")
        changed_keys = _changed_keys_between(before, after)
        if changed_keys:
            self._bus.publish(
                ConfigChangeEvent(
                    changed_keys=changed_keys, before=before, after=after, reason=reason
                )
            )

    def _validate_patch_shape(self, operations: list[PatchOp]) -> None:
        try:
            self._builder.validate(
                apply_patch(
                    ensure_parent_paths(self._config.model_dump(), operations),
                    patch=[operation.to_json_patch() for operation in operations],
                    in_place=False,
                )
            )
        except (JsonPatchException, JsonPointerException, ValidationError) as exc:
            raise ConfigPatchValidationError.from_error(exc) from exc
        except InvalidConfigError:
            raise
        except ValueError as exc:
            # A layer the patch produces can fail to normalize (e.g. a model
            # key/alias mismatch); report it like any other preflight failure,
            # keeping the reason.
            raise ConfigPatchValidationError(InvalidConfigError(str(exc))) from exc

    async def preview_patch(
        self, operations: list[PatchOp], *, without: Collection[str] = ()
    ) -> S:
        """The merged config ``operations`` would leave, read without the layers
        named in ``without``.

        Takes no lock: it reads the layers' loaded data, so a preflight that
        ``apply_patch`` runs under its lock can call it.
        """
        return await self._preview_patch(operations, without=without)

    async def _preview_patch(
        self, operations: list[PatchOp], *, without: Collection[str] = ()
    ) -> S:
        operations_by_layer = self._operations_by_layer(operations)

        overrides: dict[str, RawConfig] = {}
        try:
            for layer_name, layer_operations in operations_by_layer.items():
                layer = self.get_layer(layer_name)
                if layer.cached_data is None or layer.fingerprint is None:
                    raise LayerNotLoadedError(layer_name)
                raw = layer.cached_data.model_dump()
                layer_operations = self._on_layer_keys(layer_name, layer_operations)
                patched = apply_patch(
                    ensure_parent_paths(raw, layer_operations),
                    patch=[operation.to_json_patch() for operation in layer_operations],
                    in_place=False,
                )
                overrides[layer_name] = layer.validate_output(patched)
            for layer in self.layers:
                if layer.name in without:
                    overrides[layer.name] = layer.validate_output({})
            return await self._builder.build(layer_overrides=overrides)
        except (JsonPatchException, JsonPointerException, ValidationError) as exc:
            raise ConfigPatchValidationError.from_error(exc) from exc
        except InvalidConfigError:
            raise
        except ValueError as exc:
            # A layer the patch produces can fail to normalize (e.g. a model
            # key/alias mismatch); report it like any other preflight failure,
            # keeping the reason.
            raise ConfigPatchValidationError(InvalidConfigError(str(exc))) from exc

    def _on_layer_keys(
        self, layer_name: str, operations: list[PatchOp]
    ) -> list[PatchOp]:
        """``operations`` on the keys ``layer_name`` keeps its entries under."""
        data = self.get_layer(layer_name).cached_data
        if data is None:
            return list(operations)
        return self._config.expand_layer_writes(operations, data.model_dump())

    async def _apply_patch_to_layer(
        self,
        *,
        layer_name: str,
        layer_operations: list[PatchOp],
        reason: str,
        on_conflict: ConflictStrategy,
    ) -> None:
        layer = self.get_layer(layer_name)
        if layer.fingerprint is None:
            raise LayerNotLoadedError(layer_name)
        # Nothing left for this layer, say a removal of a field already gone:
        # its store is not rewritten.
        if not layer_operations:
            return
        await layer.apply(
            ConfigPatch(
                *layer_operations, fingerprint=layer.fingerprint, reason=reason
            ),
            on_conflict=on_conflict,
        )

    def _resolve_default_layer_name(self) -> str:
        layer = self._default_layer_resolver()
        if layer not in self._builder.layers:
            raise DefaultLayerResolutionError(
                f"Default layer resolver returned unknown layer {layer.name!r}"
            )
        return layer.name

    def subscribe(
        self, callback: ConfigChangeCallback, *, keys: set[str] | None = None
    ) -> Callable[[], None]:
        """Register a listener and return a callable that unsubscribes it.

        Args:
            callback: Invoked with the event on every matching config change.
            keys: Slash-separated config paths to filter on (e.g. {"models/active"}).
                A path matches its ancestors and descendants but not partial
                segments ("model" never matches "models"). None subscribes to
                every change (wildcard).
        """
        return self._bus.subscribe(callback, keys=keys)


_MISSING = object()


def _changed_keys_between(
    before: dict[str, Any], after: dict[str, Any]
) -> frozenset[str]:
    changed: set[str] = set()
    _collect_changed_keys(before, after, (), changed)
    return frozenset(changed)


def _collect_changed_keys(
    before: Any, after: Any, path: tuple[str, ...], changed: set[str]
) -> None:
    if before == after:
        return

    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            _collect_changed_keys(
                before.get(key, _MISSING),
                after.get(key, _MISSING),
                (*path, key),
                changed,
            )
        return

    changed.add("/".join(path))
