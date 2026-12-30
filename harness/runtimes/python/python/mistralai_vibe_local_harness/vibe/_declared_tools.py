# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""Tools a Session API client declares and runs itself.

A client declares tools in ``AgentHarnessState.tools`` with ``config/write``. The
model calls them like any provided tool, and each call becomes a
``client_tool`` callback that the client answers with ``callback/result``.

``SessionClientTools`` holds one Session's declared tools and its open calls.
The Host routes a call to a declared group here before any other provided-tool
executor, so a declared group always reaches the client that declared it. The
declared groups are laid over every other group of the Session, MCP and
connector groups included, and replace a group of the same name. The Session API
transport publishes the callbacks and hands it the answers.

Open calls live in memory only. A call that a stopped process left is asked of
the client again when the Session reopens, as a question to the user is: its
callback opens again under the same ID, which derives from the call's Action,
so a client that kept the callback answers it as before.
"""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import logging
import re
from typing import TYPE_CHECKING, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import JsonValue, ValidationError

from mistralai_vibe_local_harness.protocol import (
    RustContentBlock,
    RustHarnessCapabilitySet,
    RustHarnessConfig,
    RustPluginContextDefinition,
    RustProtocolError,
    RustProvidedToolCallAction,
    RustProvidedToolDefinition,
    RustTextContentBlock,
    RustToolFailedEvent,
    RustToolFailureResult,
    RustToolGroupDefinition,
    RustToolSucceededEvent,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        CallbackResult,
        ToolDefinition,
    )

logger = logging.getLogger(__name__)

DEFAULT_NAMESPACE = "client"
"""The namespace of a declared tool that names none."""

CLIENT_TOOL_CALLBACK_OPENED = "client_tool_callback_opened"
CLIENT_TOOL_CALLBACK_RESOLVED = "client_tool_callback_resolved"
"""Runtime events the Session API transport turns into callback events."""

DEFAULT_TOOL_ERROR_MESSAGE = "Tool returned an error"

DECLARED_TOOLS_LEFT_OUT = "declared_tools_left_out"
"""The code of the notice a reopened Session publishes when it cannot offer the
tools its saved configuration declares."""

_CALLBACK_ID_NAMESPACE = uuid5(
    NAMESPACE_URL, "mistralai-vibe-local-harness-client-tool"
)
_SURROGATE_PATTERN = re.compile("[\ud800-\udfff]")
_EXPOSURE: Mapping[
    str, Literal["programmatic", "direct", "direct_and_programmatic"]
] = {
    "programmatic": "programmatic",
    "direct": "direct",
    "both": "direct_and_programmatic",
}

type ClientToolEventSink = Callable[[JsonObject], None]
"""Publishes a Runtime event on the Session's stream."""


class ClientToolsRejectedError(ValueError):
    """Declared tools this Runtime cannot offer; nothing was applied."""


def tool_groups_from_definitions(
    definitions: Sequence["ToolDefinition"],
) -> list[RustToolGroupDefinition]:
    """The provided-tool groups that offer ``definitions``, one per namespace.

    Raises ``ClientToolsRejectedError`` when a namespace or tool cannot be a
    provided-tool group, such as a name that is not an identifier, or when a
    tool needs session inputs, which this Runtime does not provide. A tool's
    ``annotations`` are not carried: approvals here do not show them.
    """
    by_namespace: dict[str, list[RustProvidedToolDefinition]] = {}
    try:
        for definition in definitions:
            if definition.required_session_input_ids:
                raise ClientToolsRejectedError(
                    f"tool {definition.name!r} requires session inputs, which this "
                    "Runtime does not provide"
                )
            namespace = definition.namespace or DEFAULT_NAMESPACE
            by_namespace.setdefault(namespace, []).append(
                RustProvidedToolDefinition(
                    name=definition.name,
                    description=definition.description,
                    input_schema=dict(definition.input_schema) or {"type": "object"},
                    output_schema=dict(definition.output_schema) or None,
                    exposure=_EXPOSURE[definition.model_access],
                )
            )
        return [
            RustToolGroupDefinition(name=namespace, tools=tools)
            for namespace, tools in by_namespace.items()
        ]
    except ValidationError as invalid:
        raise ClientToolsRejectedError(
            "; ".join(str(error["msg"]) for error in invalid.errors())
        ) from invalid


def plugin_clashes(
    groups: Sequence[RustToolGroupDefinition],
    plugins: Sequence[RustPluginContextDefinition],
) -> dict[str, str]:
    """Each of ``groups`` a plugin group shares a name with, and that plugin.

    A client cannot take a name a bound plugin uses: Core would offer the
    plugin's tools while every call of that name went to the client.
    """
    names = {group.name for group in groups}
    return {
        group.name: plugin.name
        for plugin in plugins
        for group in plugin.capabilities.tool_groups
        if group.name in names
    }


def plugin_clash_message(clashes: Mapping[str, str]) -> str:
    return "; ".join(
        f"namespace {name!r} is a tool group of plugin {plugin!r}"
        for name, plugin in clashes.items()
    )


def client_tool_callback_id(action_id: str) -> str:
    """The ID of the callback a call opens: the same when a restart asks it again."""
    return str(uuid5(_CALLBACK_ID_NAMESPACE, action_id))


def _no_root() -> tuple[RustToolGroupDefinition, ...] | None:
    return None


def _no_names() -> frozenset[str]:
    return frozenset()


_ANSWERED_KEPT = 1_000
"""How many settled callback IDs a Session keeps to take a repeated answer."""


@dataclass(slots=True)
class _OpenCall:
    callback: JsonObject
    answer: asyncio.Future["CallbackResult"]


@dataclass(slots=True)
class SessionClientTools:
    """One Session's declared tools and its open ``client_tool`` callbacks.

    ``groups`` are offered next to the Session's own: a declared group replaces
    a group of the same name (``over``). ``sink`` publishes the callback events;
    a Session without one cannot run declared tools. ``own_tool_groups``, which
    the Host binds once the Session has a Runtime, gives the Session's tool
    groups without the declared ones, so a change of the declared groups brings
    back a group that an earlier declaration replaced. A subagent's
    ``inherited`` gives the groups its root declares now, or None when the root
    is not loaded.
    """

    session_id: str
    groups: tuple[RustToolGroupDefinition, ...] = ()
    sink: ClientToolEventSink | None = None
    own_tool_groups: Callable[[], Sequence[RustToolGroupDefinition]] | None = None
    inherited: Callable[[], tuple[RustToolGroupDefinition, ...] | None] = _no_root
    # The names of the Session's MCP and connector groups now. A namespace keeps
    # one owner: a client cannot declare one of them, and one that lands later
    # under a declared name is left out with a notice.
    integration_group_names: Callable[[], frozenset[str]] = _no_names
    _open: dict[str, _OpenCall] = field(default_factory=dict)
    # Callbacks an answer settled, latest last: a repeated answer is taken
    # without effect, so a client can safely retry ``callback/result``.
    _answered: dict[str, None] = field(default_factory=dict)
    _clashes_noticed: frozenset[str] = frozenset()
    # The plugin groups the configuration Core holds leaves out under a declared
    # name, by plugin and group name (``withhold``): a declaration that drops the
    # name puts them back.
    _withheld: dict[tuple[str, str], RustToolGroupDefinition] = field(
        default_factory=dict
    )

    @property
    def group_names(self) -> frozenset[str]:
        return frozenset(group.name for group in self.groups)

    def serves(self, group_name: str) -> bool:
        return group_name in self.group_names

    def integration_clashes(
        self, groups: Sequence[RustToolGroupDefinition]
    ) -> list[str]:
        """The names of ``groups`` an MCP or connector group of the Session holds."""
        taken = self.integration_group_names()
        return sorted(group.name for group in groups if group.name in taken)

    def notice_integration_clashes(self, integration_names: frozenset[str]) -> None:
        """Say once which MCP or connector groups a declared namesake leaves out."""
        clashes = frozenset(self.group_names & integration_names)
        if clashes == self._clashes_noticed:
            return
        self._clashes_noticed = clashes
        if not clashes or self.sink is None:
            return
        try:
            self.sink({
                "type": "notice",
                "level": "warning",
                "message": (
                    "These MCP or connector tool groups are left out, since this "
                    "Session's client declared tools under the same names: "
                    + ", ".join(sorted(clashes))
                ),
                "code": DECLARED_TOOLS_LEFT_OUT,
            })
        except Exception:
            logger.warning(
                "Could not publish the MCP or connector groups left out",
                extra={"session_id": self.session_id},
                exc_info=True,
            )

    def over_groups(
        self, groups: Sequence[RustToolGroupDefinition]
    ) -> list[RustToolGroupDefinition]:
        """``groups`` with the declared groups in place of their namesakes."""
        names = self.group_names
        return [*(group for group in groups if group.name not in names), *self.groups]

    def over(self, capabilities: RustHarnessCapabilitySet) -> RustHarnessCapabilitySet:
        """``capabilities`` with the declared groups in place of their namesakes."""
        return _with_tool_groups(
            capabilities, self.over_groups(capabilities.tool_groups)
        )

    def redeclared(
        self,
        capabilities: RustHarnessCapabilitySet,
        previous: Sequence[RustToolGroupDefinition],
    ) -> RustHarnessCapabilitySet:
        """``capabilities`` that carried ``previous``, with the current groups instead.

        A Session group that ``previous`` replaced comes back from
        ``own_tool_groups`` unless a current group replaces it too.
        """
        kept = [group for group in capabilities.tool_groups if group not in previous]
        kept_names = {group.name for group in kept}
        replaced = {group.name for group in previous} - kept_names
        restored = (
            [group for group in self.own_tool_groups() if group.name in replaced]
            if replaced and self.own_tool_groups is not None
            else []
        )
        return _with_tool_groups(capabilities, self.over_groups([*kept, *restored]))

    def over_config(self, config: RustHarnessConfig) -> RustHarnessConfig:
        """``config`` with the declared groups in place of their namesakes.

        A plugin bound after a client declared a name loses its group of that
        name; a client cannot declare a name a bound plugin already uses
        (``plugin_clashes``).
        """
        capabilities = self.over(config.capabilities)
        names = self.group_names
        plugins = [
            plugin.model_copy(
                update={
                    "capabilities": _with_tool_groups(
                        plugin.capabilities,
                        [
                            group
                            for group in plugin.capabilities.tool_groups
                            if group.name not in names
                        ],
                    )
                }
            )
            for plugin in config.plugins
        ]
        if capabilities is config.capabilities and plugins == config.plugins:
            return config
        return config.model_copy(
            update={"capabilities": capabilities, "plugins": plugins}, deep=True
        )

    def restored_plugins(
        self, plugins: Sequence[RustPluginContextDefinition]
    ) -> list[RustPluginContextDefinition] | None:
        """``plugins`` with the groups left out under a name no longer declared.

        None when no group comes back.
        """
        names = self.group_names
        changed = False
        restored: list[RustPluginContextDefinition] = []
        for plugin in plugins:
            held = {group.name for group in plugin.capabilities.tool_groups}
            back = [
                group
                for (owner, name), group in self._withheld.items()
                if owner == plugin.name and name not in names and name not in held
            ]
            if not back:
                restored.append(plugin)
                continue
            changed = True
            restored.append(
                plugin.model_copy(
                    update={
                        "capabilities": _with_tool_groups(
                            plugin.capabilities,
                            [*plugin.capabilities.tool_groups, *back],
                        )
                    }
                )
            )
        return restored if changed else None

    def withhold(self, config: RustHarnessConfig) -> None:
        """Remember the plugin groups ``over_config(config)`` leaves out.

        Called once Core holds that configuration, never for one it may refuse:
        ``config`` carries the Session's whole plugin set, so what it hides
        replaces what was remembered before.
        """
        names = self.group_names
        self._withheld = {
            (plugin.name, group.name): group
            for plugin in config.plugins
            for group in plugin.capabilities.tool_groups
            if group.name in names
        }

    def open_callbacks(self) -> list[JsonObject]:
        """The callbacks waiting for an answer, oldest first."""
        return [call.callback for call in self._open.values()]

    async def call(
        self, action: RustProvidedToolCallAction
    ) -> RustToolSucceededEvent | RustToolFailedEvent:
        """Open the call's callback and wait for the client's answer.

        Cancelled with its Turn, the callback closes as cancelled, unless the
        client's answer was already taken: it then closes as answered, as the
        client was told, and the Turn's cancellation goes on.
        """
        sink = self.sink
        if sink is None:
            return _failed(
                action,
                "client_tool_unavailable",
                "No Session API client serves this Session's declared tools",
            )
        callback_id = client_tool_callback_id(action.action_id)
        callback: JsonObject = {
            "kind": "client_tool",
            "id": callback_id,
            "turnId": action.turn_id,
            "toolCallId": action.call_id,
            "name": f"{action.call.group_name}.{action.call.tool_name}",
            "input": dict(action.call.arguments),
        }
        answer: asyncio.Future[CallbackResult] = (
            asyncio.get_running_loop().create_future()
        )
        self._open[callback_id] = _OpenCall(callback, answer)
        try:
            sink({"type": CLIENT_TOOL_CALLBACK_OPENED, "callback": callback})
        except BaseException:
            # Never announced: no reader may list it, nor a client answer it.
            self._open.pop(callback_id, None)
            raise
        try:
            result = await answer
        except asyncio.CancelledError:
            outcome: JsonObject = (
                _outcome(answer.result())
                if answer.done() and not answer.cancelled()
                else {"outcome": "cancelled"}
            )
            self._resolve(callback_id, action.turn_id, outcome)
            raise
        self._resolve(callback_id, action.turn_id, _outcome(result))
        return _tool_event(action, result)

    def answer(self, result: "CallbackResult") -> bool:
        """Settle an open call with the client's answer.

        A later answer to a call an answer settled is taken without effect.
        Returns False when no call has this callback ID, or its call was
        cancelled instead.
        """
        call = self._open.get(result.callback_id)
        if call is None or call.answer.done():
            return result.callback_id in self._answered
        call.answer.set_result(result)
        self._answered[result.callback_id] = None
        while len(self._answered) > _ANSWERED_KEPT:
            del self._answered[next(iter(self._answered))]
        # Resolved now rather than when the call resumes, so the bookmark that
        # ``callback/result`` replies with already covers the resolve event.
        self._resolve(
            result.callback_id, str(call.callback["turnId"]), _outcome(result)
        )
        return True

    def _resolve(self, callback_id: str, turn_id: str, outcome: JsonObject) -> None:
        if self._open.pop(callback_id, None) is None or self.sink is None:
            return
        try:
            self.sink({
                "type": CLIENT_TOOL_CALLBACK_RESOLVED,
                "callbackId": callback_id,
                "turnId": turn_id,
                "outcome": outcome,
            })
        except Exception:
            # Resolved while its Session shuts down: a failed publish must not
            # replace the call's own outcome or its cancellation.
            logger.warning(
                "Could not publish a resolved client tool callback",
                extra={"session_id": self.session_id, "callback_id": callback_id},
                exc_info=True,
            )


def _with_tool_groups(
    capabilities: RustHarnessCapabilitySet, groups: list[RustToolGroupDefinition]
) -> RustHarnessCapabilitySet:
    if groups == capabilities.tool_groups:
        return capabilities
    return capabilities.model_copy(update={"tool_groups": groups}, deep=True)


def _outcome(result: "CallbackResult") -> JsonObject:
    if result.error is None:
        return {"outcome": "answered"}
    return {
        "outcome": "failed",
        "error": result.error.model_dump(mode="json", by_alias=True, exclude_none=True),
    }


def _tool_event(
    action: RustProvidedToolCallAction, result: "CallbackResult"
) -> RustToolSucceededEvent | RustToolFailedEvent:
    """The tool result of a client's answer.

    ``error`` means the call did not run. Otherwise the result holds the
    answer's content blocks, else its ``output`` as text, else nothing; ``meta``
    stays with the result and the model never reads it. ``is_error`` marks a
    tool error the model reads.
    """
    if result.error is not None:
        return _failed(
            action,
            result.error.code or "callback_failed",
            result.error.message,
            details=result.error.details,
        )
    try:
        content = _content(result)
    except (ValidationError, ValueError) as invalid:
        return _failed(
            action,
            "invalid_callback_result",
            f"Client tool content is invalid: {invalid}",
        )
    fields: dict[str, object] = {"content": content, "_meta": result.meta or None}
    if result.content is None or result.output is not None:
        fields["structured_content"] = result.output
    if not result.is_error:
        return RustToolSucceededEvent(
            action_id=action.action_id,
            call_id=action.call_id,
            result=RustToolSuccessResult.model_validate(fields),
        )
    return RustToolFailedEvent(
        action_id=action.action_id,
        call_id=action.call_id,
        result=RustToolFailureResult.model_validate({
            **fields,
            "error": RustProtocolError(
                code="tool_returned_error",
                message=_error_text(content) or DEFAULT_TOOL_ERROR_MESSAGE,
                retryable=False,
                details=None,
            ),
        }),
    )


def _content(result: "CallbackResult") -> list[RustContentBlock]:
    if result.content is None:
        if result.output is None:
            return []
        output = result.output
        text = output if isinstance(output, str) else _model_json_text(output)
        return [RustTextContentBlock(text=text)]
    # Imported here: a process the Session API does not serve never loads it.
    from mistralai_vibe_local_harness.vibe._session_api_content import (
        tool_result_blocks,
    )

    return tool_result_blocks(result.content)


def _model_json_text(value: JsonValue) -> str:
    """``value`` as JSON text that keeps non-ASCII characters as written."""
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return _SURROGATE_PATTERN.sub(lambda match: f"\\u{ord(match.group()):04x}", text)


def _error_text(content: Sequence[RustContentBlock]) -> str:
    return "\n".join(
        block.text for block in content if isinstance(block, RustTextContentBlock)
    )


def _failed(
    action: RustProvidedToolCallAction,
    code: str,
    message: str,
    *,
    details: JsonValue = None,
) -> RustToolFailedEvent:
    return RustToolFailedEvent(
        action_id=action.action_id,
        call_id=action.call_id,
        result=RustToolFailureResult(
            error=RustProtocolError(
                code=code, message=message, retryable=False, details=details
            )
        ),
    )


__all__ = [
    "CLIENT_TOOL_CALLBACK_OPENED",
    "CLIENT_TOOL_CALLBACK_RESOLVED",
    "DECLARED_TOOLS_LEFT_OUT",
    "DEFAULT_NAMESPACE",
    "ClientToolEventSink",
    "ClientToolsRejectedError",
    "SessionClientTools",
    "client_tool_callback_id",
    "plugin_clash_message",
    "plugin_clashes",
    "tool_groups_from_definitions",
]
