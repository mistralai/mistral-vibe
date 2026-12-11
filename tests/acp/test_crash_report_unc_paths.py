from __future__ import annotations

import pytest

from vibe.observability.sentry import scrub_paths


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            r"open \\wsl.localhost\Ubuntu\home\johndoe\project\main.py failed",
            "open [Filtered]/main.py failed",
        ),
        (r"\\wsl$\Ubuntu\home\johndoe\project\main.py", "[Filtered]/main.py"),
        (r"\\fileserver\share\team\report.docx", "[Filtered]/report.docx"),
        ("//wsl.localhost/Ubuntu/home/johndoe/project/main.py", "[Filtered]/main.py"),
        (
            r"\\wsl.localhost\Ubuntu\home\John Doe\my project\main.py",
            "[Filtered]/main.py",
        ),
        (r"cwd \\wsl.localhost\Ubuntu\home\johndoe", "cwd [Filtered]"),
        (r"cwd \\wsl.localhost\Ubuntu\home\johndoe\ ", "cwd [Filtered]\\ "),
        (r"\\fileserver\johndoe", "[Filtered]"),
        (
            str(
                OSError(
                    64,
                    "The specified network name is no longer available",
                    r"\\wsl.localhost\Ubuntu\home\johndoe\.vibe\logs\unified",
                )
            ),
            "[Errno 64] The specified network name is no longer available: "
            "'[Filtered]/unified'",
        ),
        (
            r'{"cwd": "\\\\wsl.localhost\\Ubuntu\\home\\johndoe\\project"}',
            '{"cwd": "[Filtered]/project"}',
        ),
    ],
)
def test_scrub_paths_filters_unc_paths(value: str, expected: str):
    assert scrub_paths(value) == expected
    assert "johndoe" not in scrub_paths(value)


@pytest.mark.parametrize(
    "value",
    [
        "Windows denies this account access to [Filtered]/unified",
        "see https://example.com/api/v2/users",
        "file://example.com/share/x",
    ],
)
def test_scrub_paths_keeps_scrubbed_paths_and_urls(value: str):
    assert scrub_paths(value) == value
