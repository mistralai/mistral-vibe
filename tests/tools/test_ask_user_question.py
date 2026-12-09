from __future__ import annotations

import pytest

from vibe.app_server._tool_projection import project_effect_detail
from vibe.app_server._unified_tool_projection import project_unified_history_entry
from vibe.app_server.models import (
    CompletedEffectState,
    EffectCallDisplay,
    EffectResultDisplay,
    GenericEffectDetail,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    UserQuestionEffectDetail,
    validate_history_entry,
)
from vibe.core.tools.base import BaseToolState
from vibe.core.tools.builtins.ask_user_question import (
    AskUserQuestion,
    AskUserQuestionConfig,
)
from vibe.questions import QuestionChoice, UserQuestion, UserQuestionRequest
from vibe.utils.tool_presentation import ToolCallPresentation, ToolEffectKind


@pytest.fixture
def tool():
    config = AskUserQuestionConfig()
    return AskUserQuestion(config_getter=lambda: config, state=BaseToolState())


def test_user_question_context_defaults_empty_and_round_trips() -> None:
    legacy = UserQuestionRequest.model_validate({
        "questions": [
            {
                "question": "Which database should we use?",
                "options": [{"label": "Postgres"}, {"label": "SQLite"}],
            }
        ]
    })
    assert legacy.questions[0].context == ""
    assert "context" not in legacy.model_dump(by_alias=True)["questions"][0]

    whitespace_only = UserQuestionRequest(
        questions=[
            UserQuestion(
                question="Blank context?",
                context="   \n\t ",
                options=[QuestionChoice(label="Yes"), QuestionChoice(label="No")],
            )
        ]
    )
    assert "context" not in whitespace_only.model_dump(by_alias=True)["questions"][0]

    with_context = UserQuestionRequest(
        questions=[
            UserQuestion(
                question="Should I enqueue PR #90905?",
                context="CI is green on `dashboard-prs` and `lgtm` passed.",
                options=[
                    QuestionChoice(label="Enqueue now"),
                    QuestionChoice(label="Wait"),
                ],
            )
        ]
    )
    dumped = with_context.model_dump(by_alias=True)
    assert dumped["questions"][0]["context"] == (
        "CI is green on `dashboard-prs` and `lgtm` passed."
    )
    assert UserQuestionRequest.model_validate(dumped) == with_context


def test_user_question_ignores_unknown_extra_fields() -> None:
    parsed = UserQuestionRequest.model_validate({
        "futureTopLevelField": "v2",
        "questions": [
            {
                "question": "Continue?",
                "futureQuestionField": {"nested": True},
                "options": [{"label": "Yes", "futureOptionField": 1}, {"label": "No"}],
            }
        ],
    })
    assert parsed.questions[0].question == "Continue?"
    assert parsed.questions[0].context == ""


def test_user_question_schema_exposes_optional_context() -> None:
    schema = AskUserQuestion.get_parameters()
    assert schema["additionalProperties"] is False
    question_schema = schema["$defs"]["UserQuestion"]
    assert question_schema["additionalProperties"] is False
    assert schema["$defs"]["QuestionChoice"]["additionalProperties"] is False
    assert "context" in question_schema["properties"]
    assert "context" not in question_schema["required"]
    prompt = AskUserQuestion.get_tool_prompt()
    assert prompt is not None
    assert "`context`" in prompt


def test_question_choice_recommended_defaults_false_and_roundtrips() -> None:
    request = UserQuestionRequest.model_validate({
        "questions": [
            {
                "question": "Which database should we use?",
                "options": [
                    {
                        "label": "PostgreSQL",
                        "description": "Production default",
                        "recommended": True,
                    },
                    {"label": "SQLite"},
                ],
            }
        ]
    })

    choices = request.questions[0].options
    assert choices == [
        QuestionChoice(
            label="PostgreSQL", description="Production default", recommended=True
        ),
        QuestionChoice(label="SQLite", description="", recommended=False),
    ]
    dumped = request.model_dump(by_alias=True)
    assert dumped["questions"][0]["options"][0]["recommended"] is True
    assert dumped["questions"][0]["options"][1]["recommended"] is False


def test_ask_user_question_schema_and_prompt_describe_recommended() -> None:
    schema = UserQuestionRequest.model_json_schema()
    choice_schema = schema["$defs"]["QuestionChoice"]
    assert "recommended" in choice_schema["properties"]
    assert "recommended" not in choice_schema.get("required", [])
    assert "`recommended: true`" in AskUserQuestion.get_full_description()
    assert (
        UserQuestion(
            question="Pick one",
            options=[QuestionChoice(label="A"), QuestionChoice(label="B")],
        )
        .options[0]
        .recommended
        is False
    )


def test_recommended_projects_through_history_and_effect_detail_with_unknown_fields() -> (
    None
):
    schema = UserQuestionRequest.model_json_schema()
    assert schema.get("additionalProperties") is False
    assert schema["$defs"]["QuestionChoice"].get("additionalProperties") is False

    entry = validate_history_entry({
        "type": "callback",
        "id": "cb-1",
        "callbackId": "cb-1",
        "title": "Ask user question",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "detail": {
            "kind": "user_input",
            "request": {
                "unknownTopLevel": "ignored",
                "questions": [
                    {
                        "question": "Which option?",
                        "futureQuestionField": "ignored",
                        "options": [
                            {
                                "label": "A",
                                "recommended": True,
                                "futureChoiceField": 123,
                            },
                            {"label": "B"},
                        ],
                    }
                ],
            },
        },
        "state": {"status": "open"},
    })
    assert entry.type == "callback"
    assert entry.detail.kind == "user_input"
    assert entry.detail.request.questions[0].options[0].recommended is True
    assert entry.detail.request.questions[0].options[1].recommended is False

    detail = project_effect_detail(
        "ask_user_question",
        {
            "questions": [
                {
                    "question": "Which option?",
                    "options": [
                        {"label": "A", "recommended": True, "futureChoiceField": 123},
                        {"label": "B"},
                    ],
                }
            ]
        },
        ToolCallPresentation(
            kind=ToolEffectKind.USER_QUESTION,
            display=EffectCallDisplay(
                summary="Asking: Which option?", status_text="Waiting for user input"
            ),
        ),
    )
    assert isinstance(detail, UserQuestionEffectDetail)
    assert detail.input is not None
    assert detail.input.questions[0].options[0].recommended is True
    assert detail.input.questions[0].options[1].recommended is False

    effect = PublicEffectEntry(
        id="eff-1",
        session_id="session-1",
        turn_id="turn-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        title="ui.ask_user_question",
        detail=GenericEffectDetail(
            tool_name="ui.ask_user_question",
            input={
                "questions": [
                    {
                        "question": "Which option?",
                        "futureQuestionField": "ignored",
                        "options": [
                            {
                                "label": "A",
                                "recommended": True,
                                "futureChoiceField": 123,
                            },
                            {"label": "B"},
                        ],
                    }
                ]
            },
            display=EffectCallDisplay(
                summary="ui.ask_user_question", status_text="Asking"
            ),
        ),
        state=CompletedEffectState(
            output={
                "structured_content": {
                    "answers": [
                        {
                            "question": "Which option?",
                            "answer": "A",
                            "isOther": False,
                            "futureAnswerField": "ignored",
                        }
                    ],
                    "cancelled": False,
                    "futureResultField": True,
                }
            },
            output_text="",
            duration_ms=10.0,
            display=EffectResultDisplay(success=True, message="ok"),
        ),
    )
    projected = project_unified_history_entry(effect)
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, UserQuestionEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.questions[0].options[0].recommended is True
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Answered"
