"""The model call that classifies one tool call.

A classifier failure of any kind (timeout, provider error, unparsable answer,
refused by the Session's budget) becomes an ``ERROR`` verdict, which asks the
user. No failure path auto-approves.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
import time
from typing import TYPE_CHECKING, Literal, Protocol

from vibe.app_server.smart_approve._prompt import CLASSIFIER_PROMPT
from vibe.app_server.smart_approve._request import (
    Classification,
    ClassificationRequest,
    ClassificationTier,
    ClassificationVerdict,
    classifier_user_message,
    parse_classification,
)
from vibe.core.config._defaults import DEFAULT_SMART_APPROVE_CLASSIFIER_TIMEOUT
from vibe.core.llm.completion import (
    CompletionTransport,
    ProviderRetry,
    UtilityCompletionBackend,
    UtilityCompletionError,
    complete_once,
)
from vibe.core.llm.reasoning import written_reasoning_levels
from vibe.core.types import LLMMessage, Role
from vibe.observability.logging import logger
from vibe.utils.http import with_user_agent
from vibe.utils.session_environment import credential_variables

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import (
        CompletionPricing,
        ProviderCredentialProvider,
        ProviderCredentialResult,
        ProviderRejectionReason,
    )
    from mistralai_vibe_local_harness.vibe.completion_profile import ReasoningSupport
    from vibe.core.config import ModelConfig, ProviderConfig
    from vibe.core.llm.completion_budget import RunCompletionBudget

# The gate blocks the tool on this call, and a Session's calls are classified one
# at a time, so a Turn with N classified tools pays up to N of these back to back.
# A timeout asks the user: a slow classifier degrades to a prompt, not a hang.
CLASSIFY_TIMEOUT_S = DEFAULT_SMART_APPROVE_CLASSIFIER_TIMEOUT
_MAX_ERROR_DETAIL_CHARS = 200


class Classifier(Protocol):
    async def classify(self, request: ClassificationRequest) -> Classification: ...


@dataclass(frozen=True, slots=True)
class ClassifierRoute:
    """Where the classifier runs, chosen for the Session when its config is derived.

    ``session_model`` and ``session_reasoning`` are the root Session's. A
    subagent declared on its own model is classified as if it ran on the root's
    (sampling and reasoning levels), where the local classifier used the
    subagent's model; per-Session routes are left for later (HAR-1123 notes).
    """

    model: ModelConfig
    provider: ProviderConfig
    credentials: ProviderCredentialProvider
    session_model: ModelConfig
    """The Session's own model: the classifier samples as it does when it runs on it."""
    pricing: CompletionPricing | None
    transport: CompletionTransport
    max_tokens: int | None
    """The Session's own reply cap, which every request of the Session sends."""
    session_reasoning: ReasoningSupport | None
    """The reasoning levels compiled for the Session's model, catalogue included."""
    completion_backend: UtilityCompletionBackend | None = None
    timeout_s: float = CLASSIFY_TIMEOUT_S


class ClassifierReports(Protocol):
    """What the classifier tells the Session about its own model call."""

    def request_metadata(self) -> Mapping[str, str]: ...

    def affinity_id(self) -> str | None: ...

    def request_sent(
        self,
        *,
        model: str,
        nb_context_chars: int,
        nb_context_messages: int,
        nb_prompt_chars: int,
        reasoning_effort: str,
    ) -> None: ...

    def budget(self) -> RunCompletionBudget | None:
        """The Session's budget, which admits the call and is charged its usage."""
        ...


class ModelClassifier:
    """Classifies with a model: the route the Session chose, today's settings."""

    def __init__(
        self, route: Callable[[], ClassifierRoute], reports: ClassifierReports
    ) -> None:
        self._route = route
        self._reports = reports

    async def classify(self, request: ClassificationRequest) -> Classification:
        route = self._route()
        start = time.perf_counter()
        try:
            return await self._classify(request, route, start)
        except Exception as error:
            latency_ms = (time.perf_counter() - start) * 1000
            described = describe_classifier_error(error)
            logger.warning(
                "smart_approve classifier error tool=%s model=%s latency_ms=%.0f error=%s",
                request.tool_name,
                route.model.name,
                latency_ms,
                described,
                exc_info=error,
            )
            return Classification(
                verdict=ClassificationVerdict.ERROR,
                tier=ClassificationTier.FAST,
                reason=_error_reason(error, described),
                model=route.model.name,
                latency_ms=latency_ms,
                error=described,
                error_type=type(_provider_failure(error)).__name__,
            )

    async def _classify(
        self, request: ClassificationRequest, route: ClassifierRoute, start: float
    ) -> Classification:
        # In the local classifier's order: the credential, the request report,
        # then the budget, which ``complete_once`` checks before the provider call.
        credentials = _ResolvedOnce(await route.credentials.resolve())
        user_message = classifier_user_message(request)
        retries: list[ProviderRetry] = []

        async def record_retry(retry: ProviderRetry | None) -> None:
            if retry is not None:
                retries.append(retry)

        def report_request(reasoning_effort: str) -> None:
            self._reports.request_sent(
                model=route.model.name,
                nb_context_chars=len(CLASSIFIER_PROMPT) + len(user_message),
                nb_context_messages=2,
                nb_prompt_chars=len(user_message),
                reasoning_effort=reasoning_effort,
            )

        on_session_model = route.model.name == route.session_model.name
        from mistralai_vibe_local_harness.vibe import without_refused_sampling

        try:
            reply = await asyncio.wait_for(
                without_refused_sampling(
                    route.model.name,
                    lambda without_sampling: complete_once(
                        provider=route.provider,
                        # Greedy sampling keeps verdicts stable, but some reasoning
                        # models reject any temperature other than their own. On the
                        # Session's model the classifier samples as the Session does.
                        model=route.session_model if on_session_model else route.model,
                        messages=[
                            LLMMessage(role=Role.system, content=CLASSIFIER_PROMPT),
                            LLMMessage(role=Role.user, content=user_message),
                        ],
                        max_tokens=route.max_tokens,
                        metadata=self._reports.request_metadata(),
                        # The stream's first-output wait must not end the call
                        # before its budget.
                        transport=replace(
                            route.transport,
                            timeout_s=max(route.transport.timeout_s, route.timeout_s),
                        ),
                        temperature=None if on_session_model else 0.0,
                        request_thinking="lowest",
                        credentials=credentials,
                        on_request=report_request,
                        thinking="off",
                        max_output_tokens=None,
                        extra_headers=self._headers(route),
                        on_retry=record_retry,
                        pricing=route.pricing,
                        reasoning=_classifier_reasoning(route),
                        picks_own_sampling=True if without_sampling else "model",
                        budget=self._reports.budget(),
                        completion_backend=route.completion_backend,
                    ),
                ),
                timeout=route.timeout_s,
            )
        except TimeoutError as error:
            raise ClassifierTimeout(route.timeout_s, retries) from error
        except Exception as error:
            # A stalled stream is a timeout too, whichever side noticed it.
            if isinstance(error.__cause__, TimeoutError):
                raise ClassifierTimeout(route.timeout_s, retries) from error.__cause__
            raise
        latency_ms = (time.perf_counter() - start) * 1000
        return parse_classification(
            reply.text, model=route.model.name, latency_ms=latency_ms
        )

    def _headers(self, route: ClassifierRoute) -> dict[str, str]:
        headers = with_user_agent(
            route.provider.resolved_headers(credential_variables(route.credentials)),
            route.provider.backend,
        )
        if affinity_id := self._reports.affinity_id():
            headers = {
                name: value
                for name, value in headers.items()
                if name.lower() != "x-affinity"
            }
            headers["x-affinity"] = affinity_id
        return headers


class _ResolvedOnce:
    """The credential resolved for one classifier call, which never reports a refusal.

    A refused classifier call must not mark the Session's own credential as
    refused: the Session's model calls keep sending it. A credential the Session
    cannot provide fails the call, so the user is asked.
    """

    def __init__(self, resolved: ProviderCredentialResult) -> None:
        reason = getattr(resolved, "reason", None)
        if not hasattr(resolved, "revision") and reason is not None:
            raise RuntimeError(f"classifier credential unavailable: {reason}")
        self._resolved = resolved

    async def resolve(self) -> ProviderCredentialResult:
        return self._resolved

    async def reject(
        self, *, observed_revision: str, reason: ProviderRejectionReason
    ) -> None:
        return None


class ClassifierTimeout(TimeoutError):
    """The call ran out of time; keeps the provider failures it was retrying."""

    def __init__(self, timeout_s: float, retries: Sequence[ProviderRetry]) -> None:
        self.timeout_s = timeout_s
        self.retries = tuple(retries)
        super().__init__(self._describe())

    def _describe(self) -> str:
        budget = f"no answer within {self.timeout_s:g}s"
        if not self.retries:
            return budget
        last = self.retries[-1]
        return (
            f"{budget}; {len(self.retries)} provider "
            f"{'retry' if len(self.retries) == 1 else 'retries'}, "
            f"last {last.category} ({last.detail})"
        )


def describe_classifier_error(error: BaseException) -> str:
    failure = _provider_failure(error)
    message = str(failure).strip()
    name = type(failure).__name__
    return f"{name}: {message}" if message else name


def _classifier_reasoning(
    route: ClassifierRoute,
) -> ReasoningSupport | None | Literal["model"]:
    # The Session's levels belong to the Session's model, as compiled for it;
    # another model uses its known row's levels, else the levels its config lists.
    if route.model.name == route.session_model.name:
        return route.session_reasoning
    if route.completion_backend is not None:
        return "model"
    from mistralai_vibe_local_harness.vibe.completion_profile import find_known_model

    known = find_known_model(route.model.name)
    if known is not None and known.reasoning is not None:
        return known.reasoning
    return written_reasoning_levels(route.model)


def _error_reason(error: BaseException, described: str) -> str:
    # The user approves this call by hand, so name what broke: a classifier that
    # fails on every call otherwise looks like a cautious one.
    explanation = getattr(error, "explanation", None)
    detail = explanation if isinstance(explanation, str) and explanation else described
    first_line = detail.splitlines()[0][:_MAX_ERROR_DETAIL_CHARS]
    return (
        f"Smart approve could not verify this call is safe (classifier error: "
        f"{first_line}), so it was skipped. Try a narrower, clearly safe alternative."
    )


def _provider_failure(error: BaseException) -> BaseException:
    # Telemetry tells failures apart by the adapter's error, not its wrapper.
    if isinstance(error, UtilityCompletionError) and error.__cause__ is not None:
        return error.__cause__
    return error


__all__ = [
    "CLASSIFY_TIMEOUT_S",
    "Classifier",
    "ClassifierReports",
    "ClassifierRoute",
    "ClassifierTimeout",
    "ModelClassifier",
    "describe_classifier_error",
]
