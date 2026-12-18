from __future__ import annotations

import asyncio
from itertools import count
from typing import Any

import pytest

from mistralai_vibe_local_harness.protocol import RustTextContentBlock
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_utility_completion import FakeUtilityCompletion
from vibe.app_server import _prompt_suggestions
from vibe.app_server._loop_prompt import scheduled_loop_display
from vibe.app_server._prompt_suggestions import (
    MAX_REPLY_CHARS,
    MAX_SUGGESTION_CHARS,
    MAX_USER_MESSAGE_CHARS,
    MAX_USER_MESSAGES,
    SECOND_ANSWER_TEMPERATURE,
    SYSTEM_PROMPT,
    PromptSuggester,
    SuggestionInput,
    answers_agree,
    build_suggestion_input,
    clean_suggestion,
    suggestion_request,
)
from vibe.app_server._session_message import session_message_display
from vibe.app_server._untyped_prompts import SUBSCRIPTION_EVENT_DISPLAY_BLOCK
from vibe.app_server._utility_call_context import UtilityCallContext
from vibe.app_server.models import (
    CommittedGenerationOutcome,
    CompletedEffectState,
    DiscardedGenerationOutcome,
    EffectCallDisplay,
    EffectResultDisplay,
    GenericEffectDetail,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    TextContentBlock,
)
from vibe.app_server.protocol import SessionMessageSender
from vibe.core.config import (
    ModelConfig,
    ProviderConfig,
    UtilityFeature,
    VibeConfigSchema,
)
from vibe.core.types import Backend
from vibe.user_content import UserDisplayContent

_IDS = count()
_COMPLETED = PublicEntryGenerationStatus.COMPLETED


def _message(
    role: str,
    text: str,
    *,
    status: PublicEntryGenerationStatus = _COMPLETED,
    discarded: bool = False,
    display: UserDisplayContent | None = None,
) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=f"{role}-{next(_IDS)}",
        session_id="s1",
        turn_id="t1",
        created_at=0,
        updated_at=0,
        generation_status=status,
        role=role,  # type: ignore[arg-type]
        content=[TextContentBlock(text=text)],
        outcome=DiscardedGenerationOutcome(cause="cancelled")
        if discarded
        else CommittedGenerationOutcome(),
        user_display_content=display,
    )


def _user(text: str, **kwargs: object) -> PublicMessageEntry:
    return _message("user", text, **kwargs)  # type: ignore[arg-type]


def _assistant(text: str, **kwargs: object) -> PublicMessageEntry:
    return _message("assistant", text, **kwargs)  # type: ignore[arg-type]


def _effect() -> PublicEffectEntry:
    return PublicEffectEntry(
        id=f"effect-{next(_IDS)}",
        session_id="s1",
        turn_id="t1",
        created_at=0,
        updated_at=0,
        generation_status=_COMPLETED,
        title="bash",
        detail=GenericEffectDetail(
            tool_name="bash",
            input={"command": "ls"},
            display=EffectCallDisplay(summary="bash", status_text="bash"),
        ),
        state=CompletedEffectState(
            output_text="file.txt",
            display=EffectResultDisplay(success=True, message="done"),
        ),
    )


def _suggester(config: VibeConfigSchema | None = None) -> PromptSuggester:
    return PromptSuggester(
        lambda: UtilityCallContext(
            config=config or build_test_vibe_config(),
            session_id="s1",
            launch_context=None,
            telemetry=None,
            credentials=None,
        )
    )


def _no_fast_model_config(
    utility_models: dict[str, str] | None = None,
) -> VibeConfigSchema:
    return build_test_vibe_config(
        providers=[
            ProviderConfig(
                name="mistral",
                api_base="https://llm.acme.internal/v1",
                api_key_env_var="MISTRAL_API_KEY",
                backend=Backend.MISTRAL,
            )
        ],
        models=[
            ModelConfig(
                name="mistral-vibe-cli-latest", provider="mistral", alias="devstral"
            )
        ],
        active_model="devstral",
        utility_models=utility_models or {},
    )


def test_input_keeps_every_user_message_and_the_last_reply() -> None:
    # Prepare
    entries: list[PublicHistoryEntry] = [
        _user("first"),
        _assistant("one"),
        _user("second"),
        _assistant("two"),
        _user("third"),
        _assistant("three"),
    ]

    # Do
    suggestion_input = build_suggestion_input(entries, from_session_start=True)

    # Assert
    assert suggestion_input == SuggestionInput(
        user_messages=("first", "second", "third"), last_reply="three"
    )


def test_input_takes_the_turns_last_reply_and_skips_tools() -> None:
    # Prepare
    entries: list[PublicHistoryEntry] = [
        _user("fix the bug"),
        _assistant("Looking."),
        _effect(),
        _assistant("Fixed it. Want tests?"),
    ]

    # Do
    suggestion_input = build_suggestion_input(entries, from_session_start=True)

    # Assert
    assert suggestion_input == SuggestionInput(
        user_messages=("fix the bug",), last_reply="Fixed it. Want tests?"
    )


def test_input_keeps_the_first_request_when_there_are_many_messages() -> None:
    # Prepare
    entries: list[PublicHistoryEntry] = []
    for index in range(MAX_USER_MESSAGES + 3):
        entries += [_user(f"ask {index}"), _assistant(f"reply {index}")]

    # Do
    suggestion_input = build_suggestion_input(entries, from_session_start=True)

    # Assert
    assert suggestion_input is not None
    assert suggestion_input.user_messages[0] == "ask 0"
    assert suggestion_input.user_messages[1:] == tuple(
        f"ask {index}" for index in range(4, MAX_USER_MESSAGES + 3)
    )
    assert len(suggestion_input.user_messages) == MAX_USER_MESSAGES


def test_input_keeps_only_the_latest_messages_when_history_starts_mid_session() -> None:
    # Prepare
    entries: list[PublicHistoryEntry] = []
    for index in range(MAX_USER_MESSAGES + 3):
        entries += [_user(f"ask {index}"), _assistant(f"reply {index}")]

    # Do
    suggestion_input = build_suggestion_input(entries, from_session_start=False)

    # Assert
    assert suggestion_input is not None
    assert suggestion_input.user_messages == tuple(
        f"ask {index}" for index in range(3, MAX_USER_MESSAGES + 3)
    )


def test_input_is_none_after_an_unanswered_user_message() -> None:
    # Prepare
    entries: list[PublicHistoryEntry] = [
        _user("first"),
        _assistant("one"),
        _user("interrupted"),
        _assistant("partial", discarded=True),
        _assistant("streaming", status=PublicEntryGenerationStatus.IN_PROGRESS),
    ]

    # Do
    suggestion_input = build_suggestion_input(entries, from_session_start=True)

    # Assert
    assert suggestion_input is None


@pytest.mark.parametrize(
    "display",
    [
        session_message_display(
            SessionMessageSender(session_id="other", title="Child")
        ),
        scheduled_loop_display("loop-1", 0),
        UserDisplayContent(
            version="1",
            host="vibe",
            content=[
                {
                    "type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
                    "externalKey": "github.com/o/r/pull/1",
                    "eventKind": "check_failed",
                }
            ],
        ),
    ],
    ids=["session message", "scheduled loop", "auto-fix event"],
)
def test_input_skips_user_messages_nobody_typed(display: UserDisplayContent) -> None:
    # Prepare
    entries: list[PublicHistoryEntry] = [
        _user("fix the bug"),
        _assistant("Fixed."),
        _user("Child finished: tests pass", display=display),
        _assistant("The child session reports the tests pass."),
    ]

    # Do
    suggestion_input = build_suggestion_input(entries, from_session_start=True)

    # Assert
    assert suggestion_input == SuggestionInput(
        user_messages=("fix the bug",),
        last_reply="The child session reports the tests pass.",
    )


def test_input_is_none_without_a_reply() -> None:
    # Do
    suggestion_input = build_suggestion_input(
        [_user("hello"), _effect()], from_session_start=True
    )

    # Assert
    assert suggestion_input is None


def test_input_keeps_the_start_of_requests_and_the_end_of_the_reply() -> None:
    # Prepare
    long_user = "x" * MAX_USER_MESSAGE_CHARS + "u" * 10
    long_reply = "a" * 10 + "y" * MAX_REPLY_CHARS

    # Do
    suggestion_input = build_suggestion_input(
        [_user(long_user), _assistant(long_reply)], from_session_start=True
    )

    # Assert
    assert suggestion_input == SuggestionInput(
        user_messages=("x" * MAX_USER_MESSAGE_CHARS,), last_reply="y" * MAX_REPLY_CHARS
    )


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("  Add tests for the parser  ", "Add tests for the parser"),
        ('"Run the linter"', "Run the linter"),
        ("“Ship it”", "Ship it"),
        ("Run `pnpm test`", "Run `pnpm test`"),
        ("Rename it to 'foo'", "Rename it to 'foo'"),
        ("`README.md` needs an update too", "`README.md` needs an update too"),
        ("`a` and `b`", "`a` and `b`"),
        ("`pnpm test`", "pnpm test"),
        ("NONE", None),
        ("none.", None),
        ("null", None),
        ("", None),
        ("   ", None),
        (None, None),
        ('""', None),
        ("x" * (MAX_SUGGESTION_CHARS + 1), None),
        ("Open README.md and bump v1.2", "Open README.md and bump v1.2"),
        ("Sure, go ahead", "Sure, go ahead"),
        ("done", "done"),
        ("c'est fait", "c'est fait"),
        ("好的，提交吧", "好的，提交吧"),
        ("nothing", None),
        ("(none)", None),
        ("没有", None),
        ("没有。", None),
        ("無", None),
        ("なし", None),
        ("Aucune", None),
        ("Nada.", None),
        ("Ninguna", None),
        ("没有问题，提交吧", "没有问题，提交吧"),
        (
            "one two three four five six seven eight nine ten eleven twelve thirteen",
            None,
        ),
        ("run the tests\nthen commit", None),
        ("Can you show me how to use it?", None),
        ("Yes. Run the tests", None),
        ("Let me check the logs", None),
        ("I'll commit it", None),
        ("Here is the fix", None),
        ("Thanks!", None),
        ("Looks good", None),
        ("great work", None),
        ("- run the tests", None),
    ],
)
def test_clean_suggestion(content: str | None, expected: str | None) -> None:
    # Do
    cleaned = clean_suggestion(content)

    # Assert
    assert cleaned == expected


@pytest.mark.asyncio
async def test_suggest_skips_the_session_model_when_no_fast_model_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    completion = FakeUtilityCompletion(
        "Add a regression test", "Add a regression test"
    ).install(monkeypatch)

    # Do
    text = await _suggester(_no_fast_model_config()).suggest(
        [_user("fix the bug"), _assistant("Fixed.")], from_session_start=True
    )

    # Assert
    assert text is None
    assert completion.requests == []


@pytest.mark.asyncio
async def test_suggest_uses_the_session_model_when_configured_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    FakeUtilityCompletion("Add a regression test", "Add a regression test").install(
        monkeypatch
    )
    config = _no_fast_model_config(utility_models={"prompt_suggestion": "active"})

    # Do
    text = await _suggester(config).suggest(
        [_user("fix the bug"), _assistant("Fixed.")], from_session_start=True
    )

    # Assert
    assert text == "Add a regression test"


@pytest.mark.asyncio
async def test_suggest_probes_for_a_fast_model_before_choosing_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    from vibe.core.telemetry.types import LaunchContext

    launch_context = LaunchContext(
        agent_entrypoint="desktop",
        agent_version="3.2.0",
        client_name="vibe-desktop",
        client_version="1.2.3",
    )
    calls: list[str] = []
    seen_launch_contexts: list[object] = []

    async def record_probe(
        _config: object, *, features: object, launch_context: object = None, **_: object
    ) -> None:
        calls.append(f"probe {features}")
        seen_launch_contexts.append(launch_context)

    def record_selection(
        config: VibeConfigSchema, **kwargs: Any
    ) -> tuple[ModelConfig, ProviderConfig]:
        calls.append("select")
        return original_select(config, **kwargs)

    original_select = _prompt_suggestions.select_utility_model
    monkeypatch.setattr(
        _prompt_suggestions, "ensure_utility_models_probed", record_probe
    )
    monkeypatch.setattr(_prompt_suggestions, "select_utility_model", record_selection)
    FakeUtilityCompletion("Add a regression test", "Add a regression test").install(
        monkeypatch
    )
    suggester = PromptSuggester(
        lambda: UtilityCallContext(
            config=build_test_vibe_config(),
            session_id="s1",
            launch_context=launch_context,
            telemetry=None,
            credentials=None,
        )
    )

    # Do
    await suggester.suggest(
        [_user("fix the bug"), _assistant("Fixed.")], from_session_start=True
    )

    # Assert
    assert calls == [f"probe {(UtilityFeature.PROMPT_SUGGESTION,)}", "select"]
    assert seen_launch_contexts == [launch_context]


@pytest.mark.asyncio
async def test_suggest_sends_the_users_messages_and_the_last_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    completion = FakeUtilityCompletion(
        "Add a regression test", "Add a regression test"
    ).install(monkeypatch)
    entries: list[PublicHistoryEntry] = [
        _user("fix the bug"),
        _effect(),
        _assistant("Fixed."),
    ]

    # Do
    text = await _suggester().suggest(entries, from_session_start=True)

    # Assert
    assert text == "Add a regression test"
    assert len(completion.requests) == 2
    request = completion.requests[0]
    assert [
        (
            message.role,
            "".join(
                part.text
                for part in message.content
                if isinstance(part, RustTextContentBlock)
            ),
        )
        for message in request.messages
    ] == [
        ("system", SYSTEM_PROMPT),
        (
            "user",
            suggestion_request(
                SuggestionInput(user_messages=("fix the bug",), last_reply="Fixed.")
            ),
        ),
    ]
    assert request.metadata is not None
    assert request.metadata["call_type"] == "follow_up"
    assert request.metadata["session_id"] == "s1"


def test_request_wraps_each_part_so_the_model_tells_them_apart() -> None:
    # Do
    request = suggestion_request(
        SuggestionInput(user_messages=("fix it", "then test"), last_reply="Done.")
    )

    # Assert
    assert request == (
        "<user_messages>\n<message>\nfix it\n</message>\n<message>\nthen test\n"
        "</message>\n</user_messages>\n\n<agent_last_reply>\nDone.\n"
        "</agent_last_reply>\n\nPredict the user's next message, or reply NONE."
    )


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("Run the tests", "run the tests", True),
        ("Run the tests", "Run the unit tests now", True),
        ("open a draft PR", "Yes, open a draft PR", True),
        ("Run the tests", "Rename the module", False),
        ("Run the tests", None, False),
        ("可以，提交吧", "可以，提交吧", True),
        ("可以，提交吧", "先别提交", False),
        ("提交", "提交吧", True),
        ("Yes, go ahead", "yes", True),
        ("done", "Done.", True),
        ("Fix the token refresh", "ok", False),
        ("Add the algorithm", "go", False),
    ],
)
def test_answers_agree(first: str, second: str | None, expected: bool) -> None:
    # Do
    agreed = answers_agree(first, second)

    # Assert
    assert agreed is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replies", "expected"),
    [
        (("Run the tests", "run the tests"), "Run the tests"),
        (("Run the tests", "Rename the module"), None),
        (("Run the tests", "NONE"), None),
        (("NONE", "Run the tests"), None),
    ],
)
async def test_suggest_shows_an_answer_only_when_the_second_agrees(
    monkeypatch: pytest.MonkeyPatch, replies: tuple[str, str], expected: str | None
) -> None:
    # Prepare
    FakeUtilityCompletion(*replies).install(monkeypatch)

    # Do
    text = await _suggester().suggest(
        [_user("fix the bug"), _assistant("Fixed.")], from_session_start=True
    )

    # Assert
    assert text == expected


@pytest.mark.asyncio
async def test_suggest_samples_the_second_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    completion = FakeUtilityCompletion("Run the tests", "Run the tests").install(
        monkeypatch
    )

    # Do
    await _suggester().suggest(
        [_user("fix the bug"), _assistant("Fixed.")], from_session_start=True
    )

    # Assert
    assert sorted(request.route.temperature for request in completion.requests) == [
        0.0,
        SECOND_ANSWER_TEMPERATURE,
    ]


@pytest.mark.asyncio
async def test_suggest_returns_none_without_calling_the_model_without_a_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    completion = FakeUtilityCompletion("unused").install(monkeypatch)

    # Do
    text = await _suggester().suggest([_user("hello")], from_session_start=True)

    # Assert
    assert text is None
    assert completion.requests == []


@pytest.mark.asyncio
async def test_suggest_returns_none_when_the_model_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    FakeUtilityCompletion(error=RuntimeError("boom")).install(monkeypatch)

    # Do
    text = await _suggester().suggest(
        [_user("hi"), _assistant("hello")], from_session_start=True
    )

    # Assert
    assert text is None


@pytest.mark.asyncio
async def test_suggest_returns_none_when_the_model_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    async def hang(*_args: object, **_kwargs: object) -> str:
        await asyncio.sleep(10)
        return "late"

    monkeypatch.setattr(_prompt_suggestions, "TOTAL_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(_prompt_suggestions, "run_utility_completion", hang)

    # Do
    text = await _suggester().suggest(
        [_user("hi"), _assistant("hello")], from_session_start=True
    )

    # Assert
    assert text is None
