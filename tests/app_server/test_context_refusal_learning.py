"""Which model a refusal as too long teaches a window to, and when it teaches none."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.protocol import (
    RustImageContentBlock,
    RustSystemMessage,
    RustTextContentBlock,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe import (
    CompletionPurpose,
    HarnessConfigurationRejectedError,
    ModelRequest,
)
from vibe.app_server._config_errors import CORE_COMPACTION_THRESHOLD
from vibe.app_server._context_breakdown import ModelRequestLog
from vibe.app_server._context_limits import PROCESS_CONTEXT_LIMITS, ContextLimitKey
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)

_AGENT = ContextLimitKey("https://mais.example/v1", "agent-model", "credential")
_COMPACTION = ContextLimitKey("https://mais.example/v1", "summary-model", "credential")
_MAIS_TOO_LONG = "The prompt exceeds the model's context limit."
_TURN = "turn-1"


def _adapter(log: ModelRequestLog) -> Any:
    """The parts of an adapter learning from a refusal reads."""
    adapter = SimpleNamespace(
        session_id="root-1",
        _context=SimpleNamespace(model_requests=log),
        _running=SimpleNamespace(
            context_limit_key=_AGENT, compaction_limit_key=_COMPACTION
        ),
        _deferred=Mock(),
        _too_small_windows_shown=set(),
        _refused_limit_key=None,
        _publish_notice=Mock(),
    )
    adapter._learn_context_limit = partial(
        UnifiedHarnessBackendAdapter._learn_context_limit, cast(Any, adapter)
    )
    return adapter


def _log() -> ModelRequestLog:
    log = ModelRequestLog()
    log.bind("root-1", None)
    return log


def _refused(
    purpose: CompletionPurpose = "agent", *, image: bool = False
) -> ModelRequest:
    content: list[Any] = [RustTextContentBlock(text="look at this " * 100)]
    if image:
        content.append(RustImageContentBlock(data="AAAA", mime_type="image/png"))
    return ModelRequest(
        turn_id=_TURN,
        messages=(
            RustSystemMessage(content=[RustTextContentBlock(text="You are Vibe.")]),
            RustUserMessage(content=content),
        ),
        tools=(),
        refusal=_MAIS_TOO_LONG,
        purpose=purpose,
    )


def _warning(estimate: int = 18_000, window: int = 131_072) -> dict[str, object]:
    return {
        "code": "request_too_long",
        "turnId": _TURN,
        "details": {
            "refused_estimate": estimate,
            "estimate_correction": window / estimate,
            "context_window": window,
        },
    }


def test_a_refused_summary_teaches_the_compaction_models_window() -> None:
    """*Prepare*: A session whose compaction model is not its agent model, and a
    refused summary request reported before Core's warning.
    *Do*: Read Core's warning.
    *Assert*: The compaction model's window steps down; the agent's is kept.
    """
    # Prepare
    log = _log()
    adapter = _adapter(log)
    log.record(_refused("compaction"))

    # Do
    UnifiedHarnessBackendAdapter._note_refusal(adapter, _warning())

    # Assert
    assert PROCESS_CONTEXT_LIMITS.learned() == {_COMPACTION: 16_200}
    adapter._deferred.park.assert_called_once()


def test_a_warning_without_its_refused_request_teaches_nothing() -> None:
    """*Prepare*: An agent refusal already read, then a second warning in the
    same turn with no refused request reported for it.
    *Do*: Read both warnings.
    *Assert*: Only the first teaches a window.
    """
    # Prepare
    log = _log()
    adapter = _adapter(log)
    log.record(_refused())

    # Do
    UnifiedHarnessBackendAdapter._note_refusal(adapter, _warning())
    UnifiedHarnessBackendAdapter._note_refusal(adapter, _warning(estimate=9_000))

    # Assert
    assert PROCESS_CONTEXT_LIMITS.learned() == {_AGENT: 16_200}


def test_refusals_reported_before_their_warnings_are_read_pair_in_order() -> None:
    """*Prepare*: An agent refusal and a summary refusal in one turn, both
    reported before the adapter reads Core's first warning.
    *Do*: Read Core's two warnings, in order.
    *Assert*: Each teaches the model its own request was for.
    """
    # Prepare
    log = _log()
    adapter = _adapter(log)
    log.record(_refused())
    log.record(_refused("compaction"))

    # Do
    UnifiedHarnessBackendAdapter._note_refusal(adapter, _warning())
    UnifiedHarnessBackendAdapter._note_refusal(adapter, _warning(estimate=12_000))

    # Assert
    assert PROCESS_CONTEXT_LIMITS.learned() == {_AGENT: 16_200, _COMPACTION: 10_800}


def test_a_refusal_of_an_earlier_turn_is_not_paired() -> None:
    """*Prepare*: A refusal left from an earlier turn, whose warning never came.
    *Do*: Read a warning of the current turn.
    *Assert*: Nothing is learned from the earlier request.
    """
    # Prepare
    log = _log()
    adapter = _adapter(log)
    log.record(replace(_refused(), turn_id="turn-0"))

    # Do
    UnifiedHarnessBackendAdapter._note_refusal(adapter, _warning())

    # Assert
    assert PROCESS_CONTEXT_LIMITS.learned() == {}


def test_a_refused_request_with_an_image_does_not_step_down() -> None:
    """*Prepare*: A refused agent request that holds an image, which Core counts
    at a guess, with a refusal that states no limit.
    *Do*: Read Core's warning.
    *Assert*: No window is learned.
    """
    # Prepare
    log = _log()
    adapter = _adapter(log)
    log.record(_refused(image=True))

    # Do
    UnifiedHarnessBackendAdapter._note_refusal(adapter, _warning())

    # Assert
    assert PROCESS_CONTEXT_LIMITS.learned() == {}
    adapter._deferred.park.assert_not_called()


def _threshold_refusal() -> HarnessConfigurationRejectedError:
    """Core's refusal of a threshold that cannot hold Vibe's own prompt."""
    refusal = HarnessConfigurationRejectedError(
        "token threshold cannot fit the generated system prompt"
    )
    cause = ValueError("compaction threshold too small")
    cause.field = CORE_COMPACTION_THRESHOLD  # type: ignore[attr-defined]
    refusal.__cause__ = cause
    return refusal


@pytest.mark.parametrize(
    ("refused_key", "explained"),
    [
        pytest.param(_AGENT, True, id="the-learned-window"),
        pytest.param(
            ContextLimitKey(_AGENT.endpoint, "smaller-model", _AGENT.credential),
            False,
            id="a-switch-to-another-model",
        ),
        pytest.param(None, False, id="no-refused-derivation"),
    ],
)
def test_only_a_refusal_of_the_learned_window_is_explained_as_too_small(
    refused_key: ContextLimitKey | None, explained: bool
) -> None:
    """*Prepare*: A window learned for the session's model, and Core's refusal
    of a derivation's threshold.
    *Do*: Ask whether the learned window caused it, twice.
    *Assert*: Only a derivation on the same model, server and credential is;
    the answer is read once.
    """
    # Prepare
    PROCESS_CONTEXT_LIMITS.learn(_AGENT, 13_000, exact=False, window=131_072)
    adapter = _adapter(_log())
    adapter._refused_limit_key = refused_key
    refusal = _threshold_refusal()

    # Do
    answers = [
        UnifiedHarnessBackendAdapter._refused_for_a_learned_window(adapter, refusal)
        for _ in range(2)
    ]

    # Assert
    assert answers == [explained, False]


def test_the_window_is_told_too_small_once() -> None:
    """*Prepare*: A window learned for the session's model.
    *Do*: Tell the user twice that it is too small.
    *Assert*: One notice, naming the model and suggesting a switch.
    """
    # Prepare
    PROCESS_CONTEXT_LIMITS.learn(_AGENT, 13_000, exact=False, window=131_072)
    adapter = _adapter(_log())

    # Do
    for _ in range(2):
        UnifiedHarnessBackendAdapter._tell_window_too_small(adapter)

    # Assert
    [call] = adapter._publish_notice.call_args_list
    assert "`agent-model`" in call.args[0]
    assert "larger context window" in call.args[0]
    assert call.kwargs == {"code": "context_window_too_small"}
