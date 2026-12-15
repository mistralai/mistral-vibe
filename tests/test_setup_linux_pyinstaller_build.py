from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

import pytest

SCRIPT = (
    Path(__file__).parents[1] / "scripts" / "ci" / "setup-linux-pyinstaller-build.sh"
)


# The same bash for the skip check and the run: the run's PATH would
# otherwise pick /bin/bash, which is 3.2 on macOS.
BASH = shutil.which("bash")


def _bash_has_associative_arrays() -> bool:
    if BASH is None:
        return False
    return (
        subprocess.run([BASH, "-c", "declare -A x=()"], capture_output=True).returncode
        == 0
    )


pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not _bash_has_associative_arrays(),
    reason="the script runs in a Linux CI image with bash 4+",
)


def _run(
    tmp_path: Path, curl: str, *, yum: str = "", extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (
        ("curl", curl),
        ("sleep", ""),
        ("uv", ""),
        ("yum", yum),
        ("uname", "echo x86_64"),
    ):
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", **(extra_env or {})}
    return subprocess.run(
        [str(BASH), str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60
    )


def test_a_failing_patchelf_download_is_retried_then_stops_before_the_checksum(
    tmp_path: Path,
) -> None:
    proc = _run(tmp_path, 'echo "curl $*" >&2\nexit 22')

    assert proc.returncode != 0
    assert proc.stderr.count("curl ") == 4
    assert "failed after 4 attempts." in proc.stderr
    assert "sha256sum" not in proc.stderr


def test_a_download_that_succeeds_on_a_retry_still_goes_through_the_checksum(
    tmp_path: Path,
) -> None:
    # Fails twice, then writes a file that is not the pinned tarball.
    calls = tmp_path / "calls"
    proc = _run(
        tmp_path,
        f'echo "curl $*" >&2\necho x >> "{calls}"\n'
        f'[ "$(wc -l < "{calls}")" -ge 3 ] || exit 22\n'
        'while [ $# -gt 0 ] && [ "$1" != -o ]; do shift; done; echo not-patchelf > "$2"',
    )

    assert proc.stderr.count("curl ") == 3
    assert "failed after" not in proc.stderr
    assert "computed checksum did NOT match" in proc.stderr
    assert proc.returncode != 0


def test_prebuilt_inputs_skip_compiler_yum_install(tmp_path: Path) -> None:
    yum_log = tmp_path / "yum.log"
    proc = _run(
        tmp_path,
        "exit 22",
        yum=f'echo "yum $*" >> "{yum_log}"',
        extra_env={
            "VIBE_PREBUILT_HARNESS_WHEEL": "/tmp/harness.whl",
            "VIBE_PREBUILT_RUST_TUI": "/tmp/vibe-rs",
        },
    )

    assert proc.returncode != 0  # stopped at curl (patchelf download)
    assert not yum_log.exists()


def test_from_source_build_runs_compiler_yum_install(tmp_path: Path) -> None:
    yum_log = tmp_path / "yum.log"
    proc = _run(tmp_path, "exit 22", yum=f'echo "yum $*" >> "{yum_log}"')

    assert proc.returncode != 0
    assert (
        yum_log.read_text().strip()
        == "yum install -y clang cmake gcc gcc-c++ make perl zip"
    )
