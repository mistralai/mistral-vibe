"""How a Session hands Smart Approve the capabilities it uses, and nothing more.

The classifier reports its own model call through the Session's existing
channels: the request shape through the request-sent sink the runtime's calls
use (``vibe.request_sent``, call type ``smart_approve``), its metadata and cache
affinity through the derivation's holders, its usage through the Session's
shared budget. A classification reaches ``vibe.tool_classification`` through
the sink the Session binds.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from pydantic import JsonValue

from vibe.app_server.smart_approve._classifier import ClassifierRoute, ModelClassifier
from vibe.app_server.smart_approve._local import LocalToolPolicy
from vibe.app_server.smart_approve._policy import (
    ClassificationRecorder,
    ClassificationTelemetry,
    SmartApprovePolicy,
    SmartApproveSessions,
)

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import RequestSentTelemetry
    from vibe.core.llm.completion_budget import RunCompletionBudget

type ClassificationSink = Callable[[Mapping[str, JsonValue]], None]


class ClassifierRoutes:
    """The classifier route of the derivation each Session last adopted.

    Shared by every policy built under one Session context, keyed by the
    Session's own id so forks sharing a context do not clobber each other's
    route, while a Session's running policy still follows a model switch
    through ``config/write`` without pushing a new policy.
    """

    __slots__ = ("_by_session",)

    def __init__(self) -> None:
        self._by_session: dict[str, Callable[[], ClassifierRoute]] = {}

    def adopt(
        self, session_id: str, route: Callable[[], ClassifierRoute] | None
    ) -> None:
        if route is not None:
            self._by_session[session_id] = route

    def close(self, session_id: str) -> None:
        self._by_session.pop(session_id, None)

    def share(self, other: ClassifierRoutes) -> None:
        """Read and move the same routes as ``other``: a context rebuilt for a
        live Session, whose running policy still reads ``other``.
        """
        self._by_session = other._by_session

    def current(
        self, session_id: str, fallback: Callable[[], ClassifierRoute]
    ) -> ClassifierRoute:
        """The adopted route for ``session_id``; ``fallback`` before any adopt."""
        return self._by_session.get(session_id, fallback)()


class SmartApproveSlot:
    """One derivation's link from Smart Approve back to its Session.

    The derivation builds the policy before the Session, and so its telemetry
    client, exists. The Session binds the slot when it adopts the derivation;
    until then a classification reaches no telemetry. ``route`` is the
    derivation's classifier route, which the Session adopts with it.
    """

    __slots__ = ("_root_session_id", "_session_id", "_sink", "route")

    def __init__(self, route: Callable[[], ClassifierRoute] | None = None) -> None:
        self._sink: ClassificationSink | None = None
        self._session_id: str = ""
        self._root_session_id: Callable[[], str] = lambda: ""
        self.route = route

    def bind(
        self,
        sink: ClassificationSink,
        *,
        session_id: str,
        root_session_id: Callable[[], str],
    ) -> None:
        # The root is read on each call: a fork or a resumed child learns its
        # root after the Session binds the slot. The Session's own id is fixed
        # from open and keys ``ClassifierRoutes`` so forks do not share a slot.
        self._sink = sink
        self._session_id = session_id
        self._root_session_id = root_session_id

    def session_id(self) -> str:
        return self._session_id

    def root_session_id(self) -> str:
        return self._root_session_id()

    def tool_classification(self, properties: Mapping[str, JsonValue]) -> None:
        if self._sink is not None:
            self._sink(properties)


class _SessionReports:
    def __init__(
        self,
        *,
        metadata: Callable[[], Mapping[str, str]],
        affinity_id: Callable[[], str | None],
        request_sent: Callable[[RequestSentTelemetry], None],
        budget: Callable[[], RunCompletionBudget | None],
    ) -> None:
        self._metadata = metadata
        self._affinity_id = affinity_id
        self._request_sent = request_sent
        self._budget = budget

    def request_metadata(self) -> Mapping[str, str]:
        return self._metadata()

    def affinity_id(self) -> str | None:
        return self._affinity_id()

    def request_sent(
        self,
        *,
        model: str,
        nb_context_chars: int,
        nb_context_messages: int,
        nb_prompt_chars: int,
        reasoning_effort: str,
    ) -> None:
        from mistralai_vibe_local_harness.vibe import RequestSentTelemetry

        self._request_sent(
            RequestSentTelemetry(
                model=model,
                purpose="classify",
                iteration=0,
                nb_context_chars=nb_context_chars,
                nb_context_messages=nb_context_messages,
                nb_prompt_chars=nb_prompt_chars,
                reasoning_effort=reasoning_effort,
            )
        )

    def budget(self) -> RunCompletionBudget | None:
        return self._budget()


class _ClassificationSinkTelemetry:
    __slots__ = ("_sink",)

    def __init__(self, sink: ClassificationSink) -> None:
        self._sink = sink

    def tool_classification(self, properties: Mapping[str, JsonValue]) -> None:
        self._sink(properties)


def smart_approve_policy(
    *,
    routes: ClassifierRoutes,
    sessions: SmartApproveSessions,
    telemetry: ClassificationTelemetry | ClassificationSink,
    session_id: Callable[[], str],
    fallback_route: Callable[[], ClassifierRoute],
    metadata: Callable[[], Mapping[str, str]],
    affinity_id: Callable[[], str | None],
    request_sent: Callable[[RequestSentTelemetry], None],
    budget: Callable[[], RunCompletionBudget | None],
    record: ClassificationRecorder | None = None,
) -> SmartApprovePolicy:
    """Build one Session's ``SmartApprovePolicy``, reading its adopted route.

    ``record`` persists each settled call's classification, where the caller
    keeps it; the local runtime's records ride on its tool results instead.
    """
    reports = _SessionReports(
        metadata=metadata,
        affinity_id=affinity_id,
        request_sent=request_sent,
        budget=budget,
    )
    classifier = ModelClassifier(
        lambda: routes.current(session_id(), fallback_route), reports
    )
    sink = _ClassificationSinkTelemetry(telemetry) if callable(telemetry) else telemetry
    return SmartApprovePolicy(classifier, sink, sessions, record)


def local_tool_policy(
    *,
    routes: ClassifierRoutes,
    sessions: SmartApproveSessions,
    slot: SmartApproveSlot,
    metadata: Callable[[], Mapping[str, str]],
    affinity_id: Callable[[], str | None],
    request_sent: Callable[[RequestSentTelemetry], None],
    budget: Callable[[], RunCompletionBudget | None],
) -> LocalToolPolicy:
    """The local runtime's ``tool_policy`` for one derivation of a Session.

    It classifies on the route the Session adopted last (``routes``), falling
    back to the slot's own before the Session adopts any derivation.
    """
    own = slot.route
    if own is None:
        raise ValueError("the slot carries no classifier route")
    policy = smart_approve_policy(
        routes=routes,
        sessions=sessions,
        telemetry=slot,
        session_id=slot.session_id,
        fallback_route=own,
        metadata=metadata,
        affinity_id=affinity_id,
        request_sent=request_sent,
        budget=budget,
    )
    return LocalToolPolicy(policy, slot.root_session_id)


__all__ = [
    "ClassificationSink",
    "ClassifierRoutes",
    "SmartApproveSlot",
    "local_tool_policy",
    "smart_approve_policy",
]
