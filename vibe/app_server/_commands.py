"""The ``commands/*`` API: the harness builtins a ``/`` popup lists."""

from __future__ import annotations

from vibe.app_server._dispatch import validate_params
from vibe.app_server._model import ProtocolModel
from vibe.app_server.protocol import (
    CommandsListParams,
    CommandsListResponse,
    CommandView,
)
from vibe.core.commands.builtin_registry import AcpCommandRegistry

__all__ = ["COMMAND_METHODS", "CommandsController"]

COMMAND_METHODS = frozenset({"commands/list"})


class CommandsController:
    """Serves the built-in commands the agent's ACP handshake used to advertise.

    The registry is data only — its command kinds describe execution paths on
    surfaces that run them; here only the listing answers.
    """

    def __init__(self) -> None:
        self._registry = AcpCommandRegistry()

    async def dispatch(self, method: str, raw_params: dict) -> ProtocolModel:
        match method:
            case "commands/list":
                validate_params(CommandsListParams, raw_params)
                return CommandsListResponse(
                    commands=[
                        CommandView(
                            name=command.name,
                            description=command.description,
                            **(
                                {"input_hint": command.input_hint}
                                if command.input_hint is not None
                                else {}
                            ),
                        )
                        for command in self._registry.commands.values()
                    ]
                )
            case _:
                raise AssertionError(f"Unknown commands method: {method}")
