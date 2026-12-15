"""The retry policy shared by every model provider adapter.

One attempt covers the whole call: sending the request and reading its response
to the end. A failure part way through a stream is as retryable as one before it
starts. An attempt returns only once its response is complete, so nothing from a
failed attempt reaches the completion result.

Provisional output is different: a failed attempt may already have published
part of its stream through the delta observer. Each retry notice goes through
the same observer chain before the next attempt starts, which lets the
projection discard the failed attempt's output.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import logging
import random
import time

import httpx2

from mistralai_vibe_local_harness.protocol import RustTokenUsage
from mistralai_vibe_local_harness.vibe._completion_budget import (
    CompletionBudgetAccountingDeferred,
    CompletionPricing,
    SharedCompletionBudget,
)
from mistralai_vibe_local_harness.vibe._runtime_config import (
    ProviderRetry,
    ProviderRetryObserver,
)
from mistralai_vibe_local_harness.vibe.adapters._provider_failure import (
    ProviderErrorResponse,
    ProviderFailure,
    read_provider_failure,
)
from mistralai_vibe_local_harness.vibe.completion_profile import should_retry_stall


# Twin: mistralai.vibe.harness.runtime.completion.sleep._sleep_clock_ids picks the same pair.
def _sleep_clock_ids() -> tuple[int, int] | None:
    """The clock that counts the time asleep and the one that does not, of the pairs `time` has:
    Linux's, then macOS's; `None` without either.

    They come from `time` and not from `sys.platform`, which a host's tests may set to another
    platform's name.
    """
    for counts_sleep, stops_asleep in (
        ("CLOCK_BOOTTIME", "CLOCK_MONOTONIC"),
        ("CLOCK_MONOTONIC_RAW", "CLOCK_UPTIME_RAW"),
    ):
        if hasattr(time, counts_sleep) and hasattr(time, stops_asleep):
            return getattr(time, counts_sleep), getattr(time, stops_asleep)
    return None


_SLEEP_CLOCK_IDS = _sleep_clock_ids()
# Bound here, not read from `time` at each call: tests stand a fake in for this module's `time`.
# Windows has no `clock_gettime`.
_clock_gettime: Callable[[int], float] | None = getattr(time, "clock_gettime", None)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ProviderAttempt:
    """Budget-relevant facts observed while one provider request runs."""

    accepted: bool = False
    usage: RustTokenUsage | None = None

    def accept(self) -> None:
        """Record that the provider accepted the request with a success status."""
        self.accepted = True

    def report_usage(self, usage: RustTokenUsage) -> None:
        """Keep the measured usage reported by this provider attempt."""
        self.usage = usage


async def call_with_retries[T](
    attempt: Callable[[ProviderAttempt], Awaitable[T]],
    *,
    max_elapsed_time_s: float,
    max_time_with_sleep_s: float,
    notices: RetryNotices,
    completion_budget: SharedCompletionBudget | None = None,
    pricing: CompletionPricing | None = None,
) -> T:
    """Run ``attempt`` until it succeeds, fails for good, or its retries are spent.

    The budget bounds when a new attempt may start, not how long one may run:
    a retry whose wait would end after the budget is not made. The wait checked
    is the one the provider asked for, before the delay cap shortens it, since
    an attempt the provider said would fail is not worth making early. A budget
    of zero disables retries.

    The budget counts awake time from the first failure after the machine last
    slept. A laptop asleep with its lid closed still wakes for a minute now and
    then, often with no network: an attempt made then fails, and the next one
    the machine sleeps through dies with its connection. Those attempts would
    spend the budget hours before the user is back, so a sleep restarts it,
    with the backoff and the stall retry, until an attempt runs on a machine
    that stays awake. Sleeps stop restarting it once the call is
    ``max_time_with_sleep_s`` old, asleep time included, so a laptop closed for
    days does not keep paying for attempts each sleep cuts.

    A stall gets one retry of its own (``should_retry_stall``), and a nonzero
    budget does not bound it: a stall is noticed only after a limit of the stream
    guard, which can be longer than the whole budget. It is one because when the
    silence was a long generation the provider does not stream, every attempt
    repeats it, and each one is paid for. A response whose tool calls all lack a name is retried at
    most ``_MAX_UNUSABLE_TOOL_CALL_RETRIES`` times for the same reason, and an
    empty response at most ``_MAX_EMPTY_RESPONSE_RETRIES`` times.

    ``completion_budget`` only counts spend here: the caller admits the call
    once before it starts, and its retries always run. A failed or cancelled
    attempt the provider accepted adds the usage it reported; one that reported
    none adds nothing and is logged.
    """
    since_wake = _SinceWake(max_time_with_sleep_s)
    # Numbers the retries the user sees; ``since_wake.retries`` drives the backoff.
    retry_attempt = 0
    unusable_tool_call_retries = 0
    empty_response_retries = 0
    while True:
        provider_attempt = ProviderAttempt()
        try:
            return await attempt(provider_attempt)
        except asyncio.CancelledError:
            await _record_failed_attempt(provider_attempt, completion_budget, pricing)
            raise
        except Exception as error:
            failure = read_provider_failure(error)
            if not isinstance(error, CompletionBudgetAccountingDeferred):
                await _record_failed_attempt(
                    provider_attempt, completion_budget, pricing
                )
            if not failure.retryable:
                raise
            since_wake.restart_if_the_machine_slept()
            stalls_spent = failure.stalled and not should_retry_stall(
                since_wake.stall_retries
            )
            unusable_spent = (
                failure.unusable_tool_calls
                and unusable_tool_call_retries >= _MAX_UNUSABLE_TOOL_CALL_RETRIES
            )
            empty_spent = (
                failure.empty_response
                and empty_response_retries >= _MAX_EMPTY_RESPONSE_RETRIES
            )
            if stalls_spent or unusable_spent or empty_spent:
                raise
            wait_s = _requested_wait_s(
                failure,
                since_wake.retries + 1,
                now=datetime.now(UTC),
                jitter_s=random.uniform(0, _MAX_RETRY_JITTER_S),
            )
            budget_spent = since_wake.elapsed_s() + wait_s > max_elapsed_time_s
            stall_exempt = failure.stalled and max_elapsed_time_s > 0
            if budget_spent and not stall_exempt:
                raise
            delay_s = min(wait_s, _MAX_RETRY_DELAY_S)
            if failure.stalled:
                since_wake.stall_retries += 1
            if failure.unusable_tool_calls:
                unusable_tool_call_retries += 1
            if failure.empty_response:
                empty_response_retries += 1
            retry_attempt += 1
            since_wake.retries += 1
            logger.warning(
                "Retrying model completion (attempt %d, delay %.2fs): %r",
                retry_attempt,
                delay_s,
                error,
            )
            await notices.announce(
                ProviderRetry(
                    category=failure.category,
                    detail=failure.label,
                    delay_s=delay_s,
                    retry_attempt=retry_attempt,
                )
            )
            await asyncio.sleep(delay_s)


class _SinceWake:
    """The retry state a sleep of the machine restarts: budget, backoff, stall."""

    def __init__(self, max_time_with_sleep_s: float) -> None:
        self._started = time.monotonic()
        self._asleep_s = _seconds_asleep()
        self._restarts_until_s = self._started + self._asleep_s + max_time_with_sleep_s
        self.retries = 0
        self.stall_retries = 0

    def elapsed_s(self) -> float:
        return time.monotonic() - self._started

    def restart_if_the_machine_slept(self) -> None:
        asleep_before_s, self._asleep_s = self._asleep_s, _seconds_asleep()
        slept_s = self._asleep_s - asleep_before_s
        now = time.monotonic()
        if slept_s < _MIN_SLEEP_S or now + self._asleep_s >= self._restarts_until_s:
            return
        logger.warning(
            "Restarting the model retry budget: the machine slept %.0fs", slept_s
        )
        self._started = now
        self.retries = 0
        self.stall_retries = 0


def _seconds_asleep() -> float:
    """How long the machine has slept since it booted, or 0 where it cannot tell.

    ``time.monotonic`` stops while macOS or Linux sleeps (see
    ``_credential_wait``). Each pair in ``_sleep_clock_ids`` reads one clock
    that stops with it and one that does not, from the same source, so they drift apart only
    while the machine sleeps. On Windows the monotonic clock counts sleep, so
    a sleep there spends the budget as it always has.
    """
    if _SLEEP_CLOCK_IDS is None or _clock_gettime is None:
        return 0.0
    counts_sleep, stops_asleep = _SLEEP_CLOCK_IDS
    return _clock_gettime(counts_sleep) - _clock_gettime(stops_asleep)


async def _record_failed_attempt(
    provider_attempt: ProviderAttempt,
    completion_budget: SharedCompletionBudget | None,
    pricing: CompletionPricing | None,
) -> None:
    if completion_budget is None or not provider_attempt.accepted:
        return
    if provider_attempt.usage is None:
        # The provider may have billed it, but the spend cannot be measured.
        # Counting nothing keeps one dropped stream from ending the whole run.
        logger.warning(
            "A provider-accepted completion attempt ended without reporting usage;"
            " the completion budget does not count it"
        )
        return
    await completion_budget.record(provider_attempt.usage, pricing)


class RetryNotices:
    """The retry notice of one completion, from announcement to recovery.

    A notice stays up until the provider accepts a later attempt.
    ``clear_on_success`` is an HTTPX2 response hook, so it clears the notice as
    soon as a successful status arrives, before the response body streams.
    """

    def __init__(self, observer: ProviderRetryObserver | None) -> None:
        self._observer = observer
        self._showing = False

    async def announce(self, retry: ProviderRetry) -> None:
        self._showing = True
        if self._observer is not None:
            await self._observer(retry)

    async def clear_on_success(self, response: httpx2.Response) -> None:
        if not response.is_success or not self._showing:
            return
        self._showing = False
        if self._observer is not None:
            await self._observer(None)


_INITIAL_RETRY_DELAY_S = 0.5
_RETRY_BACKOFF = 1.5
_MAX_RETRY_DELAY_S = 30.0
_MAX_RETRY_JITTER_S = 1.0
# Above the jitter between two reads of a pair of clocks, below any real sleep.
_MIN_SLEEP_S = 1.0
_MAX_UNUSABLE_TOOL_CALL_RETRIES = 1
# Matches the target runtime's default stream_retries for an empty reply.
_MAX_EMPTY_RESPONSE_RETRIES = 2
# The backoff reaches its maximum long before this exponent; the cap keeps a
# large retry budget from overflowing the power.
_MAX_BACKOFF_EXPONENT = 16


def _requested_wait_s(
    failure: ProviderFailure, retry_attempt: int, *, now: datetime, jitter_s: float
) -> float:
    """The wait before the next attempt: the provider's ``Retry-After``, uncapped, or the backoff."""
    if failure.response is not None:
        retry_after = _retry_after_s(failure.response, now)
        if retry_after is not None:
            return retry_after
    exponent = min(retry_attempt - 1, _MAX_BACKOFF_EXPONENT)
    backoff = _INITIAL_RETRY_DELAY_S * _RETRY_BACKOFF**exponent
    return min(backoff + jitter_s, _MAX_RETRY_DELAY_S)


def _retry_after_s(response: ProviderErrorResponse, now: datetime) -> float | None:
    """The wait a ``Retry-After`` header asks for, in seconds or as an HTTP date."""
    value = response.headers.get("retry-after", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max((retry_at - now).total_seconds(), 0.0)


__all__ = ["ProviderAttempt", "RetryNotices", "call_with_retries"]
