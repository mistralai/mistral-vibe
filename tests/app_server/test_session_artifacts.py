"""Tests for the session artifact service (vibe.app_server._session_artifacts)."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import dataclasses
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Literal, NoReturn, cast
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID

import pytest

from tests.app_server._runtime_hosts import LOCAL_RUNTIME
from tests.conftest import build_test_vibe_config
from tests.stubs.app_server import FakeSessionBackendServices
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from tests.stubs.process_services import fake_process_services
from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._listed_rows import ListedRows
from vibe.app_server._mcp_auth import MCPAuthenticationService
from vibe.app_server._plugin_mcp import PluginMCPCatalog
from vibe.app_server._pr_attach import AttachPullRequestArgs, DetachPullRequestArgs
from vibe.app_server._pr_auto_fix import PullRequestToolError
from vibe.app_server._session_artifacts import (
    ArtifactRequestHandler,
    PullRequestAttachError,
    SessionArtifactService,
    to_public_artifact,
)
from vibe.app_server._session_backend_port import (
    ResolvedMCPCatalog,
    SessionBackendError,
)
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server._session_lease_poll import SharedSessionLeases
from vibe.app_server._skill_watch import SharedSkillWatch
from vibe.app_server.events import (
    ArtifactCreated,
    ArtifactUpdated,
    ClientProjection,
    _parse_event_params,
)
from vibe.app_server.models import IdleSessionStatus, PublicSession, PublicSessionState
from vibe.app_server.protocol import (
    ArtifactCreatedParams,
    ArtifactDismissedParams,
    ArtifactsListParams,
    ArtifactsListResponse,
    ArtifactsMarkViewedParams,
    ArtifactsRunActionParams,
    ArtifactsSyncParams,
    ArtifactUpdatedParams,
    DismissArtifactAction,
    EmptyResponse,
    Notification,
    ProtocolErrorCode,
    PublicGitHubPullRequestDetails,
    PublicGitLabMergeRequestDetails,
    SetAutoMergeArtifactAction,
    SubscriptionsSetParams,
    SubscriptionsUpdatedParams,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.experiments.active import ExperimentSurface
from vibe.core.git.forge_sync import GitHubPullRequestRef
from vibe.core.git.remote import names_github_repository
from vibe.core.session.artifact_detector import (
    CheckedOutPullRequest,
    DetectedPullRequest,
)
from vibe.core.session.artifacts import (
    ChecksSummary,
    GitHubPullRequestArtifact,
    GitHubPullRequestDetails,
    GitLabMergeRequestArtifact,
    SessionArtifact,
)
from vibe.core.session.session_loader import SessionLoader
from vibe.core.skills.registry import SharedSkillCatalog
from vibe.core.telemetry.send import TelemetryClient
from vibe.core.telemetry.session import SessionTelemetry
from vibe.core.telemetry.types import LaunchContext
from vibe.core.tools.mcp.registry import MCPRegistry
from vibe.core.tools.permissions import PermissionStore
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.core.types import SessionMetadata

SESSION_ID = "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5b"
DESKTOP_LAUNCH = LaunchContext(
    agent_entrypoint="desktop",
    agent_version="0",
    client_name="vibe_desktop",
    client_version="0",
)

GH_COMMAND = "gh pr create --title 'Fix login' --body 'details'"
GH_STDOUT = "https://github.com/mistralai/vibe/pull/123\n"
GLAB_COMMAND = "glab mr create -t 'Add feature'"
GLAB_STDOUT = "https://gitlab.com/team/project/-/merge_requests/7\n"


def _write_metadata(
    session_dir: Path, *, artifacts: list | None = None, session_id: str = SESSION_ID
) -> SessionMetadata:
    metadata = SessionMetadata(
        session_id=session_id,
        start_time="2026-10-13T10:00:00+00:00",
        end_time=None,
        git_commit=None,
        git_branch=None,
        environment={},
        username="tester",
        artifacts=artifacts or [],
    )
    (session_dir / "meta.json").write_text(
        json.dumps(metadata.model_dump(mode="json"), indent=2), encoding="utf-8"
    )
    return metadata


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    session_dir = tmp_path / "sessions" / SESSION_ID
    session_dir.mkdir(parents=True)
    _write_metadata(session_dir)
    return session_dir


@pytest.fixture
def service(session_dir: Path) -> SessionArtifactService:
    return SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)


class _GitHub:
    """GitHub as the pull request cache reads it: every PR answers
    ``snapshot``, or fails when it is ``None`` (as when the CLI is missing).

    Every check answers a new fingerprint, so each read is a full read.
    """

    def __init__(self) -> None:
        from vibe.core.git.forge_sync import PullRequestSnapshot

        self.snapshot: PullRequestSnapshot | None = None
        self.reads = 0
        self._fingerprints = iter(range(1_000_000))

    def checks(self, gh_path, host, refs, subscribed=frozenset()):
        from vibe.core.git.forge_sync import PullRequestFingerprint

        return {
            ref: PullRequestFingerprint(f"fingerprint-{next(self._fingerprints)}")
            for ref in refs
        }, None

    def full(self, gh_path, host, refs, checked_at, subscribed=frozenset()):
        from vibe.core.git.forge_sync import ForgeSyncError

        self.reads += len(refs)
        snapshot = self.snapshot
        return {
            ref: ForgeSyncError("stubbed: no provider read")
            if snapshot is None
            else snapshot
            for ref in refs
        }, None


@pytest.fixture(autouse=True)
def github(monkeypatch: pytest.MonkeyPatch) -> _GitHub:
    """Keep real provider reads out of the tests: every new artifact is read
    from its provider, and the default answer is a failed read (the artifact
    stands with its partial data). Tests that need a status set
    ``github.snapshot``.
    """
    from vibe.app_server import _pull_request_cache as cache_module

    fake = _GitHub()
    monkeypatch.setattr(cache_module, "read_github_checks", fake.checks)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fake.full)
    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    return fake


class TestCreatesArtifact:
    @pytest.mark.asyncio
    async def test_the_title_comes_from_the_provider(
        self, service: SessionArtifactService, github: _GitHub
    ):
        # The command passes the title through a heredoc: only the provider
        # knows it.
        github.snapshot = _snapshot(title="feat: heredoc title")
        command = "gh pr create --title \"$(cat <<'EOF'\nfeat: heredoc title\nEOF\n)\""
        [artifact] = await service.on_shell_effect(command, GH_STDOUT, "", "completed")
        assert to_public_artifact(artifact).display_title == "feat: heredoc title"

    @pytest.mark.asyncio
    async def test_github_pr(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        assert isinstance(artifact, GitHubPullRequestArtifact)
        assert artifact.provider == "github"
        assert artifact.session_id == SESSION_ID
        assert artifact.external_key == "github.com/mistralai/vibe/pull/123"
        assert artifact.external_url == "https://github.com/mistralai/vibe/pull/123"
        # The provider read fails in these tests: no title until it succeeds.
        assert artifact.display_title is None
        assert artifact.viewed_at is None
        assert artifact.details is not None
        assert artifact.details.repo_host == "github.com"
        assert artifact.details.repo_owner == "mistralai"
        assert artifact.details.repo_name == "vibe"
        assert artifact.details.pull_request_number == 123
        assert artifact.details.state == "open"

    @pytest.mark.asyncio
    async def test_loop_creating_two_prs_records_both(
        self, service: SessionArtifactService
    ):
        artifacts = await service.on_shell_effect(
            "for b in a b; do gh pr create --head $b; done",
            "https://github.com/mistralai/vibe/pull/1\n"
            "https://github.com/mistralai/vibe/pull/2\n",
            "",
            "completed",
        )
        assert [a.external_key for a in artifacts] == [
            "github.com/mistralai/vibe/pull/1",
            "github.com/mistralai/vibe/pull/2",
        ]
        assert len(service.list_artifacts()) == 2

    @pytest.mark.asyncio
    async def test_listed_prs_before_a_creation_are_not_recorded(
        self, service: SessionArtifactService
    ):
        artifacts = await service.on_shell_effect(
            "gh pr list --json url --jq '.[].url' && gh pr create --fill",
            "https://github.com/mistralai/vibe/pull/1\n"
            "https://github.com/mistralai/vibe/pull/2\n"
            "https://github.com/mistralai/vibe/pull/3\n",
            "",
            "completed",
        )
        assert [a.external_key for a in artifacts] == [
            "github.com/mistralai/vibe/pull/3"
        ]

    @pytest.mark.asyncio
    async def test_github_pr_draft(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            "gh pr create --draft", GH_STDOUT, "", "completed"
        )
        assert artifact.details is not None
        assert artifact.details.state == "draft"

    @pytest.mark.asyncio
    async def test_github_enterprise_host(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND,
            "https://github.mycompany.com/org/repo/pull/9\n",
            "",
            "completed",
        )
        assert artifact.external_key == "github.mycompany.com/org/repo/pull/9"
        assert artifact.details is not None
        assert artifact.details.repo_host == "github.mycompany.com"

    @pytest.mark.asyncio
    async def test_gitlab_mr_with_repo_id(
        self, service: SessionArtifactService, monkeypatch
    ):
        """repo_id resolved via glab api → external key uses the numeric id."""
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=4242),
        )
        [artifact] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        assert isinstance(artifact, GitLabMergeRequestArtifact)
        assert artifact.provider == "gitlab"
        assert artifact.external_key == "gitlab.com/4242/merge_requests/7"
        assert artifact.display_title is None
        assert artifact.details is not None
        assert artifact.details.repo_host == "gitlab.com"
        assert artifact.details.repo_id == 4242
        assert artifact.details.project_path == "team/project"
        assert artifact.details.merge_request_iid == 7
        assert artifact.details.state == "open"

    @pytest.mark.asyncio
    async def test_gitlab_mr_repo_id_fallback(
        self, service: SessionArtifactService, monkeypatch
    ):
        """glab unavailable → external key falls back to project_path."""
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=None),
        )
        [artifact] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        assert isinstance(artifact, GitLabMergeRequestArtifact)
        assert artifact.external_key == "gitlab.com/team/project/-/merge_requests/7"
        assert artifact.details is not None
        assert artifact.details.repo_id is None

    @pytest.mark.asyncio
    async def test_gitlab_dash_d_is_description_not_draft(
        self, service: SessionArtifactService, monkeypatch
    ):
        """glab -d means --description; the MR is not a draft."""
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=None),
        )
        [artifact] = await service.on_shell_effect(
            'glab mr create -d "my description"', GLAB_STDOUT, "", "completed"
        )
        assert artifact.details is not None
        assert artifact.details.state == "open"

    @pytest.mark.asyncio
    async def test_github_enterprise_uppercase_host_lowercased(
        self, service: SessionArtifactService
    ):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, "https://GitHub.COM/Org/Repo/pull/5\n", "", "completed"
        )
        assert artifact.external_key == "github.com/org/repo/pull/5"

    @pytest.mark.asyncio
    async def test_artifact_id_is_uuid(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        assert UUID(artifact.id).version == 5

    @pytest.mark.asyncio
    async def test_two_services_give_the_same_pr_the_same_id(self, session_dir: Path):
        first = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)
        second = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)

        [a] = await first.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        [b] = await second.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert a.id == b.id

    @pytest.mark.asyncio
    async def test_another_session_gets_another_id(self, tmp_path: Path):
        ids = []
        for session_id in (SESSION_ID, "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5c"):
            session_dir = tmp_path / session_id
            session_dir.mkdir()
            service = SessionArtifactService(
                session_id=session_id, session_dir=session_dir
            )
            [artifact] = await service.on_shell_effect(
                GH_COMMAND, GH_STDOUT, "", "completed"
            )
            ids.append(artifact.id)

        assert ids[0] != ids[1]

    @pytest.mark.asyncio
    async def test_url_in_stderr(self, service: SessionArtifactService):
        """gh prints the URL on stderr in some flows."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND,
            "",
            "remote: View the PR at https://github.com/org/repo/pull/3\n",
            "completed",
        )
        assert artifact.external_key == "github.com/org/repo/pull/3"

    @pytest.mark.asyncio
    async def test_no_title_in_command(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            "gh pr create --fill", GH_STDOUT, "", "completed"
        )
        assert artifact.display_title is None


class TestIgnoresNonArtifacts:
    @pytest.mark.asyncio
    async def test_non_pr_command(self, service: SessionArtifactService):
        assert (
            await service.on_shell_effect(
                "git push origin main", GH_STDOUT, "", "completed"
            )
            == []
        )

    @pytest.mark.asyncio
    async def test_pr_list_command(self, service: SessionArtifactService):
        assert (
            await service.on_shell_effect("gh pr list", GH_STDOUT, "", "completed")
            == []
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["running", "pending", "cancelled", "skipped"])
    async def test_non_terminal_status(
        self, service: SessionArtifactService, status: str
    ):
        assert await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", status) == []

    @pytest.mark.asyncio
    async def test_failed_status_still_detected(self, service: SessionArtifactService):
        """A non-zero exit can still carry the URL (e.g. wrapper post-hook failed)."""
        [artifact] = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "failed")

    @pytest.mark.asyncio
    async def test_no_url_in_output(self, service: SessionArtifactService):
        assert (
            await service.on_shell_effect(
                GH_COMMAND, "Creating pull request...", "", "completed"
            )
            == []
        )

    @pytest.mark.asyncio
    async def test_empty_command(self, service: SessionArtifactService):
        assert await service.on_shell_effect("", GH_STDOUT, "", "completed") == []


class TestDedup:
    @pytest.mark.asyncio
    async def test_duplicate_pr_not_recreated(self, service: SessionArtifactService):
        [first] = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        second = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        assert second == []
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_pr_stored_under_another_key_form_not_recreated(
        self, service: SessionArtifactService
    ):
        [first] = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        legacy = first.model_copy(
            update={"external_key": "github.com/MistralAI/vibe/pull/123"}
        )
        service._artifacts = {legacy.external_key: legacy}

        second = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert second == []
        assert [a.id for a in service.list_artifacts()] == [first.id]

    @pytest.mark.asyncio
    async def test_same_pr_different_title_not_recreated(
        self, service: SessionArtifactService
    ):
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        second = await service.on_shell_effect(
            "gh pr create --title 'Other'", GH_STDOUT, "", "completed"
        )
        assert second == []

    @pytest.mark.asyncio
    async def test_two_different_prs_both_recorded(
        self, service: SessionArtifactService
    ):
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        [_] = await service.on_shell_effect(
            GH_COMMAND, "https://github.com/mistralai/vibe/pull/124\n", "", "completed"
        )
        assert len(service.list_artifacts()) == 2

    @pytest.mark.asyncio
    async def test_gitlab_path_then_repo_id_key_is_same_mr(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        """A later glab api success must not store the same MR twice."""
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(side_effect=[None, 4242]),
        )
        [first] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        second = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        assert first.external_key == "gitlab.com/team/project/-/merge_requests/7"
        assert second == []
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_gitlab_repo_id_then_path_key_is_same_mr(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        """A later unresolved glab api must not store the same MR twice."""
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(side_effect=[4242, None]),
        )
        [first] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        second = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        assert first.external_key == "gitlab.com/4242/merge_requests/7"
        assert second == []
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_enriched_new_artifact_is_not_its_own_duplicate(
        self, service: SessionArtifactService, github: _GitHub
    ):
        """Enrich-from-birth must not defeat the dedup check.

        The birth enrichment applies the provider snapshot before the dedup
        check runs; applying it used to insert the artifact as a side
        effect, so the check found the artifact itself and skipped the
        recording — no persist, no created notification.
        """
        github.snapshot = _snapshot()
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        # The enrichment fetch succeeded, so the snapshot really applies.
        details = to_public_artifact(artifact).details
        assert details is not None
        assert details.source_branch == "fix/login"
        assert len(service.list_artifacts()) == 1
        # A genuine duplicate is still deduplicated.
        second = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        assert second == []
        assert len(service.list_artifacts()) == 1


class TestLoadAndList:
    @pytest.mark.asyncio
    async def test_load_from_metadata(self, session_dir: Path):
        [existing] = await SessionArtifactService(
            session_id=SESSION_ID, session_dir=session_dir
        ).on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        # Simulate a resume: fresh service seeded from the persisted metadata.
        metadata = SessionLoader.load_metadata(session_dir)
        resumed = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)
        resumed.load(metadata)

        artifacts = resumed.list_artifacts()
        assert len(artifacts) == 1
        assert artifacts[0].external_key == existing.external_key
        assert artifacts[0].id == existing.id

    @pytest.mark.asyncio
    async def test_loaded_artifact_dedupes_new_detection(self, session_dir: Path):
        """A resumed session must not re-create an artifact it already recorded."""
        first = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)
        await first.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        resumed = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)
        resumed.load(SessionLoader.load_metadata(session_dir))

        assert (
            await resumed.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed") == []
        )
        assert len(resumed.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_list_artifacts_sorted_by_discovered_at(
        self, service: SessionArtifactService
    ):
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        await service.on_shell_effect(
            GH_COMMAND, "https://github.com/mistralai/vibe/pull/124\n", "", "completed"
        )
        artifacts = service.list_artifacts()
        assert len(artifacts) == 2
        assert artifacts[0].discovered_at <= artifacts[1].discovered_at


class TestPersistence:
    @pytest.mark.asyncio
    async def test_persistence_roundtrip(
        self, service: SessionArtifactService, session_dir: Path
    ):
        """Artifacts land in meta.json and re-parse through SessionMetadata."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )

        metadata = SessionLoader.load_metadata(session_dir)
        assert len(metadata.artifacts) == 1
        restored = metadata.artifacts[0]
        assert isinstance(restored, GitHubPullRequestArtifact)
        assert restored.id == artifact.id
        assert restored.external_key == "github.com/mistralai/vibe/pull/123"
        assert restored.details is not None
        assert restored.details.pull_request_number == 123

    @pytest.mark.asyncio
    async def test_persistence_preserves_other_metadata_fields(
        self, service: SessionArtifactService, session_dir: Path
    ):
        """Read-modify-write must not clobber unrelated meta.json fields."""
        metadata_path = session_dir / "meta.json"
        raw = json.loads(metadata_path.read_text(encoding="utf-8"))
        raw["title"] = "My session"
        metadata_path.write_text(json.dumps(raw), encoding="utf-8")

        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        after = json.loads(metadata_path.read_text(encoding="utf-8"))
        assert after["title"] == "My session"
        assert after["session_id"] == SESSION_ID
        assert len(after["artifacts"]) == 1

    @pytest.mark.asyncio
    async def test_corrupted_meta_json_does_not_raise(self, session_dir: Path):
        """B9: a corrupted meta.json must not break artifact creation."""
        (session_dir / "meta.json").write_text("not json {{{", encoding="utf-8")
        service = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)

        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        # In-memory copy survives even though persistence failed.
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_missing_meta_json_skips_persist(self, tmp_path: Path):
        """Session not yet persisted → artifact kept in memory, no raise."""
        empty_dir = tmp_path / "empty-session"
        empty_dir.mkdir()
        service = SessionArtifactService(session_id=SESSION_ID, session_dir=empty_dir)

        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_persist_serializes_on_shared_lock(
        self, session_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """With the adapter's metadata lock shared, the read-modify-write of
        meta.json runs under it — serialized against the adapter's whole-file
        metadata writes (no lost updates in either direction).
        """
        import asyncio

        from vibe.app_server._session_data_store import SessionDataStore

        lock = asyncio.Lock()
        lock_held: list[bool] = []
        real_patch = SessionDataStore.patch_metadata_fields

        async def spy_patch(store: SessionDataStore, fields: Any) -> bool:
            lock_held.append(lock.locked())
            return await real_patch(store, fields)

        monkeypatch.setattr(SessionDataStore, "patch_metadata_fields", spy_patch)
        service = SessionArtifactService(
            session_id=SESSION_ID, session_dir=session_dir, metadata_lock=lock
        )

        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert lock_held == [True]
        metadata = SessionLoader.load_metadata(session_dir)
        assert len(metadata.artifacts) == 1

    @pytest.mark.asyncio
    async def test_persisted_shape_matches_contract(
        self, service: SessionArtifactService, session_dir: Path
    ):
        """The persisted JSON carries the Code Web contract field names."""
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        raw = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        (entry,) = raw["artifacts"]
        assert entry["kind"] == "pull_request"
        assert entry["provider"] == "github"
        assert entry["session_id"] == SESSION_ID
        assert entry["external_key"] == "github.com/mistralai/vibe/pull/123"
        assert entry["external_url"] == "https://github.com/mistralai/vibe/pull/123"
        assert entry["display_title"] is None
        assert entry["viewed_at"] is None
        details = entry["details"]
        assert details["kind"] == "pull_request"
        assert details["schema_version"] == 1
        assert details["repo_host"] == "github.com"
        assert details["repo_owner"] == "mistralai"
        assert details["repo_name"] == "vibe"
        assert details["pull_request_number"] == 123
        assert details["state"] == "open"


def _require_session(session_id: str) -> None:
    if session_id != SESSION_ID:
        raise SessionBackendError(
            ProtocolErrorCode.NOT_FOUND, f"Session not found: {session_id}"
        )


class TestToPublicArtifact:
    @pytest.mark.asyncio
    async def test_github(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        public = to_public_artifact(artifact)
        assert public.id == artifact.id
        assert public.session_id == SESSION_ID
        assert public.kind == "pull_request"
        assert public.provider == "github"
        assert public.external_key == "github.com/mistralai/vibe/pull/123"
        assert public.external_url == "https://github.com/mistralai/vibe/pull/123"
        assert public.display_title is None
        assert public.viewed_at is None
        assert isinstance(public.details, PublicGitHubPullRequestDetails)
        assert public.details.repo_host == "github.com"
        assert public.details.repo_owner == "mistralai"
        assert public.details.repo_name == "vibe"
        assert public.details.pull_request_number == 123
        assert public.details.state == "open"

    @pytest.mark.asyncio
    async def test_gitlab(self, service: SessionArtifactService, monkeypatch):
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=4242),
        )
        [artifact] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        public = to_public_artifact(artifact)
        assert public.provider == "gitlab"
        assert isinstance(public.details, PublicGitLabMergeRequestDetails)
        assert public.details.repo_id == 4242
        assert public.details.project_path == "team/project"
        assert public.details.merge_request_iid == 7

    @pytest.mark.asyncio
    async def test_wire_dump_is_camel_case(self, service: SessionArtifactService):
        """The serialized wire form uses the Code Web contract's camelCase keys."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        wire = to_public_artifact(artifact).model_dump(mode="json", by_alias=True)
        assert wire["sessionId"] == SESSION_ID
        assert wire["externalKey"] == "github.com/mistralai/vibe/pull/123"
        assert wire["externalUrl"] == "https://github.com/mistralai/vibe/pull/123"
        assert wire["displayTitle"] is None
        assert wire["discoveredAt"] == artifact.discovered_at
        assert wire["viewedAt"] is None
        details = wire["details"]
        assert details["schemaVersion"] == 1
        assert details["repoHost"] == "github.com"
        assert details["repoOwner"] == "mistralai"
        assert details["repoName"] == "vibe"
        assert details["pullRequestNumber"] == 123

    @pytest.mark.asyncio
    async def test_raw_status_fields_reach_the_wire(
        self, service: SessionArtifactService, github: _GitHub
    ):
        """The raw provider-neutral statuses ride the wire projection."""
        github.snapshot = _snapshot(
            state="open",
            is_in_merge_queue=True,
            checks=ChecksSummary(state="fail"),
            review_decision="APPROVED",
            merge_status="blocked",
            optional_checks_state="pass",
        )
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )

        wire = to_public_artifact(artifact).model_dump(mode="json", by_alias=True)
        assert wire["details"]["state"] == "open"
        assert wire["details"]["isInMergeQueue"] is True
        assert wire["details"]["prStatus"] == "action_needed"
        assert wire["details"]["prStatusReason"] == "checks_failing"
        assert wire["details"]["checksStatus"] == "failing"
        assert wire["details"]["optionalChecksStatus"] == "passing"
        assert wire["details"]["reviewDecision"] == "approved"
        assert wire["details"]["mergeStatus"] == "blocked"
        assert wire["details"]["providerUpdatedAt"] is not None
        # The status is a read of the provider, not session state.
        stored = json.loads((service._session_dir / "meta.json").read_text())
        assert stored["artifacts"][0]["details"]["checks_status"] is None
        assert stored["artifacts"][0]["details"]["is_in_merge_queue"] is False

    @pytest.mark.asyncio
    async def test_details_none(self, service: SessionArtifactService):
        """An artifact stored without details projects without details."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        stripped = artifact.model_copy(update={"details": None})
        assert to_public_artifact(stripped).details is None


class TestArtifactRequestHandler:
    @pytest.mark.asyncio
    async def test_list_with_service(self, service: SessionArtifactService):
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        handler = ArtifactRequestHandler(service, _require_session)
        result = await handler.dispatch("artifacts/list", {"sessionId": SESSION_ID})
        assert isinstance(result.response, ArtifactsListResponse)
        artifacts = result.response.artifacts
        assert len(artifacts) == 1
        assert artifacts[0].provider == "github"
        assert artifacts[0].external_key == "github.com/mistralai/vibe/pull/123"

    @pytest.mark.asyncio
    async def test_list_without_service_answers_empty(self):
        """Feature flag off → the namespace exists and answers empty."""
        handler = ArtifactRequestHandler(None, _require_session)
        result = await handler.dispatch("artifacts/list", {"sessionId": SESSION_ID})
        assert isinstance(result.response, ArtifactsListResponse)
        assert result.response.artifacts == []

    @pytest.mark.asyncio
    async def test_list_rejects_other_session(self, service: SessionArtifactService):
        handler = ArtifactRequestHandler(service, _require_session)
        with pytest.raises(SessionBackendError):
            await handler.dispatch("artifacts/list", {"sessionId": "another-session"})

    @pytest.mark.asyncio
    async def test_unknown_method(self, service: SessionArtifactService):
        handler = ArtifactRequestHandler(service, _require_session)
        with pytest.raises(RequestFailure):
            await handler.dispatch("artifacts/nope", {"sessionId": SESSION_ID})

    @pytest.mark.asyncio
    async def test_mark_viewed_marks_persists_and_emits(
        self, service: SessionArtifactService, session_dir: Path
    ):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        emitted: list[SessionArtifact] = []

        async def emit_updated(updated: SessionArtifact) -> None:
            emitted.append(updated)

        handler = ArtifactRequestHandler(
            service, _require_session, emit_updated=emit_updated
        )
        result = await handler.dispatch(
            "artifacts/markViewed",
            {"sessionId": SESSION_ID, "artifactIds": [artifact.id]},
        )
        assert isinstance(result.response, EmptyResponse)

        (updated,) = service.list_artifacts()
        assert updated.viewed_at is not None
        assert [a.id for a in emitted] == [artifact.id]
        assert emitted[0].viewed_at == updated.viewed_at

        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert on_disk["artifacts"][0]["viewed_at"] == updated.viewed_at

    @pytest.mark.asyncio
    async def test_mark_viewed_idempotent_keeps_original_viewed_at(
        self, service: SessionArtifactService
    ):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        emitted: list[SessionArtifact] = []

        async def emit_updated(updated: SessionArtifact) -> None:
            emitted.append(updated)

        handler = ArtifactRequestHandler(
            service, _require_session, emit_updated=emit_updated
        )
        params = {"sessionId": SESSION_ID, "artifactIds": [artifact.id]}
        await handler.dispatch("artifacts/markViewed", params)
        (first,) = service.list_artifacts()
        assert first.viewed_at is not None

        result = await handler.dispatch("artifacts/markViewed", params)
        assert isinstance(result.response, EmptyResponse)
        (second,) = service.list_artifacts()
        assert second.viewed_at == first.viewed_at
        assert len(emitted) == 1  # already viewed: no new update announced

    @pytest.mark.asyncio
    async def test_mark_viewed_ignores_unknown_ids(
        self, service: SessionArtifactService
    ):
        """Cloud parity: markViewedByIds runs with ignoreNotFound."""
        emitted: list[SessionArtifact] = []

        async def emit_updated(updated: SessionArtifact) -> None:
            emitted.append(updated)

        handler = ArtifactRequestHandler(
            service, _require_session, emit_updated=emit_updated
        )
        result = await handler.dispatch(
            "artifacts/markViewed",
            {"sessionId": SESSION_ID, "artifactIds": ["no-such-artifact"]},
        )
        assert isinstance(result.response, EmptyResponse)
        assert emitted == []

    @pytest.mark.asyncio
    async def test_mark_viewed_without_service_answers_empty(self):
        """Feature flag off → the write no-ops instead of failing."""
        handler = ArtifactRequestHandler(None, _require_session)
        result = await handler.dispatch(
            "artifacts/markViewed", {"sessionId": SESSION_ID, "artifactIds": ["any"]}
        )
        assert isinstance(result.response, EmptyResponse)

    @pytest.mark.asyncio
    async def test_mark_viewed_rejects_other_session(
        self, service: SessionArtifactService
    ):
        handler = ArtifactRequestHandler(service, _require_session)
        with pytest.raises(SessionBackendError):
            await handler.dispatch(
                "artifacts/markViewed",
                {"sessionId": "another-session", "artifactIds": ["any"]},
            )


def _projection() -> ClientProjection:
    return ClientProjection(
        PublicSessionState(
            event_id=0,
            session=PublicSession(
                id=SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
            history=[],
            turns=[],
            active_callbacks=[],
        )
    )


def _artifact_notification(method: str, artifact, sequence: int) -> Notification:
    params = ArtifactCreatedParams(
        event_id=sequence,
        session_id=SESSION_ID,
        emitted_at=1_760_000_000_000,
        artifact=artifact,
    )
    return Notification(
        method=method, params=params.model_dump(mode="json", by_alias=True)
    )


class TestArtifactEvents:
    @pytest.mark.asyncio
    async def test_parse_artifacts_created(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        notification = _artifact_notification(
            "artifacts/created", to_public_artifact(artifact), sequence=1
        )
        params = _parse_event_params(notification)
        assert isinstance(params, ArtifactCreatedParams)
        assert params.artifact.external_key == "github.com/mistralai/vibe/pull/123"

    @pytest.mark.asyncio
    async def test_projection_consume_created(self, service: SessionArtifactService):
        """The sequenced event stream reduces artifacts/created to ArtifactCreated."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        projection = _projection()
        event = projection.consume(
            _artifact_notification(
                "artifacts/created", to_public_artifact(artifact), sequence=1
            )
        )
        assert isinstance(event, ArtifactCreated)
        assert event.artifact.provider == "github"
        assert projection.last_event_id == 1

    @pytest.mark.asyncio
    async def test_projection_consume_updated(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        public = to_public_artifact(artifact).model_copy(
            update={"viewed_at": "2026-10-13T11:00:00+00:00"}
        )
        projection = _projection()
        event = projection.consume(
            _artifact_notification("artifacts/updated", public, 1)
        )
        assert isinstance(event, ArtifactUpdated)
        assert event.artifact.viewed_at == "2026-10-13T11:00:00+00:00"

    @pytest.mark.asyncio
    async def test_projection_enforces_sequence(self, service: SessionArtifactService):
        """Artifact notifications participate in the session event sequence."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        projection = _projection()
        # A gap (sequence 2 with nothing at 1) is a sequence error, and the
        # client resyncs — same as any other sequenced event.
        from vibe.app_server.events import EventSequenceError

        with pytest.raises(EventSequenceError):
            projection.consume(
                _artifact_notification(
                    "artifacts/created", to_public_artifact(artifact), sequence=2
                )
            )

    @pytest.mark.asyncio
    async def test_projection_surfaces_an_unnumbered_artifact(
        self, service: SessionArtifactService
    ):
        """One sent off the session's stream carries ID 0: it is surfaced
        without moving the sequence.
        """
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        projection = _projection()

        event = projection.consume(
            _artifact_notification(
                "artifacts/created", to_public_artifact(artifact), sequence=0
            )
        )

        assert isinstance(event, ArtifactCreated)
        assert projection.last_event_id == 0


# ---------------------------------------------------------------------------
# Harness adapter integration: shell-effect interception, drain, notification.
# ---------------------------------------------------------------------------


def _shell_effect_entry(
    effect_id: str,
    command: str,
    *,
    tool_name: str = "bash",
    status: str = "completed",
    stdout: str = "",
    stderr: str = "",
    output: object = None,
) -> dict[str, Any]:
    """A raw history effect carrying a shell command, as the Harness emits it."""
    if output is None:
        output = {
            "structured_content": {
                "stdout": stdout,
                "stderr": stderr,
                "output": stdout,
                "returncode": 0,
            }
        }
    return {
        "type": "effect",
        "id": effect_id,
        "detail": {
            "kind": "tool",
            "toolName": tool_name,
            "input": {"command": command},
        },
        "state": {"status": status, "output": output},
    }


def _state_with_entries(*entries: object) -> SimpleNamespace:
    """A session-state double exposing only what the collectors read."""
    return SimpleNamespace(
        history=SimpleNamespace(entries=list(entries)), background_processes=[]
    )


def _process(
    process_id: str,
    command: str,
    *,
    status: Literal[
        "running", "completed", "failed", "stopped", "orphaned"
    ] = "completed",
    exit_code: int | None = 0,
) -> Any:
    from mistralai_vibe_local_harness.session_protocol import PublicBackgroundProcess

    return PublicBackgroundProcess(
        process_id=process_id,
        command=command,
        status=status,
        exit_code=exit_code,
        created_at="2026-10-13T10:05:00Z",
    )


def _state_with_processes(*processes: Any) -> SimpleNamespace:
    return SimpleNamespace(
        history=SimpleNamespace(entries=[]), background_processes=list(processes)
    )


def _process_output(*pages: str | None) -> AsyncMock:
    from mistralai_vibe_local_harness.session_protocol import (
        BackgroundProcessOutputAvailable,
        BackgroundProcessOutputUnavailable,
    )

    results: list[Any] = []
    cursor = 0
    for index, page in enumerate(pages):
        if page is None:
            results.append(BackgroundProcessOutputUnavailable(process_id="p-1"))
            continue
        data = page.encode()
        results.append(
            BackgroundProcessOutputAvailable(
                process_id="p-1",
                output_base64=base64.b64encode(data).decode(),
                output_start_cursor=cursor,
                next_cursor=cursor + len(data),
                bytes_available=sum(len(p.encode()) for p in pages if p is not None),
                has_more=index < len(pages) - 1,
                truncated_before=False,
                is_final=index == len(pages) - 1,
            )
        )
        cursor += len(data)
    return AsyncMock(side_effect=results)


def _read_output_with(adapter: Any, read: AsyncMock) -> None:
    adapter._commands = SimpleNamespace(read_background_process_output=read)


def _pending_effect(
    effect_id: str,
    command: str,
    stdout: str = "",
    stderr: str = "",
    status: str = "completed",
) -> Any:
    from vibe.app_server._unified_harness_backend_adapter import _PendingShellEffect

    return _PendingShellEffect(
        effect_id=effect_id,
        command=command,
        stdout=stdout,
        stderr=stderr,
        status=status,
    )


def _github_artifact() -> GitHubPullRequestArtifact:
    return GitHubPullRequestArtifact(
        id="01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5c",
        session_id=SESSION_ID,
        external_key="github.com/mistralai/vibe/pull/123",
        external_url="https://github.com/mistralai/vibe/pull/123",
        display_title="Fix login",
        discovered_at="2026-10-13T10:05:00+00:00",
        details=GitHubPullRequestDetails(
            repo_host="github.com",
            repo_owner="mistralai",
            repo_name="vibe",
            pull_request_number=123,
            state="open",
            source_branch="",
            target_branch="",
            author="",
            provider_created_at=None,
            provider_updated_at=None,
            provider_closed_at=None,
            provider_merged_at=None,
            merge_commit_sha=None,
            pr_status=None,
            checks=None,
        ),
    )


class _ArtifactSession:
    """The Harness session surface the adapter touches at construction time."""

    def __init__(
        self, session_id: str, cwd: str | None = None, *, ephemeral: bool = True
    ) -> None:
        self.session_id = session_id
        self.cwd = cwd
        self.parent_session_id: str | None = None
        self.started_by_session_id: str | None = None
        self.ephemeral = ephemeral
        self.active_turn_id: str | None = None
        self.settle_configuration: Any = None

    @property
    def workspace(self) -> Any:
        from mistralai_vibe_local_harness.vibe import SessionWorkspace

        return SessionWorkspace(cwd=Path(self.cwd)) if self.cwd else SessionWorkspace()

    def configure_turn_settlement(self, settle: Any) -> None:
        self.settle_configuration = settle

    def configure_waiting_turn_steer(self, steered: Any) -> None:
        """Unused: no queued input joins a waiting turn here."""

    def configure_model_wait_wake_source(self, source: Any) -> None:
        """Unused: nothing outside the session ends a wait here."""

    def pin(self, _pin: Any) -> None:
        return None

    async def read(self, _params: Any) -> Any:
        from mistralai_vibe_local_harness.session_protocol import (
            IdleSessionStatus,
            LatestPublicHistoryPage,
            PublicSession as HarnessPublicSession,
            PublicSessionState as HarnessPublicSessionState,
            SessionSnapshot as HarnessSessionSnapshot,
            TurnQueue as HarnessTurnQueue,
        )

        return SimpleNamespace(
            snapshot=HarnessSessionSnapshot(
                state=HarnessPublicSessionState(
                    session=HarnessPublicSession(
                        id=self.session_id,
                        preview="",
                        status=IdleSessionStatus(),
                        created_at=1,
                        updated_at=1,
                    ),
                    history=LatestPublicHistoryPage(entries=[]),
                    turn_queue=HarnessTurnQueue(items=[], paused=False, max_items=32),
                ),
                history_limit=getattr(_params, "history_limit", 1),
                watermark=0,
            )
        )


def _artifact_adapter(
    tmp_path: Path,
    *,
    pr_monitoring: bool = True,
    auto_fix: bool = False,
    cwd: str | None = None,
    services: FakeSessionBackendServices | None = None,
    ephemeral: bool = True,
    **config: Any,
) -> Any:
    """A real UnifiedHarnessBackendAdapter over inert context doubles.

    Mirrors the inert adapter of test_unified_harness_backend_adapter with the
    ``enable_pr_monitoring`` setting (gates detection and watching) and the
    session cwd configurable; the artifact service under test is real.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig
    from mistralai_vibe_local_harness.vibe._host import _core_config
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedRuntimeDerivation,
        UnifiedSessionContext,
    )

    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(
            enable_pr_monitoring=pr_monitoring,
            experimental_enable_pr_auto_fix=auto_fix,
            **config,
        )
    )
    context = UnifiedSessionContext(
        storage_root=str(tmp_path),
        legacy_source_loader=cast(Any, None),
        legacy_source_resolver=cast(Any, None),
        plugins=cast(Any, object()),
        plugin_provider=cast(Any, object()),
        requested_plugins=(),
        config_orchestrator=orchestrator,
        harness_files=HarnessFilesManager(
            sources=(), trust_store=TrustedFoldersManager()
        ).for_session(Path(cwd) if cwd is not None else tmp_path),
        agents=cast(Any, None),
        derive=cast(Any, None),
        permissions=cast(
            Any,
            SimpleNamespace(
                store=PermissionStore(),
                follow_widened_roots=lambda _roots: None,
                read_saved_outputs=lambda _directory: None,
            ),
        ),
        mcp_catalog=ResolvedMCPCatalog(revision="test", servers=()),
        mcp_authorization_provider=MCPAuthenticationService(),
        plugin_mcp=PluginMCPCatalog(MCPRegistry(), MCPAuthenticationService()),
        mcp_cache_root=str(tmp_path / "mcp-descriptors"),
        mcp_discovery_flights=fake_process_services().mcp_discovery.flights(),
        mcp_enable_system_trust_store=False,
        org_config_service=fake_process_services().org_config,
        experiments_service=fake_process_services().experiments,
        model_catalog_service=fake_process_services().model_catalog,
        keep_awake=fake_process_services().keep_awake,
        skill_watch=SharedSkillWatch(),
        config_changes=ConfigChanges(),
        skill_catalog=SharedSkillCatalog(),
    )
    from vibe.app_server._unified_harness_backend_adapter import RemoteValuesRun

    derivation = UnifiedRuntimeDerivation(
        runtime=cast(Any, object()),
        core_config=_core_config(SESSION_ID),
        adapter_config=LocalRuntimeAdapterConfig(),
        skill_payloads={},
        registry_versions={},
        remote_values=RemoteValuesRun("", None, None),
    )
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _ArtifactSession(SESSION_ID, cwd=cwd, ephemeral=ephemeral)),
        context,
        derivation,
        services=services,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    adapter._launch_context = DESKTOP_LAUNCH
    return adapter


class TestTerminalShellEffect:
    """The raw-entry extractor feeding artifact detection."""

    def test_extracts_shell_effect_with_structured_content(self) -> None:
        """*Prepare*: a completed bash effect with nested tool output.
        *Do*: Run it through ``_terminal_shell_effect``.
        *Assert*: id, command, stdout, stderr and status survive the extraction.
        """
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry(
            "effect-1", GH_COMMAND, stdout=GH_STDOUT, stderr="warning"
        )
        effect = _terminal_shell_effect(entry)
        assert effect is not None
        assert effect.effect_id == "effect-1"
        assert effect.command == GH_COMMAND
        assert effect.stdout == GH_STDOUT
        assert effect.stderr == "warning"
        assert effect.status == "completed"

    @pytest.mark.parametrize(
        "tool_name", ["bash", "file_system.bash", "shell", "git_bash", "powershell"]
    )
    def test_accepts_every_shell_tool_name(self, tool_name: str) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        effect = _terminal_shell_effect(
            _shell_effect_entry("effect-1", GH_COMMAND, tool_name=tool_name)
        )
        assert effect is not None

    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "skipped"])
    def test_accepts_every_terminal_state(self, status: str) -> None:
        """Collection keeps every terminal state; the service filters statuses."""
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        effect = _terminal_shell_effect(
            _shell_effect_entry("effect-1", GH_COMMAND, status=status)
        )
        assert effect is not None
        assert effect.status == status

    def test_skips_non_shell_tool(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry("effect-1", GH_COMMAND, tool_name="read_file")
        assert _terminal_shell_effect(entry) is None

    def test_skips_non_effect_entry(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        assert _terminal_shell_effect({"type": "message", "id": "m-1"}) is None
        assert _terminal_shell_effect("not a mapping") is None

    def test_skips_non_terminal_state(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry("effect-1", GH_COMMAND, status="running")
        assert _terminal_shell_effect(entry) is None

    def test_skips_missing_or_malformed_command(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        def entry_with(tool_input: object) -> dict[str, object]:
            return {
                "type": "effect",
                "id": "effect-1",
                "detail": {"kind": "tool", "toolName": "bash", "input": tool_input},
                "state": {"status": "completed", "output": {}},
            }

        assert _terminal_shell_effect(entry_with({})) is None
        assert _terminal_shell_effect(entry_with("ls")) is None
        assert _terminal_shell_effect(entry_with({"command": 42})) is None

    def test_falls_back_to_state_output_text(self) -> None:
        """A failed compound command keeps the created URL in ``outputText``."""
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry("effect-1", GH_COMMAND, status="failed", output={})
        entry["state"]["outputText"] = GH_STDOUT
        effect = _terminal_shell_effect(entry)
        assert effect is not None
        assert effect.stdout == GH_STDOUT
        assert effect.status == "failed"

    def test_falls_back_to_the_content_text_of_a_failed_command(self) -> None:
        """A failed compound command saved without ``outputText`` keeps the URL
        in its output's text content.
        """
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry(
            "effect-1",
            GH_COMMAND,
            status="failed",
            output={"content": [{"type": "text", "text": GH_STDOUT}]},
        )
        effect = _terminal_shell_effect(entry)
        assert effect is not None
        assert effect.stdout == GH_STDOUT
        assert effect.status == "failed"

    def test_output_text_not_duplicated_when_already_in_stdout(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry("effect-1", GH_COMMAND, stdout=GH_STDOUT)
        entry["state"]["outputText"] = GH_STDOUT
        effect = _terminal_shell_effect(entry)
        assert effect is not None
        assert effect.stdout == GH_STDOUT


class TestShellEffectOutputTexts:
    """stdout/stderr extraction from the shell effect's output envelope."""

    def test_structured_content_preferred_over_flat_keys(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        output = {
            "structured_content": {"stdout": "structured", "stderr": "err"},
            "stdout": "flat",
        }
        assert _shell_effect_output_texts(output) == ("structured", "err")

    def test_flat_keys_fallback(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        assert _shell_effect_output_texts({"stdout": "out", "stderr": "err"}) == (
            "out",
            "err",
        )

    def test_transcript_fills_stdout(self) -> None:
        """A transcript-only output still surfaces the command's text."""
        from vibe.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        assert _shell_effect_output_texts({"output": "transcript"}) == (
            "transcript",
            "",
        )

    def test_non_mapping_output_yields_empty_texts(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        assert _shell_effect_output_texts("raw text") == ("", "")
        assert _shell_effect_output_texts(None) == ("", "")

    def test_non_string_fields_ignored(self) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        assert _shell_effect_output_texts({"stdout": 42, "stderr": None}) == ("", "")


class TestCollectPendingShellEffects:
    """The sync collector inside ``_updated_state``."""

    @pytest.mark.asyncio
    async def test_collects_new_terminal_shell_effects(self, tmp_path: Path) -> None:
        adapter = _artifact_adapter(tmp_path)
        state = _state_with_entries(
            _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT),
            _shell_effect_entry("e-2", "ls -la", tool_name="file_system.bash"),
            _shell_effect_entry("e-3", "cat file", tool_name="read_file"),
            _shell_effect_entry("e-4", "ls", status="running"),
        )
        adapter._collect_pending_shell_effects(state)
        assert [e.effect_id for e in adapter._pending_shell_effects] == ["e-1", "e-2"]
        assert adapter._processed_effect_ids == {
            (SESSION_ID, "e-1"),
            (SESSION_ID, "e-2"),
        }

    @pytest.mark.asyncio
    async def test_reconciling_the_same_snapshot_twice_dedups(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        state = _state_with_entries(
            _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        adapter._collect_pending_shell_effects(state)
        adapter._collect_pending_shell_effects(state)
        assert len(adapter._pending_shell_effects) == 1

    @pytest.mark.asyncio
    async def test_flag_off_collects_nothing(self, tmp_path: Path) -> None:
        adapter = _artifact_adapter(tmp_path, pr_monitoring=False)
        adapter._collect_pending_shell_effects(
            _state_with_entries(
                _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)
            )
        )
        assert adapter._pending_shell_effects == []
        assert adapter._processed_effect_ids == set()

    @pytest.mark.asyncio
    async def test_sandboxed_session_collects_nothing(self, tmp_path: Path) -> None:
        """Local only, like watching: the provider reads would run on the host."""
        adapter = _artifact_adapter(tmp_path, pr_monitoring=True)
        adapter._adapter_config = cast(Any, SimpleNamespace(sandbox=object()))
        adapter._collect_pending_shell_effects(
            _state_with_entries(
                _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)
            )
        )
        assert adapter._pending_shell_effects == []
        assert adapter._processed_effect_ids == set()

    @pytest.mark.asyncio
    async def test_collects_output_text_fallback(self, tmp_path: Path) -> None:
        """The state's combined transcript feeds detection when output is empty."""
        adapter = _artifact_adapter(tmp_path)
        entry = _shell_effect_entry("e-1", GH_COMMAND, status="failed", output={})
        entry["state"]["outputText"] = GH_STDOUT
        adapter._collect_pending_shell_effects(_state_with_entries(entry))
        assert len(adapter._pending_shell_effects) == 1
        assert adapter._pending_shell_effects[0].stdout == GH_STDOUT

    @pytest.mark.asyncio
    async def test_the_same_effect_id_in_root_and_child_is_collected_for_each(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        entry = _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)

        adapter._collect_shell_effects("child-1", [entry])
        adapter._collect_pending_shell_effects(_state_with_entries(entry))
        adapter._collect_shell_effects("child-1", [entry])

        assert [e.effect_id for e in adapter._pending_shell_effects] == ["e-1", "e-1"]
        assert adapter._processed_effect_ids == {
            ("child-1", "e-1"),
            (SESSION_ID, "e-1"),
        }

    @pytest.mark.asyncio
    async def test_flag_off_collects_nothing_from_children(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path, pr_monitoring=False)
        adapter._collect_shell_effects(
            "child-1", [_shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)]
        )
        assert adapter._pending_shell_effects == []
        assert adapter._processed_effect_ids == set()

    @pytest.mark.asyncio
    async def test_sandboxed_session_collects_nothing_from_children(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path, pr_monitoring=True)
        adapter._adapter_config = cast(Any, SimpleNamespace(sandbox=object()))
        adapter._collect_shell_effects(
            "child-1", [_shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)]
        )
        assert adapter._pending_shell_effects == []
        assert adapter._processed_effect_ids == set()


class TestDrainPendingShellEffects:
    """The async drain: detection, metadata sync, notification."""

    @pytest.mark.asyncio
    async def test_creates_artifact_and_notifies(self, tmp_path: Path) -> None:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()
        artifacts = adapter._artifact_service.list_artifacts()
        assert len(artifacts) == 1
        assert artifacts[0].external_key == "github.com/mistralai/vibe/pull/123"
        assert len(services.notifications) == 1
        method, params = services.notifications[0]
        assert method == "artifacts/created"
        assert isinstance(params, ArtifactCreatedParams)
        assert params.session_id == SESSION_ID
        assert params.artifact.external_key == "github.com/mistralai/vibe/pull/123"
        assert adapter._pending_shell_effects == []

    @pytest.mark.asyncio
    async def test_collect_then_drain_detects_github_pr(self, tmp_path: Path) -> None:
        """The interception wiring end to end: history entry → artifact + event."""
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._collect_pending_shell_effects(
            _state_with_entries(
                _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)
            )
        )
        await adapter._drain_pending_shell_effects()
        assert len(adapter._artifact_service.list_artifacts()) == 1
        assert [method for method, _ in services.notifications] == ["artifacts/created"]

    @pytest.mark.asyncio
    async def test_turning_monitoring_off_releases_the_watch(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        """An org config or a reload that turns it off stops the polling of
        the PRs the session already watches, at the next refresh.
        """
        from vibe.app_server._pull_request_cache import pull_request_cache

        adapter = _artifact_adapter(tmp_path)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        try:
            await adapter._drain_pending_shell_effects()
            assert adapter in pull_request_cache()._owners

            await adapter._context.config_orchestrator.set_field(
                "/enable_pr_monitoring", False, target_layer="overrides"
            )
            adapter.refresh_pull_requests(full=True)

            assert adapter not in pull_request_cache()._owners
            assert not adapter._watching_pull_requests
            # The cache's passes only read PRs still in ``_details``.
            watched = [key for key, _details in adapter._artifact_service.watched()]
            assert watched
            assert not any(key in pull_request_cache()._details for key in watched)
        finally:
            await _close_cache()

    @pytest.mark.asyncio
    async def test_turning_monitoring_back_on_restarts_the_watch(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        """A turn end or ``artifacts/sync`` after it is back on watches the
        session's PRs again, without waiting for a new PR or a resume.
        """
        from vibe.app_server._pull_request_cache import pull_request_cache

        adapter = _artifact_adapter(tmp_path)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        orchestrator = adapter._context.config_orchestrator
        try:
            await adapter._drain_pending_shell_effects()
            await orchestrator.set_field(
                "/enable_pr_monitoring", False, target_layer="overrides"
            )
            adapter.refresh_pull_requests(full=True)
            assert adapter not in pull_request_cache()._owners

            await orchestrator.set_field(
                "/enable_pr_monitoring", True, target_layer="overrides"
            )
            adapter.refresh_pull_requests(full=False)

            assert adapter._watching_pull_requests
            assert adapter in pull_request_cache()._owners
            watched = [key for key, _details in adapter._artifact_service.watched()]
            assert watched
            assert all(key in pull_request_cache()._details for key in watched)
        finally:
            await _close_cache()

    @pytest.mark.asyncio
    async def test_collect_then_drain_detects_gitlab_mr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=None),
        )
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._collect_pending_shell_effects(
            _state_with_entries(
                _shell_effect_entry("e-1", GLAB_COMMAND, stdout=GLAB_STDOUT)
            )
        )
        await adapter._drain_pending_shell_effects()
        artifacts = adapter._artifact_service.list_artifacts()
        assert len(artifacts) == 1
        assert isinstance(artifacts[0], GitLabMergeRequestArtifact)
        assert artifacts[0].external_key == (
            "gitlab.com/team/project/-/merge_requests/7"
        )

    @pytest.mark.asyncio
    async def test_syncs_adapter_metadata_and_meta_json(self, tmp_path: Path) -> None:
        """A resumed session (meta.json present) carries artifacts forward."""
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        _write_metadata(session_dir)
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        assert adapter._metadata is not None
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()
        assert adapter._metadata is not None
        keys = [a.external_key for a in adapter._metadata.artifacts]
        assert keys == ["github.com/mistralai/vibe/pull/123"]
        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert [a["external_key"] for a in on_disk["artifacts"]] == keys

    @pytest.mark.asyncio
    async def test_without_metadata_still_notifies(self, tmp_path: Path) -> None:
        """A fresh session (no meta.json yet) still records and notifies."""
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        assert adapter._metadata is None
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()
        assert adapter._metadata is None
        assert len(adapter._artifact_service.list_artifacts()) == 1
        assert [method for method, _ in services.notifications] == ["artifacts/created"]

    @pytest.mark.asyncio
    async def test_first_persist_keeps_artifacts_recorded_before_metadata(
        self, tmp_path: Path
    ) -> None:
        """Artifacts detected before meta.json must survive the first sidecar write."""
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services, ephemeral=False)
        assert adapter._metadata is None
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()
        assert adapter._metadata is None
        assert len(adapter._artifact_service.list_artifacts()) == 1

        metadata = await adapter._persist_session_metadata()
        assert [a.external_key for a in metadata.artifacts] == [
            "github.com/mistralai/vibe/pull/123"
        ]
        on_disk = json.loads(
            (tmp_path / "unified" / SESSION_ID / "meta.json").read_text(
                encoding="utf-8"
            )
        )
        assert [a["external_key"] for a in on_disk["artifacts"]] == [
            "github.com/mistralai/vibe/pull/123"
        ]

    @pytest.mark.asyncio
    async def test_promotion_persist_carries_artifacts_detected_while_ephemeral(
        self, tmp_path: Path
    ) -> None:
        from mistralai_vibe_local_harness.session_protocol import (
            IdleSessionStatus as HarnessIdleSessionStatus,
            PublicSession as HarnessPublicSession,
        )
        from vibe.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        adapter = _artifact_adapter(tmp_path, cwd="/repo")
        session_dir = tmp_path / "unified" / SESSION_ID
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()
        assert not (session_dir / "meta.json").exists()

        adapter._session.ephemeral = False
        metadata = _build_unified_session_metadata(
            HarnessPublicSession(
                id=SESSION_ID,
                status=HarnessIdleSessionStatus(),
                created_at=1_760_000_000_000,
                updated_at=1_760_000_100_000,
                title="Session title",
            ),
            "/repo",
            previous=adapter._metadata,
        )
        async with adapter._metadata_lock:
            await adapter._store_metadata_locked(metadata)

        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert [a["external_key"] for a in on_disk["artifacts"]] == [
            "github.com/mistralai/vibe/pull/123"
        ]

    @pytest.mark.asyncio
    async def test_a_drain_that_records_watches_the_session_pull_requests(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        watches: list[None] = []
        monkeypatch.setattr(
            adapter, "watch_pull_requests", lambda: watches.append(None)
        )
        adapter._pending_shell_effects.append(_pending_effect("e-1", "ls -la"))
        await adapter._drain_pending_shell_effects()
        assert watches == []

        adapter._pending_shell_effects.append(
            _pending_effect("e-2", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()

        assert watches == [None]

    @pytest.mark.asyncio
    async def test_an_announcement_failure_does_not_stop_the_next_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        announced: list[str] = []
        watches: list[None] = []

        async def flaky_announce(artifact: SessionArtifact) -> None:
            announced.append(artifact.external_key)
            if len(announced) == 1:
                raise RuntimeError("client gone")

        monkeypatch.setattr(adapter, "_emit_artifact_created", flaky_announce)
        monkeypatch.setattr(
            adapter, "watch_pull_requests", lambda: watches.append(None)
        )
        adapter._pending_shell_effects.append(
            _pending_effect(
                "e-1",
                "for b in a b; do gh pr create --head $b; done",
                stdout="https://github.com/mistralai/vibe/pull/1\n"
                "https://github.com/mistralai/vibe/pull/2\n",
            )
        )

        await adapter._drain_pending_shell_effects()

        assert announced == [
            "github.com/mistralai/vibe/pull/1",
            "github.com/mistralai/vibe/pull/2",
        ]
        assert len(adapter._artifact_service.list_artifacts()) == 2
        assert watches == [None]

    @pytest.mark.asyncio
    async def test_the_effect_exit_code_reaches_detection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = _artifact_adapter(tmp_path, cwd="/repo")
        inspected = AsyncMock(return_value=[])
        monkeypatch.setattr(adapter._artifact_service, "on_shell_effect", inspected)
        adapter._collect_pending_shell_effects(
            _state_with_entries(
                _shell_effect_entry(
                    "e-1",
                    "gh pr checkout 42",
                    output={"structured_content": {"stdout": "", "returncode": 1}},
                )
            )
        )

        await adapter._drain_pending_shell_effects()

        inspected.assert_awaited_once()
        assert inspected.await_args is not None
        assert inspected.await_args.kwargs["returncode"] == 1
        assert inspected.await_args.kwargs["cwd"] == "/repo"

    @pytest.mark.asyncio
    async def test_a_child_effect_attaches_the_pr_to_the_root(
        self, tmp_path: Path
    ) -> None:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._collect_shell_effects(
            "child-1", [_shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)]
        )

        await adapter._drain_pending_shell_effects()

        assert [a.session_id for a in adapter._artifact_service.list_artifacts()] == [
            SESSION_ID
        ]
        [(method, params)] = services.notifications
        assert method == "artifacts/created"
        assert isinstance(params, ArtifactCreatedParams)
        assert params.session_id == SESSION_ID

    @pytest.mark.asyncio
    async def test_flag_off_drops_the_queue(self, tmp_path: Path) -> None:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, pr_monitoring=False, services=services)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()
        assert adapter._pending_shell_effects == []
        assert adapter._artifact_service.list_artifacts() == []
        assert services.notifications == []

    @pytest.mark.asyncio
    async def test_non_pr_command_notifies_nothing(self, tmp_path: Path) -> None:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", "ls -la", stdout="file.txt\n")
        )
        await adapter._drain_pending_shell_effects()
        assert adapter._artifact_service.list_artifacts() == []
        assert services.notifications == []

    @pytest.mark.asyncio
    async def test_failed_effect_with_url_is_processed(self, tmp_path: Path) -> None:
        """gh exits non-zero after printing the URL in some flows."""
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT, status="failed")
        )
        await adapter._drain_pending_shell_effects()
        assert len(adapter._artifact_service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_cancelled_effect_is_ignored(self, tmp_path: Path) -> None:
        """Collected (terminal) but not processable: the service filters it."""
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT, status="cancelled")
        )
        await adapter._drain_pending_shell_effects()
        assert adapter._artifact_service.list_artifacts() == []
        assert services.notifications == []

    @pytest.mark.asyncio
    async def test_duplicate_pr_is_not_notified_twice(self, tmp_path: Path) -> None:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()
        adapter._pending_shell_effects.append(
            _pending_effect("e-2", GH_COMMAND, stdout=GH_STDOUT)
        )
        await adapter._drain_pending_shell_effects()
        assert len(adapter._artifact_service.list_artifacts()) == 1
        assert [method for method, _ in services.notifications] == ["artifacts/created"]

    @pytest.mark.asyncio
    async def test_detection_failure_is_logged_and_skipped(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A detector crash never breaks session event processing."""
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._pending_shell_effects.append(
            _pending_effect("e-1", GH_COMMAND, stdout=GH_STDOUT)
        )

        async def boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("detector exploded")

        monkeypatch.setattr(adapter._artifact_service, "on_shell_effect", boom)
        with caplog.at_level(logging.WARNING, logger="vibe"):
            await adapter._drain_pending_shell_effects()
        assert adapter._artifact_service.list_artifacts() == []
        assert services.notifications == []
        assert adapter._pending_shell_effects == []
        assert any(
            "Artifact detection failed" in record.getMessage()
            for record in caplog.records
        )


class TestSeedArtifactEffects:
    """Resume seeding: a re-scanned history is not reprocessed."""

    @pytest.mark.asyncio
    async def test_resumed_history_is_not_recollected(self, tmp_path: Path) -> None:
        adapter = _artifact_adapter(tmp_path)
        history = _state_with_entries(
            _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT),
            _shell_effect_entry("e-2", "ls -la"),
            {"type": "message", "id": "m-1"},
        )
        adapter._seed_artifact_effects(history)
        assert adapter._processed_effect_ids == {
            (SESSION_ID, "e-1"),
            (SESSION_ID, "e-2"),
        }
        adapter._collect_pending_shell_effects(history)
        assert adapter._pending_shell_effects == []

    @pytest.mark.asyncio
    async def test_effects_arriving_after_resume_are_collected(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        adapter._seed_artifact_effects(
            _state_with_entries(
                _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)
            )
        )
        adapter._collect_pending_shell_effects(
            _state_with_entries(
                _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT),
                _shell_effect_entry("e-2", GLAB_COMMAND, stdout=GLAB_STDOUT),
            )
        )
        assert [e.effect_id for e in adapter._pending_shell_effects] == ["e-2"]

    @pytest.mark.asyncio
    async def test_a_seeded_child_history_is_not_recollected(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        entry = _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)

        adapter._seed_shell_effects("child-1", [entry])
        adapter._collect_shell_effects("child-1", [entry])
        assert adapter._pending_shell_effects == []

        adapter._collect_pending_shell_effects(_state_with_entries(entry))
        assert [e.effect_id for e in adapter._pending_shell_effects] == ["e-1"]


class TestSubagentShellEffects:
    """Direct path: a subagent's shell effects are detected on the root session."""

    CHILD_ID = "child-1"

    @classmethod
    def _projected_shell_effect(cls) -> dict[str, Any]:
        """``_shell_effect_entry`` with the fields a projected window requires."""
        entry = _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)
        display = {
            "summary": "bash",
            "message": "bash",
            "statusText": "Running bash",
            "verb": "Running",
            "settledVerb": "Ran",
            "settledMessage": "bash",
        }
        entry |= {
            "sessionId": cls.CHILD_ID,
            "turnId": "child-turn-1",
            "title": "bash",
            "createdAt": 1,
            "updatedAt": 2,
            "generationStatus": "completed",
            "relatedEntryId": None,
        }
        entry["detail"]["display"] = display
        entry["state"] |= {
            "outputText": GH_STDOUT,
            "display": {"success": True, "message": "done"},
        }
        return entry

    @classmethod
    def _child_state(
        cls,
        *entries: dict[str, Any],
        created_at: int = 1,
        processes: tuple[Any, ...] = (),
    ) -> dict[str, Any]:
        from mistralai_vibe_local_harness.session_protocol import (
            IdleSessionStatus as HarnessIdleSessionStatus,
            PublicSession as HarnessPublicSession,
            PublicSessionState as HarnessPublicSessionState,
            TurnQueue as HarnessTurnQueue,
        )

        state = HarnessPublicSessionState(
            session=HarnessPublicSession(
                id=cls.CHILD_ID,
                root_session_id=SESSION_ID,
                parent_session_id=SESSION_ID,
                status=HarnessIdleSessionStatus(),
                created_at=created_at,
                updated_at=created_at,
            ),
            turn_queue=HarnessTurnQueue(items=[], paused=False, max_items=32),
        ).model_dump(mode="json", by_alias=True)
        state["history"]["entries"] = list(entries)
        state["backgroundProcesses"] = [
            process.model_dump(mode="json", by_alias=True) for process in processes
        ]
        return state

    @classmethod
    async def _register_then_update(
        cls,
        adapter: Any,
        registered: list[dict[str, Any]],
        updated: list[dict[str, Any]],
        *,
        created_at: int = 1,
        registered_processes: tuple[Any, ...] = (),
        updated_processes: tuple[Any, ...] = (),
    ) -> None:
        root_state = PublicSessionState(
            event_id=0,
            session=PublicSession(
                id=SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
        )
        _events, root_state, _watermark = adapter._register_child_event(
            {
                "type": "child_session_registered",
                "sessionId": cls.CHILD_ID,
                "eventId": 1,
                "snapshot": {
                    "state": cls._child_state(
                        *registered,
                        created_at=created_at,
                        processes=registered_processes,
                    ),
                    "historyLimit": 20,
                    "watermark": 0,
                },
            },
            root_state,
        )
        await adapter._translate_child_event(
            {
                "type": "child_session_event",
                "sessionId": cls.CHILD_ID,
                "eventId": 2,
                "event": {
                    "type": "session_state_updated",
                    "sessionId": cls.CHILD_ID,
                    "eventId": 1,
                    "state": cls._child_state(
                        *updated, created_at=created_at, processes=updated_processes
                    ),
                },
            },
            20,
            root_state,
        )

    @pytest.mark.asyncio
    async def test_a_pr_a_subagent_creates_is_the_roots(self, tmp_path: Path) -> None:
        """*Prepare*: A root adapter on the direct path, with a subagent
            registered with an empty history.
        *Do*: Apply a subagent update whose history holds a ``gh pr create``.
        *Assert*: The root records the PR and announces it on its own session.
        """
        # Prepare
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)

        # Do
        await self._register_then_update(
            adapter, registered=[], updated=[self._projected_shell_effect()]
        )

        # Assert
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            GH_STDOUT.strip()
        ]
        assert [method for method, _ in services.notifications] == ["artifacts/created"]
        created = services.notifications[0][1]
        assert isinstance(created, ArtifactCreatedParams)
        assert created.session_id == SESSION_ID

    @pytest.mark.asyncio
    async def test_a_pr_a_subagent_creates_follows_the_roots_events_on_the_stream(
        self, tmp_path: Path
    ) -> None:
        """*Prepare*: A root adapter on the direct path whose event stream
            runs, with the server routing this session's announcements to it,
            and a subagent registered with an empty history.
        *Do*: Apply a subagent update whose history holds a ``gh pr create``.
        *Assert*: The PR is numbered after the root events the update makes,
            in the stream's send order: the update's events, then the Host's
            queue.
        """
        # Prepare
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        recorded = services.notify

        async def notify(method: str, params: Any) -> None:
            if not adapter.announce(method, params):
                await recorded(method, params)

        services.notify = notify  # type: ignore[method-assign]
        root_state = PublicSessionState(
            event_id=0,
            session=PublicSession(
                id=SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
        )
        _events, root_state, _watermark = adapter._register_child_event(
            {
                "type": "child_session_registered",
                "sessionId": self.CHILD_ID,
                "eventId": 1,
                "snapshot": {
                    "state": self._child_state(),
                    "historyLimit": 20,
                    "watermark": 0,
                },
            },
            root_state,
        )
        adapter._events_subscribed = True
        adapter._translated_state = root_state
        adapter._event_id = root_state.event_id

        updated = self._child_state(self._projected_shell_effect())
        # A change the root's summary of the subagent shows: a root event.
        updated["session"]["updatedAt"] = 2

        # Do
        translated, _root_state, _watermark = await adapter._translate_child_event(
            {
                "type": "child_session_event",
                "sessionId": self.CHILD_ID,
                "eventId": 2,
                "event": {
                    "type": "session_state_updated",
                    "sessionId": self.CHILD_ID,
                    "eventId": 1,
                    "state": updated,
                },
            },
            20,
            root_state,
        )

        # Assert
        queued = []
        while not adapter._host_shell.queue.empty():
            queued.append(adapter._host_shell.queue.get_nowait())
        sent = [event for event in [*translated, *queued] if not event.child_session]
        assert [event.method for event in sent] == [
            "session/childSessionUpdated",
            "artifacts/created",
        ]
        ids = [cast(Any, event.params).event_id for event in sent]
        assert ids == sorted(ids)
        assert len(set(ids)) == len(ids)
        assert services.notifications == []

    @pytest.mark.asyncio
    async def test_a_reopened_subagents_history_is_not_rescanned(
        self, tmp_path: Path
    ) -> None:
        """*Prepare*: A root adapter on the direct path, and a subagent
            registered again (reopened) with a ``gh pr create`` already in its
            history.
        *Do*: Apply a subagent update that still holds that entry.
        *Assert*: Nothing is detected: the entry was handled when it ran.
        """
        # Prepare
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        entry = self._projected_shell_effect()

        # Do
        await self._register_then_update(adapter, registered=[entry], updated=[entry])

        # Assert
        assert adapter._artifact_service.list_artifacts() == []
        assert services.notifications == []

    @pytest.mark.asyncio
    async def test_a_pr_a_new_subagent_made_before_it_registered_is_the_roots(
        self, tmp_path: Path
    ) -> None:
        """*Prepare*: A root adapter on the direct path, and a subagent created
            after the root opened whose ``gh pr create`` finished before its
            registration reached the root.
        *Do*: Register the subagent with that entry in its history.
        *Assert*: The root records the PR: a new subagent has no past to skip.
        """
        # Prepare
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        entry = self._projected_shell_effect()

        # Do
        await self._register_then_update(
            adapter,
            registered=[entry],
            updated=[entry],
            created_at=adapter._opened_at_ms + 1,
        )

        # Assert
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            GH_STDOUT.strip()
        ]
        assert [method for method, _ in services.notifications] == ["artifacts/created"]


class TestBackgroundProcessEffects:
    @pytest.mark.asyncio
    async def test_a_pr_a_background_command_creates_is_recorded(
        self, tmp_path: Path
    ) -> None:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        read = _process_output("Creating pull request\n", GH_STDOUT)
        _read_output_with(adapter, read)
        adapter._collect_pending_shell_effects(
            _state_with_processes(_process("p-1", GH_COMMAND))
        )
        await adapter._drain_pending_shell_effects()
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            GH_STDOUT.strip()
        ]
        assert [method for method, _ in services.notifications] == ["artifacts/created"]
        assert [
            (call.args[0], call.args[1].process_id, call.args[1].cursor)
            for call in read.await_args_list
        ] == [(SESSION_ID, "p-1", 0), (SESSION_ID, "p-1", 22)]

    @pytest.mark.asyncio
    async def test_only_finished_pr_commands_are_collected_once(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        running = _state_with_processes(
            _process("p-1", GH_COMMAND, status="running", exit_code=None),
            _process("p-2", "npm test"),
        )
        finished = _state_with_processes(_process("p-1", GH_COMMAND))

        adapter._collect_pending_shell_effects(running)
        assert adapter._pending_shell_effects == []

        adapter._collect_pending_shell_effects(finished)
        adapter._collect_pending_shell_effects(finished)
        assert [e.effect_id for e in adapter._pending_shell_effects] == ["process:p-1"]

    @pytest.mark.parametrize("status", ["stopped", "orphaned"])
    @pytest.mark.asyncio
    async def test_a_stopped_command_lists_the_pr_its_output_names_but_not_a_checkout(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: Literal["stopped", "orphaned"],
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        _read_output_with(adapter, _process_output(GH_STDOUT))
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        adapter._collect_pending_shell_effects(
            _state_with_processes(
                _process(
                    "p-1",
                    f"{GH_COMMAND} && gh pr checks --watch",
                    status=status,
                    exit_code=None,
                ),
                _process("p-2", "gh pr checkout 42", status=status, exit_code=None),
            )
        )
        await adapter._drain_pending_shell_effects()

        resolve.assert_not_awaited()
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            GH_STDOUT.strip()
        ]

    @pytest.mark.asyncio
    async def test_a_finished_command_is_parsed_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        parsed: list[str] = []

        def is_pr_creation_command(command: str) -> bool:
            parsed.append(command)
            return False

        monkeypatch.setattr(
            "vibe.app_server._unified_harness_backend_adapter.is_pr_creation_command",
            is_pr_creation_command,
        )
        state = _state_with_processes(_process("p-1", "npm test"))

        adapter._collect_pending_shell_effects(state)
        adapter._collect_pending_shell_effects(state)

        assert parsed == ["npm test"]
        assert adapter._pending_shell_effects == []

    @pytest.mark.asyncio
    async def test_a_process_finished_before_the_resume_is_not_detected(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        state = _state_with_processes(
            _process("p-1", GH_COMMAND), _process("p-2", "sleep 5", status="running")
        )

        adapter._seed_artifact_effects(state)
        adapter._collect_pending_shell_effects(state)
        assert adapter._pending_shell_effects == []

        adapter._collect_pending_shell_effects(
            _state_with_processes(_process("p-2", "gh pr checkout 42"))
        )
        assert [e.effect_id for e in adapter._pending_shell_effects] == ["process:p-2"]

    @pytest.mark.parametrize(
        "read",
        [
            pytest.param(lambda: _process_output(None), id="unavailable"),
            pytest.param(
                lambda: AsyncMock(side_effect=RuntimeError("gone")), id="read-error"
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_checkout_resolves_without_its_output(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        read: Callable[[], AsyncMock],
    ) -> None:
        adapter = _artifact_adapter(tmp_path, cwd=str(tmp_path))
        _read_output_with(adapter, read())
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        adapter._collect_pending_shell_effects(
            _state_with_processes(_process("p-1", "gh pr checkout 42"))
        )
        await adapter._drain_pending_shell_effects()

        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="github", ref="42"), None
        )
        assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
            "github.com/mistralai/dashboard/pull/42"
        ]

    @pytest.mark.asyncio
    async def test_a_checkout_by_number_is_not_resolved_in_the_sessions_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = _artifact_adapter(tmp_path, cwd=str(tmp_path))
        _read_output_with(adapter, _process_output(""))
        view = AsyncMock()
        monkeypatch.setattr("vibe.core.session.artifact_detector._view_pr", view)

        adapter._collect_pending_shell_effects(
            _state_with_processes(
                _process("p-1", "gh pr checkout 42"),
                _process(
                    "p-2",
                    "gh pr checkout https://github.com/mistralai/dashboard/pull/43",
                ),
            )
        )
        await adapter._drain_pending_shell_effects()

        view.assert_not_awaited()
        assert [a.external_key for a in adapter._artifact_service.list_artifacts()] == [
            "github.com/mistralai/dashboard/pull/43"
        ]

    @pytest.mark.asyncio
    async def test_a_failed_checkout_is_not_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = _artifact_adapter(tmp_path, cwd=str(tmp_path))
        _read_output_with(adapter, _process_output(""))
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        adapter._collect_pending_shell_effects(
            _state_with_processes(
                _process("p-1", "gh pr checkout 42", status="completed", exit_code=1)
            )
        )
        await adapter._drain_pending_shell_effects()

        resolve.assert_not_awaited()
        assert adapter._artifact_service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_pr_monitoring_off_collects_nothing(self, tmp_path: Path) -> None:
        adapter = _artifact_adapter(tmp_path, pr_monitoring=False)

        adapter._collect_pending_shell_effects(
            _state_with_processes(_process("p-1", GH_COMMAND))
        )
        adapter._collect_process_effects("child-1", [_process("p-2", GH_COMMAND)])

        assert adapter._pending_shell_effects == []
        assert adapter._processed_effect_ids == set()

    @pytest.mark.asyncio
    async def test_a_new_subagent_registered_with_a_finished_pr_process_records_it(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        _read_output_with(adapter, _process_output(GH_STDOUT))
        recorded = services.notify

        async def notify(method: str, params: Any) -> None:
            if not adapter.announce(method, params):
                await recorded(method, params)

        services.notify = notify  # type: ignore[method-assign]
        adapter._events_subscribed = True
        adapter._translated_state = PublicSessionState(
            event_id=0,
            session=PublicSession(
                id=SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
        )
        created_at = adapter._opened_at_ms + 1

        translated = await adapter._translate_direct_event(
            {
                "type": "child_session_registered",
                "sessionId": TestSubagentShellEffects.CHILD_ID,
                "eventId": 1,
                "snapshot": {
                    "state": TestSubagentShellEffects._child_state(
                        created_at=created_at, processes=(_process("p-1", GH_COMMAND),)
                    ),
                    "historyLimit": 20,
                    "watermark": 0,
                },
            },
            20,
        )

        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            GH_STDOUT.strip()
        ]
        assert [event.method for event in translated] == [
            "session/childSessionUpdated",
            "artifacts/created",
        ]
        assert adapter._host_shell.queue.empty()
        assert adapter._translated_state is not None
        assert adapter._translated_state.event_id == adapter._event_id

    @pytest.mark.asyncio
    async def test_a_pr_a_subagents_background_command_creates_is_the_roots(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        read = _process_output(GH_STDOUT)
        _read_output_with(adapter, read)
        child_id = TestSubagentShellEffects.CHILD_ID
        await TestSubagentShellEffects._register_then_update(
            adapter,
            registered=[],
            updated=[],
            registered_processes=(
                _process("p-1", GH_COMMAND, status="running", exit_code=None),
            ),
            updated_processes=(_process("p-1", GH_COMMAND),),
        )
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            GH_STDOUT.strip()
        ]
        created = services.notifications[0][1]
        assert isinstance(created, ArtifactCreatedParams)
        assert created.session_id == SESSION_ID
        assert read.await_args is not None
        assert read.await_args.args[0] == child_id

    @pytest.mark.asyncio
    async def test_a_reopened_subagents_finished_process_is_not_detected(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        read = _process_output(GH_STDOUT)
        _read_output_with(adapter, read)
        finished = (_process("p-1", GH_COMMAND),)

        await TestSubagentShellEffects._register_then_update(
            adapter,
            registered=[],
            updated=[],
            registered_processes=finished,
            updated_processes=finished,
        )

        read.assert_not_awaited()
        assert adapter._artifact_service.list_artifacts() == []
        assert services.notifications == []


class TestBuildUnifiedSessionMetadata:
    """The metadata carry-over that keeps artifacts across full persists."""

    @staticmethod
    def _harness_session() -> Any:
        from mistralai_vibe_local_harness.session_protocol import (
            IdleSessionStatus,
            PublicSession as HarnessPublicSession,
        )

        return HarnessPublicSession(
            id=SESSION_ID,
            status=IdleSessionStatus(),
            created_at=1_760_000_000_000,
            updated_at=1_760_000_100_000,
            title="Session title",
        )

    def test_artifacts_carried_over_from_previous(self) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        artifact = _github_artifact()
        previous = SessionMetadata(
            session_id=SESSION_ID,
            start_time="2026-10-13T10:00:00+00:00",
            end_time=None,
            git_commit=None,
            git_branch=None,
            environment={},
            username="tester",
            artifacts=[artifact],
        )
        result = _build_unified_session_metadata(
            self._harness_session(), "/tmp/cwd", previous=previous
        )
        assert result.artifacts == [artifact]

    def test_artifacts_default_to_empty_without_previous(self) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        result = _build_unified_session_metadata(
            self._harness_session(), "/tmp/cwd", previous=None
        )
        assert result.artifacts == []

    def test_repository_is_recorded_from_the_folder(self, tmp_path: Path) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        root = tmp_path.resolve()
        (root / ".git").mkdir()
        (root / "src").mkdir()

        result = _build_unified_session_metadata(
            self._harness_session(), str(root / "src"), previous=None
        )
        assert result.repository_root == str(root)
        assert result.checkout_root == str(root)

    def test_recorded_repository_survives_the_folder_going_away(self) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        previous = SessionMetadata(
            session_id=SESSION_ID,
            start_time="2026-10-13T10:00:00+00:00",
            end_time=None,
            git_commit=None,
            git_branch=None,
            environment={"working_directory": "/gone/worktree"},
            username="tester",
            repository_root="/gone/repository",
            checkout_root="/gone/worktree",
        )
        result = _build_unified_session_metadata(
            self._harness_session(), "/gone/worktree", previous=previous
        )
        assert result.repository_root == "/gone/repository"
        assert result.checkout_root == "/gone/worktree"

    def test_repository_is_looked_up_again_when_the_folder_changes(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        root = tmp_path.resolve()
        (root / ".git").mkdir()
        previous = SessionMetadata(
            session_id=SESSION_ID,
            start_time="2026-10-13T10:00:00+00:00",
            end_time=None,
            git_commit=None,
            git_branch=None,
            environment={"working_directory": "/gone/worktree"},
            username="tester",
            repository_root="/gone/repository",
        )
        result = _build_unified_session_metadata(
            self._harness_session(), str(root), previous=previous
        )
        assert result.repository_root == str(root)


class TestListedFolderFacts:
    """What a listing adds about each row's folder."""

    def test_a_present_folder_reports_its_repository(self, tmp_path: Path) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )

        root = tmp_path.resolve()
        (root / ".git").mkdir()
        session = _listed_session(cwd=str(root), repository_root="/recorded")

        [listed] = _with_repository_roots([session])

        assert listed.repository_root == str(root)
        assert listed.checkout_root == str(root)
        assert listed.cwd_missing is False

    def test_a_missing_folder_keeps_the_recorded_repository(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )

        session = _listed_session(
            cwd=str(tmp_path / "removed-worktree"), repository_root="/recorded"
        )

        [listed] = _with_repository_roots([session])

        assert listed.repository_root == "/recorded"
        assert listed.cwd_missing is True

    def test_a_gone_folder_never_recorded_takes_its_siblings_repository(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )

        root = (tmp_path / "repository").resolve()
        (root / ".git" / "worktrees" / "live").mkdir(parents=True)
        git_dir = root / ".git" / "worktrees" / "live"
        (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
        live = (tmp_path / "worktrees" / "live").resolve()
        live.mkdir(parents=True)
        (live / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
        gone = live.parent / "removed"
        session = _listed_session(cwd=str(gone), repository_root=None)

        [listed] = _with_repository_roots([session])

        assert listed.repository_root == str(root)
        assert listed.checkout_root == str(gone)
        assert listed.cwd_missing is True

    def test_gone_folders_sharing_a_parent_scan_it_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )

        root = (tmp_path / "repository").resolve()
        git_dir = root / ".git" / "worktrees" / "live"
        git_dir.mkdir(parents=True)
        (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
        live = (tmp_path / "worktrees" / "live").resolve()
        live.mkdir(parents=True)
        (live / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
        sessions = [
            _listed_session(cwd=str(live.parent / f"removed-{index}"))
            for index in range(5)
        ]
        scanned: list[Path] = []
        iterdir = Path.iterdir

        def counting_iterdir(self: Path) -> Any:
            scanned.append(self)
            return iterdir(self)

        monkeypatch.setattr(Path, "iterdir", counting_iterdir)

        listed = _with_repository_roots(sessions)

        assert scanned == [live.parent]
        assert [session.repository_root for session in listed] == [str(root)] * 5

    def test_a_retained_worktree_keeps_its_recorded_checkout(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("mistralai_vibe_local_harness.vibe")
        from vibe.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )
        from vibe.core.git.worktree.record import WorktreeClaim, WorktreeRecoveryRecord
        from vibe.core.paths import WORKTREES_DIR

        project = (tmp_path / "project").resolve()
        project.mkdir()
        worktree = WORKTREES_DIR.path.resolve() / "bucket" / "retained"
        WorktreeClaim(bucket="bucket", name="retained").write_recovery(
            WorktreeRecoveryRecord(
                name="retained",
                branch="vibe/retained",
                repo_root=project,
                base_commit="0" * 40,
                snapshot_ref="refs/vibe/reaped/retained",
                removed_at=datetime.now(UTC),
            )
        )
        session = _listed_session(
            cwd=str(worktree), repository_root=str(project), checkout_root=str(worktree)
        )

        [listed] = _with_repository_roots([session])

        assert listed.repository_root == str(project)
        assert listed.checkout_root == str(worktree)
        assert listed.cwd_missing is True


def _listed_session(
    *, cwd: str, repository_root: str | None = None, checkout_root: str | None = None
) -> PublicSession:
    return PublicSession(
        id=SESSION_ID,
        status=IdleSessionStatus(),
        created_at=1,
        updated_at=1,
        cwd=cwd,
        repository_root=repository_root,
        checkout_root=checkout_root,
    )


class TestAdapterDispatchArtifacts:
    """The ``artifacts/`` namespace routed through a real adapter."""

    @pytest.mark.asyncio
    async def test_list_answers_persisted_artifacts(self, tmp_path: Path) -> None:
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        _write_metadata(session_dir, artifacts=[_github_artifact()])
        adapter = _artifact_adapter(tmp_path)
        result = await adapter.dispatch_extension(
            "artifacts/list", {"sessionId": SESSION_ID}
        )
        artifacts = result.response.artifacts
        assert len(artifacts) == 1
        assert artifacts[0].provider == "github"
        assert artifacts[0].external_key == "github.com/mistralai/vibe/pull/123"

    @pytest.mark.asyncio
    async def test_list_rejects_other_session(self, tmp_path: Path) -> None:
        adapter = _artifact_adapter(tmp_path)
        with pytest.raises(SessionBackendError):
            await adapter.dispatch_extension(
                "artifacts/list", {"sessionId": "another-session"}
            )

    @pytest.mark.asyncio
    async def test_mark_viewed_answers_and_notifies(self, tmp_path: Path) -> None:
        """markViewed persists viewed_at and announces artifacts/updated."""
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        artifact = _github_artifact()
        _write_metadata(session_dir, artifacts=[artifact])
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)

        result = await adapter.dispatch_extension(
            "artifacts/markViewed",
            {"sessionId": SESSION_ID, "artifactIds": [artifact.id]},
        )
        assert isinstance(result.response, EmptyResponse)

        (method, params) = services.notifications[-1]
        assert method == "artifacts/updated"
        assert isinstance(params, ArtifactUpdatedParams)
        assert params.artifact.id == artifact.id
        assert params.artifact.viewed_at is not None

        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert on_disk["artifacts"][0]["viewed_at"] is not None

        listed = await adapter.dispatch_extension(
            "artifacts/list", {"sessionId": SESSION_ID}
        )
        assert listed.response.artifacts[0].viewed_at is not None


def _artifact_host(
    tmp_path: Path,
    *,
    pr_monitoring: bool | Callable[[], bool] = False,
    auto_fix: bool = False,
) -> Any:
    """A real host adapter over an inert harness, rooted at ``tmp_path``.

    The cold artifact path reads ``<storage_root>/unified/<session_id>/
    meta.json`` through the read context, so the only context field that
    matters is the storage root. ``pr_monitoring`` may be a callable, read at
    each session read, to change the setting between reads.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
        UnifiedReadContext,
    )

    async def build_read_context(options: Any) -> UnifiedReadContext:
        enabled = pr_monitoring() if callable(pr_monitoring) else pr_monitoring
        return UnifiedReadContext(
            storage_root=str(tmp_path),
            config_orchestrator=FakeConfigOrchestrator(
                build_test_vibe_config(
                    enable_pr_monitoring=enabled,
                    experimental_enable_pr_auto_fix=auto_fix,
                )
            ),
            harness_files=HarnessFilesManager(
                sources=(), trust_store=TrustedFoldersManager()
            ).for_session(tmp_path),
            legacy_source_loader=cast(Any, None),
            legacy_source_resolver=cast(Any, None),
            build_agents=cast(Any, None),
        )

    host = UnifiedHarnessBackendHostAdapter(
        cast(Any, Mock()),
        cast(Any, None),
        build_read_context=build_read_context,
        session_hosts=NO_SESSION_HOSTS,
        session_leases=SharedSessionLeases(),
        listed_rows=ListedRows(),
        launch_context_getter=lambda: DESKTOP_LAUNCH,
    )

    # The stored session's cwd comes from its runtime host, which the inert
    # harness does not have: its context is the host's.
    async def stored_session_context(session_id: str) -> UnifiedReadContext:
        return await build_read_context(None)

    host._stored_session_context = stored_session_context
    return host


class TestHostArtifactsColdPath:
    """Host-level ``artifacts/`` answers for sessions with no attached runtime.

    Desktop's catalogue channel has no session attached; it must still list
    (and mark viewed) a stored session's persisted artifacts.
    """

    @pytest.mark.asyncio
    async def test_list_reads_persisted_artifacts(self, tmp_path: Path) -> None:
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        _write_metadata(session_dir, artifacts=[_github_artifact()])
        host = _artifact_host(tmp_path)

        response = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert len(response.artifacts) == 1
        assert (
            response.artifacts[0].external_key == "github.com/mistralai/vibe/pull/123"
        )

    @pytest.mark.asyncio
    async def test_list_unknown_session_answers_empty(self, tmp_path: Path) -> None:
        host = _artifact_host(tmp_path)

        response = await host.list_artifacts(
            ArtifactsListParams(session_id="no-such-session")
        )
        assert response.artifacts == []

    @pytest.mark.asyncio
    async def test_mark_viewed_persists_to_metadata(self, tmp_path: Path) -> None:
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        artifact = _github_artifact()
        _write_metadata(session_dir, artifacts=[artifact])
        host = _artifact_host(tmp_path)

        await host.mark_artifacts_viewed(
            ArtifactsMarkViewedParams(session_id=SESSION_ID, artifact_ids=[artifact.id])
        )
        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert on_disk["artifacts"][0]["viewed_at"] is not None

        # Unknown ids and unknown sessions are a silent no-op (cloud parity).
        await host.mark_artifacts_viewed(
            ArtifactsMarkViewedParams(
                session_id=SESSION_ID, artifact_ids=["no-such-artifact"]
            )
        )
        await host.mark_artifacts_viewed(
            ArtifactsMarkViewedParams(
                session_id="no-such-session", artifact_ids=[artifact.id]
            )
        )

    @pytest.mark.asyncio
    async def test_concurrent_marks_keep_every_update(self, tmp_path: Path) -> None:
        """Two concurrent cold-path marks cannot lose each other's update.

        Each call builds a fresh service over ``meta.json``; without a
        per-session lock, the second call's read-modify-write would overwrite
        the first call's ``viewed_at``.
        """
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        first = _github_artifact()
        second = first.model_copy(
            update={
                "id": "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5e",
                "external_key": "github.com/mistralai/vibe/pull/124",
            }
        )
        _write_metadata(session_dir, artifacts=[first, second])
        host = _artifact_host(tmp_path)

        await asyncio.gather(
            host.mark_artifacts_viewed(
                ArtifactsMarkViewedParams(
                    session_id=SESSION_ID, artifact_ids=[first.id]
                )
            ),
            host.mark_artifacts_viewed(
                ArtifactsMarkViewedParams(
                    session_id=SESSION_ID, artifact_ids=[second.id]
                )
            ),
        )

        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        viewed = {a["id"]: a["viewed_at"] for a in on_disk["artifacts"]}
        assert viewed[first.id] is not None
        assert viewed[second.id] is not None

    @pytest.mark.asyncio
    async def test_a_listed_session_is_kept_fresh_and_announced(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        # The sidebar lists the sessions it shows, open or not: their PRs
        # refresh, and the reads reach the catalogue channel's subscription.
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        _write_metadata(session_dir, artifacts=[_github_artifact()])
        before = (session_dir / "meta.json").read_text(encoding="utf-8")
        github.snapshot = _snapshot(state="merged")
        host = _artifact_host(tmp_path, pr_monitoring=True)
        updates: asyncio.Queue[ArtifactUpdatedParams] = asyncio.Queue()
        unsubscribe = host.subscribe_artifacts(
            lambda method, params: updates.put_nowait(params)
        )
        try:
            await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
            update = await asyncio.wait_for(updates.get(), timeout=5)
        finally:
            unsubscribe()
            await _close_cache()

        assert update.session_id == SESSION_ID
        assert update.artifact.details is not None
        assert update.artifact.details.state == "merged"
        listed = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert listed.artifacts[0].details is not None
        assert listed.artifacts[0].details.state == "merged"
        # The read is the cache's, not the session's: meta.json is untouched.
        assert (session_dir / "meta.json").read_text(encoding="utf-8") == before

    @pytest.mark.asyncio
    async def test_an_announcement_carries_the_view_marked_since_the_listing(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        # The client replaces its artifact with the announced one: an old
        # copy would show the PR as unread again.
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        artifact = _github_artifact()
        _write_metadata(session_dir, artifacts=[artifact])
        host = _artifact_host(tmp_path, pr_monitoring=True)
        updates: asyncio.Queue[ArtifactUpdatedParams] = asyncio.Queue()
        unsubscribe = host.subscribe_artifacts(
            lambda method, params: updates.put_nowait(params)
        )
        try:
            await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
            await host.mark_artifacts_viewed(
                ArtifactsMarkViewedParams(
                    session_id=SESSION_ID, artifact_ids=[artifact.id]
                )
            )
            # The next background refresh, not a new listing.
            github.snapshot = _snapshot(state="merged")
            from vibe.app_server._pull_request_cache import pull_request_cache

            pull_request_cache().refresh([artifact.external_key], full=True)
            update = await asyncio.wait_for(updates.get(), timeout=5)
        finally:
            unsubscribe()
            await _close_cache()

        assert update.artifact.viewed_at is not None
        assert update.artifact.details is not None
        assert update.artifact.details.state == "merged"

    @pytest.mark.asyncio
    async def test_nothing_is_read_with_pr_monitoring_off(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        session_dir = tmp_path / "unified" / SESSION_ID
        session_dir.mkdir(parents=True)
        _write_metadata(session_dir, artifacts=[_github_artifact()])
        github.snapshot = _snapshot(state="merged")
        host = _artifact_host(tmp_path, pr_monitoring=False)
        unsubscribe = host.subscribe_artifacts(lambda method, params: None)

        await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        await host.sync_artifacts(ArtifactsSyncParams(session_id=SESSION_ID))
        unsubscribe()
        await _close_cache()

        assert github.reads == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enabled", [True, False])
    async def test_set_auto_merge_answers_with_githubs_state(
        self,
        tmp_path: Path,
        github: _GitHub,
        monkeypatch: pytest.MonkeyPatch,
        enabled: bool,
    ) -> None:
        artifact = _stored_github_artifact(tmp_path)
        calls: list[tuple[str, int, bool]] = []

        def set_auto_merge(gh_path, host, ref, *, enabled):
            calls.append((host, ref.number, enabled))
            github.snapshot = _snapshot(is_auto_merge_enabled=enabled)

        _patch_set_auto_merge(monkeypatch, set_auto_merge)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)

        try:
            response = await host.run_artifact_action(
                ArtifactsRunActionParams(
                    session_id=SESSION_ID,
                    artifact_id=artifact.id,
                    action=SetAutoMergeArtifactAction(enabled=enabled),
                )
            )
        finally:
            await _close_cache()

        assert calls == [("github.com", 123, enabled)]
        assert response.artifact.details is not None
        assert response.artifact.details.is_auto_merge_enabled is enabled

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_auto_merge_enabled", [False, True, None])
    async def test_the_listing_says_whether_auto_merge_is_on_where_it_applies(
        self, tmp_path: Path, github: _GitHub, is_auto_merge_enabled: bool | None
    ) -> None:
        from vibe.app_server._pull_request_cache import pull_request_cache

        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = _snapshot(is_auto_merge_enabled=is_auto_merge_enabled)
        host = _artifact_host(tmp_path, pr_monitoring=True)
        try:
            assert artifact.details is not None
            await pull_request_cache().read_now(artifact.external_key, artifact.details)
            listed = await host.list_artifacts(
                ArtifactsListParams(session_id=SESSION_ID)
            )
        finally:
            await _close_cache()

        wire = listed.model_dump(mode="json", by_alias=True, exclude_none=True)
        assert "viewer" not in wire
        assert wire["artifacts"][0]["details"].get("isAutoMergeEnabled") is (
            is_auto_merge_enabled
        )

    @pytest.mark.asyncio
    async def test_set_auto_merge_answers_with_the_read_back_not_the_request(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = _snapshot(is_auto_merge_enabled=False)
        _patch_set_auto_merge(monkeypatch, lambda gh_path, host, ref, *, enabled: None)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)

        try:
            response = await host.run_artifact_action(
                ArtifactsRunActionParams(
                    session_id=SESSION_ID,
                    artifact_id=artifact.id,
                    action=SetAutoMergeArtifactAction(enabled=True),
                )
            )
        finally:
            await _close_cache()

        assert response.artifact.details is not None
        assert response.artifact.details.is_auto_merge_enabled is False

    @pytest.mark.asyncio
    async def test_set_auto_merge_answers_with_the_change_when_the_read_back_fails(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.app_server._pull_request_cache import pull_request_cache

        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = None
        _patch_set_auto_merge(monkeypatch, lambda gh_path, host, ref, *, enabled: None)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)

        try:
            response = await host.run_artifact_action(
                ArtifactsRunActionParams(
                    session_id=SESSION_ID,
                    artifact_id=artifact.id,
                    action=SetAutoMergeArtifactAction(enabled=True),
                )
            )
            due = pull_request_cache()._due.get(artifact.external_key)
        finally:
            await _close_cache()

        assert github.reads == 1
        assert response.artifact.details is not None
        assert response.artifact.details.is_auto_merge_enabled is True
        assert due == "full"

    @pytest.mark.asyncio
    async def test_set_auto_merge_waits_for_the_previous_change_of_the_same_pr(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        artifact = _stored_github_artifact(tmp_path)
        first_write_started = threading.Event()
        release_first_write = threading.Event()
        writes: list[bool] = []

        def set_auto_merge(gh_path, host, ref, *, enabled):
            writes.append(enabled)
            if enabled:
                first_write_started.set()
                release_first_write.wait(timeout=5)
            github.snapshot = _snapshot(is_auto_merge_enabled=enabled)

        _patch_set_auto_merge(monkeypatch, set_auto_merge)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)

        def change(enabled: bool) -> Any:
            return host.run_artifact_action(
                ArtifactsRunActionParams(
                    session_id=SESSION_ID,
                    artifact_id=artifact.id,
                    action=SetAutoMergeArtifactAction(enabled=enabled),
                )
            )

        try:
            turn_on = asyncio.create_task(change(True))
            await asyncio.to_thread(first_write_started.wait, 5)
            turn_off = asyncio.create_task(change(False))
            await asyncio.sleep(0.1)
            assert writes == [True]
            release_first_write.set()
            on, off = await asyncio.gather(turn_on, turn_off)
        finally:
            release_first_write.set()
            await _close_cache()

        assert writes == [True, False]
        assert on.artifact.details is not None
        assert on.artifact.details.is_auto_merge_enabled is True
        assert off.artifact.details is not None
        assert off.artifact.details.is_auto_merge_enabled is False

    @pytest.mark.asyncio
    async def test_a_later_change_waits_for_the_earlier_read_back(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        from vibe.app_server import _pull_request_cache as cache_module

        artifact = _stored_github_artifact(tmp_path)
        read_back_started = threading.Event()
        release_read_back = threading.Event()
        hold_next_read = threading.Event()
        writes: list[bool] = []

        def set_auto_merge(gh_path, host, ref, *, enabled):
            writes.append(enabled)
            github.snapshot = _snapshot(is_auto_merge_enabled=enabled)
            if enabled:
                hold_next_read.set()

        def full(*args, **kwargs):
            if hold_next_read.is_set():
                hold_next_read.clear()
                read_back_started.set()
                release_read_back.wait(timeout=5)
            return github.full(*args, **kwargs)

        _patch_set_auto_merge(monkeypatch, set_auto_merge)
        monkeypatch.setattr(cache_module, "read_github_pull_requests", full)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)

        def change(enabled: bool) -> Any:
            return host.run_artifact_action(
                ArtifactsRunActionParams(
                    session_id=SESSION_ID,
                    artifact_id=artifact.id,
                    action=SetAutoMergeArtifactAction(enabled=enabled),
                )
            )

        try:
            turn_on = asyncio.create_task(change(True))
            await asyncio.to_thread(read_back_started.wait, 5)
            turn_off = asyncio.create_task(change(False))
            await asyncio.sleep(0.2)
            assert writes == [True]
            release_read_back.set()
            on, off = await asyncio.gather(turn_on, turn_off)
        finally:
            release_read_back.set()
            await _close_cache()

        assert writes == [True, False]
        assert on.artifact.details is not None
        assert on.artifact.details.is_auto_merge_enabled is True
        assert off.artifact.details is not None
        assert off.artifact.details.is_auto_merge_enabled is False

    @pytest.mark.asyncio
    async def test_set_auto_merge_waits_out_a_rate_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.core.git.forge_sync import RateLimitedSyncError

        artifact = _stored_github_artifact(tmp_path)
        writes: list[bool] = []

        def rate_limited(gh_path, host, ref, *, enabled):
            writes.append(enabled)
            raise RateLimitedSyncError("rate limited", reset_at=time.time() + 600)

        _patch_set_auto_merge(monkeypatch, rate_limited)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)
        params = ArtifactsRunActionParams(
            session_id=SESSION_ID,
            artifact_id=artifact.id,
            action=SetAutoMergeArtifactAction(enabled=True),
        )

        try:
            for _ in range(2):
                with pytest.raises(RequestFailure) as raised:
                    await host.run_artifact_action(params)
                assert raised.value.code == ProtocolErrorCode.INTERNAL_ERROR
        finally:
            await _close_cache()

        assert writes == [True]

    @pytest.mark.asyncio
    async def test_a_click_queued_behind_a_rate_limited_write_does_not_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        from vibe.core.git.forge_sync import RateLimitedSyncError

        artifact = _stored_github_artifact(tmp_path)
        first_write_started = threading.Event()
        release_first_write = threading.Event()
        writes: list[bool] = []

        def rate_limited(gh_path, host, ref, *, enabled):
            writes.append(enabled)
            first_write_started.set()
            release_first_write.wait(timeout=5)
            raise RateLimitedSyncError("rate limited", reset_at=time.time() + 600)

        _patch_set_auto_merge(monkeypatch, rate_limited)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)

        def change(enabled: bool) -> Any:
            return host.run_artifact_action(
                ArtifactsRunActionParams(
                    session_id=SESSION_ID,
                    artifact_id=artifact.id,
                    action=SetAutoMergeArtifactAction(enabled=enabled),
                )
            )

        try:
            turn_on = asyncio.create_task(change(True))
            await asyncio.to_thread(first_write_started.wait, 5)
            turn_off = asyncio.create_task(change(False))
            await asyncio.sleep(0.1)
            release_first_write.set()
            results = await asyncio.gather(turn_on, turn_off, return_exceptions=True)
        finally:
            release_first_write.set()
            await _close_cache()

        assert writes == [True]
        assert all(isinstance(result, RequestFailure) for result in results)

    @pytest.mark.asyncio
    async def test_set_auto_merge_passes_githubs_refusal_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.core.git.forge_sync import GitHubRefusedError

        artifact = _stored_github_artifact(tmp_path)

        def refuse(gh_path, host, ref, *, enabled):
            raise GitHubRefusedError("Pull request is in clean status")

        _patch_set_auto_merge(monkeypatch, refuse)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)

        try:
            with pytest.raises(RequestFailure, match="clean status") as raised:
                await host.run_artifact_action(
                    ArtifactsRunActionParams(
                        session_id=SESSION_ID,
                        artifact_id=artifact.id,
                        action=SetAutoMergeArtifactAction(enabled=True),
                    )
                )
        finally:
            await _close_cache()
        assert raised.value.code == ProtocolErrorCode.INVALID_REQUEST

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pr_monitoring", "auto_fix", "artifact_id", "code"),
        [
            (False, True, "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5c", "invalid_request"),
            (True, False, "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5c", "invalid_request"),
            (True, True, "no-such-artifact", "not_found"),
        ],
    )
    async def test_set_auto_merge_refuses_without_a_github_read(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pr_monitoring: bool,
        auto_fix: bool,
        artifact_id: str,
        code: str,
    ) -> None:
        _stored_github_artifact(tmp_path)
        _patch_set_auto_merge(
            monkeypatch, Mock(side_effect=AssertionError("GitHub must not be called"))
        )
        host = _artifact_host(tmp_path, pr_monitoring=pr_monitoring, auto_fix=auto_fix)

        with pytest.raises(SessionBackendError) as raised:
            await host.run_artifact_action(
                ArtifactsRunActionParams(
                    session_id=SESSION_ID,
                    artifact_id=artifact_id,
                    action=SetAutoMergeArtifactAction(enabled=True),
                )
            )
        assert raised.value.code == code

    @pytest.mark.asyncio
    async def test_set_auto_merge_follows_an_attached_sessions_own_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The host's config allows PR monitoring; the attached session's
        # project config turns it off.
        _patch_set_auto_merge(
            monkeypatch, Mock(side_effect=AssertionError("GitHub must not be called"))
        )
        adapter = _artifact_adapter(tmp_path, pr_monitoring=False, auto_fix=True)
        adapter._artifact_service._session_dir.mkdir(parents=True, exist_ok=True)
        artifact = _seed_service_with_artifact(adapter._artifact_service)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)
        host._adapters[SESSION_ID] = adapter

        with pytest.raises(SessionBackendError) as raised:
            await host.run_artifact_action(
                ArtifactsRunActionParams(
                    session_id=SESSION_ID,
                    artifact_id=artifact.id,
                    action=SetAutoMergeArtifactAction(enabled=False),
                )
            )
        assert raised.value.code == "invalid_request"

    @pytest.mark.asyncio
    async def test_set_auto_merge_refuses_a_merged_pull_request(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.app_server._pull_request_cache import pull_request_cache

        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = _snapshot(state="merged")
        _patch_set_auto_merge(
            monkeypatch, Mock(side_effect=AssertionError("GitHub must not be called"))
        )
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)
        try:
            assert artifact.details is not None
            await pull_request_cache().read_now(artifact.external_key, artifact.details)
            with pytest.raises(RequestFailure) as raised:
                await host.run_artifact_action(
                    ArtifactsRunActionParams(
                        session_id=SESSION_ID,
                        artifact_id=artifact.id,
                        action=SetAutoMergeArtifactAction(enabled=True),
                    )
                )
        finally:
            await _close_cache()
        assert raised.value.code == ProtocolErrorCode.INVALID_REQUEST

    @pytest.mark.asyncio
    async def test_turning_monitoring_off_drops_every_listed_session_watch(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        """The catalogue channel's watches end at the next listing once
        monitoring is off, for every session it listed, instead of polling
        until the client unsubscribes.
        """
        from vibe.app_server._pull_request_cache import pull_request_cache

        other_session_id = "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5f"
        first = _github_artifact()
        second = first.model_copy(
            update={
                "id": "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a60",
                "session_id": other_session_id,
                "external_key": "github.com/mistralai/vibe/pull/124",
            }
        )
        for session_id, artifact in ((SESSION_ID, first), (other_session_id, second)):
            session_dir = tmp_path / "unified" / session_id
            session_dir.mkdir(parents=True)
            _write_metadata(session_dir, artifacts=[artifact], session_id=session_id)
        monitoring = {"on": True}
        host = _artifact_host(tmp_path, pr_monitoring=lambda: monitoring["on"])
        unsubscribe = host.subscribe_artifacts(lambda method, params: None)
        try:
            await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
            await host.list_artifacts(ArtifactsListParams(session_id=other_session_id))
            assert {first.external_key, second.external_key} <= (
                pull_request_cache()._watched_keys()
            )

            monitoring["on"] = False
            await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))

            watched = pull_request_cache()._watched_keys()
            assert first.external_key not in watched
            assert second.external_key not in watched
        finally:
            unsubscribe()
            await _close_cache()

    @pytest.mark.asyncio
    async def test_attached_session_delegates_to_the_live_service(
        self, tmp_path: Path
    ) -> None:
        """A session attached on this channel answers from its live service,
        so markViewed announces the update on the session's event stream.
        """
        session_dir = tmp_path / "sessions" / SESSION_ID
        session_dir.mkdir(parents=True)
        _write_metadata(session_dir)
        service = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        emitted: list[str] = []

        async def emit_updated(updated: SessionArtifact) -> None:
            emitted.append(updated.id)

        handler = ArtifactRequestHandler(
            service, _require_session, emit_updated=emit_updated
        )
        adapter = Mock()
        adapter._closed = False
        adapter._artifact_handler = lambda: handler
        host = _artifact_host(tmp_path)
        host._adapters[SESSION_ID] = cast(Any, adapter)

        response = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert len(response.artifacts) == 1

        (artifact,) = service.list_artifacts()
        await host.mark_artifacts_viewed(
            ArtifactsMarkViewedParams(session_id=SESSION_ID, artifact_ids=[artifact.id])
        )
        assert emitted == [artifact.id]
        assert service.list_artifacts()[0].viewed_at is not None

    @pytest.mark.asyncio
    async def test_sync_of_an_attached_session_refreshes_its_pull_requests(
        self, tmp_path: Path
    ) -> None:
        # The attached session announces the reads on its own event stream.
        adapter = Mock()
        adapter._closed = False
        host = _artifact_host(tmp_path, pr_monitoring=True)
        host._adapters[SESSION_ID] = cast(Any, adapter)

        await host.sync_artifacts(ArtifactsSyncParams(session_id=SESSION_ID))

        # A client asked: the cheap check first, not a full read.
        adapter.refresh_pull_requests.assert_called_once_with(full=False)


# ---------------------------------------------------------------------------
# Telemetry: vibe.artifact_* emission.
# ---------------------------------------------------------------------------


def _telemetry_service(session_dir: Path) -> SessionArtifactService:
    """A service wired to a real SessionTelemetry over a mocked transport.

    The autouse ``telemetry_events`` fixture patches
    ``TelemetryClient.send_telemetry_event``, so events land in that list.
    """
    client = TelemetryClient(
        config_getter=lambda: build_test_vibe_config(enable_telemetry=True),
        harness_backend=ExperimentSurface.UNIFIED,
    )
    return SessionArtifactService(
        session_id=SESSION_ID,
        session_dir=session_dir,
        telemetry=SessionTelemetry(client, model="m1"),
    )


def _artifact_events(
    telemetry_events: list[dict[str, Any]], event_name: str
) -> list[dict[str, Any]]:
    return [e for e in telemetry_events if e["event_name"] == event_name]


class TestServiceTelemetry:
    """``vibe.artifact_*`` emission from ``SessionArtifactService``."""

    @pytest.mark.asyncio
    async def test_detected_and_created_emitted(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.cli_binary_source",
            lambda _name: "system",
        )
        service = _telemetry_service(session_dir)

        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed", message_id="msg-1"
        )

        (detected,) = _artifact_events(telemetry_events, "vibe.artifact_detected")
        props = detected["properties"]
        assert props["provider"] == "github"
        assert props["cli_source"] == "system"
        assert props["command_matched"] is True
        assert props["message_id"] == "msg-1"

        (created,) = _artifact_events(telemetry_events, "vibe.artifact_created")
        props = created["properties"]
        assert props["provider"] == "github"
        assert props["is_draft"] is False
        assert props["host_type"] == "github_com"
        assert props["repo_id_resolved"] is False
        # The provider read fails in these tests: no title yet.
        assert props["has_title"] is False
        assert props["message_id"] == "msg-1"
        assert props["source"] == "detected"

    @pytest.mark.asyncio
    async def test_detected_without_created_when_no_url(
        self, session_dir: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        """Detection fires before URL extraction — a miss still counts."""
        service = _telemetry_service(session_dir)

        artifact = await service.on_shell_effect(
            GH_COMMAND, "no url here", "", "completed"
        )
        assert artifact == []
        (detected,) = _artifact_events(telemetry_events, "vibe.artifact_detected")
        assert detected["properties"]["provider"] == "github"
        assert _artifact_events(telemetry_events, "vibe.artifact_created") == []

    @pytest.mark.asyncio
    async def test_no_events_for_non_pr_command(
        self, session_dir: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        service = _telemetry_service(session_dir)

        await service.on_shell_effect("ls -la", "file.txt\n", "", "completed")

        assert telemetry_events == []

    @pytest.mark.asyncio
    async def test_no_telemetry_surface_emits_nothing(
        self, service: SessionArtifactService, telemetry_events: list[dict[str, Any]]
    ) -> None:
        """The service built without telemetry (unit tests, other callers)."""
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert telemetry_events == []

    @pytest.mark.asyncio
    async def test_duplicate_emits_detected_but_not_created(
        self, session_dir: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        """detected counts interceptions, created counts artifacts — the gap
        is the duplicate rate.
        """
        service = _telemetry_service(session_dir)

        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert len(_artifact_events(telemetry_events, "vibe.artifact_detected")) == 2
        assert len(_artifact_events(telemetry_events, "vibe.artifact_created")) == 1

    @pytest.mark.asyncio
    async def test_mark_viewed_emitted(
        self, session_dir: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        """vibe.artifact_mark_viewed fires per markViewed call, counting the
        requested ids and how many were already viewed.
        """
        service = _telemetry_service(session_dir)
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )

        await service.mark_viewed([artifact.id, "unknown-id"])
        (viewed,) = _artifact_events(telemetry_events, "vibe.artifact_mark_viewed")
        props = viewed["properties"]
        assert props["nb_artifacts"] == 2
        assert props["nb_already_viewed"] == 0

        await service.mark_viewed([artifact.id])
        (_, again) = _artifact_events(telemetry_events, "vibe.artifact_mark_viewed")
        props = again["properties"]
        assert props["nb_artifacts"] == 1
        assert props["nb_already_viewed"] == 1

    @pytest.mark.asyncio
    async def test_created_payload_gitlab_draft_enterprise_with_repo_id(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=4242),
        )
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.cli_binary_source",
            lambda _name: "bundled",
        )
        service = _telemetry_service(session_dir)

        [artifact] = await service.on_shell_effect(
            "glab mr create --draft -t 'Add feature'",
            "https://gitlab.mycompany.com/team/project/-/merge_requests/7\n",
            "",
            "completed",
        )

        (detected,) = _artifact_events(telemetry_events, "vibe.artifact_detected")
        assert detected["properties"]["provider"] == "gitlab"
        assert detected["properties"]["cli_source"] == "bundled"
        (created,) = _artifact_events(telemetry_events, "vibe.artifact_created")
        props = created["properties"]
        assert props["provider"] == "gitlab"
        assert props["is_draft"] is True
        assert props["host_type"] == "enterprise"
        assert props["repo_id_resolved"] is True
        # The provider read fails in these tests: no title yet.
        assert props["has_title"] is False

    @pytest.mark.asyncio
    async def test_created_payload_gitlab_repo_id_unresolved(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=None),
        )
        service = _telemetry_service(session_dir)

        await service.on_shell_effect(GLAB_COMMAND, GLAB_STDOUT, "", "completed")

        (created,) = _artifact_events(telemetry_events, "vibe.artifact_created")
        props = created["properties"]
        assert props["host_type"] == "gitlab_com"
        assert props["repo_id_resolved"] is False
        assert props["is_draft"] is False

    @pytest.mark.asyncio
    async def test_detection_failed_command_parse(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom(_command: str) -> None:
            raise RuntimeError("parse exploded")

        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.is_pr_creation_command", boom
        )
        service = _telemetry_service(session_dir)

        with pytest.raises(RuntimeError, match="parse exploded"):
            await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert _artifact_events(telemetry_events, "vibe.artifact_detected") == []
        (failed,) = _artifact_events(telemetry_events, "vibe.artifact_detection_failed")
        props = failed["properties"]
        assert props["error_type"] == "RuntimeError"
        assert props["provider"] == "unknown"
        assert props["stage"] == "command_parse"

    @pytest.mark.asyncio
    async def test_detection_failed_output_extract(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom(
            _stdout: str,
            _stderr: str,
            provider: str | None = None,
            limit: int | None = None,
            from_start: bool = False,
        ) -> None:
            raise ValueError("output exploded")

        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.extract_prs_from_output", boom
        )
        service = _telemetry_service(session_dir)

        with pytest.raises(ValueError, match="output exploded"):
            await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        # The command matched, so detection fired before the extraction failed.
        assert len(_artifact_events(telemetry_events, "vibe.artifact_detected")) == 1
        (failed,) = _artifact_events(telemetry_events, "vibe.artifact_detection_failed")
        props = failed["properties"]
        assert props["error_type"] == "ValueError"
        assert props["provider"] == "github"
        assert props["stage"] == "output_extract"

    @pytest.mark.asyncio
    async def test_detection_failed_repo_id_resolve(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(side_effect=TimeoutError("glab timed out")),
        )
        service = _telemetry_service(session_dir)

        with pytest.raises(TimeoutError, match="glab timed out"):
            await service.on_shell_effect(GLAB_COMMAND, GLAB_STDOUT, "", "completed")

        (failed,) = _artifact_events(telemetry_events, "vibe.artifact_detection_failed")
        props = failed["properties"]
        assert props["error_type"] == "TimeoutError"
        assert props["provider"] == "gitlab"
        assert props["stage"] == "repo_id_resolve"

    @pytest.mark.asyncio
    async def test_persist_failure_still_creates_and_reports(
        self, session_dir: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        """B9: a corrupted meta.json → artifact kept, created emitted, failure
        reported at the persist stage (and the error does not propagate).
        """
        (session_dir / "meta.json").write_text("not json {{{", encoding="utf-8")
        service = _telemetry_service(session_dir)

        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        assert len(service.list_artifacts()) == 1
        assert len(_artifact_events(telemetry_events, "vibe.artifact_created")) == 1
        (failed,) = _artifact_events(telemetry_events, "vibe.artifact_detection_failed")
        props = failed["properties"]
        assert props["error_type"] == "JSONDecodeError"
        assert props["provider"] == "github"
        assert props["stage"] == "persist"


class TestAdapterTelemetry:
    """The adapter wires its SessionTelemetry into the artifact service."""

    @pytest.mark.asyncio
    async def test_drain_emits_detected_and_created(
        self, tmp_path: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._collect_pending_shell_effects(
            _state_with_entries(
                _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)
            )
        )

        await adapter._drain_pending_shell_effects()

        assert len(_artifact_events(telemetry_events, "vibe.artifact_detected")) == 1
        assert len(_artifact_events(telemetry_events, "vibe.artifact_created")) == 1
        assert (
            _artifact_events(telemetry_events, "vibe.artifact_detection_failed") == []
        )


def _snapshot(
    *,
    state: str = "open",
    is_in_merge_queue: bool = False,
    is_auto_merge_enabled: bool | None = None,
    title: str = "Fix login",
    checks: ChecksSummary | None = None,
    review_decision: Literal["APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"]
    | None = None,
    merge_status: Literal["unknown", "mergeable", "blocked", "conflicting"]
    | None = None,
    optional_checks_state: Literal["pass", "fail", "pending", "none"] | None = None,
):
    """A provider snapshot matching the default test artifact."""
    from vibe.core.git.forge_sync import PullRequestSnapshot

    return PullRequestSnapshot(
        state=state,  # type: ignore[arg-type]
        is_in_merge_queue=is_in_merge_queue,
        is_auto_merge_enabled=is_auto_merge_enabled,
        title=title,
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        created_at="2026-10-20T10:00:00+00:00",
        closed_at=None,
        merged_at=None,
        merge_commit_sha=None,
        checks=checks,
        optional_checks_state=optional_checks_state,
        review_decision=review_decision,
        merge_status=merge_status,
    )


def _stored_github_artifact(tmp_path: Path) -> GitHubPullRequestArtifact:
    session_dir = tmp_path / "unified" / SESSION_ID
    session_dir.mkdir(parents=True)
    artifact = _github_artifact()
    _write_metadata(session_dir, artifacts=[artifact])
    return artifact


def _patch_set_auto_merge(
    monkeypatch: pytest.MonkeyPatch, set_auto_merge: Callable[..., None]
) -> None:
    monkeypatch.setattr(
        "vibe.app_server._pull_request_cache.set_github_auto_merge", set_auto_merge
    )


async def _close_cache() -> None:
    from vibe.app_server._pull_request_cache import pull_request_cache

    await pull_request_cache().aclose()


def _seed_service_with_artifact(service: SessionArtifactService) -> SessionArtifact:
    """Load the default GitHub artifact into the service (as persisted)."""
    artifact = _github_artifact()
    metadata = _write_metadata(service._session_dir, artifacts=[artifact])
    service.load(metadata)
    return artifact


class TestReopenDetection:
    """`gh pr reopen` / `glab mr reopen` produce no URL: the coordinates
    resolve from the session checkout's remote.
    """

    @pytest.mark.asyncio
    async def test_reopen_resolves_coordinates_from_remote(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        fake_repo = MagicMock()
        fake_repo.status.return_value.repo_url = (
            "https://github.com/mistralai/dashboard.git"
        )
        fake_repo.__enter__ = MagicMock(return_value=fake_repo)
        fake_repo.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.WorktreeRepository",
            MagicMock(open=MagicMock(return_value=fake_repo)),
        )

        [artifact] = await service.on_shell_effect(
            "gh pr reopen 67176",
            "✓ Reopened pull request mistralai/dashboard#67176 (Fix bug)\n",
            "",
            "completed",
            cwd="/repo",
        )
        assert artifact.external_url == (
            "https://github.com/mistralai/dashboard/pull/67176"
        )
        assert artifact.external_key == "github.com/mistralai/dashboard/pull/67176"
        assert artifact.display_title is None
        assert artifact.details is not None
        assert artifact.details.state == "open"

    @pytest.mark.asyncio
    async def test_reopen_number_only_output_resolves_owner_and_repo(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        fake_repo = MagicMock()
        fake_repo.status.return_value.repo_url = (
            "https://github.com/mistralai/dashboard.git"
        )
        fake_repo.__enter__ = MagicMock(return_value=fake_repo)
        fake_repo.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.WorktreeRepository",
            MagicMock(open=MagicMock(return_value=fake_repo)),
        )

        [artifact] = await service.on_shell_effect(
            "gh pr reopen 67176", "reopened #67176\n", "", "completed", cwd="/repo"
        )
        assert artifact.external_url == (
            "https://github.com/mistralai/dashboard/pull/67176"
        )

    @pytest.mark.asyncio
    async def test_reopen_without_checkout_is_skipped(
        self, service: SessionArtifactService
    ):
        artifact = await service.on_shell_effect(
            "gh pr reopen 67176",
            "✓ Reopened pull request mistralai/dashboard#67176\n",
            "",
            "completed",
            cwd=None,
        )
        assert artifact == []


_CHECKED_OUT = DetectedPullRequest(
    provider="github",
    url="https://github.com/mistralai/dashboard/pull/42",
    host="github.com",
    owner="mistralai",
    repo="dashboard",
    number=42,
)


def _patch_checkout_resolution(
    monkeypatch: pytest.MonkeyPatch, resolved: DetectedPullRequest | None
) -> AsyncMock:
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(
        "vibe.app_server._session_artifacts.resolve_checked_out_pr", resolve
    )
    return resolve


class TestCheckoutDetection:
    @pytest.mark.asyncio
    async def test_checkout_is_resolved_in_the_session_checkout(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        [artifact] = await service.on_shell_effect(
            "gh pr checkout 42",
            "Switched to branch 'fix/login'\n",
            "",
            "completed",
            cwd="/repo",
            returncode=0,
        )

        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="github", ref="42"), "/repo"
        )
        assert isinstance(artifact, GitHubPullRequestArtifact)
        assert artifact.external_url == "https://github.com/mistralai/dashboard/pull/42"
        assert artifact.external_key == "github.com/mistralai/dashboard/pull/42"
        assert [a.id for a in service.list_artifacts()] == [artifact.id]

    @pytest.mark.asyncio
    async def test_checkout_without_an_exit_code_is_recorded(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        [artifact] = await service.on_shell_effect(
            "gh pr checkout 42", "", "", "completed", cwd="/repo", returncode=None
        )

        assert artifact.external_key == "github.com/mistralai/dashboard/pull/42"

    @pytest.mark.asyncio
    async def test_checkout_by_url_needs_no_checkout(
        self, service: SessionArtifactService
    ):
        [artifact] = await service.on_shell_effect(
            "gh pr checkout https://github.com/mistralai/vibe/pull/123",
            "",
            "",
            "completed",
            cwd=None,
            returncode=0,
        )

        assert artifact.external_key == "github.com/mistralai/vibe/pull/123"
        assert artifact.external_url == "https://github.com/mistralai/vibe/pull/123"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "returncode"), [("completed", 1), ("failed", 1), ("failed", None)]
    )
    async def test_unsuccessful_checkout_records_nothing(
        self,
        service: SessionArtifactService,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        returncode: int | None,
    ):
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        created = await service.on_shell_effect(
            "gh pr checkout 42",
            "",
            "GraphQL: Could not resolve to a PullRequest with the number of 42.",
            status,
            cwd="/repo",
            returncode=returncode,
        )

        assert created == []
        assert service.list_artifacts() == []
        resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unresolved_checkout_records_nothing(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_checkout_resolution(monkeypatch, None)

        created = await service.on_shell_effect(
            "gh pr checkout fix/login", "", "", "completed", cwd="/repo", returncode=0
        )

        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="github", ref="fix/login"), "/repo"
        )
        assert created == []
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_checkout_in_a_creation_command_is_recorded_too(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        created = await service.on_shell_effect(
            f"{GH_COMMAND} --draft && gh pr checkout 42",
            GH_STDOUT,
            "",
            "completed",
            cwd="/repo",
            returncode=0,
        )

        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="github", ref="42"), "/repo"
        )
        assert [
            (a.external_key, a.details.state if a.details else None) for a in created
        ] == [
            ("github.com/mistralai/vibe/pull/123", "draft"),
            ("github.com/mistralai/dashboard/pull/42", "open"),
        ]

    @pytest.mark.asyncio
    async def test_checkout_of_a_recorded_pr_is_not_recorded_again(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        [created] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        _patch_checkout_resolution(
            monkeypatch,
            DetectedPullRequest(
                provider="github",
                url="https://github.com/mistralai/vibe/pull/123",
                host="github.com",
                owner="mistralai",
                repo="vibe",
                number=123,
            ),
        )

        checked_out = await service.on_shell_effect(
            "gh pr checkout 123", "", "", "completed", cwd="/repo", returncode=0
        )

        assert checked_out == []
        assert [a.id for a in service.list_artifacts()] == [created.id]

    @pytest.mark.asyncio
    async def test_checkout_telemetry_says_checked_out_and_detects_nothing(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ):
        _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)
        service = _telemetry_service(session_dir)

        await service.on_shell_effect(
            "gh pr checkout 42",
            "",
            "",
            "completed",
            message_id="msg-1",
            cwd="/repo",
            returncode=0,
        )

        assert _artifact_events(telemetry_events, "vibe.artifact_detected") == []
        (created,) = _artifact_events(telemetry_events, "vibe.artifact_created")
        assert created["properties"]["source"] == "checked_out"
        assert created["properties"]["message_id"] == "msg-1"


def _patch_checkout_remote(monkeypatch: pytest.MonkeyPatch, remote_url: str) -> None:
    fake_repo = MagicMock()
    fake_repo.status.return_value.repo_url = remote_url
    fake_repo.__enter__ = MagicMock(return_value=fake_repo)
    fake_repo.__exit__ = MagicMock(return_value=False)
    monkeypatch.setattr(
        "vibe.app_server._session_artifacts.WorktreeRepository",
        MagicMock(open=MagicMock(return_value=fake_repo)),
    )


def _patch_branch_resolution(
    monkeypatch: pytest.MonkeyPatch, resolved: DetectedPullRequest | None
) -> AsyncMock:
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(
        "vibe.app_server._session_artifacts.resolve_own_branch_pr", resolve
    )
    return resolve


def _patch_push_remote(monkeypatch: pytest.MonkeyPatch, push_url: str) -> None:
    fake_repo = MagicMock()
    fake_repo.pushes_to = lambda _branch, repository: names_github_repository(
        push_url, repository
    )
    fake_repo.__enter__ = MagicMock(return_value=fake_repo)
    fake_repo.__exit__ = MagicMock(return_value=False)
    monkeypatch.setattr(
        "vibe.app_server._session_artifacts.GitRepo",
        MagicMock(open=MagicMock(return_value=fake_repo)),
    )


def _patch_continued_checkout(
    monkeypatch: pytest.MonkeyPatch,
    resolved: DetectedPullRequest | None,
    *,
    remote_url: str = "git@github.com:mistralai/dashboard.git",
    push_url: str = "git@github.com:mistralai/dashboard.git",
) -> AsyncMock:
    _patch_checkout_remote(monkeypatch, remote_url)
    _patch_push_remote(monkeypatch, push_url)
    return _patch_branch_resolution(monkeypatch, resolved)


class TestContinuedBranch:
    @pytest.mark.asyncio
    async def test_the_branch_is_resolved_in_the_worktree(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_continued_checkout(monkeypatch, _CHECKED_OUT)

        [artifact] = await service.on_branch_continued("fix/login", "/worktree")

        resolve.assert_awaited_once_with("github", "fix/login", "/worktree")
        assert artifact.external_key == "github.com/mistralai/dashboard/pull/42"
        assert [a.id for a in service.list_artifacts()] == [artifact.id]
        assert service.opened_by_session(artifact.external_key) == "continued"

    @pytest.mark.asyncio
    async def test_telemetry_reports_a_continued_branch_as_checked_out(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ):
        _patch_continued_checkout(monkeypatch, _CHECKED_OUT)
        service = _telemetry_service(session_dir)

        await service.on_branch_continued("fix/login", "/worktree")

        (created,) = _artifact_events(telemetry_events, "vibe.artifact_created")
        assert created["properties"]["source"] == "checked_out"

    @pytest.mark.asyncio
    async def test_the_branch_of_the_worktree_a_session_opens_in_is_listed_without_automation_defaults(
        self,
        session_dir: Path,
        telemetry_events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ):
        _patch_continued_checkout(monkeypatch, _CHECKED_OUT)
        service = _telemetry_service(session_dir)

        [artifact] = await service.on_branch_continued(
            "fix/login", "/worktree", source="opened_in_worktree"
        )

        assert [a.id for a in service.list_artifacts()] == [artifact.id]
        assert service.opened_by_session(artifact.external_key) is None
        (created,) = _artifact_events(telemetry_events, "vibe.artifact_created")
        assert created["properties"]["source"] == "opened_in_worktree"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source", "remote_url", "state", "head", "fresh", "lookups"),
        [
            (
                "opened_in_worktree",
                "git@github.com:mistralai/dashboard.git",
                "open",
                "mistralai/dashboard",
                True,
                1,
            ),
            (
                "opened_in_worktree",
                "git@github.com:mistralai/dashboard.git",
                "merged",
                "mistralai/dashboard",
                True,
                2,
            ),
            (
                "opened_in_worktree",
                "git@github.com:mistralai/dashboard.git",
                None,
                "mistralai/dashboard",
                True,
                2,
            ),
            (
                "opened_in_worktree",
                "git@github.com:someone/other.git",
                "open",
                "mistralai/dashboard",
                True,
                2,
            ),
            (
                "continued",
                "git@github.com:mistralai/dashboard.git",
                "open",
                "mistralai/dashboard",
                True,
                2,
            ),
            (
                "opened_in_worktree",
                "git@github.com:mistralai/dashboard.git",
                "open",
                "someone/dashboard",
                True,
                2,
            ),
            (
                "opened_in_worktree",
                "git@github.com:mistralai/dashboard.git",
                "open",
                "mistralai/dashboard",
                False,
                2,
            ),
        ],
        ids=[
            "open",
            "merged",
            "never-read",
            "other-repository",
            "continued",
            "fork",
            "stale",
        ],
    )
    async def test_a_worktree_branch_with_an_open_listed_pull_request_is_not_looked_up_again(
        self,
        session_dir: Path,
        github: _GitHub,
        monkeypatch: pytest.MonkeyPatch,
        source: Literal["continued", "opened_in_worktree"],
        remote_url: str,
        state: str | None,
        head: str | None,
        fresh: bool,
        lookups: int,
    ):
        if not fresh:
            monkeypatch.setattr(
                "vibe.app_server._session_artifacts.read_recently", lambda _entry: False
            )
        github.snapshot = (
            None
            if state is None
            else dataclasses.replace(_snapshot(state=state), source_repository=head)
        )
        resolve = _patch_continued_checkout(
            monkeypatch, _CHECKED_OUT, remote_url=remote_url
        )
        try:
            await SessionArtifactService(
                session_id=SESSION_ID, session_dir=session_dir
            ).on_branch_continued("fix/login", "/worktree", source=source)
            reopened = SessionArtifactService(
                session_id=SESSION_ID, session_dir=session_dir
            )
            reopened.load(SessionLoader.load_metadata(session_dir))

            await reopened.on_branch_continued("fix/login", "/worktree", source=source)
        finally:
            await _close_cache()

        assert resolve.await_count == lookups

    @pytest.mark.asyncio
    async def test_a_pull_request_of_a_repository_the_branch_is_not_pushed_to_is_ignored(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        _patch_continued_checkout(
            monkeypatch, _CHECKED_OUT, push_url="git@github.com:someone/dashboard.git"
        )

        assert await service.on_branch_continued("fix/login", "/worktree") == []
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_a_dismissed_pull_request_stays_dismissed(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        _patch_continued_checkout(monkeypatch, _CHECKED_OUT)
        [artifact] = await service.on_branch_continued("fix/login", "/worktree")
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        assert (
            await service.on_branch_continued(
                "fix/login", "/worktree", source="opened_in_worktree"
            )
            == []
        )
        assert service.list_artifacts() == []
        assert [a.id for a in service.list_dismissed()] == [artifact.id]

    @pytest.mark.asyncio
    async def test_a_gitlab_remote_resolves_with_glab(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_continued_checkout(
            monkeypatch, None, remote_url="https://gitlab.com/g/p.git"
        )

        assert await service.on_branch_continued("fix/login", "/worktree") == []
        resolve.assert_awaited_once_with("gitlab", "fix/login", "/worktree")

    @pytest.mark.asyncio
    async def test_another_forge_resolves_nothing(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_continued_checkout(
            monkeypatch, _CHECKED_OUT, remote_url="https://bitbucket.org/o/r.git"
        )

        assert await service.on_branch_continued("fix/login", "/worktree") == []
        resolve.assert_not_awaited()


class TestWireProjection:
    """The wire projection converts the storage checks model explicitly."""

    def test_to_public_artifact_with_checks(self):
        from vibe.app_server._session_artifacts import _to_public_checks
        from vibe.app_server.protocol import PublicChecksSummary
        from vibe.core.session.artifacts import ChecksSummary, CheckStatus

        checks = ChecksSummary(
            state="fail",
            checked_at="2026-10-21T15:11:56+00:00",
            checks=[
                CheckStatus(name="ci / test", status="fail", url="https://ci/1"),
                CheckStatus(name="lint", status="pass", url=""),
            ],
        )
        projected = _to_public_checks(checks)
        assert isinstance(projected, PublicChecksSummary)
        assert projected.state == "fail"
        assert projected.checked_at == "2026-10-21T15:11:56+00:00"
        assert projected.checks[0].name == "ci / test"

        # And the wire model accepts the projection (no model-class mismatch).
        details = PublicGitHubPullRequestDetails(
            repo_host="github.com",
            repo_owner="mistralai",
            repo_name="vibe",
            pull_request_number=123,
            state="open",
            source_branch="fix/login",
            target_branch="main",
            author="pierre",
            provider_created_at=None,
            provider_updated_at=None,
            provider_closed_at=None,
            provider_merged_at=None,
            merge_commit_sha=None,
            pr_status=None,
            checks=projected,
        )
        assert details.checks is not None
        assert details.checks.checks[1].status == "pass"

    def test_to_public_checks_none(self):
        from vibe.app_server._session_artifacts import _to_public_checks

        assert _to_public_checks(None) is None


def _stored_dismiss_host(tmp_path: Path) -> Any:
    host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)
    # The inert harness has no stored cwd to check the PRs' checkouts against.
    host._stored_auto_fixable = AsyncMock(return_value=[])
    return host


_NO_AUTOMATIONS = {
    "had_auto_fix": False,
    "had_archive_on_merge": False,
    "had_auto_merge": False,
}


class TestDismiss:
    @pytest.mark.asyncio
    async def test_a_dismissed_pr_leaves_the_session_and_is_saved(
        self, service: SessionArtifactService, session_dir: Path
    ) -> None:
        artifact = _seed_service_with_artifact(service)

        dismissed = await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        assert dismissed == artifact
        assert service.list_artifacts() == []
        assert service.watched() == []
        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert on_disk["artifacts"] == []
        assert [a["id"] for a in on_disk["dismissed_artifacts"]] == [artifact.id]
        reloaded = SessionArtifactService(
            session_id=SESSION_ID, session_dir=session_dir
        )
        reloaded.load(SessionMetadata.model_validate(on_disk))
        assert reloaded.list_artifacts() == []
        assert reloaded.find_dismissed(artifact.id) == artifact

    @pytest.mark.asyncio
    async def test_an_unknown_id_dismisses_nothing(
        self, service: SessionArtifactService
    ) -> None:
        artifact = _seed_service_with_artifact(service)

        assert await service.dismiss("no-such-artifact", **_NO_AUTOMATIONS) is None
        assert service.list_artifacts() == [artifact]

    @pytest.mark.asyncio
    async def test_two_dismisses_waiting_on_a_save_dismiss_once(
        self, session_dir: Path
    ) -> None:
        lock = asyncio.Lock()
        service = SessionArtifactService(
            session_id=SESSION_ID, session_dir=session_dir, metadata_lock=lock
        )
        artifact = _seed_service_with_artifact(service)

        async with lock:
            first = asyncio.create_task(service.dismiss(artifact.id, **_NO_AUTOMATIONS))
            second = asyncio.create_task(
                service.dismiss(artifact.id, **_NO_AUTOMATIONS)
            )
            await asyncio.sleep(0)

        assert await first == artifact
        assert await second is None
        assert service.list_dismissed() == [artifact]

    @pytest.mark.asyncio
    async def test_creating_the_pr_again_does_not_bring_it_back(
        self, service: SessionArtifactService
    ) -> None:
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        again = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert again == []
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_checking_the_pr_out_does_not_bring_it_back(
        self, service: SessionArtifactService
    ) -> None:
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        again = await service.on_shell_effect(
            "gh pr checkout https://github.com/mistralai/vibe/pull/123",
            "",
            "",
            "completed",
            cwd=None,
            returncode=0,
        )

        assert again == []
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_a_replacement_session_keeps_the_pr_dismissed(
        self, service: SessionArtifactService, tmp_path: Path
    ) -> None:
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)
        replacement_id = "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a99"
        replacement_dir = tmp_path / "sessions" / replacement_id
        replacement_dir.mkdir(parents=True)
        _write_metadata(replacement_dir, session_id=replacement_id)
        replacement = SessionArtifactService(
            session_id=replacement_id, session_dir=replacement_dir
        )

        await replacement.carry_dismissed(service.list_dismissed())
        again = await replacement.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )

        assert again == []
        [carried] = replacement.list_dismissed()
        assert carried.session_id == replacement_id
        assert carried.id != artifact.id
        on_disk = json.loads(
            (replacement_dir / "meta.json").read_text(encoding="utf-8")
        )
        assert [a["id"] for a in on_disk["dismissed_artifacts"]] == [carried.id]

    @pytest.mark.asyncio
    async def test_the_dismissal_is_counted(self, session_dir: Path) -> None:
        telemetry = MagicMock(spec=SessionTelemetry)
        service = SessionArtifactService(
            session_id=SESSION_ID, session_dir=session_dir, telemetry=telemetry
        )
        artifact = _seed_service_with_artifact(service)

        await service.dismiss(
            artifact.id,
            had_auto_fix=True,
            had_archive_on_merge=False,
            had_auto_merge=True,
        )

        telemetry.record_artifact_dismissed.assert_called_once_with(
            provider="github",
            state="open",
            had_auto_fix=True,
            had_archive_on_merge=False,
            had_auto_merge=True,
        )

    @pytest.mark.asyncio
    async def test_a_failed_save_keeps_the_pr_listed(
        self, session_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.app_server._session_data_store import SessionDataStore

        telemetry = MagicMock(spec=SessionTelemetry)
        seen: list[tuple[list[SessionArtifact], list[SessionArtifact]]] = []
        service = SessionArtifactService(
            session_id=SESSION_ID,
            session_dir=session_dir,
            telemetry=telemetry,
            on_artifacts_changed=lambda artifacts, dismissed, _worktrees: seen.append((
                artifacts,
                dismissed,
            )),
        )
        artifact = _seed_service_with_artifact(service)
        recorded_meanwhile = artifact.model_copy(
            update={
                "id": "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5d",
                "external_key": "github.com/mistralai/vibe/pull/124",
                "external_url": "https://github.com/mistralai/vibe/pull/124",
                "discovered_at": "2026-10-13T10:06:00+00:00",
            }
        )

        async def fail_after_a_record(fields: dict[str, Any]) -> NoReturn:
            service._artifacts[recorded_meanwhile.external_key] = recorded_meanwhile
            raise OSError("disk full")

        monkeypatch.setattr(
            SessionDataStore,
            "patch_metadata_fields",
            lambda _store, fields: fail_after_a_record(fields),
        )

        with pytest.raises(OSError, match="disk full"):
            await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        assert service.list_artifacts() == [artifact, recorded_meanwhile]
        assert service.list_dismissed() == []
        assert seen[-1] == ([artifact, recorded_meanwhile], [])
        telemetry.record_artifact_dismissed.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_stored_session_turns_off_archive_on_merge_and_drops_the_pr(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = _snapshot()
        _patch_set_auto_merge(
            monkeypatch, Mock(side_effect=AssertionError("GitHub must not be called"))
        )
        host = _stored_dismiss_host(tmp_path)
        await _archive_on_merge(host, artifact)

        try:
            response = await host.run_artifact_action(_dismiss(artifact))
            repeated = await host.run_artifact_action(_dismiss(artifact))
        finally:
            await _close_cache()

        assert response.artifact.id == artifact.id
        assert repeated.artifact.id == artifact.id
        listed = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert listed.artifacts == []
        assert _stored_automations(tmp_path) == [(False, False)]

    @pytest.mark.asyncio
    async def test_a_stored_session_announces_the_dismissed_pr(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = _snapshot()
        host = _stored_dismiss_host(tmp_path)
        announced: list[tuple[str, Any]] = []
        unsubscribe = host.subscribe_artifacts(
            lambda method, params: announced.append((method, params))
        )

        try:
            await host.run_artifact_action(_dismiss(artifact))
            await host.run_artifact_action(_dismiss(artifact))
        finally:
            unsubscribe()
            await _close_cache()

        dismissed = [
            params for method, params in announced if method == "artifacts/dismissed"
        ]
        assert [(params.session_id, params.artifact.id) for params in dismissed] == [
            (SESSION_ID, artifact.id)
        ]

    @pytest.mark.asyncio
    async def test_auto_merge_set_on_github_since_the_last_read_is_turned_off_first(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        artifact = _stored_github_artifact(tmp_path)
        # Nothing read it before: the cache cannot know auto-merge is on.
        github.snapshot = _snapshot(is_auto_merge_enabled=True)
        subscriptions_when_called: list[list[tuple[bool, bool]]] = []

        def set_auto_merge(gh_path, host, ref, *, enabled):
            subscriptions_when_called.append(_stored_automations(tmp_path))
            github.snapshot = _snapshot(is_auto_merge_enabled=enabled)

        _patch_set_auto_merge(monkeypatch, set_auto_merge)
        host = _stored_dismiss_host(tmp_path)
        host._stored_auto_fixable = AsyncMock(return_value=[artifact.external_key])
        await _auto_fix(host, artifact)
        await _archive_on_merge(host, artifact)

        try:
            await host.run_artifact_action(_dismiss(artifact))
        finally:
            await _close_cache()

        assert subscriptions_when_called == [[(True, True)]]
        assert _stored_automations(tmp_path) == [(False, False)]
        listed = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert listed.artifacts == []

    @pytest.mark.asyncio
    async def test_a_pr_reopened_since_the_last_read_has_auto_merge_turned_off(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.app_server._pull_request_cache import pull_request_cache

        artifact = _stored_github_artifact(tmp_path)
        assert artifact.details is not None
        github.snapshot = _snapshot(state="closed")
        await pull_request_cache().read_now(artifact.external_key, artifact.details)
        github.snapshot = _snapshot(is_auto_merge_enabled=True)
        calls: list[bool] = []

        def set_auto_merge(gh_path, host, ref, *, enabled):
            calls.append(enabled)
            github.snapshot = _snapshot(is_auto_merge_enabled=enabled)

        _patch_set_auto_merge(monkeypatch, set_auto_merge)
        host = _stored_dismiss_host(tmp_path)

        try:
            await host.run_artifact_action(_dismiss(artifact))
        finally:
            await _close_cache()

        assert calls == [False]
        listed = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert listed.artifacts == []

    @pytest.mark.asyncio
    async def test_a_github_refusal_changes_nothing(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.core.git.forge_sync import GitHubRefusedError

        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = _snapshot(is_auto_merge_enabled=True)

        def refuse(gh_path, host, ref, *, enabled):
            raise GitHubRefusedError("Must have admin rights")

        _patch_set_auto_merge(monkeypatch, refuse)
        host = _stored_dismiss_host(tmp_path)
        await _archive_on_merge(host, artifact)

        try:
            with pytest.raises(RequestFailure, match="admin rights"):
                await host.run_artifact_action(_dismiss(artifact))
        finally:
            await _close_cache()

        listed = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert [a.id for a in listed.artifacts] == [artifact.id]
        assert _stored_automations(tmp_path) == [(False, True)]

    @pytest.mark.parametrize(
        ("last_read", "dismissed"),
        [
            pytest.param(None, False, id="never-read"),
            pytest.param({"is_auto_merge_enabled": True}, False, id="auto-merge-on"),
            pytest.param({"is_auto_merge_enabled": False}, True, id="auto-merge-off"),
            pytest.param({"state": "closed"}, True, id="closed"),
            pytest.param({"state": "merged"}, True, id="merged"),
        ],
    )
    @pytest.mark.asyncio
    async def test_while_github_cannot_be_read_only_a_pr_that_may_auto_merge_stays(
        self,
        tmp_path: Path,
        github: _GitHub,
        monkeypatch: pytest.MonkeyPatch,
        last_read: dict[str, Any] | None,
        dismissed: bool,
    ) -> None:
        from vibe.app_server._pull_request_cache import pull_request_cache

        artifact = _stored_github_artifact(tmp_path)
        assert artifact.details is not None
        if last_read is not None:
            github.snapshot = _snapshot(**last_read)
            await pull_request_cache().read_now(artifact.external_key, artifact.details)
        github.snapshot = None
        _patch_set_auto_merge(
            monkeypatch, Mock(side_effect=AssertionError("GitHub must not be called"))
        )
        host = _stored_dismiss_host(tmp_path)
        await _archive_on_merge(host, artifact)

        try:
            if dismissed:
                await host.run_artifact_action(_dismiss(artifact))
            else:
                with pytest.raises(RequestFailure, match="may be on") as refused:
                    await host.run_artifact_action(_dismiss(artifact))
                assert refused.value.code is ProtocolErrorCode.INVALID_REQUEST
        finally:
            await _close_cache()

        listed = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert [a.id for a in listed.artifacts] == ([] if dismissed else [artifact.id])
        assert _stored_automations(tmp_path) == [(False, not dismissed)]

    @pytest.mark.asyncio
    async def test_a_dismiss_that_fails_halfway_completes_on_retry(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.app_server import _unified_harness_backend_adapter as module

        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = _snapshot(is_auto_merge_enabled=True)
        calls: list[bool] = []

        def set_auto_merge(gh_path, host, ref, *, enabled):
            calls.append(enabled)
            github.snapshot = _snapshot(is_auto_merge_enabled=enabled)

        _patch_set_auto_merge(monkeypatch, set_auto_merge)
        host = _stored_dismiss_host(tmp_path)
        await _archive_on_merge(host, artifact)
        real = module.set_stored_subscription
        failures = iter([SessionBackendError(ProtocolErrorCode.INTERNAL_ERROR, "io")])

        async def fail_once(*args: Any, **kwargs: Any) -> Any:
            if (failure := next(failures, None)) is not None:
                raise failure
            return await real(*args, **kwargs)

        monkeypatch.setattr(module, "set_stored_subscription", fail_once)

        try:
            with pytest.raises(SessionBackendError, match="io"):
                await host.run_artifact_action(_dismiss(artifact))
            listed = await host.list_artifacts(
                ArtifactsListParams(session_id=SESSION_ID)
            )
            assert [a.id for a in listed.artifacts] == [artifact.id]
            await host.run_artifact_action(_dismiss(artifact))
        finally:
            await _close_cache()

        assert calls == [False]
        assert _stored_automations(tmp_path) == [(False, False)]
        listed = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert listed.artifacts == []

    @pytest.mark.asyncio
    async def test_a_session_another_process_holds_is_left_alone(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mistralai_vibe_local_harness.vibe._storage import SessionLease

        artifact = _stored_github_artifact(tmp_path)
        github.snapshot = _snapshot(is_auto_merge_enabled=True)
        _patch_set_auto_merge(
            monkeypatch, Mock(side_effect=AssertionError("GitHub must not be called"))
        )
        host = _stored_dismiss_host(tmp_path)
        lease = SessionLease(tmp_path, SESSION_ID)
        lease.acquire()

        try:
            with pytest.raises(SessionBackendError, match="Another Vibe") as refused:
                await host.run_artifact_action(_dismiss(artifact))
        finally:
            lease.release()
            await _close_cache()

        assert refused.value.code is ProtocolErrorCode.INVALID_REQUEST
        listed = await host.list_artifacts(ArtifactsListParams(session_id=SESSION_ID))
        assert [a.id for a in listed.artifacts] == [artifact.id]

    @pytest.mark.asyncio
    async def test_an_attached_session_turns_everything_off_and_reports_it(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=True)

        def set_auto_merge(gh_path, host, ref, *, enabled):
            github.snapshot = _snapshot(is_auto_merge_enabled=enabled)

        _patch_set_auto_merge(monkeypatch, set_auto_merge)
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(
            tmp_path, pr_monitoring=True, auto_fix=True, services=services
        )
        adapter._artifact_service._session_dir.mkdir(parents=True, exist_ok=True)
        telemetry = MagicMock(spec=SessionTelemetry)
        adapter._artifact_service._telemetry = telemetry
        artifact = _seed_service_with_artifact(adapter._artifact_service)
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)
        host._adapters[SESSION_ID] = adapter
        await _archive_on_merge(host, artifact)
        services.notifications.clear()

        try:
            await host.run_artifact_action(_dismiss(artifact))
        finally:
            await _close_cache()

        assert adapter._artifact_service.list_artifacts() == []
        assert adapter._artifact_service.find_dismissed(artifact.id) == artifact
        telemetry.record_artifact_dismissed.assert_called_once_with(
            provider="github",
            state="open",
            had_auto_fix=False,
            had_archive_on_merge=True,
            had_auto_merge=True,
        )
        [subscription] = adapter._subscriptions.snapshot()
        assert subscription.archive_on_merge is None
        (method, params), (dismissed_method, dismissed) = services.notifications[-2:]
        assert method == "subscriptions/updated"
        assert isinstance(params, SubscriptionsUpdatedParams)
        assert [item.archive_on_merge for item in params.subscriptions] == [False]
        assert dismissed_method == "artifacts/dismissed"
        assert isinstance(dismissed, ArtifactDismissedParams)
        assert dismissed.artifact.id == artifact.id


def _dismiss(artifact: SessionArtifact) -> ArtifactsRunActionParams:
    return ArtifactsRunActionParams(
        session_id=SESSION_ID, artifact_id=artifact.id, action=DismissArtifactAction()
    )


async def _auto_fix(host: Any, artifact: SessionArtifact) -> None:
    await host.set_subscription(
        SubscriptionsSetParams(
            session_id=SESSION_ID, external_key=artifact.external_key, enabled=True
        )
    )


async def _archive_on_merge(host: Any, artifact: SessionArtifact) -> None:
    await host.set_subscription(
        SubscriptionsSetParams(
            session_id=SESSION_ID,
            external_key=artifact.external_key,
            archive_on_merge=True,
        )
    )


def _stored_automations(tmp_path: Path) -> list[tuple[bool, bool]]:
    from vibe.app_server._session_subscriptions import (
        SUBSCRIPTIONS_FILE,
        read_stored_subscriptions,
    )

    return [
        (item.enabled, item.archive_on_merge is not None)
        for item in read_stored_subscriptions(
            tmp_path / "unified" / SESSION_ID / SUBSCRIPTIONS_FILE
        )
    ]


_REF = GitHubPullRequestRef("mistralai", "dashboard", 86105)


class TestAttachGitHubPullRequest:
    @pytest.fixture(autouse=True)
    def readable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.find_cli_binary", lambda name: name
        )

    @pytest.mark.asyncio
    async def test_a_number_attaches_the_checkouts_pull_request_once(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        from vibe.app_server import _pull_request_cache as cache_module

        github.snapshot = _snapshot()

        first, attached = await service.attach_github_pull_request(_REF)
        again, attached_again = await service.attach_github_pull_request(_REF)

        assert first.external_key == "github.com/mistralai/dashboard/pull/86105"
        assert first.external_url == "https://github.com/mistralai/dashboard/pull/86105"
        assert (attached, attached_again) == (True, False)
        assert github.reads == 1
        assert cache_module.pull_request_cache().get(first.external_key) is not None
        assert again.id == first.id
        assert [artifact.id for artifact in service.list_artifacts()] == [first.id]

    @pytest.mark.asyncio
    async def test_a_dismissed_pull_request_is_not_attached_again(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()
        artifact, _ = await service.attach_github_pull_request(_REF)
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        with pytest.raises(PullRequestAttachError, match="was dismissed"):
            await service.attach_github_pull_request(_REF)

        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_the_agent_attaches_a_dismissed_pull_request_again(
        self, session_dir: Path, github: _GitHub, telemetry_events: list[dict[str, Any]]
    ) -> None:
        github.snapshot = _snapshot()
        service = _telemetry_service(session_dir)
        artifact, _ = await service.attach_github_pull_request(_REF)
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        restored, attached = await service.attach_github_pull_request(
            _REF, source="agent_attached"
        )

        assert attached is True
        assert restored.id == artifact.id
        assert service.list_artifacts() == [restored]
        assert service.list_dismissed() == []
        metadata = SessionLoader.load_metadata(session_dir)
        assert [a.id for a in metadata.artifacts] == [artifact.id]
        assert metadata.dismissed_artifacts == []
        sources = [
            event["properties"]["source"]
            for event in _artifact_events(telemetry_events, "vibe.artifact_created")
        ]
        assert sources == ["attached", "agent_attached"]

    @pytest.mark.asyncio
    async def test_a_lookup_never_restores_a_dismissed_pull_request(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()
        artifact, _ = await service.attach_github_pull_request(_REF)
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        with pytest.raises(PullRequestAttachError, match="was dismissed"):
            await service.attach_github_pull_request(
                _REF, attach_missing=False, source="agent_attached"
            )

        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_two_attaches_waiting_on_the_lock_restore_a_dismissed_pr_once(
        self, session_dir: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()
        lock = asyncio.Lock()
        service = SessionArtifactService(
            session_id=SESSION_ID, session_dir=session_dir, metadata_lock=lock
        )
        artifact, _ = await service.attach_github_pull_request(_REF)
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        async with lock:
            first = asyncio.create_task(
                service.attach_github_pull_request(_REF, source="agent_attached")
            )
            second = asyncio.create_task(
                service.attach_github_pull_request(_REF, source="agent_attached")
            )
            await asyncio.sleep(0)
        results = await asyncio.gather(first, second)

        assert [attached for _, attached in results] == [True, False]
        assert {restored.id for restored, _ in results} == {artifact.id}

    @pytest.mark.asyncio
    async def test_an_agent_attached_pull_request_is_not_opened_by_the_session(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()

        artifact, _ = await service.attach_github_pull_request(
            _REF, source="agent_attached"
        )

        assert service.opened_by_session(artifact.external_key) is None

    @pytest.mark.asyncio
    async def test_an_attached_pull_request_is_logged_as_attached(
        self, session_dir: Path, github: _GitHub, telemetry_events: list[dict[str, Any]]
    ) -> None:
        github.snapshot = _snapshot()
        service = _telemetry_service(session_dir)

        await service.attach_github_pull_request(_REF)

        (created,) = _artifact_events(telemetry_events, "vibe.artifact_created")
        assert created["properties"]["source"] == "attached"
        assert _artifact_events(telemetry_events, "vibe.artifact_detected") == []

    @pytest.mark.asyncio
    async def test_a_pull_request_github_cannot_read_is_not_attached(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        github.snapshot = None

        with pytest.raises(PullRequestAttachError, match="Could not read"):
            await service.attach_github_pull_request(
                GitHubPullRequestRef("mistralai", "dashboard", 99999)
            )

        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_a_pull_request_is_not_read_while_github_reads_are_paused(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.app_server import _pull_request_cache as cache_module
        from vibe.core.git.forge_sync import RateLimitedSyncError

        checks: list[object] = []

        def rate_limited(*args: object, **kwargs: object) -> NoReturn:
            checks.append(args)
            raise RateLimitedSyncError("rate limited", reset_at=time.time() + 600)

        monkeypatch.setattr(cache_module, "read_github_checks", rate_limited)

        try:
            for _ in range(2):
                with pytest.raises(PullRequestAttachError, match="rate limiting"):
                    await service.attach_github_pull_request(_REF)
        finally:
            await _close_cache()

        assert len(checks) == 1
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_a_pull_request_not_shown_is_not_attached_when_asked_not_to(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()

        with pytest.raises(PullRequestAttachError, match="does not show"):
            await service.attach_github_pull_request(_REF, attach_missing=False)

        assert service.list_artifacts() == []


# github-mcp-server v2.3.0 (pkg/github/pullrequests.go, CreatePullRequest),
# which connector_github_app runs, answers {"id", "url"} with the PR's html_url.
GH_TOOL_OUTPUT = (
    '{"id":"5645630404","url":"https://github.com/mistralai/vibe/pull/123"}'
)
GH_TOOL_INPUT: dict[str, object] = {
    "owner": "mistralai",
    "repo": "vibe",
    "base": "main",
    "head": "fix/login",
    "title": "Fix login",
    "draft": True,
}


_PR_URL = "https://github.com/mistralai/dashboard/pull/86105"


class TestAgentPullRequestList:
    @pytest.fixture(autouse=True)
    def readable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.find_cli_binary", lambda name: name
        )

    @pytest.fixture(autouse=True)
    def authored(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, bool | None]:
        author: dict[str, bool | None] = {"mine": True}
        monkeypatch.setattr(
            "vibe.app_server._unified_subscriptions.gh_account_authorship",
            lambda _url, _cwd: author["mine"],
        )
        return author

    @pytest.mark.asyncio
    async def test_detaching_turns_off_the_sessions_automations_but_not_github_auto_merge(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=True)
        calls: list[bool] = []
        _patch_set_auto_merge(
            monkeypatch, lambda gh_path, host, ref, *, enabled: calls.append(enabled)
        )
        adapter, _services = self._adapter(tmp_path, auto_fix=True)
        artifact = _seed_service_with_artifact(adapter._artifact_service)
        adapter._auto_fixable = AsyncMock(return_value=[artifact.external_key])
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)
        host._adapters[SESSION_ID] = adapter

        try:
            await _auto_fix(host, artifact)
            await _archive_on_merge(host, artifact)
            result = await adapter.detach_pull_request(
                DetachPullRequestArgs(pull_request=artifact.external_url)
            )
        finally:
            await _close_cache()

        assert calls == []
        assert adapter._artifact_service.list_artifacts() == []
        assert [
            (item.enabled, item.archive_on_merge)
            for item in adapter._subscriptions.snapshot()
        ] == [(False, None)]
        assert "Nothing changed on GitHub" in result.message

    @staticmethod
    def _host_of(tmp_path: Path, adapter: Any) -> Any:
        host = _artifact_host(tmp_path, pr_monitoring=True)
        host._adapters[SESSION_ID] = adapter
        return host

    @staticmethod
    def _adapter(
        tmp_path: Path, **config: Any
    ) -> tuple[Any, FakeSessionBackendServices]:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services, **config)
        adapter._artifact_service._session_dir.mkdir(parents=True, exist_ok=True)
        _write_metadata(adapter._artifact_service._session_dir, artifacts=[])
        return adapter, services

    @pytest.mark.asyncio
    async def test_the_agent_attaches_a_pull_request_without_its_automations(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=False)
        adapter, services = self._adapter(
            tmp_path,
            auto_fix=True,
            pr_auto_fix_new_prs=True,
            pr_auto_merge_new_prs=True,
            pr_archive_on_merge_new_prs=True,
        )
        host = self._host_of(tmp_path, adapter)

        try:
            result = await host.attach_pull_request(
                SESSION_ID, AttachPullRequestArgs(pull_request=_PR_URL)
            )
            await asyncio.gather(*adapter._subscription_tasks)
        finally:
            await _close_cache()

        assert (result.url, result.attached) == (_PR_URL, True)
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            _PR_URL
        ]
        assert [method for method, _ in services.notifications] == ["artifacts/created"]
        assert adapter._subscriptions.snapshot() == []

    @pytest.mark.asyncio
    async def test_a_subagents_call_attaches_to_the_root(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()
        adapter, services = self._adapter(tmp_path)
        await TestSubagentShellEffects._register_then_update(
            adapter, registered=[], updated=[]
        )
        host = self._host_of(tmp_path, adapter)

        try:
            await host.attach_pull_request(
                TestSubagentShellEffects.CHILD_ID,
                AttachPullRequestArgs(pull_request=_PR_URL),
            )
        finally:
            await _close_cache()

        assert [a.session_id for a in adapter._artifact_service.list_artifacts()] == [
            SESSION_ID
        ]
        (_, created) = services.notifications[-1]
        assert isinstance(created, ArtifactCreatedParams)
        assert created.session_id == SESSION_ID

    @pytest.mark.asyncio
    async def test_a_detached_pull_request_stays_gone_until_the_agent_attaches_it(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=False)
        adapter, services = self._adapter(tmp_path)
        host = self._host_of(tmp_path, adapter)

        try:
            await host.attach_pull_request(
                SESSION_ID, AttachPullRequestArgs(pull_request=_PR_URL)
            )
            detached = await host.detach_pull_request(
                SESSION_ID, DetachPullRequestArgs(pull_request="#86105")
            )
            metadata = SessionLoader.load_metadata(
                adapter._artifact_service._session_dir
            )
            again = await host.attach_pull_request(
                SESSION_ID, AttachPullRequestArgs(pull_request=_PR_URL)
            )
        finally:
            await _close_cache()

        assert detached.url == _PR_URL
        assert metadata.artifacts == []
        assert [a.external_url for a in metadata.dismissed_artifacts] == [_PR_URL]
        assert [
            method
            for method, _ in services.notifications
            if method != "artifacts/updated"
        ] == ["artifacts/created", "artifacts/dismissed", "artifacts/created"]
        assert again.attached is True
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            _PR_URL
        ]

    @pytest.mark.asyncio
    async def test_a_pull_request_the_session_does_not_show_is_not_detached(
        self, tmp_path: Path
    ) -> None:
        adapter, _services = self._adapter(tmp_path)

        with pytest.raises(PullRequestToolError, match="does not show"):
            await adapter.detach_pull_request(DetachPullRequestArgs(pull_request="7"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("github_listed", "says"),
        [(False, "is a GitLab merge request"), (True, "pass the URL")],
    )
    async def test_a_bare_number_never_detaches_a_github_pr_for_a_listed_gitlab_mr(
        self,
        tmp_path: Path,
        github: _GitHub,
        monkeypatch: pytest.MonkeyPatch,
        github_listed: bool,
        says: str,
    ) -> None:
        github.snapshot = _snapshot()
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=4242),
        )
        adapter, _services = self._adapter(tmp_path)
        await adapter._artifact_service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )

        try:
            if github_listed:
                await adapter.attach_pull_request(
                    AttachPullRequestArgs(
                        pull_request="https://github.com/mistralai/dashboard/pull/7"
                    )
                )
            with pytest.raises(PullRequestToolError, match=says):
                await adapter.detach_pull_request(
                    DetachPullRequestArgs(pull_request="7")
                )
        finally:
            await _close_cache()

        assert len(adapter._artifact_service.list_artifacts()) == 1 + github_listed

    @pytest.mark.asyncio
    async def test_a_github_url_never_detaches_an_enterprise_pull_request(
        self, tmp_path: Path
    ) -> None:
        adapter, _services = self._adapter(tmp_path)
        github_com = _github_artifact()
        assert github_com.details is not None
        enterprise = github_com.model_copy(
            update={
                "external_key": "ghe.example.com/mistralai/dashboard/pull/86105",
                "external_url": "https://ghe.example.com/mistralai/dashboard/pull/86105",
                "details": github_com.details.model_copy(
                    update={"repo_host": "ghe.example.com"}
                ),
            }
        )
        adapter._artifact_service._artifacts[enterprise.external_key] = enterprise

        with pytest.raises(PullRequestToolError, match="does not show"):
            await adapter.detach_pull_request(
                DetachPullRequestArgs(pull_request=_PR_URL)
            )

        assert adapter._artifact_service.list_artifacts() == [enterprise]

    @pytest.mark.asyncio
    async def test_a_subagent_cannot_detach_its_roots_pull_request(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()
        adapter, _services = self._adapter(tmp_path)
        await TestSubagentShellEffects._register_then_update(
            adapter, registered=[], updated=[]
        )
        host = self._host_of(tmp_path, adapter)

        try:
            await host.attach_pull_request(
                SESSION_ID, AttachPullRequestArgs(pull_request=_PR_URL)
            )
            with pytest.raises(PullRequestToolError, match="Only a top-level session"):
                await host.detach_pull_request(
                    TestSubagentShellEffects.CHILD_ID,
                    DetachPullRequestArgs(pull_request=_PR_URL),
                )
        finally:
            await _close_cache()

        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            _PR_URL
        ]

    @pytest.mark.asyncio
    async def test_a_subscription_store_failure_is_a_tool_error(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=False)
        adapter, _services = self._adapter(tmp_path)

        async def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR, "Could not save the subscriptions"
            )

        monkeypatch.setattr(adapter, "dismiss_artifact", refuse)

        try:
            await adapter.attach_pull_request(
                AttachPullRequestArgs(pull_request=_PR_URL)
            )
            with pytest.raises(PullRequestToolError, match="Could not save"):
                await adapter.detach_pull_request(
                    DetachPullRequestArgs(pull_request=_PR_URL)
                )
        finally:
            await _close_cache()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pull_request", "says"),
        [
            ("https://gitlab.com/group/project/-/merge_requests/5", "GitLab merge"),
            ("https://ghe.example.com/o/r/pull/5", "Only github.com"),
        ],
    )
    async def test_only_github_pull_requests_are_attached(
        self, tmp_path: Path, pull_request: str, says: str
    ) -> None:
        adapter, _services = self._adapter(tmp_path)

        with pytest.raises(PullRequestToolError, match=says):
            await adapter.attach_pull_request(
                AttachPullRequestArgs(pull_request=pull_request)
            )

        assert adapter._artifact_service.list_artifacts() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pr_monitoring", "sandbox", "says"),
        [(False, None, "PR monitoring is off"), (True, object(), "sandboxed")],
    )
    async def test_nothing_is_attached_where_vibe_does_not_read_pull_requests(
        self, tmp_path: Path, pr_monitoring: bool, sandbox: object, says: str
    ) -> None:
        adapter, _services = self._adapter(tmp_path, pr_monitoring=pr_monitoring)
        if sandbox is not None:
            adapter._adapter_config = cast(Any, SimpleNamespace(sandbox=sandbox))

        with pytest.raises(PullRequestToolError, match=says):
            await adapter.attach_pull_request(
                AttachPullRequestArgs(pull_request=_PR_URL)
            )


def _tool_effect_entry(
    effect_id: str,
    *,
    tool_name: str = "connector_github_app.create_pull_request",
    tool_input: dict[str, object] | None = None,
    output_text: str = GH_TOOL_OUTPUT,
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "type": "effect",
        "id": effect_id,
        "detail": {
            "kind": "tool",
            "toolName": tool_name,
            "input": GH_TOOL_INPUT if tool_input is None else tool_input,
        },
        "state": {
            "status": status,
            "output": {
                "type": "success",
                "content": [{"type": "text", "text": output_text}],
            },
            "outputText": output_text,
        },
    }


class TestToolCreatedPullRequests:
    @pytest.mark.asyncio
    async def test_records_the_pull_request(
        self, session_dir: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        service = _telemetry_service(session_dir)

        [artifact] = await service.on_tool_effect(
            "connector_github_app.create_pull_request",
            GH_TOOL_INPUT,
            GH_TOOL_OUTPUT,
            message_id="msg-1",
        )

        assert isinstance(artifact, GitHubPullRequestArtifact)
        assert artifact.external_key == "github.com/mistralai/vibe/pull/123"
        assert artifact.details is not None
        assert artifact.details.state == "draft"
        (detected,) = _artifact_events(telemetry_events, "vibe.artifact_detected")
        assert detected["properties"]["provider"] == "github"
        assert detected["properties"]["cli_source"] == "tool"
        assert detected["properties"]["message_id"] == "msg-1"
        (created,) = _artifact_events(telemetry_events, "vibe.artifact_created")
        assert created["properties"]["source"] == "detected"
        assert created["properties"]["is_draft"] is True

    @pytest.mark.asyncio
    async def test_a_pull_request_the_shell_already_recorded_is_not_recorded_twice(
        self, service: SessionArtifactService
    ) -> None:
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert (
            await service.on_tool_effect(
                "mcp_github.create_pull_request", GH_TOOL_INPUT, GH_TOOL_OUTPUT
            )
            == []
        )
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_an_output_without_a_pull_request_is_detected_but_not_recorded(
        self, session_dir: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        service = _telemetry_service(session_dir)

        assert (
            await service.on_tool_effect(
                "connector_github_app.create_pull_request",
                GH_TOOL_INPUT,
                "Pull request created.",
            )
            == []
        )

        assert len(_artifact_events(telemetry_events, "vibe.artifact_detected")) == 1
        assert _artifact_events(telemetry_events, "vibe.artifact_created") == []
        assert (
            _artifact_events(telemetry_events, "vibe.artifact_detection_failed") == []
        )

    @pytest.mark.asyncio
    async def test_other_tools_are_ignored(
        self, session_dir: Path, telemetry_events: list[dict[str, Any]]
    ) -> None:
        service = _telemetry_service(session_dir)

        assert (
            await service.on_tool_effect(
                "connector_github_app.create_pull_request_review_comment_reply",
                GH_TOOL_INPUT,
                GH_TOOL_OUTPUT,
            )
            == []
        )
        assert telemetry_events == []

    @pytest.mark.asyncio
    async def test_a_gitlab_merge_request_keeps_its_project_id(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve = AsyncMock(return_value=None)
        monkeypatch.setattr(
            "vibe.app_server._session_artifacts.resolve_gitlab_repo_id", resolve
        )

        # zereight gitlab-mcp (index.ts, create_merge_request) answers the
        # GitLab merge request as JSON.
        [artifact] = await service.on_tool_effect(
            "mcp_gitlab.create_merge_request",
            {"project_id": "team/project", "source_branch": "fix", "title": "Fix"},
            '{"iid":7,"project_id":42,'
            '"web_url":"https://gitlab.com/team/project/-/merge_requests/7"}',
        )

        assert isinstance(artifact, GitLabMergeRequestArtifact)
        assert artifact.details is not None
        assert artifact.details.repo_id == 42
        assert artifact.details.state == "open"
        resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_collects_completed_creation_tool_effects_only(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        adapter._collect_pending_shell_effects(
            _state_with_entries(
                _tool_effect_entry("e-1"),
                _tool_effect_entry("e-2", status="failed"),
                _tool_effect_entry("e-3", status="running"),
                _tool_effect_entry(
                    "e-4", tool_name="mcp_github.create_pull_request_with_copilot"
                ),
                _tool_effect_entry("e-5", tool_input=cast(Any, ["not", "a", "map"])),
            )
        )
        assert [e.effect_id for e in adapter._pending_shell_effects] == ["e-1"]
        assert adapter._processed_effect_ids == {(SESSION_ID, "e-1")}

    @pytest.mark.asyncio
    async def test_collect_then_drain_records_and_notifies(
        self, tmp_path: Path
    ) -> None:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services)
        adapter._collect_shell_effects(
            "child-1",
            [_tool_effect_entry("e-1", tool_name="mcp_github.create_pull_request")],
        )

        await adapter._drain_pending_shell_effects()

        [artifact] = adapter._artifact_service.list_artifacts()
        assert artifact.external_key == "github.com/mistralai/vibe/pull/123"
        assert [method for method, _ in services.notifications] == ["artifacts/created"]

    @pytest.mark.asyncio
    async def test_a_seeded_tool_effect_is_not_recollected(
        self, tmp_path: Path
    ) -> None:
        adapter = _artifact_adapter(tmp_path)
        history = _state_with_entries(_tool_effect_entry("e-1"))

        adapter._seed_artifact_effects(history)
        adapter._collect_pending_shell_effects(history)

        assert adapter._pending_shell_effects == []
