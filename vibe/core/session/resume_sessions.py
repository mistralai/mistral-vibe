from __future__ import annotations

from dataclasses import dataclass

from vibe.core.config import VibeConfigSchema
from vibe.core.session.session_loader import SessionLoader
from vibe.utils.session_id import shorten_session_id


def short_session_id(session_id: str) -> str:
    return shorten_session_id(session_id)


@dataclass(frozen=True)
class ResumeSessionInfo:
    session_id: str
    cwd: str
    title: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    bumped_at: str | None = None
    pinned_at: str | None = None
    archived_at: str | None = None
    updated_at: str = ""
    parent_session_id: str | None = None

    @property
    def option_id(self) -> str:
        return self.session_id


def list_local_resume_sessions(
    config: VibeConfigSchema, cwd: str | None
) -> list[ResumeSessionInfo]:
    return [
        ResumeSessionInfo(
            session_id=session["session_id"],
            cwd=session["cwd"],
            parent_session_id=session["parent_session_id"],
            title=session.get("title"),
            start_time=session.get("start_time"),
            end_time=session.get("end_time"),
            bumped_at=session.get("bumped_at"),
            pinned_at=session.get("pinned_at"),
            archived_at=session.get("archived_at"),
            updated_at=session["updated_at"],
        )
        for session in SessionLoader.list_sessions(config.session_logging, cwd=cwd)
    ]


def session_latest_messages(
    sessions: list[ResumeSessionInfo], config: VibeConfigSchema
) -> dict[str, str]:
    messages: dict[str, str] = {}
    for session in sessions:
        messages[session.option_id] = (
            session.title
            or SessionLoader.get_first_user_message(
                session.session_id, config.session_logging
            )
        )
    return messages
