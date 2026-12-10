from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, PrivateAttr
from pydantic.fields import FieldInfo

from vibe.core.config.patch import PatchOp
from vibe.core.utils.merge import MergeStrategy


class DuplicateMergeMetadataError(TypeError):
    """Raised when a field declares more than one MergeFieldMetadata marker."""


class ConfigDefinitionError(TypeError):
    """Raised when a config schema or fragment is declared with invalid fields."""


class ConfigSchema(BaseModel):
    """Base for composite config schemas composed of fragments and merge-aware fields."""

    model_config = ConfigDict(frozen=True)

    _origins: dict[str, str] = PrivateAttr(default_factory=dict)
    _defined_entries: dict[str, dict[str, tuple[str, ...]]] = PrivateAttr(
        default_factory=dict
    )
    _entry_origins: dict[str, dict[str, tuple[str, ...]]] = PrivateAttr(
        default_factory=dict
    )
    _layer_order: tuple[str, ...] = PrivateAttr(default=())

    def origin_of(self, key: str) -> str | None:
        return self._origins.get(key)

    def entry_origins(self, key: str) -> Mapping[str, tuple[str, ...]]:
        """For a concatenated list field, the layers that listed each entry.

        ``origin_of`` names only the last layer that touched the field; this
        names every layer behind each entry, in stack order, once per time it
        lists it. Recorded beside the values, never used to merge them.
        """
        return self._entry_origins.get(key, {})

    def layer_rank(self, layer: str) -> int:
        """The layer's place in the stack this config was built from, lowest
        first, counting the layers the build skipped as empty or untrusted;
        -1 for a layer not in that stack.
        """
        try:
            return self._layer_order.index(layer)
        except ValueError:
            return -1

    def defined_entries_by_layer(self, key: str) -> Mapping[str, tuple[str, ...]]:
        """The entries each layer defines in a deep-merged field, in stack order.

        ``origin_of`` names only the last layer that touched the field; a
        layer listed here defines every entry key in its tuple, in its own
        order. An entry ``defines_entry`` rejects is not listed.
        """
        return self._defined_entries.get(key, {})

    @classmethod
    def defines_entry(cls, key: str, payload: Any) -> bool:
        """Whether a layer's entry in the deep-merged field ``key`` defines it.

        Every entry does by default; a schema narrows this where a layer can
        also adjust an entry another layer defines.
        """
        return True

    @classmethod
    def prepare_layers(
        cls, layers: list[tuple[str, dict[str, Any]]]
    ) -> list[tuple[str, dict[str, Any]]]:
        """Rewrite each layer's data before the merge; unchanged by default.

        ``layers`` are (layer name, raw data) pairs in stack order; the result
        keeps them in that order.
        """
        return layers

    def expand_layer_write(
        self, op: PatchOp, layer_data: Mapping[str, Any]
    ) -> list[PatchOp]:
        """The ops a write takes in a layer holding ``layer_data``. One by default."""
        del layer_data
        return [op]

    def expand_layer_writes(
        self, operations: Sequence[PatchOp], layer_data: Mapping[str, Any]
    ) -> list[PatchOp]:
        """The ops a batch of writes takes in a layer holding ``layer_data``:
        each write's, in order, by default.
        """
        return [
            mapped
            for op in operations
            for mapped in self.expand_layer_write(op, layer_data)
        ]

    def layer_write_op(self, op: PatchOp, layer_data: Mapping[str, Any]) -> PatchOp:
        """The op a write takes in a layer holding ``layer_data``.

        Unchanged by default; a schema whose ``prepare_layers`` re-keys entries
        maps the merged key back to the key the layer uses.
        """
        del layer_data
        return op

    def check_layer_keys(self, layers: Sequence[tuple[str, Mapping[str, Any]]]) -> None:
        """Look at each layer's raw keys once the merged config is valid.

        The merge reads only declared keys; a schema overrides this to say
        what it makes of the rest. ``layers`` are (name, raw data) pairs in
        stack order, one per document each layer reads
        (``ConfigLayer.key_check_documents``).
        """

    def report_load_warnings(self, warnings: Sequence[str]) -> None:
        """Take what the layers ignored while loading; dropped by default."""

    @classmethod
    def validate_merged(
        cls,
        data: dict[str, Any],
        *,
        origins: dict[str, str],
        defined_entries: dict[str, dict[str, tuple[str, ...]]],
    ) -> Self:
        config = cls.model_validate(data)
        config._origins = origins
        config._defined_entries = defined_entries
        return config

    @classmethod
    def __pydantic_on_complete__(cls) -> None:
        super().__pydantic_on_complete__()

        if not cls.model_fields:
            return

        for field_name, field_info in cls.model_fields.items():
            has_merge_metadata = MergeFieldMetadata.from_field(field_info) is not None
            is_fragment = isinstance(field_info.annotation, type) and issubclass(
                field_info.annotation, ConfigFragment
            )

            if is_fragment and has_merge_metadata:
                raise ConfigDefinitionError(
                    f"{cls.__name__}.{field_name} is a ConfigFragment field and "
                    "must not declare merge metadata"
                )

            if is_fragment or has_merge_metadata:
                continue

            raise ConfigDefinitionError(
                f"{cls.__name__}.{field_name} must declare merge metadata or use a "
                "ConfigFragment subclass"
            )


class ConfigFragment(BaseModel):
    """Base for domain config groups with merge-aware top-level fields."""

    model_config = ConfigDict(frozen=True)

    @classmethod
    def __pydantic_on_complete__(cls) -> None:
        super().__pydantic_on_complete__()

        if cls.__name__ == "ConfigFragment" and cls.__module__ == __name__:
            return

        for field_name, field_info in cls.model_fields.items():
            if MergeFieldMetadata.from_field(field_info) is not None:
                continue

            raise ConfigDefinitionError(
                f"{cls.__name__}.{field_name} must declare merge metadata via "
                "MergeFieldMetadata"
            )


@dataclass(frozen=True)
class MergeFieldMetadata:
    """Base Pydantic Annotated marker that declares how a config field merges across layers.

    Usage::

        active_model: Annotated[str, WithReplaceMerge()] = "mistral-medium-3-5"
        models: Annotated[list[M], WithUnionMerge(merge_key="alias")]

    Use the concrete subclasses (``WithReplaceMerge``, ``WithConcatMerge``, etc.)
    rather than instantiating this base class directly.
    """

    merge_strategy: MergeStrategy
    merge_key: str | None = None

    @classmethod
    def from_field(cls, field_info: FieldInfo) -> MergeFieldMetadata | None:
        """Extract MergeFieldMetadata from a FieldInfo's metadata, if present.

        Raises DuplicateMergeMetadataError if more than one marker is found.
        """
        result: MergeFieldMetadata | None = None
        for item in field_info.metadata:
            if isinstance(item, cls):
                if result is not None:
                    raise DuplicateMergeMetadataError(
                        f"Field has multiple MergeFieldMetadata markers: "
                        f"{result} and {item}"
                    )
                result = item
        return result


@dataclass(frozen=True)
class WithReplaceMerge(MergeFieldMetadata):
    """Higher layer wins outright."""

    merge_strategy: MergeStrategy = field(default=MergeStrategy.REPLACE, init=False)


@dataclass(frozen=True)
class WithConcatMerge(MergeFieldMetadata):
    """Lists appended in layer order."""

    merge_strategy: MergeStrategy = field(default=MergeStrategy.CONCAT, init=False)


@dataclass(frozen=True)
class WithUnionMerge(MergeFieldMetadata):
    """Lists merged by key, higher layer wins per-key."""

    merge_strategy: MergeStrategy = field(default=MergeStrategy.UNION, init=False)
    merge_key: str = ""

    def __post_init__(self) -> None:
        if not self.merge_key:
            raise TypeError("WithUnionMerge requires merge_key")


@dataclass(frozen=True)
class WithShallowMerge(MergeFieldMetadata):
    """Dicts shallow-merged, absent keys preserved."""

    merge_strategy: MergeStrategy = field(default=MergeStrategy.MERGE, init=False)


@dataclass(frozen=True)
class WithDeepMerge(MergeFieldMetadata):
    """Dicts recursively merged, absent keys preserved."""

    merge_strategy: MergeStrategy = field(default=MergeStrategy.DEEP_MERGE, init=False)


@dataclass(frozen=True)
class WithConflictMerge(MergeFieldMetadata):
    """Raises error if more than one layer provides a value."""

    merge_strategy: MergeStrategy = field(default=MergeStrategy.CONFLICT, init=False)
