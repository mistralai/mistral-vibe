from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from pydantic import BaseModel, JsonValue, ValidationError

from vibe.app_server._model import ProtocolModel
from vibe.app_server.protocol import (
    InvalidParamsData,
    InvalidParamsIssue,
    ProtocolErrorCode,
)


@dataclass(frozen=True, slots=True)
class DispatchResult:
    response: ProtocolModel
    after_response: Callable[[], None] | None = None
    on_response_abandoned: Callable[[], None] | None = None
    runtime_updated: bool = False
    session_attached: bool = False
    # The attach checked the client could answer the session's open callbacks.
    callbacks_checked: bool = False
    events_flushed: bool = False


class RequestFailure(Exception):
    def __init__(
        self, code: ProtocolErrorCode, message: str, data: JsonValue = None
    ) -> None:
        self.code = code
        self.data = data
        super().__init__(message)


class SessionOpenFailure(RequestFailure):
    """The failure came from opening the session, not from the request made
    once it was open.
    """


def method_not_found(method: str) -> RequestFailure:
    return RequestFailure(
        ProtocolErrorCode.METHOD_NOT_FOUND, f"Method not found: {method}"
    )


INVALID_PARAMS_MESSAGE = "Invalid request parameters"
UNREADABLE_DATA_MESSAGE = "The app server could not read data this request needs"


class UnreadableDataError(Exception):
    """Where a value the server stored or read failed its model. It carries
    neither that value nor the error it was built from: both would reach the
    logs and crash reports. It keeps the frames the error was raised through,
    which say where the read failed.
    """

    def __init__(
        self, exception_type: str, issues: Iterable[Mapping[str, object]]
    ) -> None:
        self.exception_type = exception_type
        self.issues = tuple(_where(issue) for issue in issues)
        where = "; ".join(
            f"{'.'.join(path) or '<root>'}: {kind}" for path, kind in self.issues
        )
        super().__init__(f"{exception_type}: {where}")

    @classmethod
    def from_validation_error(cls, exc: ValidationError) -> UnreadableDataError:
        failure = cls(
            type(exc).__name__, exc.errors(include_input=False, include_url=False)
        )
        failure.__traceback__ = exc.__traceback__
        return failure


def _where(issue: Mapping[str, object]) -> tuple[tuple[str, ...], str]:
    location = issue.get("loc")
    steps = location if isinstance(location, (list, tuple)) else ()
    # A field name or a list index says where to look; any other step is a
    # key of stored data, which may hold its content.
    path = tuple(str(step) if _is_a_place(step) else "<key>" for step in steps)
    return path, str(issue.get("type"))


def _is_a_place(step: object) -> bool:
    if isinstance(step, str):
        return step.isidentifier()
    return isinstance(step, int) and not isinstance(step, bool)


def validate_params[ModelT: BaseModel](
    model: type[ModelT], value: object, *, strict: bool = False, wire: bool = True
) -> ModelT:
    """A request's parameters, or a value built from them, as ``model``; one
    that does not fit is the client's ``invalid_params``, with each issue.
    ``strict`` refuses unknown fields in nested models that ignore them;
    ``wire=False`` takes field names too, for a runtime's own models.

    Only for what the client sent: a failure to validate anything else is the
    server's, which the dispatcher answers as ``internal_error`` and reports.
    """
    try:
        return model.model_validate(
            value, by_alias=True, by_name=not wire, extra="forbid" if strict else None
        )
    except ValidationError as exc:
        raise invalid_params(exc) from exc


def invalid_params(exc: ValidationError) -> RequestFailure:
    return RequestFailure(
        ProtocolErrorCode.INVALID_PARAMS,
        INVALID_PARAMS_MESSAGE,
        data=InvalidParamsData(
            error_count=exc.error_count(),
            issues=[
                InvalidParamsIssue(path=list(issue["loc"]), message=issue["msg"])
                for issue in exc.errors()
            ],
        ).model_dump(mode="json", by_alias=True),
    )
