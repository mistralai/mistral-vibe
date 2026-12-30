from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass
from typing import Any, cast

from pydantic import BeforeValidator, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import ErrorDetails

from vibe.core.config.layer import (
    ConfigLayer,
    EmptyLayerError,
    RawConfig,
    UntrustedLayerError,
)
from vibe.core.config.schema import ConfigFragment, ConfigSchema, MergeFieldMetadata
from vibe.core.utils.merge import MergeKeyError, MergeStrategy


class InvalidConfigError(ValueError):
    """The merged config breaks a rule of its schema, which the user can fix.

    Carries pydantic's errors as one readable issue per problem, without the
    error type and input dump of ``str(ValidationError)``, so a client can show
    it as a configuration error.
    """

    @classmethod
    def from_validation_error(cls, err: ValidationError) -> InvalidConfigError:
        return cls("; ".join(_config_issue(issue) for issue in err.errors()))


class MissingMergeKeyError(InvalidConfigError):
    """A list entry lacks the key its layers merge on, such as an MCP server's name."""


class ConfigMergeError(InvalidConfigError):
    """A layer gives a setting the wrong shape, such as a table for a list."""

    def __init__(
        self, field_name: str, layer_name: str, expected_type: str, value: Any
    ) -> None:
        actual_type = "dictionary" if isinstance(value, dict) else type(value).__name__
        message = (
            f"Invalid configuration: {field_name} from {layer_name} must be a "
            f"{expected_type}, not a {actual_type}."
        )
        if field_name == "mcp_servers" and isinstance(value, dict):
            message += " Use [[mcp_servers]] instead of [mcp_servers.<name>]."
        super().__init__(message)


def _config_issue(issue: ErrorDetails) -> str:
    """One refused setting, named once, without pydantic's ``Value error,``."""
    message = issue["msg"].removeprefix("Value error, ")
    setting = ".".join(str(part) for part in issue["loc"])
    if not setting or message.startswith(f"{setting}:"):
        return message
    return f"{setting}: {message}"


@dataclass(frozen=True, slots=True)
class _LayerData:
    name: str
    data: dict[str, Any]


class ConfigBuilder[S: ConfigSchema]:
    """Collects layers and merges them into an immutable Config[S]."""

    def __init__(self, schema: type[S]) -> None:
        self._schema = schema
        self._layers: list[ConfigLayer[RawConfig]] = []
        self._lock = asyncio.Lock()

    def add_layer(self, layer: ConfigLayer[RawConfig]) -> None:
        self._layers.append(layer)

    def add_layers(self, layers: list[ConfigLayer[RawConfig]]) -> None:
        self._layers.extend(layers)

    def insert_layer(self, layer: ConfigLayer[RawConfig], index: int) -> None:
        self._layers.insert(index, layer)

    def remove_layer(self, index: int) -> ConfigLayer[RawConfig]:
        return self._layers.pop(index)

    @property
    def layers(self) -> list[ConfigLayer[RawConfig]]:
        return self._layers

    def copy(self) -> ConfigBuilder[S]:
        """Return a new builder for the same schema with deep-copied layers."""
        new_builder = ConfigBuilder(self._schema)
        new_builder.add_layers([copy.deepcopy(layer) for layer in self._layers])
        return new_builder

    def validate(self, data: dict[str, Any]) -> S:
        return self._schema.model_validate(data)

    async def build(
        self,
        force_load: bool = False,
        *,
        layer_overrides: Mapping[str, RawConfig] | None = None,
    ) -> S:
        """Merge all layers and return a validated schema.

        Untrusted and empty layers are skipped.
        Pass ``force_load=True`` to bypass caching.
        ``layer_overrides`` previews already-validated layer values without
        mutating the layer or its backing store.
        """
        async with self._lock:
            internal_layers = self._layers.copy()
            overrides = layer_overrides or {}

            layer_dicts: list[_LayerData] = []
            key_check_documents: list[tuple[str, dict[str, Any]]] = []
            load_warnings: list[str] = []
            for layer in internal_layers:
                try:
                    data = overrides.get(layer.name)
                    loaded = data is None
                    if data is None:
                        data = await layer.load(force=force_load)
                        load_warnings.extend(layer.load_warnings)
                    raw = data.model_dump()
                    # Even when ``raw`` is empty: a layer merged from several
                    # files may have dropped every key one of them holds. An
                    # override is not what the layer holds: it is its own and
                    # only document.
                    key_check_documents.extend(
                        layer.key_check_documents(raw)
                        if loaded
                        else ((layer.name, raw),)
                    )
                    if raw:
                        layer.check_lower_layers([
                            (below.name, below.data) for below in layer_dicts
                        ])
                        documents = layer.merge_documents(raw) if loaded else (raw,)
                        layer_dicts.extend(
                            _LayerData(name=layer.name, data=document)
                            for document in documents
                            if document
                        )
                except (UntrustedLayerError, EmptyLayerError):
                    continue

            prepared = self._schema.prepare_layers([
                (ld.name, ld.data) for ld in layer_dicts
            ])
            layers = [_LayerData(name=name, data=data) for name, data in prepared]
            merged, origins, defined_entries = self._merge_fields(self._schema, layers)
            config = self._schema.validate_merged(
                merged, origins=origins, defined_entries=defined_entries
            )
            config._entry_origins = _concat_entry_origins(self._schema, layers)
            # The whole stack, not only the layers that loaded: an empty user
            # file still sits between the layers below it and those above.
            config._layer_order = tuple(layer.name for layer in internal_layers)
            config.check_layer_keys(key_check_documents)
            config.report_load_warnings(load_warnings)
            return config

    def merge(self, sources: Sequence[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
        """Merge named sparse sources, lowest priority first, without validating.

        The result stays sparse, so it can feed another merge as one layer.
        """
        layer_dicts = [_LayerData(name=name, data=data) for name, data in sources]
        merged, _, _ = self._merge_fields(self._schema, layer_dicts)
        return dict(merged)

    def _merge_fields(
        self, schema: type[S], layer_dicts: list[_LayerData]
    ) -> tuple[dict[str, Any], dict[str, str], dict[str, dict[str, tuple[str, ...]]]]:
        accumulated: dict[str, Any] = defaultdict(dict)
        origins: dict[str, str] = {}
        defined_entries: dict[str, dict[str, tuple[str, ...]]] = defaultdict(dict)
        non_default_web_fetch: dict[str, Any] = {}

        for ld in layer_dicts:
            for key, value in ld.data.items():
                if key not in schema.model_fields:
                    continue

                field_info = schema.model_fields[key]
                annotation = field_info.annotation
                if annotation is None:
                    continue

                if isinstance(annotation, type) and issubclass(
                    annotation, ConfigFragment
                ):
                    if not isinstance(value, dict):
                        continue

                    merged_fragment = False
                    for fragment_key, fragment_value in value.items():
                        if fragment_key not in annotation.model_fields:
                            continue

                        fragment_field = annotation.model_fields[fragment_key]
                        fragment_meta = MergeFieldMetadata.from_field(fragment_field)
                        if fragment_meta is None:
                            continue

                        fragment_value = self._apply_model_before_validators(
                            fragment_key, fragment_field, fragment_value
                        )
                        self._validate_merge_value(
                            f"{key}.{fragment_key}",
                            ld.name,
                            fragment_meta.merge_strategy,
                            fragment_value,
                        )
                        accumulated[key][fragment_key] = (
                            fragment_meta.merge_strategy.apply(
                                accumulated[key].get(fragment_key),
                                fragment_value,
                                key_fn=self._make_key_fn(fragment_meta),
                            )
                        )
                        merged_fragment = True
                    if merged_fragment:
                        origins[key] = ld.name
                    continue

                meta = MergeFieldMetadata.from_field(field_info)
                if meta is None:
                    continue

                value = self._apply_model_before_validators(key, field_info, value)
                below = accumulated.get(key)
                accumulated[key] = self._merge_value(
                    key, meta, accumulated, value, layer_name=ld.name
                )
                if key == "tools" and isinstance(value, dict):
                    accumulated[key], non_default_web_fetch = _merge_tools_layer(
                        below,
                        accumulated[key],
                        value,
                        layer_name=ld.name,
                        non_default_web_fetch=non_default_web_fetch,
                    )
                origins[key] = ld.name
                if meta.merge_strategy is MergeStrategy.DEEP_MERGE and isinstance(
                    value, dict
                ):
                    defined = tuple(
                        entry
                        for entry, payload in value.items()
                        if schema.defines_entry(key, payload)
                    )
                    if defined:
                        # A layer may come as several documents, one per file.
                        defined_entries[key][ld.name] = tuple(
                            dict.fromkeys([
                                *defined_entries[key].get(ld.name, ()),
                                *defined,
                            ])
                        )

        return accumulated, origins, dict(defined_entries)

    def _validate_merge_value(
        self, field_name: str, layer_name: str, strategy: MergeStrategy, value: Any
    ) -> None:
        if value is None:
            return
        if strategy in {MergeStrategy.CONCAT, MergeStrategy.UNION}:
            if isinstance(value, list) or isinstance(value, dict) and not value:
                return
            raise ConfigMergeError(field_name, layer_name, "list", value)
        if strategy in {
            MergeStrategy.MERGE,
            MergeStrategy.DEEP_MERGE,
        } and not isinstance(value, dict):
            raise ConfigMergeError(field_name, layer_name, "dictionary", value)

    def _merge_value(
        self,
        key: str,
        meta: MergeFieldMetadata,
        accumulated: dict[str, Any],
        value: Any,
        *,
        layer_name: str,
    ) -> Any:
        """Combine one field across layers, reporting a shape clash as user error.

        A strategy raises ``TypeError`` when the layers disagree on shape, which
        in practice means a setting was typed as a scalar where a table or list
        belongs. That is the user's config, not a bug, so it is re-raised as an
        ``InvalidConfigError`` naming the field and the layer -- the startup
        path prints that and exits, instead of showing a traceback, and the app
        server reports it as a configuration error.

        Neither swallowing it nor keeping one side is safe: the schema coerces
        several of these fields rather than rejecting them, so a mistyped
        ``tools`` would validate as ``{}`` and silently drop the permissions a
        lower layer had set.
        """
        try:
            return meta.merge_strategy.apply(
                accumulated.get(key), value, key_fn=self._make_key_fn(meta)
            )
        except MergeKeyError as error:
            raise MissingMergeKeyError(
                f"Invalid configuration: an entry of {key} from {layer_name} has no "
                f"{error.key!r}. Add {error.key!r} to every [[{key}]] entry."
            ) from error
        except TypeError as error:
            if key == "mcp_servers" and isinstance(value, dict):
                raise ConfigMergeError(key, layer_name, "list", value) from error
            raise InvalidConfigError(
                f"Invalid configuration for '{key}' in the {layer_name} layer: "
                f"it is a {type(value).__name__}, which cannot be combined with "
                f"the value another layer provides. Fix or remove that setting."
            ) from error

    def _apply_model_before_validators(
        self, field_name: str, field_info: FieldInfo, value: Any
    ) -> Any:
        if field_name != "models":
            return value

        for item in field_info.metadata:
            if isinstance(item, BeforeValidator):
                func = cast(Callable[[Any], Any], item.func)
                value = func(value)
        return value

    def _make_key_fn(
        self, merge_field_meta: MergeFieldMetadata
    ) -> Callable[[Any], str] | None:
        merge_key = merge_field_meta.merge_key
        if merge_key is None:
            return None

        return lambda item: item[merge_key]


def _concat_entry_origins(
    schema: type[ConfigSchema], layers: list[_LayerData]
) -> dict[str, dict[str, tuple[str, ...]]]:
    """For each top-level concatenated list of strings, the layers behind each entry.

    A layer that lists an entry twice appears twice: the merged list keeps
    both, so removing one still leaves the entry in place.
    """
    concat_fields = {
        key
        for key, field_info in schema.model_fields.items()
        if (meta := MergeFieldMetadata.from_field(field_info)) is not None
        and meta.merge_strategy is MergeStrategy.CONCAT
    }
    origins: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for ld in layers:
        for key in concat_fields & ld.data.keys():
            value = ld.data[key]
            if not isinstance(value, list):
                continue
            for entry in value:
                if isinstance(entry, str):
                    origins[key][entry].append(ld.name)
    return {
        key: {entry: tuple(names) for entry, names in entries.items()}
        for key, entries in origins.items()
    }


def _merge_allowlist_additions(
    below: Any, merged: dict[str, Any], layer: dict[str, Any]
) -> dict[str, Any]:
    """Each layer's ``allowlist_extra`` adds to the ones below it, unless the
    layer also sets ``allowlist``: that replaces the list below, additions
    included.
    """
    for tool, settings in layer.items():
        lower = below.get(tool) if isinstance(below, dict) else None
        if not isinstance(settings, dict) or not isinstance(lower, dict):
            continue
        lower_extra = lower.get("allowlist_extra")
        if not isinstance(lower_extra, list):
            continue
        if "allowlist" in settings:
            extra = settings.get("allowlist_extra", [])
        elif isinstance(settings.get("allowlist_extra"), list):
            extra = list(dict.fromkeys([*lower_extra, *settings["allowlist_extra"]]))
        else:
            continue
        merged = {**merged, tool: {**merged[tool], "allowlist_extra": extra}}
    return merged


_ADMIN_LAYER_NAME = "admin"
_DEFAULT_LAYER_NAME = "default"
_PROJECT_LAYER_NAME = "project-toml"


def _merge_tools_layer(
    below: Any,
    merged: dict[str, Any],
    layer: dict[str, Any],
    *,
    layer_name: str,
    non_default_web_fetch: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    merged = _merge_allowlist_additions(below, merged, layer)
    wf = layer.get("web_fetch")
    base_wf = (
        merged.get("web_fetch") if isinstance(merged.get("web_fetch"), dict) else None
    )
    if layer_name == _ADMIN_LAYER_NAME:
        if not isinstance(wf, dict):
            return merged, non_default_web_fetch
        from vibe.core.tools.builtins.web_fetch import merge_web_fetch_admin_over_user

        combined = merge_web_fetch_admin_over_user(
            wf, non_default_web_fetch, base_merged=base_wf
        )
        return {**merged, "web_fetch": combined}, non_default_web_fetch
    if layer_name == _DEFAULT_LAYER_NAME or not isinstance(wf, dict):
        return merged, non_default_web_fetch
    from vibe.core.tools.builtins.web_fetch import (
        merge_web_fetch_project_over_user,
        merge_web_fetch_same_trust,
    )

    if layer_name == _PROJECT_LAYER_NAME:
        combined, updated_explicit = merge_web_fetch_project_over_user(
            non_default_web_fetch, wf, base_merged=base_wf
        )
        return {**merged, "web_fetch": combined}, updated_explicit
    combined, updated_explicit = merge_web_fetch_same_trust(
        non_default_web_fetch, wf, base_merged=base_wf
    )
    return {**merged, "web_fetch": combined}, updated_explicit
