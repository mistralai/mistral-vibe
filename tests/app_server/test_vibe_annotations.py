from __future__ import annotations

import pytest

from vibe.app_server._vibe_annotations import (
    OUTCOME,
    SOURCE,
    USER_DISPLAY_CONTENT,
    annotation,
    vibe_fields,
)


def test_present_keys_come_back_by_their_name_without_the_prefix() -> None:
    annotations = {
        SOURCE: "turn_steer",
        OUTCOME: {"type": "committed"},
        "mistralai.vibe.harness/route": "local",
    }

    fields = vibe_fields(annotations, (SOURCE, USER_DISPLAY_CONTENT, OUTCOME))

    assert fields == {"source": "turn_steer", "outcome": {"type": "committed"}}


def test_a_missing_key_reads_as_none() -> None:
    assert annotation({}, SOURCE) is None


def test_a_key_outside_the_vibe_namespace_is_refused() -> None:
    with pytest.raises(ValueError, match="Not a Vibe annotation key"):
        annotation({"source": "x"}, "source")
