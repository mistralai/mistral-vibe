"""What a session supports, as the app server tells its clients.

Clients gate their commands and keys on these flags instead of deciding from
the session's kind. The ``supports*`` names follow the ones Desktop's session
hosts use (``CodeSessionHostSchema``) wherever they mean the same thing. A flag
the server does not send reads as ``False``, as it does there.
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic.alias_generators import to_camel

from vibe.app_server._model import ProtocolModel

type SessionRuntimeType = Literal["local", "target"]


class SessionCapabilities(ProtocolModel):
    supports_worktrees: bool = False
    supports_host_skills: bool = False
    supports_host_plugins: bool = False
    supports_user_hooks: bool = False
    supports_local_mcp_servers: bool = False
    supports_queued_message_steering: bool = False
    supports_queued_message_editing: bool = False
    # The model and the thinking level, as Desktop's flag covers both.
    supports_changing_models_in_session: bool = False
    supports_changing_approval_policy_in_session: bool = False
    # Choosing Smart Approve among the policies the session can change to.
    supports_smart_approve: bool = False
    supports_changing_agent_in_session: bool = False
    supports_session_fork: bool = False
    supports_session_rewind: bool = False
    # Rewinding into a new session that leaves this one whole.
    supports_session_rewind_fork: bool = False
    supports_session_summarize: bool = False
    supports_session_compact: bool = False
    # Starting a new conversation in the same session (`/clear`).
    supports_session_clear: bool = False
    # Moving a session to another folder (`/cd`).
    supports_session_relocate: bool = False
    supports_turn_retry: bool = False
    supports_goals: bool = False
    supports_scheduled_loops: bool = False
    supports_background_processes: bool = False
    supports_stopping_subagents: bool = False
    # Attachments sent as inline data. A target session refuses an image named
    # by a path, which only Desktop sends.
    supports_file_upload: bool = False
    # Desktop's name; the CLI also reads it for `/pr`, and it does not follow the experimental auto-fix setting.
    supports_pull_request_auto_fix: bool = False
    # The session runs in a folder on this machine: its cwd, trust gate, `@` file index and file previews.
    supports_local_folder: bool = False
    # Manual `!` shell commands.
    supports_shell_commands: bool = False
    # A prompt typed while a turn runs waits in a queue.
    supports_prompt_queue: bool = False


LOCAL_SESSION_CAPABILITIES: Final = SessionCapabilities(
    **dict.fromkeys(SessionCapabilities.model_fields, True)
)

# The target runtime has caught up with the local one on every flag; a host that
# supports less (the cloud host) builds its own block.
TARGET_SESSION_CAPABILITIES: Final = LOCAL_SESSION_CAPABILITIES


def session_capabilities(runtime_type: SessionRuntimeType) -> SessionCapabilities:
    return (
        TARGET_SESSION_CAPABILITIES
        if runtime_type == "target"
        else LOCAL_SESSION_CAPABILITIES
    )


def capability_wire_name(capability: str) -> str:
    return to_camel(capability)
