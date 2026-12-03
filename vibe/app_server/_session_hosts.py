"""Sessions this app server does not run itself.

A starter or peer id that a session host owns is one of that host's sessions,
not a local one: the host resolves the peers its sessions name and takes their
messages and owed replies through its own link, which the client's
`sessionPeers` does not gate. It marks the refusals that are final. The process builds
its hosts once and hands them to every layer that needs them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol

from pydantic import Field

from vibe.app_server.protocol import (
    ReplyOutcome,
    SessionOptions,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
    SessionStartParams,
)
from vibe.core.config.vibe_schema import VibeConfigSchema


class HostedSendParams(SessionPeerSendParams):
    """A send to a host's session. Its extra fields never reach the client."""

    # The peer the session named, which its host resolves.
    to: str | None = Field(default=None, exclude=True)
    # The ended turn a reply is for, and how it ended.
    reply_turn_id: str | None = Field(default=None, exclude=True)
    reply_outcome: ReplyOutcome | None = Field(default=None, exclude=True)

    @classmethod
    def of(
        cls,
        params: SessionPeerSendParams,
        *,
        to: str | None = None,
        reply_turn_id: str | None = None,
        reply_outcome: ReplyOutcome | None = None,
    ) -> HostedSendParams:
        fields = {
            name: getattr(params, name) for name in SessionPeerSendParams.model_fields
        }
        return cls(
            **fields, to=to, reply_turn_id=reply_turn_id, reply_outcome=reply_outcome
        )


class SessionHost(Protocol):
    """A host's sessions relay their user's words, so ``_sender_meta`` gives
    their messages the ``relays_user`` role.
    """

    @property
    def max_reply_chars(self) -> int: ...

    def owns(self, session_id: str) -> bool: ...

    # A start it asked for, as it may run on this machine.
    def hosted_start(
        self, params: SessionStartParams, config: VibeConfigSchema
    ) -> SessionStartParams: ...

    # Applied whenever a session it started opens.
    def session_options(self, options: SessionOptions) -> SessionOptions: ...

    # `instance` is the client the send leaves from.
    async def deliver(
        self, params: HostedSendParams, *, instance: str | None
    ) -> SessionPeerSendResponse: ...

    # A turn the session owes a reply waits on the user. Raising means it was
    # not told; the session tells it again on its next open.
    async def deliver_waiting(
        self, params: SessionPeerWaitingParams, *, instance: str | None
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class SessionHosts:
    hosts: tuple[SessionHost, ...] = ()

    def of(self, session_id: str | None) -> SessionHost | None:
        if session_id is None:
            return None
        return next((host for host in self.hosts if host.owns(session_id)), None)


NO_SESSION_HOSTS: Final = SessionHosts()
