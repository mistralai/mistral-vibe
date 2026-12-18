"""Value types shared by Session state, events, and procedures."""

from typing import Annotated, Literal

from pydantic import Field

from ....session_values import EXPERIMENTAL
from ....session_values import EncryptedValue as EncryptedValue
from ....session_values import OutputType as OutputType
from ....session_values import ProtocolError as ProtocolError
from ....session_values import UnknownValue as UnknownValue

type SessionId = str
type TurnId = str
type HistoryEntryId = str
type ToolCallId = str
type CallbackId = str
type EventId = str
type AppToolCallId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._-]+$",
        description="1 to 128 ASCII letters, digits, `.`, `_` or `-`, such as a UUID.",
        json_schema_extra=EXPERIMENTAL,
    ),
]
"""The id an app gives its tool call. The Session names the call's actions, Hook callbacks and
log lines after it, joining their parts with `:`, so it holds no `:`, no line break, and is
short."""
type UnixMs = int
type Uri = str
type AbsolutePath = str
type MessageRole = Literal["system", "user", "assistant"]
type ToolKind = Literal["builtin", "local", "mcp", "client", "plugin", "connector"]
type GenerationStatus = Literal["generating", "complete"]
type SessionStatus = Literal["running", "waiting", "terminated"]
type TurnStatus = Literal["running", "blocked", "terminated"]

DEFAULT_INTERRUPT_REASON = "interrupt requested"
"""Reason recorded when a Turn interruption does not give one.

Clients and parent agents share it, so an interrupted Turn ends the same way
whoever interrupted it.
"""
