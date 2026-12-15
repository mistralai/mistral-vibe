from __future__ import annotations

from collections.abc import Mapping
import copy
import functools
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, cast, get_args

from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic.fields import FieldInfo
from pydantic_core.core_schema import ErrorType
from pydantic_settings import BaseSettings, EnvSettingsSource, SettingsError

from vibe.core.config.fingerprint import create_dict_fingerprint
from vibe.core.config.layer import ConfigLayer, RawConfig
from vibe.core.config.types import LayerConfigSnapshot
from vibe.observability.logging import logger
from vibe.utils.session_environment import environ_snapshot

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails


class _EnvBase(BaseModel):
    # BaseSettings' defaults; the variables come from ``_VariablesSource``.
    model_config = ConfigDict(extra="ignore", validate_default=True)


class _VariablesSource(EnvSettingsSource):
    """pydantic-settings' parsing of ``VIBE_*`` variables, over the given ones.

    A ``BaseSettings`` builds its default environment sources, which read
    ``os.environ``, even when ``settings_customise_sources`` drops them; that read
    raises ``KeyError`` when another thread deletes a variable meanwhile (see
    ``environ_snapshot``).
    """

    def __init__(self, model: type[BaseModel], variables: Mapping[str, str]) -> None:
        self._variables = variables
        super().__init__(
            cast("type[BaseSettings]", model),
            case_sensitive=False,
            env_prefix="VIBE_",
            env_nested_delimiter="__",
            env_ignore_empty=True,
        )

    def _load_env_vars(self) -> Mapping[str, str | None]:
        return {name.lower(): value for name, value in self._variables.items() if value}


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
            environ_snapshot() if self._environ is None else self._environ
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
    settings_class: type[BaseModel], variables: tuple[tuple[str, str], ...]
) -> bool:
    """Whether a variable sets a field whose validation can resolve a path."""
    fields = _path_fields(settings_class)
    return any(
        name[len("VIBE_") :].lower().split("__", 1)[0] in fields
        for name, _ in variables
    )


@functools.cache
def _path_fields(settings_class: type[BaseModel]) -> frozenset[str]:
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
    settings_class: type[BaseModel], variables: tuple[tuple[str, str], ...]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    try:
        return _parse(settings_class, variables), ()
    except (SettingsError, ValidationError):
        pass
    data: dict[str, Any] = {}
    warnings: list[str] = []
    for field_name, info in settings_class.model_fields.items():
        try:
            data |= _parse(_settings_class({field_name: info}), variables)
        except (SettingsError, ValidationError) as error:
            env_name = f"VIBE_{field_name.upper()}"
            warning = (
                f"Ignoring unparseable {env_name} or {env_name}__* environment"
                f" value{_reasons(error)}"
            )
            logger.warning("%s", warning)
            warnings.append(warning)
    return data, tuple(warnings)


def _parse(
    settings_class: type[BaseModel], variables: tuple[tuple[str, str], ...]
) -> dict[str, Any]:
    values = _VariablesSource(settings_class, dict(variables))()
    return settings_class.model_validate(values).model_dump(exclude_unset=True)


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
def _schema_settings_class(schema: type[BaseModel]) -> type[BaseModel]:
    return _settings_class(schema.model_fields)


def _settings_class(fields: dict[str, FieldInfo]) -> type[BaseModel]:
    definitions: dict[str, Any] = {
        name: (info.annotation, info) for name, info in fields.items()
    }
    return create_model("_EnvSchema", __base__=_EnvBase, **definitions)
