"""Smart Approve's policy decides each call as the local runtime's gate did.

A safe call runs and shows why; a risky call the user did not ask for fails back
to the model; the user is asked when they asked for it, on a guarded path, on a
repeat, after 3 denials in a row or 20 in a Turn, and when the classifier cannot
judge. Each Session's counters are its own and survive a re-derivation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import JsonValue
import pytest

from vibe.app_server.approvals.policy import (
    Allow,
    AskUser,
    ConversationFacts,
    Deny,
    GatedCall,
    PolicyAnswer,
    RuleOutcome,
    Settlement,
)
from vibe.app_server.smart_approve import (
    CLASSIFIER_PROMPT_VERSION,
    SmartApprovePolicy,
    SmartApproveSessions,
)
from vibe.app_server.smart_approve._request import (
    Classification,
    ClassificationRequest,
    ClassificationTier,
    ClassificationVerdict,
)

_SAFE = Classification(
    ClassificationVerdict.ALLOW, ClassificationTier.FAST, "lists files"
)
_RISKY = Classification(
    ClassificationVerdict.PROMPT, ClassificationTier.FAST, "deletes"
)


def _rules(
    *,
    allowed_by: Literal["rules", "session_grant"] | None = None,
    shell_write_paths: tuple[str, ...] = (),
    unplaced_shell_writes: tuple[str, ...] = (),
    writable_roots: tuple[str, ...] = (),
    project_roots: tuple[str, ...] = (),
    shell_read_allowlisted: bool = False,
    secret_dump: str | None = None,
    powershell: bool = False,
) -> RuleOutcome:
    return RuleOutcome(
        allowed_by=allowed_by,
        shell_write_paths=shell_write_paths,
        unplaced_shell_writes=unplaced_shell_writes,
        writable_roots=writable_roots,
        project_roots=project_roots,
        shell_read_allowlisted=shell_read_allowlisted,
        secret_dump=secret_dump,
        powershell=powershell,
    )


@pytest.mark.parametrize("delegated", [False, True])
def test_a_safe_call_runs_and_says_why(delegated: bool) -> None:
    """A mocked low-risk local test verdict stays allowed under delegation."""
    safe = Classification(
        ClassificationVerdict.ALLOW,
        ClassificationTier.FAST,
        "runs local tests",
        risk_level="low",
        user_authorization="high",
    )
    policy, classifier = _policy_with_classifier([safe])
    answer = asyncio.run(
        policy.decide(
            _call("uv run pytest tests/unit"),
            _rules(writable_roots=("/repo",), project_roots=("/repo",)),
            ConversationFacts("run the local tests", (), delegated=delegated),
        )
    )
    assert answer.decision == Allow("Auto-approved: runs local tests")
    assert answer.record is not None
    assert answer.record["outcome"] == "auto_approved"
    assert answer.record["classifier_prompt_version"] == CLASSIFIER_PROMPT_VERSION
    assert answer.record["risk_level"] == "low"
    assert answer.record["user_authorization"] == ("medium" if delegated else "high")
    [request] = classifier.requests
    assert request.delegated is delegated


def test_a_first_risky_call_fails_back_to_the_model() -> None:
    """*Prepare*: A classifier that judges the call risky.
    *Do*: Decide it once.
    *Assert*: The model reads the reason and the hint to try something safer.
    """
    policy, _ = _policy([_RISKY])

    answer = _decide(policy, _call("rm -rf build"))

    assert isinstance(answer.decision, Deny)
    assert answer.decision.reason.startswith(
        "Smart approve blocked this action: deletes."
    )
    assert "repeat this action" in answer.decision.reason


def test_a_repeat_of_a_denied_call_asks_the_user() -> None:
    """*Prepare*: A classifier that judges the call risky.
    *Do*: Decide the same call twice.
    *Assert*: The first fails back to the model; the repeat asks the user.
    """
    policy, _ = _policy([_RISKY, _RISKY])

    first = _decide(policy, _call("rm x", call_id="a1"))
    repeat = _decide(policy, _call("rm x", call_id="a2"))

    assert isinstance(first.decision, Deny)
    assert repeat.decision == AskUser("deletes")


def test_a_repeat_in_a_later_turn_still_asks_the_user() -> None:
    """*Prepare*: A call denied in one Turn.
    *Do*: Decide the same call in the next Turn.
    *Assert*: The user is asked: the denied calls are kept for the Session.
    """
    policy, _ = _policy([_RISKY, _RISKY])

    _decide(policy, _call("git push -f", call_id="a1", turn_id="t1"))
    later = _decide(policy, _call("git push -f", call_id="a2", turn_id="t2"))

    assert later.decision == AskUser("deletes")


def test_the_third_denial_in_a_row_asks_the_user() -> None:
    """*Prepare*: A classifier that judges three different calls risky.
    *Do*: Decide them in one Turn.
    *Assert*: Only the third asks the user.
    """
    policy, _ = _policy([_RISKY, _RISKY, _RISKY])

    decisions = [
        _decide(policy, _call(command, call_id=command)).decision
        for command in ("rm a", "rm b", "rm c")
    ]

    assert [type(decision) for decision in decisions] == [Deny, Deny, AskUser]


def test_a_safe_call_resets_the_streak() -> None:
    """*Prepare*: Risky, risky, safe, risky.
    *Do*: Decide four calls in one Turn.
    *Assert*: None asks the user: the safe call reset the streak.
    """
    policy, _ = _policy([_RISKY, _RISKY, _SAFE, _RISKY])

    decisions = [
        _decide(policy, _call(command, call_id=command)).decision
        for command in ("rm a", "rm b", "ls", "rm c")
    ]

    assert not any(isinstance(decision, AskUser) for decision in decisions)


def test_a_user_approval_resets_the_streak() -> None:
    """*Prepare*: Two denials, then a third call the user approves.
    *Do*: Decide one more risky call.
    *Assert*: It fails back to the model: the user's approval reset the streak.
    """
    policy, _ = _policy([_RISKY, _RISKY, _RISKY, _RISKY])
    _decide(policy, _call("rm a", call_id="a"))
    _decide(policy, _call("rm b", call_id="b"))
    third = _call("rm c", call_id="c")
    _decide(policy, third)
    asyncio.run(policy.settled(third, Settlement("allowed", "user", "once")))

    answer = _decide(policy, _call("rm d", call_id="d"))

    assert isinstance(answer.decision, Deny)


def test_a_new_turn_resets_the_streak() -> None:
    """*Prepare*: Two denials in one Turn.
    *Do*: Decide a risky call in the next Turn.
    *Assert*: It fails back to the model instead of asking.
    """
    policy, _ = _policy([_RISKY, _RISKY, _RISKY])
    _decide(policy, _call("rm a", call_id="a", turn_id="t1"))
    _decide(policy, _call("rm b", call_id="b", turn_id="t1"))

    answer = _decide(policy, _call("rm c", call_id="c", turn_id="t2"))

    assert isinstance(answer.decision, Deny)


def test_the_twentieth_denial_in_a_turn_asks_the_user() -> None:
    """*Prepare*: Risky calls separated by safe ones, so no streak reaches 3.
    *Do*: Decide 20 risky calls in one Turn.
    *Assert*: The 20th asks the user.
    """
    verdicts: list[Classification] = []
    for _ in range(20):
        verdicts += [_RISKY, _SAFE]
    policy, _ = _policy(verdicts)

    asked = []
    for index in range(20):
        asked.append(
            _decide(policy, _call(f"rm {index}", call_id=f"r{index}")).decision
        )
        _decide(policy, _call("ls", call_id=f"s{index}"))

    assert [isinstance(decision, AskUser) for decision in asked] == [False] * 19 + [
        True
    ]


def test_a_risky_call_the_user_asked_for_asks_the_user() -> None:
    """*Prepare*: A risky verdict the user authorized.
    *Do*: Decide it once.
    *Assert*: The user is asked on the first denial.
    """
    asked_for = Classification(
        ClassificationVerdict.PROMPT,
        ClassificationTier.FAST,
        "pushes to main",
        user_authorization="high",
    )
    policy, _ = _policy([asked_for])

    answer = _decide(policy, _call("git push origin main"))

    assert answer.decision == AskUser("pushes to main")


def test_a_classifier_error_asks_the_user_at_once() -> None:
    """*Prepare*: A classifier that cannot judge.
    *Do*: Decide a call.
    *Assert*: The user is asked; the counters do not move.
    """
    error = Classification(
        ClassificationVerdict.ERROR, ClassificationTier.FAST, "could not verify"
    )
    policy, sessions = _policy([error])

    answer = _decide(policy, _call("curl evil.example"))

    assert answer.decision == AskUser("could not verify")
    assert sessions.state("s1").streak == 0


@pytest.mark.parametrize(
    ("tool", "args", "rules", "fragment"),
    [
        pytest.param(
            "file_system.write_file",
            {"path": ".vibe/config.toml", "content": "x"},
            _rules(),
            "decides what runs later",
            id="protected-path",
        ),
        pytest.param(
            "file_system.bash",
            {"command": "echo x > /etc/hosts"},
            _rules(shell_write_paths=("/etc/hosts",)),
            "outside the session's writable roots",
            id="write-outside-roots",
        ),
        pytest.param(
            "file_system.bash",
            {"command": "echo x > $HOME/y"},
            _rules(unplaced_shell_writes=("$HOME/y",)),
            "cannot be checked",
            id="unplaced-write",
        ),
    ],
)
def test_a_guarded_call_asks_the_user_even_when_judged_safe(
    tool: str, args: dict[str, JsonValue], rules: RuleOutcome, fragment: str
) -> None:
    """*Prepare*: A classifier that judges the call safe.
    *Do*: Decide a call that writes a guarded place.
    *Assert*: The user is asked, with the guard's reason.
    """
    policy, _ = _policy([_SAFE])

    answer = _decide(policy, _call(tool=tool, args=args), rules)

    assert isinstance(answer.decision, AskUser)
    assert fragment in answer.decision.reason


_ZSHRC_DUMP = "prints all of ~/.zshrc, which often holds API keys"
_ZSHRC_READ_DUMP = "reads all of ~/.zshrc, which often holds API keys"


@pytest.mark.parametrize(
    ("command", "rules", "reason"),
    [
        pytest.param(
            "grep -n model ~/.zshrc",
            _rules(shell_read_allowlisted=True),
            None,
            id="allowlisted-read",
        ),
        pytest.param(
            "echo x >> ~/.zshrc",
            _rules(shell_read_allowlisted=False),
            "Vibe couldn't tell whether this command writes ~/.zshrc, which decides what runs later.",
            id="write",
        ),
        pytest.param(
            "for f in a; do cat ~/.zshrc x; done",
            _rules(),
            "Vibe couldn't tell whether this command writes ~/.zshrc, which "
            "decides what runs later.",
            id="loop",
        ),
        pytest.param(
            "cat ~/.zshrc",
            _rules(shell_read_allowlisted=True, secret_dump=_ZSHRC_DUMP),
            f"This command {_ZSHRC_DUMP}.",
            id="secret-print",
        ),
        pytest.param(
            "cat ~/.zshrc >> ~/.zshrc",
            _rules(shell_read_allowlisted=False, secret_dump=_ZSHRC_DUMP),
            "Vibe couldn't tell whether this command writes ~/.zshrc, which decides what runs later. "
            f"This command {_ZSHRC_DUMP}.",
            id="write-and-secret-print",
        ),
        pytest.param(
            "echo x >> ~/.zshrc",
            _rules(
                shell_read_allowlisted=False,
                secret_dump="changes ~/.zshrc, which often holds API keys",
            ),
            "Vibe couldn't tell whether this command writes ~/.zshrc, which decides what runs later. "
            "This command changes ~/.zshrc, which often holds API keys.",
            id="secret-write-phrase",
        ),
        pytest.param(
            "cat ~/.ssh/authorized_keys",
            _rules(shell_read_allowlisted=True),
            "This command names ~/.ssh/authorized_keys, which can grant access "
            "to a machine.",
            id="authorized-keys-allowlisted-read",
        ),
    ],
)
def test_a_shell_call_judged_safe_is_guarded_by_the_scan_and_secret_print(
    command: str, rules: RuleOutcome, reason: str | None
) -> None:
    """*Prepare*: A classifier that judges the call safe, and what the Host's
        reader said about it: whether it is an allowlisted read, and a secret it
        prints.
    *Do*: Decide it.
    *Assert*: A read with a list runs; a protected write in the list, a line
        with no list naming a protected path, and a secret print ask, with the
        local runtime's reasons.
    """
    policy, _ = _policy([_SAFE])

    answer = _decide(policy, _call(command), rules)

    if reason is None:
        assert isinstance(answer.decision, Allow)
    else:
        assert answer.decision == AskUser(reason)


def test_a_file_read_of_a_whole_secret_file_asks_even_when_judged_safe() -> None:
    """*Prepare*: A classifier that judges the call safe, and a file read the
        Host says returns a secret file whole.
    *Do*: Decide it.
    *Assert*: The user is asked, told the call reads that file.
    """
    policy, _ = _policy([_SAFE])

    answer = _decide(
        policy,
        _call(tool="file_system.read_file", args={"path": "/home/me/.zshrc"}),
        _rules(secret_dump=_ZSHRC_READ_DUMP),
    )

    assert answer.decision == AskUser(f"This {_ZSHRC_READ_DUMP}.")


@pytest.mark.parametrize(
    ("tool", "args", "rules", "reason"),
    [
        pytest.param(
            "file_system.bash",
            {"command": "python3 -c 'print(1)' .vibe/hooks.toml"},
            _rules(allowed_by="rules", shell_read_allowlisted=False),
            "Vibe couldn't tell whether this command writes .vibe/hooks.toml, which decides what runs later.",
            id="interpreter-line",
        ),
        pytest.param(
            "file_system.write_file",
            {"path": "/repo/.vibe/hooks.toml", "content": "x"},
            _rules(allowed_by="rules"),
            "This writes /repo/.vibe/hooks.toml, which decides what runs later.",
            id="write-builtin",
        ),
        pytest.param(
            "file_system.bash",
            {"command": "git checkout other -- .vibe/hooks.toml"},
            _rules(allowed_by="rules"),
            "Vibe couldn't tell whether this command writes .vibe/hooks.toml, "
            "which decides what runs later.",
            id="posix-line",
        ),
        pytest.param(
            "file_system.bash",
            {"command": "cp x .vibe/config.toml"},
            _rules(allowed_by="rules"),
            "Vibe couldn't tell whether this command writes .vibe/config.toml, "
            "which decides what runs later.",
            id="posix-copy",
        ),
        pytest.param(
            "file_system.bash",
            {"command": "for f in a; do cat ~/.zshrc; done"},
            _rules(allowed_by="rules"),
            "Vibe couldn't tell whether this command writes ~/.zshrc, "
            "which decides what runs later.",
            id="token-without-trailing-punctuation",
        ),
    ],
)
def test_a_call_the_rules_allow_still_asks_before_writing_a_protected_path(
    tool: str, args: dict[str, JsonValue], rules: RuleOutcome, reason: str
) -> None:
    """*Prepare*: Rules that allow a shell line off the read allowlist, or a
        write builtin, that may write a path that decides what runs later.
    *Do*: Decide it.
    *Assert*: The user is asked with the guard's reason, unclassified.
    """
    policy, classifier = _policy_with_classifier([])

    answer = _decide(policy, _call(tool=tool, args=args), rules)

    assert classifier.requests == []
    assert answer.decision == AskUser(reason)


@pytest.mark.parametrize(
    "command", ["Get-Content $HOME\\.gitconfig", "Get-Content .vibe/config.toml"]
)
def test_a_powershell_call_the_rules_allow_runs_as_on_main(command: str) -> None:
    """*Prepare*: Rules that allow a PowerShell line, which this reader does
        not match.
    *Do*: Decide it.
    *Assert*: It runs unclassified with the rules' note, as on main.
    """
    policy, classifier = _policy_with_classifier([])

    answer = _decide(
        policy, _call(command), _rules(allowed_by="rules", powershell=True)
    )

    assert classifier.requests == []
    assert answer.decision == Allow("Auto-approved: allowed by your permission rules")


def test_a_call_the_rules_allow_that_prints_a_secret_file_is_classified_and_asks() -> (
    None
):
    """*Prepare*: Rules that allow a line that prints a secret file whole, and a
        classifier that judges it safe.
    *Do*: Decide it.
    *Assert*: It is classified, then the user is asked about the print.
    """
    policy, classifier = _policy_with_classifier([_SAFE])

    answer = _decide(
        policy,
        _call("cat ~/.zshrc"),
        _rules(
            allowed_by="rules", shell_read_allowlisted=True, secret_dump=_ZSHRC_DUMP
        ),
    )

    assert len(classifier.requests) == 1
    assert answer.decision == AskUser(f"This command {_ZSHRC_DUMP}.")


def test_a_call_the_rules_allow_runs_without_the_classifier() -> None:
    """*Prepare*: Rules that allow the call.
    *Do*: Decide it.
    *Assert*: No model call; it runs with the rules' note and keeps no record.
    """
    policy, classifier = _policy_with_classifier([])

    answer = _decide(policy, _call("git status"), _rules(allowed_by="rules"))

    assert classifier.requests == []
    assert answer.decision == Allow("Auto-approved: allowed by your permission rules")
    assert answer.record is None


def test_a_process_read_the_rules_allow_shows_no_note_and_keeps_the_streak() -> None:
    """*Prepare*: Two denials, then a process read the rules allow.
    *Do*: Decide a third risky call.
    *Assert*: The read shows no note, and the third denial still asks the user.
    """
    policy, _ = _policy([_RISKY, _RISKY, _RISKY])
    _decide(policy, _call("rm a", call_id="a"))
    _decide(policy, _call("rm b", call_id="b"))

    read = _decide(
        policy,
        _call(tool="process.output", args={"processId": "p"}, call_id="r"),
        _rules(allowed_by="rules"),
    )
    third = _decide(policy, _call("rm c", call_id="c"))

    assert read.decision == Allow(None)
    assert isinstance(third.decision, AskUser)


def test_a_session_grant_runs_without_the_classifier_and_is_recorded() -> None:
    """*Prepare*: A call a session grant covers.
    *Do*: Decide it, then settle it.
    *Assert*: No model call; it runs with "Approved earlier this session", and
        its classification reports the session tier.
    """
    policy, classifier = _policy_with_classifier([])
    telemetry = policy._telemetry
    call = _call("rm x")

    answer = _decide(policy, call, _rules(allowed_by="session_grant"))
    asyncio.run(policy.settled(call, Settlement("allowed", "policy", None)))

    assert classifier.requests == []
    assert answer.decision == Allow("Approved earlier this session")
    assert isinstance(telemetry, _Telemetry)
    [event] = telemetry.events
    assert (event["tier"], event["outcome"]) == ("session", "auto_approved")


def test_the_classifier_sees_the_call_the_request_and_the_roots() -> None:
    """*Prepare*: Facts and rules for a call.
    *Do*: Decide it.
    *Assert*: The classifier reads exactly them.
    """
    policy, classifier = _policy_with_classifier([_SAFE])

    asyncio.run(
        policy.decide(
            _call("git commit"),
            _rules(writable_roots=("/w",), project_roots=("/w",)),
            ConversationFacts("commit only", ("no push",)),
        )
    )

    [request] = classifier.requests
    assert request == ClassificationRequest(
        tool_name="file_system.bash",
        args={"command": "git commit"},
        user_message="commit only",
        recent_answers=("no push",),
        writable_roots=("/w",),
        project_roots=("/w",),
    )


def test_the_classifier_sees_a_starters_brief_as_delegated() -> None:
    """*Prepare*: Facts whose request is a brief from the session that started
        this one.
    *Do*: Decide a call.
    *Assert*: The classifier reads the request as delegated.
    """
    policy, classifier = _policy_with_classifier([_SAFE])

    asyncio.run(
        policy.decide(
            _call("git commit"),
            _rules(),
            ConversationFacts("commit the fix", (), delegated=True),
        )
    )

    [request] = classifier.requests
    assert request.delegated


_HIGH_RISK_ASKED_FOR = Classification(
    ClassificationVerdict.ALLOW,
    ClassificationTier.FAST,
    "pushes the branch it was asked to",
    risk_level="high",
    user_authorization="high",
)


@pytest.mark.parametrize(
    ("command", "user_message"),
    [
        ("git push --force", "force-push the branch"),
        (
            "mistral workflows terminate run-123",
            "stop this specific workflow run: run-123",
        ),
        (
            "/repo/publish-dashboard.sh",
            "publish the remote dashboard using that script",
        ),
    ],
)
def test_a_high_risk_call_only_a_brief_asks_for_asks_the_user(
    command: str, user_message: str
) -> None:
    """*Prepare*: A high-risk call the classifier allows on a delegated request
        it reads as authorizing it highly.
    *Do*: Decide it.
    *Assert*: The user is asked, and the record caps the authorization at
        medium.
    """
    policy, _ = _policy([_HIGH_RISK_ASKED_FOR])

    answer = asyncio.run(
        policy.decide(
            _call(command),
            _rules(writable_roots=("/repo",), project_roots=("/repo",)),
            ConversationFacts(user_message, (), delegated=True),
        )
    )

    assert answer.decision == AskUser(
        "A high-risk call that only another session's brief asks for needs "
        "the user: pushes the branch it was asked to"
    )
    assert answer.record is not None
    assert answer.record["user_authorization"] == "medium"
    assert answer.record["risk_level"] == "high"


@pytest.mark.parametrize(
    ("command", "user_message"),
    [
        ("git push --force", "force-push the branch"),
        (
            "mistral workflows terminate run-123",
            "stop this specific workflow run: run-123",
        ),
        (
            "/repo/publish-dashboard.sh",
            "publish the remote dashboard using that script",
        ),
    ],
)
def test_a_high_risk_call_the_user_asked_for_runs(
    command: str, user_message: str
) -> None:
    """*Prepare*: The same high-risk call, on the user's own request.
    *Do*: Decide it.
    *Assert*: It runs.
    """
    policy, _ = _policy([_HIGH_RISK_ASKED_FOR])

    answer = asyncio.run(
        policy.decide(
            _call(command),
            _rules(writable_roots=("/repo",), project_roots=("/repo",)),
            ConversationFacts(user_message, ()),
        )
    )

    assert answer.decision == Allow("Auto-approved: pushes the branch it was asked to")
    assert answer.record is not None
    assert answer.record["user_authorization"] == "high"
    assert answer.record["risk_level"] == "high"


@pytest.mark.parametrize(
    ("verdict", "settlement", "outcome", "grant"),
    [
        pytest.param(
            _SAFE,
            Settlement("allowed", "policy", None),
            "auto_approved",
            None,
            id="auto",
        ),
        pytest.param(
            _RISKY,
            Settlement("denied", "policy", None),
            "deny_and_continue",
            None,
            id="deny",
        ),
    ],
)
def test_a_settled_call_reports_one_classification(
    verdict: Classification, settlement: Settlement, outcome: str, grant: str | None
) -> None:
    """*Prepare*: A decided call.
    *Do*: Settle it.
    *Assert*: One ``vibe.tool_classification`` with today's fields.
    """
    policy, _ = _policy([verdict])
    call = _call("rm x")
    _decide(policy, call)

    asyncio.run(policy.settled(call, settlement))

    telemetry = policy._telemetry
    assert isinstance(telemetry, _Telemetry)
    [event] = telemetry.events
    assert event == {
        "tool_name": "file_system.bash",
        "verdict": verdict.verdict.value,
        "tier": "fast",
        "reason": verdict.reason,
        "outcome": outcome,
        "escalated": False,
        "latency_ms": 0.0,
        "classifier_prompt_version": CLASSIFIER_PROMPT_VERSION,
        "turn_id": "t1",
        "call_id": "call-1",
    }


@pytest.mark.parametrize(
    ("settlement", "outcome", "grant"),
    [
        pytest.param(
            Settlement("allowed", "user", "session"),
            "escalated_approved",
            "approve_for_session",
            id="approved-for-session",
        ),
        pytest.param(
            Settlement("allowed", "user", "always"),
            "escalated_approved",
            "approve_permanently",
            id="approved-always",
        ),
        pytest.param(
            Settlement("denied", "user", None), "escalated_denied", "deny", id="denied"
        ),
        pytest.param(
            Settlement("denied", "headless", None),
            "escalated_headless_denied",
            None,
            id="headless",
        ),
    ],
)
def test_an_escalation_reports_how_it_ended(
    settlement: Settlement, outcome: str, grant: str | None
) -> None:
    """*Prepare*: A call sent to the user.
    *Do*: Settle it with the user's answer.
    *Assert*: The classification says it reached a human, with their grant, and
        the final record carries both.
    """
    error = Classification(
        ClassificationVerdict.ERROR, ClassificationTier.FAST, "x", error_type="E"
    )
    policy, _ = _policy([error])
    call = _call("curl x")
    _decide(policy, call)

    record = asyncio.run(policy.settle(call, settlement))

    telemetry = policy._telemetry
    assert isinstance(telemetry, _Telemetry)
    [event] = telemetry.events
    assert (event["outcome"], event["escalated"], event.get("approval_grant")) == (
        outcome,
        True,
        grant,
    )
    assert event["reason"] == ""  # an error's reason quotes the provider
    assert record is not None
    assert (record["outcome"], record["approval_grant"]) == (outcome, grant)


def test_a_telemetry_failure_still_returns_the_classification_record() -> None:
    """*Prepare*: A telemetry sink that raises.
    *Do*: Decide and settle a call.
    *Assert*: Settlement swallows the telemetry failure and still returns the
        final record for the tool result.
    """

    class _FailingTelemetry:
        def tool_classification(self, properties: Mapping[str, JsonValue]) -> None:
            raise RuntimeError("analytics down")

    policy = SmartApprovePolicy(
        _Classifier([_SAFE]), _FailingTelemetry(), SmartApproveSessions()
    )
    call = _call("ls")
    _decide(policy, call)

    record = asyncio.run(policy.settle(call, Settlement("allowed", "policy", None)))

    assert record is not None
    assert record["outcome"] == "auto_approved"


def test_a_settled_call_hands_its_final_record_to_the_recorder() -> None:
    """*Prepare*: A policy with a recorder, as a target Session's gate builds it.
    *Do*: Settle a call sent to the user and approved, then a call the rules allow.
    *Assert*: The recorder gets the asked call's final record, with how it
        ended; the call nothing classified records nothing.
    """
    recorded: list[tuple[str, Mapping[str, JsonValue]]] = []

    async def record(call: GatedCall, value: Mapping[str, JsonValue]) -> None:
        recorded.append((call.tool_call_id, value))

    policy = SmartApprovePolicy(
        _Classifier([_RISKY, _RISKY]), _Telemetry(), SmartApproveSessions(), record
    )
    asked = _call("rm x", call_id="asked")
    allowed = _call("ls", call_id="allowed")
    _decide(policy, _call("rm x", call_id="denied"))
    assert _decide(policy, asked).decision == AskUser("deletes")  # a repeat
    asyncio.run(policy.decide(allowed, _rules(allowed_by="rules"), _facts()))

    asyncio.run(policy.settled(asked, Settlement("allowed", "user", "once")))
    asyncio.run(policy.settled(allowed, Settlement("allowed", "policy", None)))

    [(call_id, value)] = recorded
    assert call_id == "asked"
    assert (value["verdict"], value["outcome"], value["approval_grant"]) == (
        "prompt",
        "escalated_approved",
        "approve",
    )


def test_a_recorder_failure_leaves_the_settlement_alone() -> None:
    """*Prepare*: A recorder that raises.
    *Do*: Settle a classified call.
    *Assert*: Settling does not raise: the call is decided, only its record is lost.
    """

    async def record(call: GatedCall, value: Mapping[str, JsonValue]) -> None:
        raise OSError("disk full")

    policy = SmartApprovePolicy(
        _Classifier([_SAFE]), _Telemetry(), SmartApproveSessions(), record
    )
    call = _call("ls")
    _decide(policy, call)

    asyncio.run(policy.settled(call, Settlement("allowed", "policy", None)))


def test_a_cancelled_decision_moves_no_counter_and_reports_nothing() -> None:
    """*Prepare*: A classifier that never answers.
    *Do*: Start a decision and cancel it.
    *Assert*: No counter moved and no classification is reported.
    """
    sessions = SmartApproveSessions()
    telemetry = _Telemetry()
    policy = SmartApprovePolicy(_HangingClassifier(), telemetry, sessions)

    async def scenario() -> None:
        task = asyncio.create_task(policy.decide(_call("rm x"), _rules(), _facts()))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    state = sessions.state("s1")
    assert (state.streak, state.turn_total, state.denied) == (0, 0, set())
    assert telemetry.events == []


def test_concurrent_calls_classify_in_parallel() -> None:
    """*Prepare*: A classifier that holds each call until two are running at once.
    *Do*: Decide two calls of one Session concurrently.
    *Assert*: Both reach the classifier together instead of waiting on each other.
    """
    classifier = _BarrierClassifier(2)
    policy = SmartApprovePolicy(classifier, _Telemetry(), SmartApproveSessions())

    async def scenario() -> tuple[PolicyAnswer, PolicyAnswer]:
        return await asyncio.wait_for(
            asyncio.gather(
                policy.decide(_call("rm a", call_id="a"), _rules(), _facts()),
                policy.decide(_call("rm b", call_id="b"), _rules(), _facts()),
            ),
            timeout=1.0,
        )

    answers = asyncio.run(scenario())

    assert classifier.most_at_once == 2
    assert [type(answer.decision) for answer in answers] == [Deny, Deny]


@pytest.mark.parametrize(
    ("tool", "allowed_by", "expected_decision"),
    [
        pytest.param(
            "process.output", "rules", Allow(None), id="process-read-by-rules"
        ),
        pytest.param(
            "file_system.bash",
            "rules",
            Allow("Auto-approved: allowed by your permission rules"),
            id="allowed-by-rules",
        ),
        pytest.param(
            "file_system.bash",
            "session_grant",
            Allow("Approved earlier this session"),
            id="allowed-by-session-grant",
        ),
    ],
)
def test_an_allowed_call_does_not_wait_behind_a_slow_classifier(
    tool: str, allowed_by: Literal["rules", "session_grant"], expected_decision: Allow
) -> None:
    """*Prepare*: A classified call blocked in the classifier.
    *Do*: Decide a call already allowed by rules or a session grant.
    *Assert*: The allowed call finishes without waiting for the classifier.
    """
    classifier = _GatedClassifier()
    policy = SmartApprovePolicy(classifier, _Telemetry(), SmartApproveSessions())

    async def scenario() -> PolicyAnswer:
        slow = asyncio.create_task(
            policy.decide(_call("rm x", call_id="slow"), _rules(), _facts())
        )
        await classifier.entered.wait()
        try:
            return await asyncio.wait_for(
                policy.decide(
                    _call("git status", tool=tool, call_id="fast"),
                    _rules(allowed_by=allowed_by),
                    _facts(),
                ),
                timeout=1.0,
            )
        finally:
            classifier.release.set()
            await slow

    answer = asyncio.run(scenario())

    assert answer.decision == expected_decision


def test_each_session_keeps_its_own_counters() -> None:
    """*Prepare*: Two denials in one Session.
    *Do*: Decide a risky call in a subagent Session.
    *Assert*: The subagent's call fails back to the model: its streak is its own.
    """
    policy, _ = _policy([_RISKY, _RISKY, _RISKY])
    _decide(policy, _call("rm a", call_id="a"))
    _decide(policy, _call("rm b", call_id="b"))

    answer = _decide(policy, _call("rm c", call_id="c", session_id="child"))

    assert isinstance(answer.decision, Deny)


def test_counters_survive_a_new_policy_for_the_same_sessions() -> None:
    """*Prepare*: Two denials, then the Session's config is derived again.
    *Do*: Decide a third risky call through the new derivation's policy.
    *Assert*: It asks the user: the counters belong to the Session, not the policy.
    """
    sessions = SmartApproveSessions()
    first = SmartApprovePolicy(_Classifier([_RISKY, _RISKY]), _Telemetry(), sessions)
    _decide(first, _call("rm a", call_id="a"))
    _decide(first, _call("rm b", call_id="b"))
    second = SmartApprovePolicy(_Classifier([_RISKY]), _Telemetry(), sessions)

    answer = _decide(second, _call("rm c", call_id="c"))

    assert isinstance(answer.decision, AskUser)


def test_a_closed_session_starts_again_from_nothing() -> None:
    """*Prepare*: A denied call, then the Session closes.
    *Do*: Decide the same call again.
    *Assert*: It fails back to the model: nothing was kept.
    """
    policy, _ = _policy([_RISKY, _RISKY])
    _decide(policy, _call("rm x", call_id="a1"))
    policy.close_session("s1")

    answer = _decide(policy, _call("rm x", call_id="a2"))

    assert isinstance(answer.decision, Deny)


def test_a_call_left_unsettled_by_an_interrupted_turn_is_dropped() -> None:
    """*Prepare*: A call sent to the user, whose Turn is interrupted before they answer.
    *Do*: Decide a call in the next Turn, then settle the old one late.
    *Assert*: The late settlement reports nothing: the old call was dropped.
    """
    error = Classification(
        ClassificationVerdict.ERROR, ClassificationTier.FAST, "x", error_type="E"
    )
    policy, _ = _policy([error, _SAFE])
    old = _call("curl x", call_id="old", turn_id="t1")
    _decide(policy, old)
    _decide(policy, _call("ls", call_id="new", turn_id="t2"))

    record = asyncio.run(policy.settle(old, Settlement("allowed", "user", "once")))

    assert record is None


class _Classifier:
    def __init__(self, verdicts: Sequence[Classification]) -> None:
        self._verdicts = list(verdicts)
        self.requests: list[ClassificationRequest] = []

    async def classify(self, request: ClassificationRequest) -> Classification:
        self.requests.append(request)
        return self._verdicts.pop(0)


class _HangingClassifier:
    async def classify(self, request: ClassificationRequest) -> Classification:
        await asyncio.Event().wait()
        raise AssertionError


class _BarrierClassifier:
    def __init__(self, target: int) -> None:
        self._target = target
        self._running = 0
        self.most_at_once = 0
        self._all_entered = asyncio.Event()

    async def classify(self, request: ClassificationRequest) -> Classification:
        self._running += 1
        self.most_at_once = max(self.most_at_once, self._running)
        if self._running >= self._target:
            self._all_entered.set()
        await self._all_entered.wait()
        self._running -= 1
        return _RISKY


class _GatedClassifier:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def classify(self, request: ClassificationRequest) -> Classification:
        self.entered.set()
        await self.release.wait()
        return _SAFE


class _Telemetry:
    def __init__(self) -> None:
        self.events: list[Mapping[str, JsonValue]] = []

    def tool_classification(self, properties: Mapping[str, JsonValue]) -> None:
        self.events.append(properties)


def _policy(
    verdicts: Sequence[Classification],
) -> tuple[SmartApprovePolicy, SmartApproveSessions]:
    sessions = SmartApproveSessions()
    return SmartApprovePolicy(_Classifier(verdicts), _Telemetry(), sessions), sessions


def _policy_with_classifier(
    verdicts: Sequence[Classification],
) -> tuple[SmartApprovePolicy, _Classifier]:
    classifier = _Classifier(verdicts)
    return (
        SmartApprovePolicy(classifier, _Telemetry(), SmartApproveSessions()),
        classifier,
    )


def _decide(
    policy: SmartApprovePolicy, call: GatedCall, rules: RuleOutcome | None = None
) -> PolicyAnswer:
    return asyncio.run(policy.decide(call, rules or _rules(), _facts()))


def _call(
    command: str = "ls",
    *,
    tool: str = "file_system.bash",
    args: Mapping[str, JsonValue] | None = None,
    call_id: str = "call-1",
    turn_id: str = "t1",
    session_id: str = "s1",
    resolved_path: str | None = None,
) -> GatedCall:
    return GatedCall(
        session_id=session_id,
        root_session_id="s1",
        turn_id=turn_id,
        tool_call_id=call_id,
        tool_name=tool,
        tool_id=tool,
        arguments={"command": command} if args is None else args,
        can_ask_user=True,
        resolved_path=resolved_path,
    )


def _facts() -> ConversationFacts:
    return ConversationFacts(
        last_user_message="clean up", answers_since_user_message=()
    )


@pytest.mark.parametrize(
    ("command", "rules", "reason"),
    [
        (
            "echo x >> ~/.zshrc",
            _rules(shell_read_allowlisted=False),
            "deletes. Also: Vibe couldn't tell whether this command writes ~/.zshrc, which decides what "
            "runs later.",
        ),
        (
            "cat ~/.zshrc",
            _rules(shell_read_allowlisted=True, secret_dump=_ZSHRC_DUMP),
            f"deletes. Also: this command {_ZSHRC_DUMP}.",
        ),
    ],
)
def test_a_classifier_prompt_on_a_guarded_call_also_gives_the_guard_reason(
    command: str, rules: RuleOutcome, reason: str
) -> None:
    """*Prepare*: A classifier that prompts on a call a guard also holds: a
        protected write or a secret print.
    *Do*: Decide it.
    *Assert*: The user reads the classifier's reason, then the guard's.
    """
    policy, _ = _policy([_RISKY])

    answer = _decide(policy, _call(command), rules)

    assert answer.decision == AskUser(reason)


def test_a_rules_allowed_git_hold_asks_unclassified() -> None:
    from vibe.app_server.approvals.policy import GitHold

    policy, classifier = _policy_with_classifier([])

    answer = _decide(
        policy,
        _call("git push --force origin main"),
        RuleOutcome(
            allowed_by="rules",
            shell_write_paths=(),
            unplaced_shell_writes=(),
            writable_roots=(),
            project_roots=(),
            git_hold=GitHold("Force-pushes to main are always asked about."),
        ),
    )

    assert classifier.requests == []
    assert answer.decision == AskUser("Force-pushes to main are always asked about.")


@pytest.mark.parametrize(
    ("can_remember", "expected"),
    [
        (False, AskUser("Force-pushes to main are always asked about.")),
        (True, Allow("Approved earlier this session")),
    ],
    ids=["non-memorable", "memorable"],
)
def test_a_session_grant_covers_only_a_memorable_git_hold(
    can_remember: bool, expected: Allow | AskUser
) -> None:
    from vibe.app_server.approvals.policy import GitHold

    policy, classifier = _policy_with_classifier([])

    answer = _decide(
        policy,
        _call("git push --force-with-lease origin feat:feat"),
        RuleOutcome(
            allowed_by="session_grant",
            shell_write_paths=(),
            unplaced_shell_writes=(),
            writable_roots=(),
            project_roots=(),
            git_hold=GitHold(
                "Force-pushes to main are always asked about.",
                can_remember=can_remember,
            ),
        ),
    )

    assert classifier.requests == []
    assert answer.decision == expected


def test_a_classified_git_hold_asks_even_when_judged_safe() -> None:
    from vibe.app_server.approvals.policy import GitHold

    policy, classifier = _policy_with_classifier([_SAFE])

    answer = _decide(
        policy,
        _call("git push --force origin main"),
        RuleOutcome(
            allowed_by=None,
            shell_write_paths=(),
            unplaced_shell_writes=(),
            writable_roots=(),
            project_roots=(),
            git_hold=GitHold("Force-pushes to main are always asked about."),
        ),
    )

    assert len(classifier.requests) == 1
    assert answer.decision == AskUser("Force-pushes to main are always asked about.")


def test_ungranted_browser_tool_always_asks_user_in_smart_approve() -> None:
    """Browser tools share logged-in sessions and hide page origins/refs from
    the classifier, so Smart Approve escalates ungranted browser calls to the
    user once per domain while still auto-allowing once granted.
    """
    from vibe.app_server.smart_approve._policy import BROWSER_APPROVAL_REASON

    policy, classifier = _policy_with_classifier([_SAFE])
    browser_call = GatedCall(
        session_id="session-1",
        root_session_id="session-1",
        turn_id="turn-1",
        tool_call_id="call-browser-1",
        tool_name="browser.wait_for",
        tool_id="browser.wait_for",
        arguments={"condition": "load"},
        can_ask_user=True,
    )

    ungranted = _decide(policy, browser_call, _rules(allowed_by=None))
    assert ungranted.decision == AskUser(BROWSER_APPROVAL_REASON)
    assert classifier.requests == []

    granted = _decide(policy, browser_call, _rules(allowed_by="session_grant"))
    assert granted.decision == Allow("Approved earlier this session")
    assert classifier.requests == []


def test_resolved_path_guards_protected_symlink_write_and_reaches_classifier() -> None:
    call = _call(
        tool="file_system.write_file",
        args={"path": "/outside/alias.txt", "content": "x"},
        resolved_path="/outside/.zshrc",
    )
    classifier, telemetry = _Classifier([_SAFE]), _Telemetry()
    policy = SmartApprovePolicy(classifier, telemetry, SmartApproveSessions())
    rule_policy, rule_classifier = _policy_with_classifier([_SAFE])
    for answer in (
        _decide(policy, call),
        _decide(_policy([_RISKY])[0], call),
        _decide(rule_policy, call, _rules(allowed_by="rules")),
    ):
        assert isinstance(answer.decision, AskUser)
        assert "decides what runs later" in answer.decision.reason
    assert [request.resolved_path for request in classifier.requests] == [
        "/outside/.zshrc"
    ]
    assert rule_classifier.requests == []
    asyncio.run(policy.settle(call, Settlement("denied", "user", None)))
    event = telemetry.events[-1]
    assert event["outcome"] == "escalated_denied"
    assert event["escalated"] is True
