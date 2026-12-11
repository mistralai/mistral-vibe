from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
import copy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar, Self

from jsonpatch import JsonPatchException, apply_patch
from jsonpointer import JsonPointerException
from pydantic import BaseModel, ConfigDict, ValidationError

from vibe.core.config.patch import ConfigPatch, ensure_parent_paths
from vibe.core.config.types import (
    ConcurrencyConflictError,
    ConflictStrategy,
    LayerConfigSnapshot,
)


class RawConfig(BaseModel):
    """Permissive default schema that preserves all fields as extras."""

    model_config = ConfigDict(extra="allow")


class ConfigLayerError(Exception):
    """Base error for all ConfigLayer errors."""

    def __init__(self, layer_name: str, message: str) -> None:
        super().__init__(message)
        self.layer_name = layer_name


class UntrustedLayerError(ConfigLayerError):
    """Raised when attempting to load data from an untrusted layer."""

    def __init__(self, layer_name: str) -> None:
        super().__init__(layer_name, f"Layer '{layer_name}' is not trusted")


class EmptyLayerError(ConfigLayerError):
    """Raised when a trusted layer has no data."""

    def __init__(self, layer_name: str) -> None:
        super().__init__(layer_name, f"Layer '{layer_name}' has no data after load")


class LayerNotLoadedError(ConfigLayerError):
    """Raised when a layer operation requires cached data and fingerprint."""

    def __init__(self, layer_name: str) -> None:
        super().__init__(
            layer_name, f"Layer '{layer_name}' must be loaded before applying patches"
        )


class ConfigPatchApplicationError(ConfigLayerError):
    """Raised when a patch cannot be applied to cached layer data."""

    def __init__(self, layer_name: str) -> None:
        super().__init__(layer_name, f"Layer '{layer_name}': failed to apply patch")


class TrustResolutionError(ConfigLayerError):
    """Raised when trust status is not resolvable."""

    def __init__(self, layer_name: str) -> None:
        super().__init__(
            layer_name,
            f"Layer '{layer_name}': _check_trust() must return bool, got None",
        )


class LayerImplementationError(ConfigLayerError):
    """Raised when a subclass-provided method fails."""

    def __init__(self, layer_name: str, method_name: str) -> None:
        super().__init__(layer_name, f"Layer '{layer_name}': {method_name}() failed")
        self.method_name = method_name


class ConfigStorageError(ConfigLayerError):
    """Raised when a config file cannot be read from or written to.

    Wraps the underlying ``OSError`` (e.g. a read-only ``config.toml``) so
    callers can surface a clear message without catching raw ``OSError``,
    which other subsystems also raise.
    """

    def __init__(self, layer_name: str, path: Path, operation: str) -> None:
        super().__init__(
            layer_name,
            f"Layer '{layer_name}': cannot {operation} config file at {path}",
        )
        self.path = path
        self.operation = operation


@dataclass(frozen=True, slots=True)
class _LayerState[S: BaseModel]:
    is_trusted: bool | None = None
    data: S | None = None
    fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class _ResolveTrust:
    pass


@dataclass(frozen=True, slots=True)
class _Load:
    force: bool = False


@dataclass(frozen=True, slots=True)
class _InvalidateCache:
    pass


@dataclass(frozen=True, slots=True)
class _ApplyPatch:
    patch: ConfigPatch
    on_conflict: ConflictStrategy


class ConfigLayer[S: BaseModel](ABC):
    """Each layer represents a named source that produces a sparse
    dictionary of configuration values.
    """

    # Other processes can write the store, so patches apply to a fresh read of it.
    shared_store: ClassVar[bool] = False

    def __init__(self, *, name: str, output_schema: type[S] = RawConfig) -> None:
        self.name = name
        self.output_schema = output_schema

        self._state: _LayerState[S] = _LayerState()
        self._lock = asyncio.Lock()

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        """A copy with a lock of its own. A copy taken while a load holds this
        layer's lock would otherwise inherit it held, and nothing would ever
        release it: every load of the copy would wait forever.
        """
        copied = type(self).__new__(type(self))
        memo[id(self)] = copied
        for key, value in vars(self).items():
            vars(copied)[key] = (
                asyncio.Lock() if key == "_lock" else copy.deepcopy(value, memo)
            )
        return copied

    # --- Overridable ---

    def check_lower_layers(self, lower: Sequence[tuple[str, dict[str, Any]]]) -> None:
        """Raise when this layer cannot apply over ``lower``, the loaded layers
        below it as ``(name, data)``, lowest first. Every build calls it.

        Accepts any by default.
        """
        del lower

    def key_check_documents(
        self, data: dict[str, Any]
    ) -> Sequence[tuple[str, dict[str, Any]]]:
        """The documents the schema checks for keys it does not use, as
        ``(name, data)``; ``data`` is what this layer loaded.

        The loaded data under the layer's name by default. A layer merged from
        several files returns each file as ``<layer name>:<file name>``: the
        merge keeps only declared keys, so a misspelt one is only seen there.
        """
        return ((self.name, data),)

    def merge_documents(self, data: dict[str, Any]) -> Sequence[dict[str, Any]]:
        """The documents the builder merges for this layer, lowest priority
        first; ``data`` is what this layer loaded.

        The loaded data by default. A layer merged from several files returns
        each file, so the schema prepares each one before the merge and a later
        file wins the way a higher layer would.
        """
        return (data,)

    async def _check_trust(self) -> bool:
        """Resolve whether this layer should be trusted.

        Override in subclasses to implement custom trust logic.
        E.g. a user-local layer returns ``True``,
        a project layer checks persisted permissions.

        Returns ``False`` by default (untrusted).
        """
        return False

    @abstractmethod
    async def _build_config_snapshot(self) -> LayerConfigSnapshot:
        """Read and return sparse config with its backing-store fingerprint.

        Subclasses only need to implement the raw read logic; caching
        is handled by the base.
        """
        ...

    @abstractmethod
    async def _save_to_store(self, _next_config: S) -> str:
        """Persist full layer data and return the store's new fingerprint.

        The base class applies patches and validates the result before calling this.
        """
        ...

    def _store_lock(self) -> AbstractAsyncContextManager[object]:
        """Exclusive access to the backing store across a read, check, and save."""
        return nullcontext()

    # --- Internal ---

    async def _resolve_check_trust(self) -> bool:
        """Call ``_check_trust`` and wrap any error."""
        try:
            return await self._check_trust()
        except Exception as e:
            raise LayerImplementationError(self.name, "_check_trust") from e

    async def _dispatch(self, action: Any) -> _LayerState[S]:
        """Serialize all state mutations through a single lock."""
        async with self._lock:
            state = _LayerState(
                is_trusted=self._state.is_trusted,
                data=self._state.data,
                fingerprint=self._state.fingerprint,
            )

            match action:
                case _ResolveTrust():
                    new_state = await self._handle_resolve_trust(state)
                case _Load(force=force):
                    new_state = await self._handle_load(state, force)
                case _InvalidateCache():
                    new_state = await self._handle_invalidate_cache(state)
                case _ApplyPatch(patch=patch, on_conflict=on_conflict):
                    new_state = await self._handle_apply_patch(
                        state, patch, on_conflict
                    )
                case _:
                    raise NotImplementedError(f"Unknown action: {action!r}")

            self._state = new_state

            return new_state

    async def _handle_resolve_trust(self, state: _LayerState[S]) -> _LayerState[S]:
        is_trusted = await self._resolve_check_trust()

        return _LayerState(
            is_trusted=is_trusted,
            data=state.data if is_trusted else None,
            fingerprint=state.fingerprint if is_trusted else None,
        )

    async def _handle_load(self, state: _LayerState[S], force: bool) -> _LayerState[S]:
        if state.is_trusted is not None:
            is_trusted = state.is_trusted
        else:
            is_trusted = await self._resolve_check_trust()

        if not is_trusted:
            return _LayerState(is_trusted=is_trusted, data=None, fingerprint=None)

        next_state = _LayerState(
            is_trusted=is_trusted, data=state.data, fingerprint=state.fingerprint
        )

        if next_state.data is None or force:
            data, fingerprint = await self._read_store()
            next_state = replace(next_state, data=data, fingerprint=fingerprint)

        return next_state

    async def _read_store(self) -> tuple[S, str]:
        try:
            snapshot = await self._build_config_snapshot()
            return self.validate_output(snapshot.data), snapshot.fingerprint
        except (ConcurrencyConflictError, ConfigStorageError):
            raise
        except Exception as e:
            raise LayerImplementationError(self.name, "_build_config_snapshot") from e

    async def _handle_invalidate_cache(self, state: _LayerState[S]) -> _LayerState[S]:
        return _LayerState(is_trusted=state.is_trusted, data=None, fingerprint=None)

    async def _handle_apply_patch(
        self, state: _LayerState[S], patch: ConfigPatch, on_conflict: ConflictStrategy
    ) -> _LayerState[S]:

        data, fingerprint = state.data, state.fingerprint
        if data is None or fingerprint is None:
            raise LayerNotLoadedError(self.name)
        async with self._store_lock():
            if self.shared_store:
                data, fingerprint = await self._read_store()

            match on_conflict:
                case ConflictStrategy.CANCEL:
                    if patch.fingerprint != fingerprint:
                        raise ConcurrencyConflictError(
                            expected_fp=patch.fingerprint, actual_fp=fingerprint
                        )
                case ConflictStrategy.REPLACE:
                    pass
                case _:
                    raise ValueError(f"Unsupported conflict strategy: {on_conflict!r}")

            try:
                new_data = apply_patch(
                    ensure_parent_paths(data.model_dump(), patch.operations),
                    patch.to_json_patch(),
                )
                validated_new_data = self.validate_output(new_data)
            except (JsonPatchException, JsonPointerException, ValidationError) as e:
                raise ConfigPatchApplicationError(self.name) from e

            try:
                new_fingerprint = await self._save_to_store(validated_new_data)
            except (NotImplementedError, ConfigStorageError):
                raise
            except Exception as e:
                raise LayerImplementationError(self.name, "_save_to_store") from e
        return replace(state, data=validated_new_data, fingerprint=new_fingerprint)

    # --- Public ---

    @property
    def is_trusted(self) -> bool | None:
        """Current trust status. ``None`` if unresolved."""
        return self._state.is_trusted

    async def resolve_trust(self) -> bool:
        """Resolve and cache trust status."""
        state = await self._dispatch(_ResolveTrust())

        if state.is_trusted is None:
            raise TrustResolutionError(self.name)

        return state.is_trusted

    async def read_store(self) -> S:
        """What the backing store holds now, read without caching it."""
        data, _ = await self._read_store()
        return data

    async def invalidate_cache(self) -> None:
        """Clear the in-memory cache so the next ``load()`` re-reads."""
        await self._dispatch(_InvalidateCache())

    async def refresh(self) -> None:
        """Re-read a shared store, so the next patch builds on what it holds now."""
        if self.shared_store:
            await self._dispatch(_Load(force=True))

    async def load(self, *, force: bool = False) -> S:
        """Load data from this layer, enforcing trust and caching the result.

        Use ``force=True`` to bypass caching.
        """
        state = await self._dispatch(_Load(force=force))

        if state.is_trusted is None:
            raise TrustResolutionError(self.name)

        if not state.is_trusted:
            raise UntrustedLayerError(self.name)

        if state.data is None:
            raise EmptyLayerError(self.name)

        return state.data.model_copy(deep=True)

    @property
    def fingerprint(self) -> str | None:
        """Cached opaque fingerprint token for this layer. ``None`` if unresolved."""
        return self._state.fingerprint

    @property
    def cached_data(self) -> S | None:
        """Last loaded sparse data, if any. Reads the cache without I/O."""
        return self._state.data

    @property
    def load_warnings(self) -> tuple[str, ...]:
        """What the last read of the store ignored, for the user to see."""
        return ()

    async def apply(
        self,
        patch: ConfigPatch,
        *,
        on_conflict: ConflictStrategy = ConflictStrategy.CANCEL,
    ) -> None:
        """Persist a patch to this layer's backing store."""
        await self._dispatch(_ApplyPatch(patch=patch, on_conflict=on_conflict))

    def validate_output(self, data: dict[str, Any]) -> S:
        """Validate *data* against ``output_schema``."""
        return self.output_schema.model_validate(data)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r})"
