from __future__ import annotations

from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
)
from pydantic.alias_generators import to_camel

__all__ = [
    "QuestionChoice",
    "UserAnswer",
    "UserQuestion",
    "UserQuestionRequest",
    "UserQuestionResult",
]


class QuestionModel(BaseModel):
    # Ignore unknown fields when reading persisted sessions from newer builds,
    # while keeping the LLM tool JSON schema strict against mistyped arguments.
    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="ignore",
        populate_by_name=True,
        json_schema_extra={"additionalProperties": False},
    )


class QuestionChoice(QuestionModel):
    label: str = Field(description="Short label for the choice (1-5 words)")
    description: str = Field(default="", description="What choosing this option does")
    recommended: bool = Field(
        default=False,
        description="Set to true when you clearly recommend this option. Put it first and do not write '(Recommended)' in the label or description.",
    )


class UserQuestion(QuestionModel):
    question: str = Field(
        description="Concise question to answer (one sentence, naming the subject)."
    )
    context: str = Field(
        default="",
        description="Optional background details the user needs to decide (status, findings, relevant links, why you ask). Keep it concise; plain text, bare URLs, short lists, and inline code work cleanly across surfaces.",
    )
    header: str = Field(
        default="",
        description="Short chip/tag label for the question (max 20 chars)",
        max_length=20,
    )
    options: list[QuestionChoice] = Field(
        description="Available options (2-4 recommended, not including 'Other'). An 'Other' option for free text is automatically added.",
        min_length=2,
    )
    multi_select: bool = Field(
        default=False, description="If true, user can select multiple options"
    )
    hide_other: bool = Field(
        default=False, description="If true, hide the 'Other' free text option"
    )

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not self.context.strip():
            data.pop("context", None)
        return data


class UserQuestionRequest(QuestionModel):
    questions: list[UserQuestion] = Field(
        description="Questions to ask, one per decision. Displayed as tabs if multiple.",
        min_length=1,
    )
    footer_note: str | None = Field(
        default=None,
        description="Optional subtle note displayed at the bottom of the question widget.",
    )


class UserAnswer(QuestionModel):
    question: str = Field(description="The original question")
    answer: str = Field(description="The user's answer")
    is_other: bool = Field(
        default=False, description="True if user typed a custom answer via 'Other'"
    )


class UserQuestionResult(QuestionModel):
    answers: list[UserAnswer] = Field(description="List of answers")
    cancelled: bool = Field(
        default=False,
        description="True if the user cancelled without answering the questions.",
    )
