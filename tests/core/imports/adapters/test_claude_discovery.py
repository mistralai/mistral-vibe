from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from uuid import UUID

import pytest

from vibe.core.imports.adapters.claude_project import (
    ClaudeProject,
    ClaudeProjectSource,
    ProjectDirectoryStatus,
)
from vibe.core.imports.adapters.claude_session import (
    ClaudeSessionSource,
    ClaudeSessionSummary,
)


def test_claude_project_fast_discovery_reports_every_configuration_project(
    tmp_path: Path,
) -> None:
    existing_project_path = tmp_path / "existing-project"
    existing_project_path.mkdir()
    missing_project_path = tmp_path / "missing-project"
    config_path = tmp_path / ".claude.json"
    config_path.write_text(
        json.dumps({
            "projects": {
                str(missing_project_path): {"hasTrustDialogAccepted": True},
                str(existing_project_path): {"hasTrustDialogAccepted": True},
            }
        }),
        encoding="utf-8",
    )

    projects = ClaudeProjectSource(config_path).discover()

    assert projects == [
        ClaudeProject(
            name="existing-project",
            cwd=existing_project_path,
            directory_status=ProjectDirectoryStatus.DIRECTORY_EXISTS,
        ),
        ClaudeProject(
            name="missing-project",
            cwd=missing_project_path,
            directory_status=ProjectDirectoryStatus.NO_DIRECTORY,
        ),
    ]


def test_claude_session_discovery_lists_transcripts_holding_a_conversation(
    tmp_path: Path,
) -> None:
    projects_path = tmp_path / "projects"
    transcript_directory = projects_path / "encoded-project"
    transcript_directory.mkdir(parents=True)
    project_path = tmp_path / "project"
    session_id = UUID("11111111-1111-1111-1111-111111111111")
    session_path = transcript_directory / f"{session_id}.jsonl"
    conversation_row = json.dumps({
        "type": "user",
        "cwd": str(project_path),
        "message": {"role": "user", "content": "inspect"},
    })
    session_path.write_text(
        f'not JSON\n{{"type": "summary", "cwd": "/elsewhere"}}\n{conversation_row}\n',
        encoding="utf-8",
    )
    (transcript_directory / "22222222-2222-2222-2222-222222222222.jsonl").write_text(
        '{"type": "summary", "summary": "no conversation"}\n', encoding="utf-8"
    )
    (transcript_directory / "not-a-session.jsonl").write_text(
        conversation_row + "\n", encoding="utf-8"
    )

    sessions = ClaudeSessionSource(projects_path).discover()

    assert sessions == [
        ClaudeSessionSummary(id=session_id, path=session_path, cwd=project_path)
    ]


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX permissions that bind the user",
)
def test_claude_session_discovery_skips_a_transcript_it_cannot_open(
    tmp_path: Path,
) -> None:
    transcript_directory = tmp_path / "projects" / "encoded-project"
    transcript_directory.mkdir(parents=True)
    transcript = transcript_directory / "11111111-1111-1111-1111-111111111111.jsonl"
    transcript.write_text(
        json.dumps({
            "type": "user",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": "inspect"},
        })
        + "\n",
        encoding="utf-8",
    )
    transcript.chmod(0)

    sessions = ClaudeSessionSource(tmp_path / "projects").discover()

    assert sessions == []
