"""What a session supports, as each runtime reports it."""

from __future__ import annotations

from vibe.app_server._session_capabilities import (
    LOCAL_SESSION_CAPABILITIES,
    TARGET_SESSION_CAPABILITIES,
    SessionCapabilities,
    capability_wire_name,
    session_capabilities,
)


def test_a_local_session_supports_everything() -> None:
    assert all(LOCAL_SESSION_CAPABILITIES.model_dump(by_alias=False).values())


def test_each_runtime_reports_its_own_values() -> None:
    assert session_capabilities("local") == LOCAL_SESSION_CAPABILITIES
    assert session_capabilities("target") == TARGET_SESSION_CAPABILITIES


def test_a_flag_a_server_does_not_send_reads_as_unsupported() -> None:
    parsed = SessionCapabilities.model_validate({"supportsGoals": True}, by_alias=True)

    assert parsed.supports_goals is True
    assert [
        name for name, value in parsed.model_dump(by_alias=False).items() if value
    ] == ["supports_goals"]


def test_the_wire_names_follow_the_hosts_supports_flags() -> None:
    wire = SessionCapabilities().model_dump(by_alias=True)

    assert "supportsQueuedMessageSteering" in wire
    assert "supportsChangingModelsInSession" in wire
    assert "supportsPullRequestAutoFix" in wire
    assert all(name.startswith("supports") for name in wire)


def test_a_flag_is_named_on_the_wire_like_desktops_host_flag() -> None:
    assert (
        capability_wire_name("supports_changing_agent_in_session")
        == "supportsChangingAgentInSession"
    )
