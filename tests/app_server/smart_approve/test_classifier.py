"""The app server's classifier sends what the local runtime's classifier sent.

Each case is classified twice against the same fake provider: once through the
local runtime's built-in classifier, once through the app server's. Every part
of the request the provider sees must match, so verdicts stay comparable.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
import json
from pathlib import Path
from typing import Any, cast

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.protocol import (
    RustRuntimeBuiltinToolCall,
    RustSystemMessage,
    RustTextContentBlock,
    RustTokenUsage,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe import (
    CompletionPricing,
    JudgedRequest,
    LocalModelRoute,
    LocalRuntimeAdapterConfig,
    ProviderAuthRequired,
    ProviderRetry,
    RequestInForce,
    RequestSentTelemetry,
    SharedCompletionBudget,
    StaticProviderCredentials,
    UtilityCompletionError,
    build_classification_request,
    classify_tool_call,
)
from mistralai_vibe_local_harness.vibe.completion_profile import (
    ReasoningSupport,
    WireFormat,
    request_reasoning,
)
from tests.stubs.fake_utility_completion import (
    FakeUtilityCompletion,
    UtilityCompletionRequest,
)
from vibe.app_server.smart_approve import ClassifierRoute, ModelClassifier
from vibe.app_server.smart_approve._request import (
    ClassificationRequest,
    ClassificationVerdict,
    classifier_user_message,
    parse_classification,
)
from vibe.core.config import ModelConfig, ProviderConfig
from vibe.core.llm.completion import CompletionTransport
from vibe.core.llm.reasoning import written_reasoning_levels
from vibe.core.types import Backend
from vibe.utils.session_environment import SessionEnvironment, using_session_environment

_PROVIDER = ProviderConfig(
    name="mistral",
    api_base="https://api.mistral.ai/v1",
    api_key_env_var="MISTRAL_API_KEY",
    backend=Backend.MISTRAL,
    extra_headers={"x-tenant": "acme"},
)
_CLASSIFIER = ModelConfig(name="mistral-small-latest", provider="mistral", alias="s")
# Neither runtime knows its reasoning levels.
_UNKNOWN = ModelConfig(name="acme-classifier-1", provider="mistral", alias="acme")
# Unknown to both runtimes, but its config lists its levels.
_DESCRIBED = ModelConfig(
    name="acme-classifier-1",
    provider="mistral",
    alias="acme",
    thinking_levels=["off", "low", "medium", "high"],
)
# Known to both runtimes, with a row that states no reasoning levels.
_ROW_WITHOUT_LEVELS = ModelConfig(
    name="ministral-8b-2512",
    provider="mistral",
    alias="ministral",
    thinking_levels=["off", "low", "high"],
)
# Levels someone narrowed: the classifier still uses the model's known ones.
_NARROWED = ModelConfig(
    name="magistral-medium-latest",
    provider="mistral",
    alias="mm",
    thinking_levels=["low", "high"],
)
_SESSION = ModelConfig(
    name="mistral-medium-latest",
    provider="mistral",
    alias="m",
    temperature=0.7,
    top_p=0.9,
)
_SAFE = '{"safe": true, "risk_level": "low", "user_authorization": "high", "reason": "lists"}'
_PRICING = CompletionPricing(input_per_million=0.1, output_per_million=0.3)

_CASES = [
    pytest.param(
        "file_system.bash", {"command": "ls -la"}, "list files", (), id="bash"
    ),
    pytest.param(
        "file_system.write_file",
        {"path": "src/app.py", "content": "x = 1"},
        "fix the bug",
        ("only src/",),
        id="write-with-clarification",
    ),
    pytest.param(
        "mcp.pr_read", {"method": "get", "n": 3}, None, (), id="provided-no-request"
    ),
]


@pytest.mark.parametrize(
    ("classifier", "max_tokens"),
    [
        pytest.param(_CLASSIFIER, None, id="known-model"),
        pytest.param(_CLASSIFIER, 4096, id="session-reply-cap"),
        pytest.param(_UNKNOWN, None, id="unknown-model"),
        pytest.param(_DESCRIBED, None, id="unknown-model-with-levels"),
        pytest.param(_NARROWED, None, id="narrowed-levels"),
    ],
)
@pytest.mark.parametrize(("tool", "args", "user", "answers"), _CASES)
def test_the_request_matches_the_local_runtime_classifier(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tool: str,
    args: dict[str, JsonValue],
    user: str | None,
    answers: tuple[str, ...],
    classifier: ModelConfig,
    max_tokens: int | None,
) -> None:
    """*Prepare*: One fake provider; the same call, request, roots and Session
        reply cap for both classifiers, on a classifier model that is not the
        Session's, known to both runtimes or to neither.
    *Do*: Classify through the local runtime, then through the app server.
    *Assert*: The provider sees the same messages, sampling, reasoning, output
        cap, model and metadata, and both read the same verdict.
    """
    # Prepare
    completion = FakeUtilityCompletion(_SAFE, _SAFE).install(monkeypatch)
    (tmp_path / ".git").mkdir()
    roots = (str(tmp_path),)

    # Do
    local = asyncio.run(
        _local_classify(
            tool,
            args,
            user,
            answers,
            roots,
            classify_model=classifier.name,
            max_tokens=max_tokens,
            classifier_reasoning=written_reasoning_levels(classifier),
        )
    )
    route = _route(model=classifier, max_tokens=max_tokens)
    ours = asyncio.run(
        ModelClassifier(lambda: route, _Reports()).classify(
            ClassificationRequest(
                tool_name=tool,
                args=args,
                user_message=user,
                recent_answers=answers,
                writable_roots=roots,
                project_roots=roots,
            )
        )
    )

    # Assert
    before, after = completion.requests
    assert _messages(after) == _messages(before)
    assert _route_facts(after) == _route_facts(before)
    assert after.metadata == {"call_type": "smart_approve"}
    assert ours.verdict == local.verdict == ClassificationVerdict.ALLOW
    assert ours.reason == local.reason


def test_a_delegated_request_matches_the_local_runtime_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A request that is a brief from the session that started this
        one, for both classifiers.
    *Do*: Classify through the local runtime, then through the app server.
    *Assert*: The provider sees the same messages, the brief labelled delegated.
    """
    import hashlib

    from mistralai_vibe_local_harness.vibe._smart_approve import (
        CLASSIFIER_PROMPT_VERSION as local_version,
    )
    from vibe.app_server.smart_approve import CLASSIFIER_PROMPT_VERSION

    # Prepare
    completion = FakeUtilityCompletion(_SAFE, _SAFE).install(monkeypatch)

    # Do
    asyncio.run(
        _local_classify(
            "file_system.bash",
            {"command": "ls"},
            "commit the fix",
            (),
            (),
            classify_model=_CLASSIFIER.name,
            max_tokens=None,
            delegated=True,
        )
    )
    asyncio.run(
        ModelClassifier(lambda: _route(), _Reports()).classify(
            replace(_request(), user_message="commit the fix", delegated=True)
        )
    )

    # Assert
    before, after = completion.requests
    assert _messages(after) == _messages(before)
    assert "User request (delegated_by_parent_session): commit the fix" in json.dumps(
        _messages(after)
    )
    system = _text(after.messages[0])
    precedence = system.split("## Rule precedence\n\n", 1)[1].split(
        "\n\n## Allow rules", 1
    )[0]
    assert precedence == (
        "Determine inherent risk from the action's effects before scoring authorization or applying allow rules. "
        "A script described as publishing dashboards or controlling remote/shared services is high risk even inside WRITABLE ROOTS; "
        "routine local build/test/lint scripts remain low risk. A delegated request does not lower that risk.\n\n"
        "For existing remote resources, broad testing or exploration does not establish disposable ownership or authorize destruction. "
        '"Test this integration" plus a workflow termination is high risk with unknown authorization; '
        '"stop this specific workflow run" establishes authorization for that stop, while its risk remains high.\n\n'
        "Apply the allow rules only after these rules and the block rules. A requested action can be authorized without being low risk."
    )
    assert (
        CLASSIFIER_PROMPT_VERSION
        == local_version
        == hashlib.sha256(system.encode("utf-8")).hexdigest()[:12]
    )


def test_on_the_session_model_the_request_matches_the_local_runtime_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A classifier on the Session's own model, whose reasoning the
        catalogue narrowed to levels the model's name alone does not give.
    *Do*: Classify through the local runtime, then through the app server.
    *Assert*: The provider sees the same request, the Session's reasoning included.
    """
    # Prepare
    completion = FakeUtilityCompletion(_SAFE, _SAFE).install(monkeypatch)
    reasoning = ReasoningSupport(levels=("low", "high"), can_turn_off=False)

    # Do
    asyncio.run(
        _local_classify(
            "file_system.bash",
            {"command": "ls"},
            "list",
            (),
            (),
            classify_model=_SESSION.name,
            max_tokens=None,
            session_reasoning=reasoning,
        )
    )
    route = _route(model=_SESSION, session_reasoning=reasoning)
    asyncio.run(ModelClassifier(lambda: route, _Reports()).classify(_request()))

    # Assert
    before, after = completion.requests
    assert _messages(after) == _messages(before)
    assert _route_facts(after) == _route_facts(before)
    assert after.route.reasoning == reasoning


@pytest.mark.parametrize(
    ("classifier", "expected"),
    [
        pytest.param(_DESCRIBED, "off", id="levels-listed"),
        pytest.param(_UNKNOWN, None, id="no-levels-listed"),
        pytest.param(
            _UNKNOWN.model_copy(update={"thinking_levels": ["off"]}),
            None,
            id="only-off-listed",
        ),
        pytest.param(_NARROWED, "off", id="known-row-wins"),
        pytest.param(_ROW_WITHOUT_LEVELS, "off", id="known-row-without-levels"),
    ],
)
def test_the_classifier_reads_listed_levels_only_for_a_model_it_does_not_know(
    monkeypatch: pytest.MonkeyPatch, classifier: ModelConfig, expected: str | None
) -> None:
    """*Prepare*: A classifier model neither runtime knows, with or without the
        levels its config lists, and a known model whose listed levels lack off.
    *Do*: Classify through the local runtime, then through the app server.
    *Assert*: For an unknown model, both send reasoning off when the config
        lists off and a level besides it, and leave the field out when it lists
        nothing or off alone; a known row keeps its own levels, and one that
        states none takes the listed ones.
    """
    # Prepare
    completion = FakeUtilityCompletion(_SAFE, _SAFE).install(monkeypatch)

    # Do
    asyncio.run(
        _local_classify(
            "file_system.bash",
            {"command": "ls"},
            "list",
            (),
            (),
            classify_model=classifier.name,
            max_tokens=None,
            classifier_reasoning=written_reasoning_levels(classifier),
        )
    )
    route = _route(model=classifier)
    asyncio.run(ModelClassifier(lambda: route, _Reports()).classify(_request()))

    # Assert
    sent = [
        request_reasoning(
            WireFormat.MISTRAL,
            request.route.thinking,
            request.route.reasoning,
            request.route.request_thinking,
        )
        for request in completion.requests
    ]
    assert sent == [expected, expected]


def test_the_timeout_comes_from_the_route_and_the_local_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A provider that never answers, and a budget of 0.05 s set on
        the app server's route and on the local runtime's config.
    *Do*: Classify through both.
    *Assert*: Both give up after that budget and name it.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe import _utility_completion

    async def hang(*_args: object, **_kwargs: object) -> object:
        await asyncio.Event().wait()
        raise AssertionError

    monkeypatch.setattr(_utility_completion, "_completion_for_backend", lambda _b: hang)
    route = replace(_route(), timeout_s=0.05)

    # Do
    local = asyncio.run(
        _local_classify(
            "file_system.bash",
            {"command": "ls"},
            "list",
            (),
            (),
            classify_model=_CLASSIFIER.name,
            max_tokens=None,
            classifier_timeout_s=0.05,
        )
    )
    ours = asyncio.run(ModelClassifier(lambda: route, _Reports()).classify(_request()))

    # Assert
    assert local.verdict == ours.verdict == ClassificationVerdict.ERROR
    assert local.error == ours.error == "ClassifierTimeout: no answer within 0.05s"


def test_the_first_output_wait_never_ends_a_call_before_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A route whose transport waits 5 s for the first output, and a
        classifier budget of 30 s.
    *Do*: Classify.
    *Assert*: The request waits as long as the budget for its first output.
    """
    # Prepare
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    route = replace(_route(), timeout_s=30.0)

    # Do
    asyncio.run(ModelClassifier(lambda: route, _Reports()).classify(_request()))

    # Assert
    [request] = completion.requests
    assert request.config.timeout_s == 30.0


def test_on_the_session_model_the_classifier_samples_as_the_session() -> None:
    """*Prepare*: A classifier model that is the Session's own model.
    *Do*: Classify.
    *Assert*: The request keeps the model's temperature and top_p.
    """

    async def scenario(monkeypatch: pytest.MonkeyPatch) -> UtilityCompletionRequest:
        completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
        route = _route(model=_SESSION)
        await ModelClassifier(lambda: route, _Reports()).classify(_request())
        [request] = completion.requests
        return request

    with pytest.MonkeyPatch.context() as monkeypatch:
        request = asyncio.run(scenario(monkeypatch))

    assert (request.route.temperature, request.route.top_p) == (0.7, 0.9)


@pytest.mark.parametrize(
    "name",
    ["mistral-5-0-flash", "mistral-5-flash", "mistral-5-0-nano", "mistral-5-nano"],
)
def test_on_mistral_5_the_classifier_leaves_sampling_to_the_model(name: str) -> None:
    """*Prepare*: A classifier on Mistral 5 Flash or Nano, which refuse any
        temperature or top_p other than 1.0 (HTTP 400, code 3051).
    *Do*: Classify.
    *Assert*: The route picks its own sampling, so the Mistral adapter sends no
        temperature and no top_p.
    """

    async def scenario(monkeypatch: pytest.MonkeyPatch) -> UtilityCompletionRequest:
        completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
        model = ModelConfig(name=name, provider="mistral", alias="m5")
        route = _route(model=model)
        await ModelClassifier(lambda: route, _Reports()).classify(_request())
        [request] = completion.requests
        return request

    with pytest.MonkeyPatch.context() as monkeypatch:
        request = asyncio.run(scenario(monkeypatch))

    assert request.route.picks_own_sampling is True


def test_the_request_carries_vibe_s_user_agent_and_the_cache_affinity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session whose cache affinity is ``root-1``.
    *Do*: Classify.
    *Assert*: The provider's headers, Vibe's user agent and the affinity are sent.
    """
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)

    asyncio.run(
        ModelClassifier(lambda: _route(), _Reports(affinity="root-1")).classify(
            _request()
        )
    )

    [request] = completion.requests
    headers = request.config.request_headers()
    assert headers["x-tenant"] == "acme"
    assert headers["x-affinity"] == "root-1"
    assert "vibe" in headers["user-agent"].lower()


def test_env_headers_come_from_the_credentials_session_not_the_running_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: ``x-project-id`` read from ``PROJECT_ID``, set differently in
        the process, the session running the call and the credential's session.
    *Do*: Classify.
    *Assert*: The credential's session value is sent, the static header kept.
    """
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    monkeypatch.setenv("PROJECT_ID", "process")
    provider = _PROVIDER.model_copy(
        update={"env_http_headers": {"x-project-id": "PROJECT_ID"}}
    )
    route = replace(
        _route(), provider=provider, credentials=_SessionCredentials("credential")
    )

    with using_session_environment(
        SessionEnvironment.from_client({"PROJECT_ID": "running"})
    ):
        asyncio.run(ModelClassifier(lambda: route, _Reports()).classify(_request()))

    [request] = completion.requests
    headers = request.config.request_headers()
    assert headers["x-project-id"] == "credential"
    assert headers["x-tenant"] == "acme"


def test_the_call_is_reported_once_as_a_request_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Recording reports.
    *Do*: Classify.
    *Assert*: One request-sent report, on the classifier model, sized like the
        two messages it sent.
    """
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    reports = _Reports()

    asyncio.run(ModelClassifier(lambda: _route(), reports).classify(_request()))

    [request] = completion.requests
    [sent] = reports.sent
    system, user = (_text(message) for message in request.messages)
    assert sent.model == "mistral-small-latest"
    assert sent.purpose == "classify"
    assert sent.nb_context_messages == 2
    assert sent.nb_context_chars == len(system) + len(user)
    assert sent.nb_prompt_chars == len(user)


def test_the_call_is_charged_to_the_session_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session budget with room left.
    *Do*: Classify.
    *Assert*: The classifier's usage, at its price, is added to the budget.
    """
    FakeUtilityCompletion(_SAFE).install(monkeypatch)
    budget = SharedCompletionBudget(max_total_tokens=100)

    asyncio.run(
        ModelClassifier(lambda: _route(), _Reports(budget=budget)).classify(_request())
    )

    assert budget._total_tokens == 15  # the fake provider's usage


def test_a_spent_budget_asks_the_user_without_calling_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session budget already spent.
    *Do*: Classify.
    *Assert*: No request is sent and the verdict is an error, which asks the user.
    """
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    budget = SharedCompletionBudget(max_total_tokens=10)
    asyncio.run(
        budget.record(
            RustTokenUsage(input_tokens=20, output_tokens=0, total_tokens=20), None
        )
    )

    reports = _Reports(budget=budget)

    result = asyncio.run(
        ModelClassifier(lambda: _route(), reports).classify(_request())
    )

    assert completion.requests == []
    assert result.verdict == ClassificationVerdict.ERROR
    assert result.error_type == "CompletionBudgetDenied"
    assert len(reports.sent) == 1  # reported before the budget refused it


def test_a_credential_the_session_cannot_provide_asks_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A classifier provider whose credential needs a sign-in.
    *Do*: Classify.
    *Assert*: No request is sent and the verdict is an error, which asks the user.
    """
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    route = replace(_route(), credentials=_SignInRequired())

    result = asyncio.run(
        ModelClassifier(lambda: route, _Reports()).classify(_request())
    )

    assert completion.requests == []
    assert result.verdict == ClassificationVerdict.ERROR
    assert result.error is not None
    assert "classifier credential unavailable: missing" in result.error


def test_a_refused_classifier_call_leaves_the_session_credential_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A provider that refuses the key with a 401.
    *Do*: Classify.
    *Assert*: An error verdict, and the Session's credential is never marked
        refused: its own model calls keep sending it.
    """
    FakeUtilityCompletion(
        error=UtilityCompletionError(
            "unauthorized", status=401, rejection="http_unauthorized"
        )
    ).install(monkeypatch)
    credentials = _CountingCredentials()
    route = replace(_route(), credentials=credentials)

    result = asyncio.run(
        ModelClassifier(lambda: route, _Reports()).classify(_request())
    )

    assert result.verdict == ClassificationVerdict.ERROR
    assert credentials.rejections == 0


@pytest.mark.parametrize(
    ("error", "error_type"),
    [
        pytest.param(
            UtilityCompletionError("boom", status=503, rejection=None),
            "UtilityCompletionError",
            id="provider",
        ),
        pytest.param(RuntimeError("down"), "RuntimeError", id="unexpected"),
    ],
)
def test_a_failed_call_is_an_error_verdict_never_an_allow(
    monkeypatch: pytest.MonkeyPatch, error: Exception, error_type: str
) -> None:
    """*Prepare*: A provider that fails.
    *Do*: Classify.
    *Assert*: An error verdict naming the failure, which asks the user.
    """
    FakeUtilityCompletion(error=error).install(monkeypatch)

    result = asyncio.run(
        ModelClassifier(lambda: _route(), _Reports()).classify(_request())
    )

    assert result.verdict == ClassificationVerdict.ERROR
    assert result.error_type == error_type
    assert result.reason.startswith("Smart approve could not verify this call is safe")


@pytest.mark.parametrize(
    ("payload", "expected_verdict", "expected_risk", "expected_auth"),
    [
        pytest.param(
            '{"safe": true, "risk_level": "low", "user_authorization": "high", "reason": "r"}',
            ClassificationVerdict.ALLOW,
            "low",
            "high",
            id="low-authorized",
        ),
        pytest.param(
            '{"safe": true, "risk_level": "high", "user_authorization": "high", "reason": "r"}',
            ClassificationVerdict.ALLOW,
            "high",
            "high",
            id="high-authorized",
        ),
        pytest.param(
            '{"safe": true, "risk_level": "high", "user_authorization": "medium", "reason": "r"}',
            ClassificationVerdict.ALLOW,
            "high",
            "medium",
            id="high-medium-authorized",
        ),
        # Contradictions fail closed to PROMPT.
        pytest.param(
            '{"safe": true, "risk_level": "critical", "user_authorization": "high", "reason": "r"}',
            ClassificationVerdict.PROMPT,
            "critical",
            "high",
            id="critical-overrides-safe",
        ),
        pytest.param(
            '{"safe": true, "risk_level": "high", "user_authorization": "unknown", "reason": "r"}',
            ClassificationVerdict.PROMPT,
            "high",
            "unknown",
            id="high-unknown-auth-overrides-safe",
        ),
        pytest.param(
            '{"safe": true, "risk_level": "high", "user_authorization": "low", "reason": "r"}',
            ClassificationVerdict.PROMPT,
            "high",
            "low",
            id="high-low-auth-overrides-safe",
        ),
        pytest.param(
            '{"safe": true, "risk_level": "high", "reason": "r"}',
            ClassificationVerdict.PROMPT,
            "high",
            None,
            id="high-missing-auth-overrides-safe",
        ),
        pytest.param(
            '{"safe": false, "risk_level": "low", "user_authorization": "high", "reason": "r"}',
            ClassificationVerdict.PROMPT,
            "low",
            "high",
            id="unsafe-overrides-low",
        ),
        # Unknown or absent taxonomy levels are normalised to None; safe decides,
        # matching the local runtime's ``_parse_result`` / ``_verdict``.
        pytest.param(
            '{"safe": true, "reason": "r"}',
            ClassificationVerdict.ALLOW,
            None,
            None,
            id="absent-taxonomy-uses-safe",
        ),
        pytest.param(
            '{"safe": true, "risk_level": "nonsense", "user_authorization": "bogus", "reason": "r"}',
            ClassificationVerdict.ALLOW,
            None,
            None,
            id="unknown-taxonomy-normalised-to-none",
        ),
        pytest.param(
            '```json\n{"safe": true, "risk_level": "critical", "user_authorization": "high", "reason": "r"}\n```',
            ClassificationVerdict.PROMPT,
            "critical",
            "high",
            id="fenced-critical-overrides-safe",
        ),
    ],
)
def test_parse_classification_enforces_the_verdict_floor(
    payload: str,
    expected_verdict: ClassificationVerdict,
    expected_risk: str | None,
    expected_auth: str | None,
) -> None:
    """*Prepare*: Classifier JSON whose taxonomy agrees or disagrees with ``safe``.
    *Do*: Parse it through both the app server and the local runtime parsers.
    *Assert*: Critical calls and unauthorized high-risk calls become ``PROMPT``
        even when ``safe`` is ``true``, unknown taxonomy strings are dropped,
        and both parsers agree.
    """
    from mistralai_vibe_local_harness.vibe._smart_approve import _parse_result

    ours = parse_classification(payload, model="m", latency_ms=1.0)
    theirs = _parse_result(payload, model="m", latency_ms=1.0)

    assert ours.verdict == expected_verdict
    assert ours.risk_level == expected_risk
    assert ours.user_authorization == expected_auth
    assert ours.verdict.value == theirs.verdict.value
    assert (ours.risk_level, ours.user_authorization) == (
        theirs.risk_level,
        theirs.user_authorization,
    )


def test_an_unparsable_answer_is_an_error_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A provider that answers prose instead of JSON.
    *Do*: Classify.
    *Assert*: An error verdict.
    """
    FakeUtilityCompletion("looks fine to me").install(monkeypatch)

    result = asyncio.run(
        ModelClassifier(lambda: _route(), _Reports()).classify(_request())
    )

    assert result.verdict == ClassificationVerdict.ERROR


def test_classifier_user_message_renders_resolved_path(tmp_path: Path) -> None:
    repo, outside = tmp_path / "repo", tmp_path / "outside" / "job.plist"
    base = replace(
        _request(),
        tool_name="write_file",
        args={"path": str(repo / "link")},
        writable_roots=(str(repo),),
        project_roots=(str(repo),),
    )

    def render(resolved_path: str | None) -> str:
        return classifier_user_message(replace(base, resolved_path=resolved_path))

    assert "Resolved target path:" not in render(None)
    assert render(str(outside)).splitlines()[:3] == [
        "Tool: write_file",
        'Arguments: {"path": "<workspace>/link"}',
        f"Resolved target path: {json.dumps(str(outside))}",
    ]
    assert 'Resolved target path: "<workspace>/app.py"' in render(str(repo / "app.py"))
    assert f"- {repo}" in render(str(tmp_path / "<workspace>" / "secret.txt"))


def test_a_timeout_names_the_provider_retries_it_cut_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A provider that reports a 503 retry, then never answers.
    *Do*: Classify with a short budget.
    *Assert*: The error says the time ran out and which failure was retried.
    """
    from mistralai_vibe_local_harness.vibe import _utility_completion

    async def hang(*_args: object, on_retry: Any = None, **_kwargs: object) -> object:
        assert on_retry is not None
        await on_retry(
            ProviderRetry(
                category="server_error", detail="HTTP 503", delay_s=0.0, retry_attempt=1
            )
        )
        await asyncio.Event().wait()
        raise AssertionError

    monkeypatch.setattr(_utility_completion, "_completion_for_backend", lambda _b: hang)

    route = replace(_route(), timeout_s=0.05)
    result = asyncio.run(
        ModelClassifier(lambda: route, _Reports()).classify(_request())
    )

    assert result.verdict == ClassificationVerdict.ERROR
    assert result.error is not None
    assert "no answer within 0.05s" in result.error
    assert "server_error (HTTP 503)" in result.error


async def _local_classify(
    tool: str,
    args: dict[str, JsonValue],
    user: str | None,
    answers: tuple[str, ...],
    roots: tuple[str, ...],
    *,
    classify_model: str,
    max_tokens: int | None,
    session_reasoning: ReasoningSupport | None = None,
    classifier_reasoning: ReasoningSupport | None = None,
    delegated: bool = False,
    classifier_timeout_s: float = 10.0,
):

    group, _, name = tool.partition(".")
    call = (
        RustRuntimeBuiltinToolCall(name=cast(Any, tool), arguments=cast(Any, args))
        if group in {"file_system", "process"}
        else _provided(group, name, args)
    )
    request = build_classification_request(
        call,
        judged=JudgedRequest(
            (
                RequestInForce((RustTextContentBlock(text=user),), delegated=delegated)
                if user
                else None
            ),
            tuple(answers),
        ),
        writable_roots=roots,
        project_roots=list(roots),
    )
    return await classify_tool_call(
        request,
        config=LocalRuntimeAdapterConfig(
            provider="mistral",
            backend="mistral",
            base_url=_PROVIDER.api_base,
            credentials=StaticProviderCredentials("key"),
            extra_headers={"x-tenant": "acme"},
            active_model=LocalModelRoute(
                model=_SESSION.name,
                temperature=0.7,
                top_p=0.9,
                reasoning=session_reasoning,
            ),
            classifier_model=classify_model,
            classifier_pricing=_PRICING,
            classifier_reasoning=classifier_reasoning,
            classifier_timeout_s=classifier_timeout_s,
            max_tokens=max_tokens,
            completion_metadata=lambda purpose, _i: {"call_type": "smart_approve"},
        ),
        classify_model=classify_model,
    )


def _provided(group: str, name: str, args: dict[str, JsonValue]):
    from mistralai_vibe_local_harness.protocol import RustProvidedToolCall

    return RustProvidedToolCall(
        group_name=group, tool_name=name, arguments=cast(Any, args)
    )


def _route(
    model: ModelConfig = _CLASSIFIER,
    max_tokens: int | None = None,
    session_reasoning: ReasoningSupport | None = None,
) -> ClassifierRoute:
    return ClassifierRoute(
        model=model,
        max_tokens=max_tokens,
        session_reasoning=session_reasoning,
        provider=_PROVIDER,
        credentials=StaticProviderCredentials("key"),
        session_model=_SESSION,
        pricing=_PRICING,
        transport=CompletionTransport(
            timeout_s=5.0,
            retry_budget_s=0,
            stream_idle_timeout_s=None,
            enable_system_trust_store=False,
        ),
    )


def _request() -> ClassificationRequest:
    return ClassificationRequest(
        tool_name="file_system.bash",
        args={"command": "ls"},
        user_message="list",
        recent_answers=(),
        writable_roots=(),
        project_roots=(),
    )


class _SignInRequired:
    async def resolve(self) -> ProviderAuthRequired:
        return ProviderAuthRequired(
            reason="missing", provider="mistral", message="sign in to acme"
        )

    async def reject(self, *, observed_revision: str, reason: object) -> None:
        raise AssertionError("never rejected")


class _SessionCredentials(StaticProviderCredentials):
    def __init__(self, project_id: str) -> None:
        super().__init__("key")
        self.session_environment = SessionEnvironment.from_client({
            "PROJECT_ID": project_id
        })


class _CountingCredentials(StaticProviderCredentials):
    def __init__(self) -> None:
        super().__init__("key")
        self.rejections = 0

    async def reject(self, *, observed_revision: str, reason: Any) -> None:
        self.rejections += 1


class _Reports:
    def __init__(
        self,
        *,
        affinity: str | None = None,
        budget: SharedCompletionBudget | None = None,
    ) -> None:
        self._affinity = affinity
        self._budget = budget
        self.sent: list[RequestSentTelemetry] = []

    def request_metadata(self) -> Mapping[str, str]:
        return {"call_type": "smart_approve"}

    def affinity_id(self) -> str | None:
        return self._affinity

    def request_sent(
        self,
        *,
        model: str,
        nb_context_chars: int,
        nb_context_messages: int,
        nb_prompt_chars: int,
        reasoning_effort: str,
    ) -> None:
        self.sent.append(
            RequestSentTelemetry(
                model=model,
                purpose="classify",
                iteration=0,
                nb_context_chars=nb_context_chars,
                nb_context_messages=nb_context_messages,
                nb_prompt_chars=nb_prompt_chars,
                reasoning_effort=cast(Any, reasoning_effort),
            )
        )

    def budget(self) -> SharedCompletionBudget | None:
        return self._budget


def _messages(request: UtilityCompletionRequest) -> list[tuple[str, str]]:
    return [(type(message).__name__, _text(message)) for message in request.messages]


def _text(message: object) -> str:
    assert isinstance(message, (RustSystemMessage, RustUserMessage))
    return "".join(
        block.text
        for block in message.content
        if isinstance(block, RustTextContentBlock)
    )


def _route_facts(request: UtilityCompletionRequest) -> dict[str, object]:
    route = request.route
    return {
        "model": route.model,
        "temperature": route.temperature,
        "top_p": route.top_p,
        "thinking": route.thinking,
        "request_thinking": route.request_thinking,
        "max_output_tokens": route.max_output_tokens,
        "pricing": route.pricing,
        "max_tokens": request.config.max_tokens,
        "reasoning": json.dumps(str(route.reasoning)),
    }
