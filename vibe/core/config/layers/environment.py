from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
import copy
import functools
import os
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, get_args

from pydantic import BaseModel, ValidationError, create_model
from pydantic.fields import FieldInfo
from pydantic_core.core_schema import ErrorType
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    SettingsError,
)

from vibe.core.config.fingerprint import create_dict_fingerprint
from vibe.core.config.layer import ConfigLayer, RawConfig
from vibe.core.config.types import LayerConfigSnapshot
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails


# The variables a parse reads, instead of ``os.environ``: the layer's own.
_parsed_variables: ContextVar[Mapping[str, str] | None] = ContextVar(
    "parsed_variables", default=None
)


class _VariablesSource(EnvSettingsSource):
    """pydantic-settings' environment source, over ``_parsed_variables``."""

    def _load_env_vars(self) -> Mapping[str, str | None]:
        return {
            name if self.case_sensitive else name.lower(): value
            for name, value in (_parsed_variables.get() or {}).items()
            if not (self.env_ignore_empty and value == "")
        }


class _EnvBase(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="VIBE_",
        case_sensitive=False,
        env_nested_delimiter="__",
        env_ignore_empty=True,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings, _VariablesSource(settings_cls))


class EnvironmentLayer(ConfigLayer[RawConfig]):
    """Reads VIBE_* env vars via pydantic-settings, which handles type coercion
    and validation against the schema.

    A top-level field whose variables do not parse is ignored with a warning, so an
    unrelated tool exporting a colliding ``VIBE_*`` name cannot block startup. A
    nested field such as ``VIBE_SESSION_LOGGING__ENABLED`` drops its whole
    ``VIBE_SESSION_LOGGING`` group.

    ``environ`` is a session's own environment, read instead of the process's.
    """

    NAME = "environment"

    def __init__(
        self,
        *,
        name: str = NAME,
        schema: type[BaseModel],
        environ: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(name=name)

        self._settings_class = _schema_settings_class(schema)
        # A copy: layers are deep-copied with their orchestrator.
        self._environ = None if environ is None else dict(environ)
        self._load_warnings: tuple[str, ...] = ()

    @property
    def load_warnings(self) -> tuple[str, ...]:
        return self._load_warnings

    async def _check_trust(self) -> bool:
        return True

    async def _build_config_snapshot(self) -> LayerConfigSnapshot:
        data = self._read_environment()
        fingerprint = create_dict_fingerprint(data)
        return LayerConfigSnapshot(data=data, fingerprint=fingerprint)

    async def _save_to_store(self, _next_config: RawConfig) -> str:
        raise NotImplementedError(
            "EnvironmentLayer patch persistence is not implemented yet"
        )

    def _read_environment(self) -> dict[str, Any]:
        variables = _vibe_variables(
            os.environ if self._environ is None else self._environ
        )
        parse = (
            _parse_environment.__wrapped__
            if _resolves_paths(self._settings_class, variables)
            else _parse_environment
        )
        data, self._load_warnings = parse(self._settings_class, variables)
        return copy.deepcopy(data)


def _vibe_variables(environ: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (name, value)
            for name, value in environ.items()
            if name.upper().startswith("VIBE_")
        )
    )


def _resolves_paths(
    settings_class: type[BaseSettings], variables: tuple[tuple[str, str], ...]
) -> bool:
    """Whether a variable sets a field whose validation can resolve a path."""
    fields = _path_fields(settings_class)
    return any(
        name[len("VIBE_") :].lower().split("__", 1)[0] in fields
        for name, _ in variables
    )


@functools.cache
def _path_fields(settings_class: type[BaseSettings]) -> frozenset[str]:
    # A Path or a nested model's validators may follow a symlink, which can be retargeted.
    return frozenset(
        name
        for name, info in settings_class.model_fields.items()
        if _may_resolve_paths(info.annotation)
    )


def _may_resolve_paths(annotation: object) -> bool:
    if isinstance(annotation, type) and issubclass(annotation, PurePath | BaseModel):
        return True
    return any(_may_resolve_paths(arg) for arg in get_args(annotation))


# Every config build reads the environment: the same variables parse once.
@functools.lru_cache(maxsize=16)
def _parse_environment(
    settings_class: type[BaseSettings], variables: tuple[tuple[str, str], ...]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    token = _parsed_variables.set(dict(variables))
    try:
        return _parse_variables(settings_class)
    finally:
        _parsed_variables.reset(token)


def _parse_variables(
    settings_class: type[BaseSettings],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    try:
        return settings_class().model_dump(exclude_unset=True), ()
    except (SettingsError, ValidationError):
        pass
    data: dict[str, Any] = {}
    warnings: list[str] = []
    for field_name, info in settings_class.model_fields.items():
        try:
            data |= _settings_class({field_name: info})().model_dump(exclude_unset=True)
        except (SettingsError, ValidationError) as error:
            env_name = f"VIBE_{field_name.upper()}"
            warning = (
                f"Ignoring unparseable {env_name} or {env_name}__* environment"
                f" value{_reasons(error)}"
            )
            logger.warning("%s", warning)
            warnings.append(warning)
    return data, tuple(warnings)


def _reasons(error: SettingsError | ValidationError) -> str:
    if not isinstance(error, ValidationError):
        return ""
    reasons = "; ".join(
        f"{'.'.join(map(str, detail['loc']))}: {_input_free_message(detail)}"
        for detail in error.errors(include_input=False, include_url=False)
    )
    return f": {reasons}"


def _input_free_message(detail: ErrorDetails) -> str:
    # A variable can hold a secret: a message filled from context or written
    # by a validator can quote it, so only pydantic's fixed messages are shown.
    if "ctx" in detail or detail["type"] not in _BUILTIN_ERROR_TYPES:
        return detail["type"]
    return detail["msg"]


_BUILTIN_ERROR_TYPES = frozenset(get_args(ErrorType))


@functools.cache
def _schema_settings_class(schema: type[BaseModel]) -> type[BaseSettings]:
    return _settings_class(schema.model_fields)


def _settings_class(fields: dict[str, FieldInfo]) -> type[BaseSettings]:
    definitions: dict[str, Any] = {
        name: (info.annotation, info) for name, info in fields.items()
    }
    return create_model("_EnvSchema", __base__=_EnvBase, **definitions)
