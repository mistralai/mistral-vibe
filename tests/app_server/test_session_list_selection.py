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
    paginate_listed_sessions,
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
    archived_at: int | None = None,
    is_unseen: bool = False,
    project: PublicSessionProject | None = None,
    started_by_session_id: str | None = None,
    cwd: str | None = "/work",
) -> PublicSession:
    return PublicSession(
        id=session_id,
        status=IdleSessionStatus(),
        created_at=created_at,
        updated_at=updated_at,
        bumped_at=bumped_at,
        pinned_at=pinned_at,
        archived_at=archived_at,
        is_unseen=is_unseen,
        project=project,
        started_by_session_id=started_by_session_id,
        cwd=cwd,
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
    merged = [_session("in-a-folder", cwd="/work"), _session("folderless", cwd=None)]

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
        _session("folderless", cwd=None),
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


def test_include_started_sessions_reads_from_the_wire_and_stays_off_it_unset() -> None:
    params = SessionListParams.model_validate(
        {"includeStartedSessions": True}, by_alias=True
    )

    assert params.include_started_sessions is True
    assert "includeStartedSessions" not in SessionListParams().model_dump()


def test_grouped_paging_returns_parent_with_all_older_children_and_pages_cleanly() -> (
    None
):
    parent = _session("parent", bumped_at=100, project=LOCAL)
    children = [
        _session(
            f"child-{index}",
            bumped_at=index,
            project=LOCAL,
            started_by_session_id="parent",
        )
        for index in range(1, 6)
    ]
    unrelated = [
        _session(f"other-{index:02d}", bumped_at=20 + index, project=LOCAL)
        for index in range(1, 26)
    ]
    merged = [parent, *unrelated, *children]

    page1 = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL], order="bumped", limit=20, include_started_sessions=True
        ),
    )

    page1_ids = _ids(page1.items)
    assert page1_ids[:6] == [
        "parent",
        "child-5",
        "child-4",
        "child-3",
        "child-2",
        "child-1",
    ]
    assert len(page1_ids) == 25
    assert page1.next_cursor is not None
    assert page1.total == 31

    page2 = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL],
            order="bumped",
            limit=20,
            cursor=page1.next_cursor,
            include_started_sessions=True,
        ),
    )

    page2_ids = _ids(page2.items)
    assert page2_ids == [f"other-{index:02d}" for index in range(6, 0, -1)]
    assert page2.next_cursor is None
    assert set(page1_ids).isdisjoint(page2_ids)
    assert len(page1_ids) + len(page2_ids) == len(merged)


def test_grouped_paging_ranks_group_by_newest_descendant_and_keeps_siblings() -> None:
    parent = _session("parent", bumped_at=2, project=LOCAL)
    recent_child = _session(
        "child-recent", bumped_at=100, project=LOCAL, started_by_session_id="parent"
    )
    old_child = _session(
        "child-old", bumped_at=1, project=LOCAL, started_by_session_id="parent"
    )
    grandchild = _session(
        "grandchild", bumped_at=0, project=LOCAL, started_by_session_id="child-old"
    )
    unrelated = [
        _session(f"other-{index:02d}", bumped_at=10 + index, project=LOCAL)
        for index in range(1, 26)
    ]
    merged = [recent_child, *unrelated, parent, old_child, grandchild]

    page1 = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL], order="bumped", limit=20, include_started_sessions=True
        ),
    )

    assert _ids(page1.items)[:4] == [
        "parent",
        "child-recent",
        "child-old",
        "grandchild",
    ]
    assert page1.next_cursor is not None


def test_grouped_cursor_uses_group_sort_key_not_oldest_child_key() -> None:
    merged = [
        _session("p1", bumped_at=100, project=LOCAL),
        _session("c1", bumped_at=1, project=LOCAL, started_by_session_id="p1"),
        _session("p2", bumped_at=50, project=LOCAL),
        _session("c2", bumped_at=2, project=LOCAL, started_by_session_id="p2"),
        _session("p3", bumped_at=40, project=LOCAL),
    ]
    base = SessionListParams(
        projects=[LOCAL], order="bumped", limit=1, include_started_sessions=True
    )

    first = paginate_listed_sessions(merged, base)
    second = paginate_listed_sessions(
        merged, base.model_copy(update={"cursor": first.next_cursor})
    )
    third = paginate_listed_sessions(
        merged, base.model_copy(update={"cursor": second.next_cursor})
    )

    assert _ids(first.items) == ["p1", "c1"]
    assert _ids(second.items) == ["p2", "c2"]
    assert _ids(third.items) == ["p3"]
    assert third.next_cursor is None


def test_grouped_and_flat_cursors_refuse_each_other() -> None:
    merged = [
        _session("s2", bumped_at=2, project=LOCAL),
        _session("s1", bumped_at=1, project=LOCAL),
    ]
    grouped = paginate_listed_sessions(
        merged,
        SessionListParams(order="bumped", limit=1, include_started_sessions=True),
    )
    flat_cursor = encode_listed_cursor(merged[0], SessionListParams(order="bumped"))

    with pytest.raises(SessionBackendError) as flat_refused:
        paginate_listed_sessions(
            merged,
            SessionListParams(
                order="bumped",
                limit=1,
                cursor=grouped.next_cursor,
                include_started_sessions=False,
            ),
        )
    with pytest.raises(SessionBackendError) as grouped_refused:
        paginate_listed_sessions(
            merged,
            SessionListParams(
                order="bumped",
                limit=1,
                cursor=flat_cursor,
                include_started_sessions=True,
            ),
        )

    assert flat_refused.value.data == {"reason": "cursor_mismatch"}
    assert grouped_refused.value.data == {"reason": "cursor_mismatch"}


def test_grouped_paging_keeps_orphaned_children_as_top_level_roots() -> None:
    merged = [
        _session(
            "child-of-deleted",
            bumped_at=30,
            project=LOCAL,
            started_by_session_id="missing-parent",
        ),
        _session(
            "child-of-archived",
            bumped_at=20,
            project=LOCAL,
            started_by_session_id="archived-parent",
        ),
        _session(
            "grandchild-of-archived",
            bumped_at=1,
            project=LOCAL,
            started_by_session_id="child-of-archived",
        ),
        _session("archived-parent", bumped_at=99, archived_at=50, project=LOCAL),
        _session("other-project-parent", bumped_at=80, project=OTHER),
        _session(
            "child-of-other-project",
            bumped_at=10,
            project=LOCAL,
            started_by_session_id="other-project-parent",
        ),
    ]

    page = paginate_listed_sessions(
        [s for s in merged if s.archived_at is None],
        SessionListParams(
            projects=[LOCAL], order="bumped", limit=10, include_started_sessions=True
        ),
    )

    assert _ids(page.items) == [
        "child-of-deleted",
        "child-of-archived",
        "grandchild-of-archived",
        "child-of-other-project",
    ]


def test_grouped_paging_handles_pinned_parent_and_pinned_child_trees() -> None:
    merged = [
        _session("pinned-parent", bumped_at=10, pinned_at=200, project=LOCAL),
        _session(
            "pinned-parent-child-old",
            bumped_at=1,
            project=LOCAL,
            started_by_session_id="pinned-parent",
        ),
        _session(
            "pinned-parent-child-other-project",
            bumped_at=2,
            project=OTHER,
            started_by_session_id="pinned-parent",
        ),
        _session(
            "pinned-child-of-pinned-parent",
            bumped_at=3,
            pinned_at=150,
            project=LOCAL,
            started_by_session_id="pinned-parent",
        ),
        _session(
            "grandchild-of-pinned-child",
            bumped_at=1,
            project=LOCAL,
            started_by_session_id="pinned-child-of-pinned-parent",
        ),
        _session("unpinned-parent", bumped_at=50, project=LOCAL),
        _session(
            "unpinned-sibling",
            bumped_at=1,
            project=LOCAL,
            started_by_session_id="unpinned-parent",
        ),
        _session(
            "pinned-child-of-unpinned",
            bumped_at=4,
            pinned_at=100,
            project=LOCAL,
            started_by_session_id="unpinned-parent",
        ),
        _session(
            "grandchild-of-pinned-child-2",
            bumped_at=1,
            project=LOCAL,
            started_by_session_id="pinned-child-of-unpinned",
        ),
        *[
            _session(f"other-{index:02d}", bumped_at=20 + index, project=LOCAL)
            for index in range(1, 26)
        ],
    ]

    pinned_page1 = paginate_listed_sessions(
        merged,
        SessionListParams(
            pinned=True,
            order="pinned",
            has_cwd=True,
            limit=2,
            include_started_sessions=True,
        ),
    )
    pinned_page2 = paginate_listed_sessions(
        merged,
        SessionListParams(
            pinned=True,
            order="pinned",
            has_cwd=True,
            limit=2,
            cursor=pinned_page1.next_cursor,
            include_started_sessions=True,
        ),
    )

    assert _ids(pinned_page1.items) == [
        "pinned-parent",
        "pinned-parent-child-other-project",
        "pinned-parent-child-old",
        "pinned-child-of-pinned-parent",
        "grandchild-of-pinned-child",
    ]
    assert _ids(pinned_page2.items) == [
        "pinned-child-of-unpinned",
        "grandchild-of-pinned-child-2",
    ]
    assert pinned_page2.next_cursor is None

    unpinned_page1 = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL],
            pinned=False,
            order="bumped",
            has_cwd=True,
            limit=20,
            include_started_sessions=True,
        ),
    )

    unpinned_ids = _ids(unpinned_page1.items)
    assert unpinned_ids[:2] == ["unpinned-parent", "unpinned-sibling"]
    assert "pinned-parent" not in unpinned_ids
    assert "pinned-child-of-pinned-parent" not in unpinned_ids
    assert "pinned-child-of-unpinned" not in unpinned_ids
    assert len(unpinned_ids) == 21

    unpinned_page2 = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL],
            pinned=False,
            order="bumped",
            has_cwd=True,
            limit=20,
            cursor=unpinned_page1.next_cursor,
            include_started_sessions=True,
        ),
    )
    all_unpinned = unpinned_ids + _ids(unpinned_page2.items)
    assert "pinned-parent-child-old" in all_unpinned
    assert "grandchild-of-pinned-child" in all_unpinned
    assert "grandchild-of-pinned-child-2" in all_unpinned
    assert unpinned_page2.next_cursor is None


def test_grouped_paging_keeps_excluded_open_parent_children_on_page_1() -> None:
    merged = [
        _session("open-parent", bumped_at=100, project=LOCAL),
        _session(
            "closed-child",
            bumped_at=1,
            project=LOCAL,
            started_by_session_id="open-parent",
        ),
        _session("open-standalone", bumped_at=95, project=LOCAL),
        _session("p2", bumped_at=50, project=LOCAL),
        _session("p3", bumped_at=40, project=LOCAL),
    ]

    page1 = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL],
            order="bumped",
            limit=1,
            exclude_session_ids=["open-parent", "open-standalone"],
            include_started_sessions=True,
        ),
    )
    page2 = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL],
            order="bumped",
            limit=1,
            cursor=page1.next_cursor,
            exclude_session_ids=["open-parent", "open-standalone"],
            include_started_sessions=True,
        ),
    )

    assert _ids(page1.items) == ["closed-child"]
    assert _ids(page2.items) == ["p2"]


def test_grouped_paging_handles_started_by_cycles_without_looping() -> None:
    merged = [
        _session("a", bumped_at=20, project=LOCAL, started_by_session_id="b"),
        _session("b", bumped_at=10, project=LOCAL, started_by_session_id="a"),
    ]

    page = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL], order="bumped", limit=10, include_started_sessions=True
        ),
    )

    assert _ids(page.items) == ["a", "b"]
    assert page.next_cursor is None


def test_grouped_paging_keeps_archived_pinned_root_standalone() -> None:
    merged = [
        _session(
            "archived-pinned",
            bumped_at=50,
            pinned_at=100,
            archived_at=90,
            project=LOCAL,
        ),
        _session(
            "live-child",
            bumped_at=10,
            project=LOCAL,
            started_by_session_id="archived-pinned",
        ),
    ]

    pinned = paginate_listed_sessions(
        merged,
        SessionListParams(
            include_archived=True,
            pinned=True,
            order="pinned",
            include_started_sessions=True,
        ),
    )
    unpinned = paginate_listed_sessions(
        merged,
        SessionListParams(
            include_archived=True,
            pinned=False,
            order="bumped",
            include_started_sessions=True,
        ),
    )

    assert _ids(pinned.items) == ["archived-pinned"]
    assert _ids(unpinned.items) == ["live-child"]


def test_grouped_paging_filters_unseen_roots_consistently_across_pinned_and_unpinned() -> (
    None
):
    merged = [
        _session("pinned-unseen", bumped_at=50, pinned_at=200, is_unseen=True),
        _session(
            "pinned-seen-child",
            bumped_at=10,
            is_unseen=False,
            started_by_session_id="pinned-unseen",
        ),
        _session("unpinned-unseen", bumped_at=40, is_unseen=True),
        _session(
            "unpinned-seen-child",
            bumped_at=5,
            is_unseen=False,
            started_by_session_id="unpinned-unseen",
        ),
        _session("unpinned-seen-root", bumped_at=30, is_unseen=False),
    ]

    pinned = paginate_listed_sessions(
        merged,
        SessionListParams(
            pinned=True, unseen=True, order="pinned", include_started_sessions=True
        ),
    )
    unpinned = paginate_listed_sessions(
        merged,
        SessionListParams(
            pinned=False, unseen=True, order="bumped", include_started_sessions=True
        ),
    )

    assert _ids(pinned.items) == ["pinned-unseen", "pinned-seen-child"]
    assert _ids(unpinned.items) == ["unpinned-unseen", "unpinned-seen-child"]


def test_grouped_paging_with_started_by_keeps_matching_subtrees() -> None:
    merged = [
        _session("parent", bumped_at=50, project=LOCAL),
        _session("child", bumped_at=20, project=LOCAL, started_by_session_id="parent"),
        _session(
            "grandchild", bumped_at=5, project=LOCAL, started_by_session_id="child"
        ),
        _session("other", bumped_at=40, project=LOCAL),
    ]

    page = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL],
            started_by=["parent"],
            order="bumped",
            include_started_sessions=True,
        ),
    )

    assert _ids(page.items) == ["child", "grandchild"]


def test_grouped_paging_keeps_archived_child_of_pinned_parent_in_unpinned_list() -> (
    None
):
    merged = [
        _session("pinned-parent", bumped_at=50, pinned_at=200, project=LOCAL),
        _session(
            "archived-child",
            bumped_at=10,
            archived_at=30,
            project=LOCAL,
            started_by_session_id="pinned-parent",
        ),
        _session(
            "live-child",
            bumped_at=5,
            project=LOCAL,
            started_by_session_id="pinned-parent",
        ),
    ]

    pinned = paginate_listed_sessions(
        merged,
        SessionListParams(
            include_archived=True,
            pinned=True,
            order="pinned",
            include_started_sessions=True,
        ),
    )
    unpinned = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL],
            include_archived=True,
            pinned=False,
            order="bumped",
            include_started_sessions=True,
        ),
    )

    assert _ids(pinned.items) == ["pinned-parent", "live-child"]
    assert _ids(unpinned.items) == ["archived-child", "live-child"]


def test_grouped_paging_keeps_unpinned_children_of_pinned_parent_in_both_lists() -> (
    None
):
    merged = [
        _session("pinned-other-project", bumped_at=50, pinned_at=200, project=OTHER),
        _session(
            "child-in-local",
            bumped_at=20,
            project=LOCAL,
            started_by_session_id="pinned-other-project",
        ),
        _session(
            "grandchild-in-local",
            bumped_at=1,
            project=LOCAL,
            started_by_session_id="child-in-local",
        ),
    ]

    pinned = paginate_listed_sessions(
        merged,
        SessionListParams(
            pinned=True, order="pinned", has_cwd=True, include_started_sessions=True
        ),
    )
    unpinned_local = paginate_listed_sessions(
        merged,
        SessionListParams(
            projects=[LOCAL],
            pinned=False,
            order="bumped",
            has_cwd=True,
            include_started_sessions=True,
        ),
    )

    assert _ids(pinned.items) == [
        "pinned-other-project",
        "child-in-local",
        "grandchild-in-local",
    ]
    assert _ids(unpinned_local.items) == ["child-in-local", "grandchild-in-local"]
