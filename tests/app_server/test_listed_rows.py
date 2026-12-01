from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

from vibe.app_server._listed_rows import ListedRow, ListedRows


def _row(index: int) -> ListedRow:
    return cast(Any, ListedRow)(index, None, None, None, None)


def test_rows_written_while_another_listing_prunes_are_all_kept() -> None:
    rows = ListedRows()
    ids = [f"session-{index}" for index in range(2000)]

    def write(chunk: list[str]) -> None:
        for session_id in chunk:
            rows.put("root", session_id, _row(0))
            # A complete listing prunes to every stored session meanwhile.
            rows.keep_only("root", ids)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, [ids[start::8] for start in range(8)]))

    assert all(rows.get("root", session_id) is not None for session_id in ids)
