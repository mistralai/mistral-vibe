"""SDK-independent contracts for Runtime-owned connector execution."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence, Set
from dataclasses import dataclass, fields, is_dataclass
import functools
import operator
from types import MappingProxyType
from typing import Any, Literal, Protocol

from pydantic import JsonValue

from mistralai_vibe_local_harness.vibe._mcp_before_call import BeforeCallStep
from mistralai_vibe_local_harness.vibe._tool_schemas import ToolsLeftOutSignal

type JsonObject = dict[str, JsonValue]
type JsonSchema = bool | JsonObject
type ConnectorAuthAction = Literal[
    "none", "oauth", "credentials_setup", "no_auth_connect", "unknown"
]
type ConnectorSourceStatus = Literal[
    "disabled", "connected", "needs_auth", "needs_setup", "needs_connect", "unavailable"
]


@dataclass(frozen=True, slots=True)
class ResolvedConnectorTool:
    raw_name: str
    description: str | None
    input_schema: Mapping[str, JsonValue]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "input_schema", MappingProxyType(dict(self.input_schema))
        )


@dataclass(frozen=True, slots=True)
class ResolvedConnector:
    raw_id: str
    alias: str
    display_name: str
    ready: bool
    auth_action: ConnectorAuthAction
    tools: tuple[ResolvedConnectorTool, ...]
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ResolvedConnectorCatalog:
    revision: str
    connectors: tuple[ResolvedConnector, ...]


@dataclass(frozen=True, slots=True)
class ResolvedConnectorSetting:
    alias: str
    disabled: bool
    disabled_tools: frozenset[str]


@dataclass(frozen=True, slots=True)
class ResolvedConnectorSelection:
    selection_revision: str
    enable_connectors: bool
    implicit_source_enabled: bool
    connector_settings: tuple[ResolvedConnectorSetting, ...]
    enabled_tools: tuple[str, ...]
    disabled_tools: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConnectorToolDescriptor:
    raw_connector_id: str
    alias: str
    remote_name: str
    group_name: str
    programmatic_name: str
    display_name: str
    description: str
    input_schema: JsonSchema
    enabled: bool


@dataclass(frozen=True, slots=True)
class ConnectorToolRoute:
    group_name: str
    tool_name: str
    raw_connector_id: str
    remote_tool_name: str
    catalog_revision: str
    route_revision: str


@dataclass(frozen=True, slots=True)
class ConnectorToolGroup:
    name: str
    description: str
    tools: tuple[ConnectorToolDescriptor, ...]


@dataclass(frozen=True, slots=True)
class ConnectorSourceState:
    raw_id: str
    alias: str
    display_name: str
    status: ConnectorSourceStatus
    tools: tuple[ConnectorToolDescriptor, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True, weakref_slot=True)
class ConnectorRouteSnapshot:
    catalog_revision: str
    selection_revision: str
    route_revision: str
    groups: tuple[ConnectorToolGroup, ...]
    routes: Mapping[tuple[str, str], ConnectorToolRoute]
    sources: tuple[ConnectorSourceState, ...]


def identical_connector_values(left: object, right: object) -> bool:
    """Whether two connector values hold the same content, down to JSON types.

    Python equality treats ``1``, ``1.0`` and ``True`` as one value, and
    ``0.0`` as ``-0.0``, though each serializes to different JSON and so to a
    different digest or schema. Values that compare equal here also serialize
    alike. Shared parts are recognized by identity, so equal copies built from
    the same source compare in time proportional to what was copied.
    """
    if left is right:
        return True
    kind = type(left)
    if kind is not type(right):
        return False
    return _comparison_of(kind)(left, right)


@functools.cache
def _comparison_of(kind: type) -> Callable[[Any, Any], bool]:
    if issubclass(kind, float):
        return _identical_floats
    if issubclass(kind, Mapping):
        return _identical_mappings
    if issubclass(kind, tuple | list):
        return _identical_sequences
    if issubclass(kind, Set):
        return _identical_sets
    if is_dataclass(kind):
        return functools.partial(
            _identical_fields, tuple(field.name for field in fields(kind))
        )
    return operator.eq


def _identical_floats(left: float, right: float) -> bool:
    return left.hex() == right.hex()


def _identical_fields(names: tuple[str, ...], left: object, right: object) -> bool:
    return all(
        identical_connector_values(getattr(left, name), getattr(right, name))
        for name in names
    )


def _identical_mappings(
    left: Mapping[object, object], right: Mapping[object, object]
) -> bool:
    return left.keys() == right.keys() and all(
        identical_connector_values(value, right[key]) for key, value in left.items()
    )


def _identical_sequences(left: Sequence[object], right: Sequence[object]) -> bool:
    return len(left) == len(right) and all(
        identical_connector_values(item, other)
        for item, other in zip(left, right, strict=True)
    )


def _identical_sets(left: Set[object], right: Set[object]) -> bool:
    if len(left) != len(right):
        return False
    if all(type(member) is str for member in left) and all(
        type(member) is str for member in right
    ):
        return left == right
    unmatched = list(right)
    for member in left:
        match = next(
            (
                index
                for index, other in enumerate(unmatched)
                if identical_connector_values(member, other)
            ),
            None,
        )
        if match is None:
            return False
        del unmatched[match]
    return True


@dataclass(frozen=True, slots=True)
class ConnectorNormalizedResult:
    content: tuple[JsonObject, ...] = ()
    structured_content: JsonValue = None
    meta: JsonObject | None = None
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class ConnectorAuthorizationRequiredSignal:
    raw_connector_id: str
    alias: str
    accepted_catalog_revision: str
    action: ConnectorAuthAction
    reason: Literal["needs_auth", "needs_setup", "gateway_rejected"]


type ConnectorRuntimeEventSink = Callable[
    [ConnectorAuthorizationRequiredSignal | ToolsLeftOutSignal], Awaitable[None] | None
]


class ConnectorRuntimeFailure(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after_s: int | None = None,
        before_call_step: BeforeCallStep | None = None,
    ) -> None:
        self.code = code
        self.retryable = retryable
        self.retry_after_s = retry_after_s
        self.before_call_step: BeforeCallStep | None = before_call_step
        super().__init__(message)


def connector_authorization_required() -> ConnectorRuntimeFailure:
    """The connector needs authorization; the runtime withdraws it for the turn."""
    return ConnectorRuntimeFailure(
        "connector_authorization_required", "Connector authorization is required"
    )


def connector_sign_in_unavailable() -> ConnectorRuntimeFailure:
    """The host's platform sign-in is briefly out of reach; the call may succeed later.

    Unlike ``connector_authorization_required``, the connector stays routed.
    """
    return ConnectorRuntimeFailure(
        "connector_sign_in_unavailable",
        "The Mistral sign-in is briefly unavailable",
        retryable=True,
    )


class ConnectorGateway(Protocol):
    async def call(
        self,
        *,
        raw_connector_id: str,
        remote_tool_name: str,
        arguments: JsonObject,
        session_id: str | None = None,
    ) -> ConnectorNormalizedResult: ...

    async def aclose(self) -> None: ...


# The usage attribution of one Session, read before each gateway request: the
# host computes it on each call, as it does for the Session's model calls.
type ConnectorMetadataSource = Callable[[], Mapping[str, str] | None]

# Builds the gateway of one Session, which attributes its usage with the source.
type ConnectorGatewayFactory = Callable[[ConnectorMetadataSource], ConnectorGateway]


type ConnectorSnapshotAcceptor = Callable[[ConnectorRouteSnapshot], Awaitable[None]]


def empty_connector_snapshot() -> ConnectorRouteSnapshot:
    return ConnectorRouteSnapshot(
        catalog_revision="",
        selection_revision="",
        route_revision="",
        groups=(),
        routes=MappingProxyType({}),
        sources=(),
    )


__all__ = [
    "ConnectorAuthorizationRequiredSignal",
    "ConnectorGateway",
    "ConnectorGatewayFactory",
    "ConnectorMetadataSource",
    "ConnectorNormalizedResult",
    "ConnectorRouteSnapshot",
    "ConnectorRuntimeEventSink",
    "ConnectorRuntimeFailure",
    "ConnectorSnapshotAcceptor",
    "ConnectorSourceState",
    "ConnectorSourceStatus",
    "ConnectorToolDescriptor",
    "ConnectorToolGroup",
    "ConnectorToolRoute",
    "ResolvedConnector",
    "ResolvedConnectorCatalog",
    "ResolvedConnectorSelection",
    "ResolvedConnectorSetting",
    "ResolvedConnectorTool",
    "connector_authorization_required",
    "connector_sign_in_unavailable",
    "empty_connector_snapshot",
    "identical_connector_values",
]
