"""Transport-neutral Session values shared by commands and public projections."""

import builtins
import re
import warnings
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Final, Literal, Self, TypeAliasType, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    JsonValue,
    Tag,
    TypeAdapter,
    ValidationInfo,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, PydanticCustomError, PydanticOmit, core_schema

EMBEDDED_RESOURCE_URI_PREFIX = "vibe-agents://embedded-resources/"

MAX_TIMEOUT_SECONDS = 1_000_000_000
# A timeout: positive and finite, with no upper bound. Sessions, Agents Controller rows and workflow
# histories save these values, and a maximum would refuse what an earlier build saved (ADR 0044
# rule 2), so the code that waits on a timeout bounds the wait with `bounded_wait_seconds`.
PositiveFiniteSeconds = Annotated[float, Field(gt=0, strict=True, allow_inf_nan=False)]
OptionalPositiveFiniteSeconds = Annotated[
    float | None, Field(gt=0, strict=True, allow_inf_nan=False)
]
POSITIVE_FINITE_SECONDS_ADAPTER: TypeAdapter[float] = TypeAdapter(PositiveFiniteSeconds)


def bounded_wait_seconds(seconds: float) -> float:
    """``seconds``, or ``MAX_TIMEOUT_SECONDS`` (about 31.7 years) when it is longer.

    A timeout has no upper bound, and a longer wait overflows the conversions that take it: a
    socket timeout past about 9.2e9 seconds, MCP 1's ``timedelta`` past about 8.6e13 seconds, a
    count of milliseconds near the float maximum.
    """
    return min(seconds, MAX_TIMEOUT_SECONDS)


REQUEST_CONTEXT = {"request": True}
"""Validation context of a request a server reads: an `UnknownValue` is refused there."""

INSTRUCTIONS_KEY_MAX_LENGTH = 128
"""The longest key instructions may be held under, matching Core's limit."""

INSTRUCTIONS_KEY_PATTERN = r"^[A-Za-z0-9._:-]+$"
"""The characters an instructions key may use, matching Core: letters, digits, `.`, `_`, `:`
and `-`."""

CORE_INSTRUCTIONS_KEY_PREFIXES = ("core.", "core:")
"""Instructions keys starting with these, in any letter case, belong to Core, which holds the
Session's catalogs under them."""


def reject_core_instructions_key(key: str) -> str:
    """Return `key` unchanged. Raise `ValueError` when it starts with `core.` or `core:`, in any
    letter case."""

    if key.lower().startswith(CORE_INSTRUCTIONS_KEY_PREFIXES):
        raise ValueError(
            "instructions keys starting with 'core.' or 'core:', in any letter case, "
            "are reserved for the harness"
        )
    return key


def require_absolute_skill_path(path: str) -> str:
    """Return `path` unchanged. Raise `ValueError` unless it is an absolute POSIX or Windows path.

    The path names a file in the sandbox or on the client's machine, not on the host running
    this code, so both path styles are checked whatever the host's operating system."""

    if not (PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()):
        raise ValueError("skill path must be absolute")
    return path


INSTRUCTIONS_CONTENT_PATTERN = r"\S"
"""Instructions content must hold a character that is not whitespace, as Core requires."""


@dataclass(frozen=True, slots=True)
class UnknownValue:
    """A value of a closed set, such as a status, added after your SDK version.

    A field a reader gets from a Runtime, such as a status or a kind, is typed
    ``Literal[...] | UnknownValue``. A value from the ``Literal`` reads as the plain string. A
    string added after your SDK version reads as an instance with that ``text``, so the model
    that holds it is still read. It is not a ``str``, so a type checker still flags a typo in a
    known value. Serialized, it is its text. A request refuses it, and it is left out of the
    JSON schema, so the published contract keeps the closed set.

    Compare with ``str(value) == "paused"``, never with an instance holding ``"paused"``: a later
    reader that knows ``paused`` reads it as the plain string.
    """

    text: str

    def __str__(self) -> str:
        return self.text

    @classmethod
    def _read(cls, value: object, info: ValidationInfo) -> Self:
        if isinstance(value, UnknownValue):
            text = value.text
        elif isinstance(value, str):
            text = value
        else:
            raise PydanticCustomError("unknown_value", "An unknown value must be a string")
        if isinstance(info.context, dict) and info.context.get("request"):
            raise PydanticCustomError(
                "unknown_value", "'{text}' is not a value this Runtime knows", {"text": text}
            )
        return cls(text)

    @staticmethod
    def _write(value: "UnknownValue") -> str:
        return value.text

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: object, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.with_info_plain_validator_function(
            cls._read,
            serialization=core_schema.plain_serializer_function_ser_schema(cls._write),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        raise PydanticOmit


class ForwardCompatibleModel(BaseModel):
    """Base for every model a client reads: a field it does not know is ignored.

    A newer server may add fields, and a client built on this base keeps reading the
    response or event. Subclasses must not set ``extra="forbid"``; a test checks every
    Session model. A server checks requests strictly at its boundary instead, through
    ``validate_request``, so one model serves both sides.
    """

    model_config = ConfigDict(extra="ignore")


class SessionModel(ForwardCompatibleModel):
    """Camel-case Session wire model with forward-compatible client parsing."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        serialize_by_alias=True,
        validate_by_alias=True,
        validate_by_name=True,
    )


EXPERIMENTAL: Final[dict[str, JsonValue]] = {"x-experimental": True}
"""Marks a model or field as experimental, as its ``json_schema_extra``.

One value of a closed set is marked as its own type alias,
``Annotated[Literal["value"], Field(json_schema_extra=EXPERIMENTAL)]``, joined to the set's
other values with ``|`` (see ``RepeatedToolFailureStopReason``).

A minor release can change or remove a model, field or value that carries the mark, without a
compatibility path. The Session API schema shows the mark as ``x-experimental``, and the public
contract snapshot (``scripts/public_contract.py``) does not record what carries it.
"""

# Plain set (no threading.Lock) so this module stays importable in Temporal workflow sandboxes.
_experimental_warned: set[str] = set()


def warn_experimental(keyword: str, *, stacklevel: int = 1) -> None:
    """Warn once per process that ``keyword`` is experimental.

    ``stacklevel`` counts from the caller of this function, as ``warnings.warn`` does from its own.
    """
    if keyword in _experimental_warned:
        return
    _experimental_warned.add(keyword)
    warnings.warn(
        f"{keyword} is experimental: a minor release may change or remove it.",
        UserWarning,
        stacklevel=stacklevel + 1,
    )


def _reset_experimental_warnings() -> None:
    """Clear recorded experimental warning keys (for tests)."""
    _experimental_warned.clear()


class EncryptedValue(ForwardCompatibleModel):
    """A value encrypted with the key of an encrypted Session. This documentation calls it sealed.

    The worker that runs the Session and the clients of the Session hold the key. The control plane,
    the server that stores and relays the Session, does not: it stores and relays the value without
    reading it. ``data`` holds the value as encrypted JSON.

    The keys stay snake_case because this is the form that the Workflows payload codec encrypts in
    partial mode. When the worker seals a value, its code holds plain JSON in ``data``, and the
    codec encrypts ``data`` when the worker publishes it. When a client seals a value, the worker
    receives encrypted ``data``. The codec decrypts it if the payload is marked partially encrypted;
    otherwise the worker decrypts it with the key. A client decrypts every sealed value it reads.

    This model is defined here, not imported from the Workflows client, so that only this package
    changes the Session API.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    field_type: Literal["__encrypted_str__"] = "__encrypted_str__"
    data: str


def sealed_variant(value: object) -> str:
    """Tag a value of a union of a model and its encrypted form.

    The encrypted form has no tag field, so its ``encrypted`` member tells the two apart: a value
    with an ``encrypted`` member is tagged ``encrypted``, any other ``plain``. A member set to null
    still tags the value ``encrypted``, so the value fails validation instead of reading as an empty
    plain value.
    """
    if isinstance(value, dict):
        return "encrypted" if "encrypted" in value else "plain"
    return "encrypted" if hasattr(value, "encrypted") else "plain"


class ProtocolError(SessionModel):
    """Serializable error exposed through the Session boundary."""

    message: str
    code: str | None = None
    # Whether sending the same request again may succeed, for example after a model stream
    # timeout. A server that predates the flag omits it, which reads as not retryable.
    retryable: bool = False
    details: JsonValue = None


type RepeatedToolFailureStopReason = Annotated[
    Literal["repeated_tool_failure"], Field(json_schema_extra=EXPERIMENTAL)
]
"""Experimental: a minor release may change or remove it, with the identical-failure limit
(`maxIdenticalToolFailures`) that produces it."""
type CompletedStopReason = (
    Literal["iteration_limit", "skipped", "rejected", "output_limit"]
    | RepeatedToolFailureStopReason
)


class CompletedTermination(SessionModel):
    outcome: Literal["completed"] = "completed"
    output: JsonValue = None
    stop_reason: CompletedStopReason | UnknownValue | None = None
    encrypted_output: EncryptedValue | None = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=EXPERIMENTAL
    )
    """In an encrypted Session, the output as a sealed value; ``output`` stays empty.

    The worker writes it, and the clients of the Session decrypt it. This field is experimental: a
    minor release can change it without a compatibility path."""


type RetryCategory = Annotated[
    Literal["rate_limited", "server_error", "timed_out", "connection", "unknown"],
    Field(json_schema_extra=EXPERIMENTAL),
]
"""Why a model call failed before the runtime tries it again. Experimental, like `RetryState`."""

# Open: a newer server may name a cause this client does not know yet.
type CancelledCause = Literal["lifetime_limit", "idle_limit", "budget_limit"] | str


class CancelledTermination(SessionModel):
    outcome: Literal["cancelled"] = "cancelled"
    reason: str | None = None
    # Why the work ended, when more than an interrupt ended it: `cancelled` when the Session was
    # cancelled, `lifetime_limit` when it reached its maximum lifetime, `idle_limit` when it stayed
    # idle too long, `budget_limit` when its Session Tree spent the budget its Host set.
    cause: CancelledCause | None = None
    output: JsonValue = Field(default=None, exclude_if=lambda value: value is None)
    encrypted_output: EncryptedValue | None = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=EXPERIMENTAL
    )
    """In an encrypted Session, the output as a sealed value; ``output`` stays empty.

    The worker writes it, and the clients of the Session decrypt it. This field is experimental: a
    minor release can change it without a compatibility path."""


class FailedTermination(SessionModel):
    outcome: Literal["failed"] = "failed"
    error: ProtocolError


def original_tag_keys(tag: str) -> frozenset[str]:
    """The keys, in both spellings, under which a reader fallback keeps a wire object's ``tag``."""
    return frozenset({f"original_{tag}", f"original{tag.capitalize()}"})


def refuse_known_original(value: dict[str, object], known_tags: frozenset[str], tag: str) -> None:
    """Refuse an object already in a reader fallback's shape that names one of ``known_tags``.

    It would be written back as that variant without the fields the variant requires.
    """
    # Both spellings may be present, and either may be the one the model binds.
    for key in original_tag_keys(tag) & value.keys():
        original = value[key]
        if isinstance(original, str) and original in known_tags:
            raise ValueError(f"{original!r} is a known {tag}")


def _known_tags(union: TypeAliasType) -> frozenset[str]:
    """The tags of a tagged union's variants, ``unknown`` aside, so a new variant is known once it
    joins the union. ``union`` is a ``type`` alias of ``Annotated[A | B | ..., Discriminator]``."""
    return frozenset(
        metadata.tag
        for variant in get_args(get_args(union.__value__)[0])
        for metadata in variant.__metadata__
        if isinstance(metadata, Tag) and metadata.tag != "unknown"
    )


def _is_read_fallback(value: dict[str, object], key: str) -> bool:
    """Whether ``value`` is already a reader fallback's fields, as built in Python or stored by an
    older reader: it has an ``original_<key>``, in either spelling, and its ``key`` is ``unknown``
    or missing."""
    has_original = not original_tag_keys(key).isdisjoint(value)
    return has_original and value.get(key, "unknown") == "unknown"


def _read_raw_variant(value: object, key: str, known: frozenset[str]) -> object:
    """The fields of a reader fallback that keeps a wire object whole, for an object whose ``key``
    (its ``type`` or ``outcome``) this reader does not know.

    The object goes to ``raw`` and its ``key`` to ``original_<key>``. An object already in that
    shape, with an ``original_<key>`` and the ``key`` ``unknown``, is returned as it is, unless it
    names one of ``known``. A wire object whose own ``key`` is ``unknown`` and that has no
    ``original_<key>`` is wrapped.
    """
    if not isinstance(value, dict):
        return value
    if _is_read_fallback(value, key):
        refuse_known_original(value, known, key)
        return value
    return {f"original_{key}": value.get(key), "raw": value}


def _write_raw_variant(
    raw: dict[str, JsonValue], key: str, original_tag: str
) -> dict[str, JsonValue]:
    """The wire object of a reader fallback built by ``_read_raw_variant``: the object as it came.

    ``unknown`` is only this reader's name for it. A stored or relayed copy keeps the real
    ``key``, so that a reader that knows it reads it.
    """
    return {key: original_tag, **{name: item for name, item in raw.items() if name != key}}


def _variant_tag(value: object, key: str, known: frozenset[str]) -> str | None:
    """The tag of the union variant that reads ``value``: its ``key`` if known, else ``unknown``."""
    tag = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
    # A missing or non-string tag is malformed, not unknown: no variant accepts it.
    if not isinstance(tag, str):
        return None
    return tag if tag in known else "unknown"


class UnknownTermination(SessionModel):
    """A termination whose outcome was added after your SDK version.

    Such a termination is kept, so that it does not fail the Turn, Session or event that
    holds it. Its outcome is saved in ``original_outcome`` and the termination as it came in
    ``raw``. Its own ``outcome`` is ``unknown``, so a ``match`` on ``outcome`` still works
    for the known ones. Serialized, it is the termination as it came: its own ``outcome``,
    no ``original_outcome``. A writer never sends one.
    """

    outcome: Literal["unknown"] = "unknown"
    original_outcome: str
    raw: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def wrap_wire_termination(cls, value: object) -> object:
        return _read_raw_variant(value, "outcome", _TERMINATION_OUTCOMES)

    @model_serializer
    def write_wire_termination(self) -> dict[str, JsonValue]:
        return _write_raw_variant(self.raw, "outcome", self.original_outcome)


def _termination_variant(value: object) -> str | None:
    return _variant_tag(value, "outcome", _TERMINATION_OUTCOMES)


type Termination = Annotated[
    Annotated[CompletedTermination, Tag("completed")]
    | Annotated[CancelledTermination, Tag("cancelled")]
    | Annotated[FailedTermination, Tag("failed")]
    | Annotated[UnknownTermination, Tag("unknown")],
    Discriminator(_termination_variant),
]

_TERMINATION_OUTCOMES = _known_tags(Termination)


# The largest Turn count a forked child may ask for, the u32 limit of Core's schema.
MAX_FORKED_TURNS = 4_294_967_295


class ForkedContext(SessionModel):
    """A child that starts from a copy of its parent's conversation, then its task."""

    mode: Literal["forked"]
    turns: Annotated[int, Field(strict=True, ge=1, le=MAX_FORKED_TURNS)] | Literal["all"] = Field(
        default="all",
        description=(
            "How many of the parent's latest whole Turns to copy, the current one included: "
            "a positive integer, or `all` (the default), which also lets the child reuse "
            "the parent's cached prompt prefix."
        ),
    )


type SubagentContext = Literal["fresh"] | ForkedContext
"""What a spawned child starts from: `fresh`, a new conversation with only its task, or a
copy of its parent's conversation."""


class OutputType(SessionModel):
    """The JSON Schema one Turn's answer must match: an ask on that Turn, not a model setting.

    It names no provider: the Runtime asks its completion provider for an answer in this
    schema, in strict mode. Strict mode makes every object of the schema require all its
    properties and reject properties it does not list.
    """

    name: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
    # Named `schema` on the wire. Set as validation and serialization aliases, not `alias`, so
    # Python code builds the model with the attribute name.
    json_schema: dict[str, JsonValue] = Field(
        validation_alias="schema", serialization_alias="schema"
    )

    @classmethod
    def from_model(cls, model: builtins.type[BaseModel]) -> Self:
        """Build the output type of a Pydantic model: its class name and its JSON Schema.

        Each character of the class name that `name` does not allow becomes `_`, and only the
        first 64 characters are kept, so a generic model such as `Page[City]` is named
        `Page_City_`.
        """

        name = _OUTPUT_TYPE_NAME_DISALLOWED.sub("_", model.__name__)[:64]
        return cls(name=name or "output", json_schema=model.model_json_schema())


_OUTPUT_TYPE_NAME_DISALLOWED = re.compile(r"[^A-Za-z0-9_-]")


# How the model reads a context message: inside a `<Context>` block, so it does not take it for
# the user's words. Each Runtime builds the block for its own model adapters with these.
# TODO: remove the Agents SDK's Channels copies of this escape (`channels/handling.py` and
# `channels/_prompts.py`). They are redundant, since the SDK pins this Harness, and they store
# the escaped text in history; removing them changes that history, so it is a change of its own.
CONTEXT_BLOCK_START: Final = "<Context>\n"
CONTEXT_BLOCK_END: Final = "\n</Context>"
# The start of the tag that closes a `<Context>` block, in any case.
_CONTEXT_END_TAG = re.compile(r"</(?=context)", re.IGNORECASE)


def escape_context_end_tag(text: str) -> str:
    r"""`text` with each `</Context`, in any case, written `<\/Context`.

    Text in a `<Context>` block that wrote the end tag would close the block early, and the
    model would read what follows as the user's words. Text escaped this way stays as it is.
    """
    return _CONTEXT_END_TAG.sub(r"<\/", text)
