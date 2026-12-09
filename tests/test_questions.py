from __future__ import annotations

from pydantic import ValidationError
import pytest

from vibe.core.tools.builtins.ask_user_question import AskUserQuestion
from vibe.questions import (
    QuestionChoice,
    UserAnswer,
    UserQuestion,
    UserQuestionRequest,
    UserQuestionResult,
)


def test_question_models_ignore_unknown_extra_fields() -> None:
    request = UserQuestionRequest.model_validate({
        "questions": [
            {
                "question": "Ship it?",
                "header": "Release",
                "context": "CI is green and approvals landed.",
                "options": [
                    {"label": "Yes", "description": "Merge now", "recommended": True},
                    {"label": "No", "futureChoiceFlag": 1},
                ],
                "multiSelect": True,
                "hideOther": False,
                "futureQuestionField": {"nested": True},
            }
        ],
        "footerNote": "You can change this later.",
        "futureRequestField": "ignored",
    })

    assert request == UserQuestionRequest(
        questions=[
            UserQuestion(
                question="Ship it?",
                context="CI is green and approvals landed.",
                header="Release",
                options=[
                    QuestionChoice(
                        label="Yes", description="Merge now", recommended=True
                    ),
                    QuestionChoice(label="No"),
                ],
                multi_select=True,
                hide_other=False,
            )
        ],
        footer_note="You can change this later.",
    )
    assert request.model_extra in (None, {})
    assert request.questions[0].model_extra in (None, {})
    assert request.questions[0].options[0].model_extra in (None, {})

    result = UserQuestionResult.model_validate({
        "answers": [
            {
                "question": "Ship it?",
                "answer": "Yes",
                "isOther": False,
                "futureAnswerField": "ignored",
            }
        ],
        "cancelled": False,
        "futureResultField": 42,
    })

    assert result == UserQuestionResult(
        answers=[UserAnswer(question="Ship it?", answer="Yes", is_other=False)],
        cancelled=False,
    )
    assert result.model_extra in (None, {})
    assert result.answers[0].model_extra in (None, {})


def test_question_models_still_validate_known_fields() -> None:
    with pytest.raises(ValidationError):
        UserQuestionRequest.model_validate({
            "questions": [{"question": "Ship it?", "options": [{"label": "Only one"}]}]
        })

    with pytest.raises(ValidationError):
        UserQuestionResult.model_validate({"answers": "Yes"})


def test_question_json_schema_forbids_additional_properties() -> None:
    request_schema = UserQuestionRequest.model_json_schema()
    assert request_schema["additionalProperties"] is False
    assert request_schema["$defs"]["UserQuestion"]["additionalProperties"] is False
    assert request_schema["$defs"]["QuestionChoice"]["additionalProperties"] is False

    result_schema = UserQuestionResult.model_json_schema()
    assert result_schema["additionalProperties"] is False
    assert result_schema["$defs"]["UserAnswer"]["additionalProperties"] is False

    tool_schema = AskUserQuestion.get_parameters()
    assert tool_schema["additionalProperties"] is False
    assert tool_schema["$defs"]["UserQuestion"]["additionalProperties"] is False
    assert tool_schema["$defs"]["QuestionChoice"]["additionalProperties"] is False
