from __future__ import annotations

import base64
import json
from pathlib import Path

from pydantic import ValidationError
import pytest

from vibe.app_server._local_projects import CloudBacking, CloudOwner, LocalProject
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_projection import (
    claimed_project_stamps,
    encode_listed_cursor,
    listed_cursor_index,
    select_listed_sessions,
    sessions_using_folders,
)
from vibe.app_server.models import (
    IdleSessionStatus,
    PublicSession,
    PublicSessionProject,
)
from vibe.app_server.protocol import (
    LocalProjectCloudOwner,
    ProtocolErrorCode,
    SessionListParams,
)

LOCAL = PublicSessionProject(kind="local", id="local-1")
CLOUD = PublicSessionProject(kind="cloud", id="cloud-1")
OTHER = PublicSessionProject(kind="local", id="local-2")
NONE = PublicSessionProject(kind="none")


def _session(
    session_id: str,
    *,
    updated_at: int = 1,
    created_at: int = 1,
    bumped_at: int | None = None,
    pinned_at: int | None = None,
    is_unseen: bool = False,
    project: PublicSessionProject | None = None,
) -> PublicSession:
    return PublicSession(
        id=session_id,
        status=IdleSessionStatus(),
        created_at=created_at,
        updated_at=updated_at,
        bumped_at=bumped_at,
        pinned_at=pinned_at,
        is_unseen=is_unseen,
        project=project,
    )


def _ids(sessions: list[PublicSession]) -> list[str]:
    return [session.id for session in sessions]


def test_projects_keep_the_sessions_stamped_with_any_of_them() -> None:
    merged = [
        _session("local", project=LOCAL),
        _session("cloud", project=CLOUD),
        _session("other", project=OTHER),
        _session("unstamped"),
    ]

    selected = select_listed_sessions(
        merged, SessionListParams(projects=[LOCAL, CLOUD])
    )

    assert _ids(selected) == ["local", "cloud"]


def _project(
    project_id: str, cloud_id: str | None = None, owner: str | None = None
) -> LocalProject:
    return LocalProject(
        id=project_id,
        name=project_id,
        root_paths=(),
        created_at=0,
        updated_at=0,
        cloud=CloudBacking(
            project_id=cloud_id,
            state="backed",
            owner=CloudOwner(organization_id="org", workspace_id="ws", user_id=owner)
            if owner
            else None,
        )
        if cloud_id
        else None,
    )


def test_projectless_keeps_the_sessions_no_local_project_claims() -> None:
    merged = [
        _session("local", project=LOCAL),
        _session("cloud", project=CLOUD),
        _session(
            "other-accounts-cloud",
            project=PublicSessionProject(kind="cloud", id="cloud-2"),
        ),
        _session("removed-project", project=OTHER),
        _session("none", project=NONE),
        _session("unstamped"),
    ]
    claimed = claimed_project_stamps(
        [
            _project("local-1", "cloud-1", owner="me"),
            _project("local-3", "cloud-2", owner="them"),
        ],
        LocalProjectCloudOwner(organization_id="org", workspace_id="ws", user_id="me"),
    )

    selected = select_listed_sessions(
        merged, SessionListParams(projectless=True), claimed
    )

    assert _ids(selected) == [
        "other-accounts-cloud",
        "removed-project",
        "none",
        "unstamped",
    ]


def test_without_an_account_every_backing_claims_its_sessions() -> None:
    claimed = claimed_project_stamps(
        [_project("local-3", "cloud-2", owner="them")], None
    )

    assert claimed == frozenset({("local", "local-3"), ("cloud", "cloud-2")})


def test_pinned_unseen_and_excluded_ids_narrow_the_listing() -> None:
    merged = [
        _session("pinned-unseen", pinned_at=5, is_unseen=True),
        _session("pinned-seen", pinned_at=4),
        _session("unpinned-unseen", is_unseen=True),
        _session("open-elsewhere", is_unseen=True),
    ]

    pinned = select_listed_sessions(merged, SessionListParams(pinned=True))
    unseen = select_listed_sessions(
        merged, SessionListParams(unseen=True, exclude_session_ids=["open-elsewhere"])
    )

    assert _ids(pinned) == ["pinned-unseen", "pinned-seen"]
    assert _ids(unseen) == ["pinned-unseen", "unpinned-unseen"]


def test_has_cwd_keeps_the_sessions_that_run_in_a_folder() -> None:
    merged = [
        _session("in-a-folder").model_copy(update={"cwd": "/work"}),
        _session("folderless"),
    ]

    selected = select_listed_sessions(merged, SessionListParams(has_cwd=True))

    assert _ids(selected) == ["in-a-folder"]


def test_started_by_keeps_the_sessions_any_of_them_started() -> None:
    merged = [
        _session("started-by-a").model_copy(update={"started_by_session_id": "a"}),
        _session("started-by-b").model_copy(update={"started_by_session_id": "b"}),
        _session("started-by-c").model_copy(update={"started_by_session_id": "c"}),
        _session("started-by-the-user"),
    ]

    selected = select_listed_sessions(merged, SessionListParams(started_by=["a", "b"]))

    assert _ids(selected) == ["started-by-a", "started-by-b"]


def test_using_folders_keeps_the_sessions_in_or_under_them_as_resolved(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    (worktree / "sub").mkdir(parents=True)
    (tmp_path / "worktree-sibling").mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(worktree)
    sessions = [
        _session("at-the-root").model_copy(update={"cwd": str(worktree)}),
        _session("in-a-subfolder").model_copy(update={"cwd": str(worktree / "sub")}),
        _session("through-a-link").model_copy(update={"cwd": str(alias / "sub")}),
        _session("in-a-sibling").model_copy(
            update={"cwd": str(tmp_path / "worktree-sibling")}
        ),
        _session("folderless"),
    ]

    selected = sessions_using_folders(sessions, [str(alias)])

    assert _ids(selected) == ["at-the-root", "in-a-subfolder", "through-a-link"]


def test_using_folders_compares_a_folder_it_cannot_resolve_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path.resolve() / "worktree"
    worktree.mkdir()
    loop = worktree / "loop"
    loop.symlink_to(loop)
    locked = worktree / "locked"
    (locked / "inner").mkdir(parents=True)
    resolve = Path.resolve

    # As Python 3.12 does for these two; later versions give the path back.
    def resolve_as_on_3_12(path: Path, strict: bool = False) -> Path:
        if path == loop:
            raise RuntimeError(f"Symlink loop from {str(path)!r}")
        if path.is_relative_to(locked):
            raise PermissionError(13, "Permission denied", str(path))
        return resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_as_on_3_12)
    sessions = [
        _session("in-a-loop").model_copy(update={"cwd": str(loop)}),
        _session("in-a-locked-folder").model_copy(
            update={"cwd": str(locked / "inner")}
        ),
        _session("of-an-unknown-user").model_copy(
            update={"cwd": "~no-such-user-for-vibe-tests/repo"}
        ),
        _session("elsewhere").model_copy(update={"cwd": str(tmp_path / "other")}),
    ]
    locked.chmod(0)
    try:
        selected = sessions_using_folders(sessions, [str(worktree)])
    finally:
        locked.chmod(0o755)

    assert _ids(selected) == ["in-a-loop", "in-a-locked-folder"]


def test_the_new_filters_read_from_the_wire_and_stay_off_it_unset() -> None:
    params = SessionListParams.model_validate(
        {"startedBy": ["a"], "usingFolders": ["/work"]}, by_alias=True
    )

    assert (params.started_by, params.using_folders) == (["a"], ["/work"])
    unset = SessionListParams().model_dump()
    assert "startedBy" not in unset
    assert "usingFolders" not in unset


def test_a_filter_this_server_does_not_know_is_refused_not_ignored() -> None:
    with pytest.raises(ValidationError):
        SessionListParams.model_validate({"notAFilter": ["a"]}, by_alias=True)


def test_bumped_order_ranks_by_the_last_user_turn_then_creation() -> None:
    merged = [
        _session("recently-changed", updated_at=9, bumped_at=1, created_at=1),
        _session("bumped", updated_at=2, bumped_at=5, created_at=1),
        _session("newer-tie", updated_at=1, bumped_at=3, created_at=2),
        _session("older-tie", updated_at=1, bumped_at=3, created_at=1),
    ]

    selected = select_listed_sessions(merged, SessionListParams(order="bumped"))

    assert _ids(selected) == ["bumped", "newer-tie", "older-tie", "recently-changed"]


def test_pinned_order_ranks_by_the_pin() -> None:
    merged = [
        _session("first-pinned", updated_at=9, pinned_at=1),
        _session("last-pinned", updated_at=1, pinned_at=7),
    ]

    selected = select_listed_sessions(merged, SessionListParams(order="pinned"))

    assert _ids(selected) == ["last-pinned", "first-pinned"]


def test_a_cursor_goes_on_after_its_session_once_that_session_left() -> None:
    params = SessionListParams(order="bumped")
    sessions = [
        _session(f"session-{index}", bumped_at=index, created_at=index)
        for index in range(5, 0, -1)
    ]
    cursor = encode_listed_cursor(sessions[1], params)
    next_page = params.model_copy(update={"cursor": cursor})

    remaining = [session for session in sessions if session.id != "session-4"]

    assert listed_cursor_index(sessions, next_page) == 2
    assert _ids(remaining[listed_cursor_index(remaining, next_page) :]) == [
        "session-3",
        "session-2",
        "session-1",
    ]


def test_a_cursor_goes_on_when_the_selection_changed_between_pages() -> None:
    params = SessionListParams(order="bumped", pinned=False, projects=[LOCAL], limit=2)
    sessions = [_session(f"session-{index}", bumped_at=index) for index in (3, 2, 1)]
    cursor = encode_listed_cursor(sessions[0], params)

    # The project got a cloud backing; the client asks more at once, and holds
    # another session open.
    later = params.model_copy(
        update={
            "cursor": cursor,
            "projects": [LOCAL, CLOUD],
            "limit": 20,
            "exclude_session_ids": ["open"],
        }
    )

    assert listed_cursor_index(sessions, later) == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"order": "pinned"}, "cursor_mismatch"),
        ({"order": "updated"}, "cursor_mismatch"),
        ({"cursor": "not a cursor"}, "cursor_invalid"),
        (
            {
                "cursor": base64.urlsafe_b64encode(
                    json.dumps({"order": "foo", "after": [2, 0, "s"]}).encode()
                ).decode()
            },
            "cursor_invalid",
        ),
    ],
)
def test_a_cursor_of_another_order_or_unreadable_is_refused(
    change: dict[str, object], reason: str
) -> None:
    params = SessionListParams(order="bumped", pinned=False, projects=[LOCAL])
    sessions = [_session("session-2", bumped_at=2), _session("session-1", bumped_at=1)]
    cursor = encode_listed_cursor(sessions[0], params)

    with pytest.raises(SessionBackendError) as refused:
        listed_cursor_index(
            sessions, params.model_copy(update={"cursor": cursor, **change})
        )

    assert refused.value.code is ProtocolErrorCode.INVALID_PARAMS
    assert refused.value.data == {"reason": reason}
