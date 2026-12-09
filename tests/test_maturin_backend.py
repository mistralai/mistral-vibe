from __future__ import annotations

from contextlib import contextmanager, nullcontext
import importlib.util
import os
from pathlib import Path
import shlex
import struct
import subprocess
import sys
import tarfile
from types import ModuleType
import zipfile

import maturin as real_maturin
from maturin import get_maturin_pep517_args
import pytest

BACKEND_PATH = Path(__file__).parents[1] / "build_backend/maturin_backend.py"


def _load_backend(
    monkeypatch: pytest.MonkeyPatch, *, mock_native: bool = True
) -> ModuleType:
    # The Vibe CI lanes run with it set; each test opts in explicitly instead.
    monkeypatch.delenv("VIBE_EXTERNAL_HARNESS", raising=False)
    maturin = ModuleType("maturin")

    monkeypatch.setattr(
        maturin, "get_maturin_pep517_args", get_maturin_pep517_args, raising=False
    )
    monkeypatch.setattr(
        maturin,
        "_additional_pep517_args",
        real_maturin._additional_pep517_args,
        raising=False,
    )
    monkeypatch.setattr(maturin, "_get_env", lambda: None, raising=False)
    monkeypatch.setitem(sys.modules, "maturin", maturin)
    spec = importlib.util.spec_from_file_location(
        "vibe_combined_maturin_backend", BACKEND_PATH
    )
    assert spec is not None and spec.loader is not None
    backend = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backend)
    if mock_native:
        monkeypatch.setattr(
            backend,
            "_native_target",
            lambda: (
                "x86_64-unknown-linux-gnu" if backend.sys.platform == "linux" else None
            ),
        )
    return backend


def _write_wheel(path: Path, entries: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for entry in entries:
            archive.writestr(entry, "stub")


def test_linux_wheel_build_environment_provides_zig(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(
        backend.maturin,
        "get_requires_for_build_wheel",
        lambda _settings: ["maturin-runtime"],
        raising=False,
    )

    assert backend.get_requires_for_build_wheel() == [
        "maturin-runtime",
        "ziglang==0.16.0",
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        "--compatibility linux",
        "--compatibility=linux",
        "--manylinux linux",
        "--manylinux=linux",
    ],
)
def test_native_linux_intermediate_wheel_uses_the_image_toolchain(
    monkeypatch: pytest.MonkeyPatch, arguments: str
) -> None:
    """*Prepare*: A Linux image requests a wheel for local PyInstaller consumption.
    *Do*: Resolve the native build arguments.
    *Assert*: The image compiler is used and the explicit wheel tag is retained.
    """
    # Prepare
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setenv("MATURIN_PEP517_ARGS", arguments)

    # Do
    with backend._maturin_environment(portable_linux_wheel=True):
        resolved = os.environ["MATURIN_PEP517_ARGS"]

        # Assert
        assert "--zig" not in resolved
        assert arguments.replace("=", " ") in resolved
        assert "--locked" in resolved
    assert os.environ["MATURIN_PEP517_ARGS"] == arguments


def test_stage_harness_prefers_public_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    public = tmp_path / "public-harness"
    dashboard = tmp_path / "dashboard-harness"
    staged_core = tmp_path / "staged-core"
    bundled_runtime = tmp_path / "mistralai_vibe_local_harness"
    runtime = public / backend._RUNTIME_PACKAGE
    (public / "core/src").mkdir(parents=True)
    runtime.mkdir(parents=True)
    (public / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (public / "core/src/lib.rs").write_text("// public\n")
    (public / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    (public / "core/target/ignored").mkdir(parents=True)
    (runtime / "__init__.py").write_text("SOURCE = 'public'\n")
    (dashboard / "core").mkdir(parents=True)
    (dashboard / "core/Cargo.toml").write_text("[package]\nname='dashboard'\n")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", public)
    monkeypatch.setattr(backend, "_DASHBOARD_HARNESS_ROOT", dashboard)
    monkeypatch.setattr(backend, "_STAGED_CORE", staged_core)
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)

    backend._stage_harness()

    assert (staged_core / "src/lib.rs").read_text() == "// public\n"
    assert "1.97.1" in (staged_core / "rust-toolchain.toml").read_text()
    assert not (staged_core / "target").exists()
    assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'public'\n"


def test_stage_harness_accepts_public_root_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    public = tmp_path / "harness"
    staged_core = tmp_path / "staged-core"
    bundled_runtime = tmp_path / "mistralai_vibe_local_harness"
    (public / "core/src").mkdir(parents=True)
    (public / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (public / "core/src/lib.rs").write_text("// public\n")
    (public / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    bundled_runtime.mkdir()
    (bundled_runtime / "__init__.py").write_text("SOURCE = 'public-root'\n")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", public)
    monkeypatch.setattr(backend, "_DASHBOARD_HARNESS_ROOT", tmp_path / "missing")
    monkeypatch.setattr(backend, "_STAGED_CORE", staged_core)
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)

    backend._stage_harness()

    assert (staged_core / "src/lib.rs").read_text() == "// public\n"
    assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'public-root'\n"


def test_stage_rust_cli_builds_into_private_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    project = tmp_path / "project"
    manifest = project / "vibe/cli-rust/Cargo.toml"
    target = project / ".native-build/vibe-rs-target"
    bundled = project / "vibe/_bin" / backend._TUI_NAME
    manifest.parent.mkdir(parents=True)
    manifest.write_text("[package]\nname='vibe-rs'\n")
    calls: list[tuple[list[str], Path, dict[str, str]]] = []

    def run(command: list[str], *, cwd: Path, env: dict[str, str], check: bool) -> None:
        assert check
        calls.append((command, cwd, env))
        built = target / "release" / backend._TUI_NAME
        built.parent.mkdir(parents=True)
        built.write_bytes(b"rust-cli")

    monkeypatch.setattr(backend, "_PROJECT_ROOT", project)
    monkeypatch.setattr(backend, "_TUI_MANIFEST", manifest)
    monkeypatch.setattr(backend, "_TUI_TARGET", target)
    monkeypatch.setattr(backend, "_BUNDLED_TUI", bundled)
    monkeypatch.setattr(backend.subprocess, "run", run)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", "--no-default-features")

    backend._stage_rust_cli()

    command, cwd, environment = calls[0]
    assert command[-1] == "--no-default-features"
    assert "--locked" in command
    assert cwd == project
    assert environment["CARGO_TARGET_DIR"] == str(target)
    assert bundled.read_bytes() == b"rust-cli"


@pytest.mark.parametrize(
    ("flags", "build_target"),
    [
        ("--target x86_64-apple-darwin", None),
        ("--target=x86_64-apple-darwin", None),
        ("", "x86_64-apple-darwin"),
    ],
)
def test_stage_rust_cli_finds_a_cross_target_build(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    flags: str,
    build_target: str | None,
) -> None:
    backend = _load_backend(monkeypatch)
    project = tmp_path / "project"
    manifest = project / "vibe/cli-rust/Cargo.toml"
    target = project / ".native-build/vibe-rs-target"
    bundled = project / "vibe/_bin" / backend._TUI_NAME
    manifest.parent.mkdir(parents=True)
    manifest.write_text("[package]\nname='vibe-rs'\n")

    def run(command: list[str], *, cwd: Path, env: dict[str, str], check: bool) -> None:
        built = target / "x86_64-apple-darwin/release" / backend._TUI_NAME
        built.parent.mkdir(parents=True)
        built.write_bytes(b"cross-rust-cli")

    monkeypatch.setattr(backend, "_PROJECT_ROOT", project)
    monkeypatch.setattr(backend, "_TUI_MANIFEST", manifest)
    monkeypatch.setattr(backend, "_TUI_TARGET", target)
    monkeypatch.setattr(backend, "_BUNDLED_TUI", bundled)
    monkeypatch.setattr(backend.subprocess, "run", run)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", flags)
    if build_target is None:
        monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    else:
        monkeypatch.setenv("CARGO_BUILD_TARGET", build_target)

    backend._stage_rust_cli()

    assert bundled.read_bytes() == b"cross-rust-cli"


def _stage_portable_rust_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    binary: bytes,
    *,
    host: str = "linux",
    built_triple: str | None = "x86_64-unknown-linux-gnu",
) -> tuple[ModuleType, list[tuple[list[str], dict[str, str]]], Path]:
    """Stage vibe-rs as a manylinux wheel build on x86_64 Linux does."""
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", host)
    project = tmp_path / "project"
    target = project / ".native-build/vibe-rs-target"
    bundled = project / "vibe/_bin" / backend._TUI_NAME
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"previous-rust-cli")
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(command: list[str], *, cwd: Path, env: dict[str, str], check: bool) -> None:
        calls.append((command, env))
        built = target / (built_triple or "") / "release" / backend._TUI_NAME
        built.parent.mkdir(parents=True)
        built.write_bytes(binary)

    monkeypatch.setattr(backend, "_PROJECT_ROOT", project)
    monkeypatch.setattr(backend, "_TUI_TARGET", target)
    monkeypatch.setattr(backend, "_BUNDLED_TUI", bundled)
    monkeypatch.setattr(backend, "_ZIG_WRAPPERS", project / ".native-build/zig")
    monkeypatch.setattr(backend.subprocess, "run", run)
    monkeypatch.setattr(backend.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(backend.shutil, "which", lambda _name: "/build env/maturin")
    monkeypatch.setenv(
        "MATURIN_PEP517_ARGS", "--locked --compatibility manylinux_2_28 --zig"
    )
    monkeypatch.setenv("CARGO_BUILD_FLAGS", "--no-default-features")
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    return backend, calls, bundled


@pytest.mark.parametrize(
    ("arguments", "glibc"),
    [
        ("--locked --compatibility manylinux_2_28 --zig", "2.28"),
        ("--locked --compatibility manylinux2014 --zig", "2.17"),
        ("--locked --compatibility=manylinux_2_31 --zig", "2.31"),
        ("--locked --compatibility linux --zig", "2.28"),
        ("--locked --zig", "2.17"),
    ],
)
def test_portable_linux_rust_cli_is_linked_for_the_wheel_glibc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: str, glibc: str
) -> None:
    """*Prepare*: A zig wheel build on x86_64 Linux for a manylinux tag, a
    `linux` tag or no tag, whose vibe-rs needs glibc 2.17 at most.
    *Do*: Stage vibe-rs.
    *Assert*: Cargo built it for the gnu target, linked and compiled with
    Maturin's zig wrappers for the tag's glibc (2.17, Maturin's zig default,
    without a tag; 2.28 for `linux`), and the binary was bundled.
    """
    # Prepare
    binary = b"\x7fELF\0GLIBC_2.2.5\0GLIBC_2.17\0"
    backend, calls, bundled = _stage_portable_rust_cli(monkeypatch, tmp_path, binary)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", arguments)

    # Do
    backend._stage_rust_cli()

    # Assert
    [(command, environment)] = calls
    assert command[-3:] == [
        "--no-default-features",
        "--target",
        "x86_64-unknown-linux-gnu",
    ]
    linker = Path(environment["CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER"])
    assert environment["CC_x86_64_unknown_linux_gnu"] == str(linker)
    assert linker.read_text() == (
        "#!/bin/sh\nexec '/build env/maturin' zig cc -- "
        f'-target x86_64-linux-gnu.{glibc} "$@"\n'
    )
    assert "zig c++ --" in Path(environment["CXX_x86_64_unknown_linux_gnu"]).read_text()
    assert "zig ar --" in Path(environment["AR_x86_64_unknown_linux_gnu"]).read_text()
    assert bundled.read_bytes() == binary


@pytest.mark.parametrize(
    ("arguments", "binary", "floor"),
    [
        (
            "--locked --compatibility manylinux_2_28 --zig",
            b"\x7fELF\0GLIBC_2.28\0GLIBC_2.34\0",
            "2.34",
        ),
        ("--locked --zig", b"\x7fELF\0GLIBC_2.17\0GLIBC_2.28\0", "2.28"),
    ],
)
def test_portable_linux_rust_cli_needing_a_newer_glibc_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arguments: str,
    binary: bytes,
    floor: str,
) -> None:
    """*Prepare*: A manylinux_2_28 wheel build whose vibe-rs needs glibc 2.34,
    or a bare `--zig` build (Maturin's manylinux2014) whose vibe-rs needs 2.28.
    *Do*: Stage vibe-rs.
    *Assert*: The build fails naming the floor and keeps the previous binary.
    """
    # Prepare
    backend, _calls, bundled = _stage_portable_rust_cli(monkeypatch, tmp_path, binary)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", arguments)

    # Do / Assert
    with pytest.raises(backend.NativeBuildError, match=f"needs glibc {floor}"):
        backend._stage_rust_cli()
    assert bundled.read_bytes() == b"previous-rust-cli"


@pytest.mark.parametrize(
    ("flags", "build_target"),
    [("--target x86_64-unknown-linux-gnu", None), ("", "x86_64-unknown-linux-gnu")],
)
def test_explicit_target_rust_cli_needing_a_newer_glibc_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    flags: str,
    build_target: str | None,
) -> None:
    """*Prepare*: A manylinux_2_28 wheel build with an explicit Cargo target,
    which links vibe-rs without zig, and a vibe-rs that needs glibc 2.34.
    *Do*: Stage vibe-rs.
    *Assert*: The wheel's glibc floor is still checked and the build fails.
    """
    # Prepare
    binary = b"\x7fELF\0GLIBC_2.28\0GLIBC_2.34\0"
    backend, calls, bundled = _stage_portable_rust_cli(monkeypatch, tmp_path, binary)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", flags)
    if build_target is not None:
        monkeypatch.setenv("CARGO_BUILD_TARGET", build_target)

    # Do / Assert
    with pytest.raises(backend.NativeBuildError, match=r"needs glibc 2\.34"):
        backend._stage_rust_cli()
    [(_command, environment)] = calls
    assert "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER" not in environment
    assert bundled.read_bytes() == b"previous-rust-cli"


@pytest.mark.parametrize(
    ("arguments", "tag"),
    [
        ("--locked --compatibility manylinux_2_28 --zig", (2, 28)),
        ("--compatibility=manylinux_2_31", (2, 31)),
        ("--compatibility manylinux2014 --zig", (2, 17)),
        ("--locked --zig", (2, 17)),
        ("--manylinux manylinux_2_28 --zig", (2, 28)),
        ("--manylinux=manylinux_2_31 --zig", (2, 31)),
        ("--compatibility linux --zig", None),
        ("--compatibility linux", None),
        ("--compatibility pypi", None),
        ("", None),
    ],
)
def test_wheel_manylinux_glibc_reads_the_compatibility_tag(
    monkeypatch: pytest.MonkeyPatch, arguments: str, tag: tuple[int, int] | None
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.platform, "machine", lambda: "x86_64")
    monkeypatch.setenv("MATURIN_PEP517_ARGS", arguments)

    assert backend._wheel_manylinux_glibc() == tag


def test_bare_zig_default_tag_is_only_assumed_on_x86_64_and_aarch64(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A bare `--zig` build on riscv64, where Maturin's zig default
    is manylinux_2_31, not manylinux2014.
    *Do*: Read the wheel's glibc.
    *Assert*: No floor is assumed.
    """
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.platform, "machine", lambda: "riscv64")
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--locked --zig")

    assert backend._wheel_manylinux_glibc() is None


def test_native_linux_wheel_rust_cli_skips_the_manylinux_floor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A `--compatibility linux` wheel build, whose vibe-rs needs
    the image's newer glibc.
    *Do*: Stage vibe-rs.
    *Assert*: No manylinux floor applies, so the binary is bundled.
    """
    # Prepare
    binary = b"\x7fELF\0GLIBC_2.39\0"
    backend, _calls, bundled = _stage_portable_rust_cli(
        monkeypatch, tmp_path, binary, built_triple=None
    )
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--locked --compatibility linux")

    # Do
    backend._stage_rust_cli()

    # Assert
    assert bundled.read_bytes() == binary


@pytest.mark.parametrize("host", ["darwin", "win32"])
def test_zig_flag_off_linux_builds_the_host_rust_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str
) -> None:
    """*Prepare*: A macOS or Windows wheel build with a user-passed `--zig`.
    *Do*: Stage vibe-rs.
    *Assert*: Cargo builds it for the host, not as a Linux ELF via zig.
    """
    # Prepare
    backend, calls, bundled = _stage_portable_rust_cli(
        monkeypatch, tmp_path, b"host-rust-cli", host=host, built_triple=None
    )
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--locked --zig")

    # Do
    backend._stage_rust_cli()

    # Assert
    [(command, environment)] = calls
    assert "--target" not in command
    assert not any(name.endswith("_LINKER") for name in environment)
    assert bundled.read_bytes() == b"host-rust-cli"


@pytest.mark.parametrize(
    ("binary", "floor"),
    [
        (b"GLIBC_2.2.5\0GLIBC_2.17\0GLIBC_PRIVATE\0", (2, 17)),
        (b"GLIBC_2.9\0GLIBC_2.28\0", (2, 28)),
        (b"no glibc symbols", None),
    ],
)
def test_glibc_floor_is_the_newest_symbol_version(
    monkeypatch: pytest.MonkeyPatch, binary: bytes, floor: tuple[int, int] | None
) -> None:
    backend = _load_backend(monkeypatch)

    assert backend._glibc_floor(binary) == floor


def _stage_rust_cli_commands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    platform: str,
    flags: str,
    build_target: str | None = None,
    maturin_args: str | None = None,
) -> list[list[str]]:
    backend = _load_backend(monkeypatch)
    project = tmp_path / "project"
    manifest = project / "vibe/cli-rust/Cargo.toml"
    target = project / ".native-build/vibe-rs-target"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("[package]\nname='vibe-rs'\n")
    commands: list[list[str]] = []

    def run(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        triple = backend._cargo_target_triple(command) or build_target
        built = (target / triple if triple else target) / "release" / backend._TUI_NAME
        built.parent.mkdir(parents=True)
        built.write_bytes(b"rust-cli")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(backend.sys, "platform", platform)
    monkeypatch.setattr(backend, "_PROJECT_ROOT", project)
    monkeypatch.setattr(backend, "_TUI_MANIFEST", manifest)
    monkeypatch.setattr(backend, "_TUI_TARGET", target)
    monkeypatch.setattr(backend, "_BUNDLED_TUI", project / "vibe/_bin/vibe-rs")
    monkeypatch.setattr(backend.subprocess, "run", run)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", flags)
    if build_target is None:
        monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    else:
        monkeypatch.setenv("CARGO_BUILD_TARGET", build_target)
    if maturin_args is None:
        monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    else:
        monkeypatch.setenv("MATURIN_PEP517_ARGS", maturin_args)
        monkeypatch.setattr(backend, "_ZIG_WRAPPERS", project / ".native-build/zig")
        monkeypatch.setattr(backend.platform, "machine", lambda: "x86_64")
        monkeypatch.setattr(backend.shutil, "which", lambda _name: "/env/maturin")

    backend._stage_rust_cli()

    return commands


@pytest.mark.parametrize(
    ("platform", "maturin_args", "build_target"),
    [
        ("linux", None, None),
        ("linux", "--locked --compatibility manylinux_2_28 --zig", None),
        (
            "linux",
            "--target x86_64-unknown-linux-musl --compatibility musllinux_1_2",
            None,
        ),
        ("linux", "--target powerpc64le-unknown-linux-gnu", None),
        ("linux", "--target aarch64-unknown-linux-gnu", None),
        ("linux", None, "aarch64-unknown-linux-gnu"),
        ("darwin", None, None),
        ("win32", None, None),
    ],
)
def test_rust_cli_build_keeps_voice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    platform: str,
    maturin_args: str | None,
    build_target: str | None,
) -> None:
    """*Prepare*: vibe-rs builds on each platform, including the portable Linux
    wheel linked with zig, with no Cargo features chosen.
    *Do*: Stage vibe-rs.
    *Assert*: The build keeps the default `voice` feature without probing for
    system audio packages: miniaudio needs none to build.
    """
    # Prepare / Do
    commands = _stage_rust_cli_commands(
        monkeypatch,
        tmp_path,
        platform=platform,
        flags="--jobs 2",
        build_target=build_target,
        maturin_args=maturin_args,
    )

    # Assert
    [cargo] = commands
    assert cargo[0] == "cargo"
    assert "--no-default-features" not in cargo
    assert ["--jobs", "2"] == cargo[cargo.index("--jobs") : cargo.index("--jobs") + 2]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "flags", ["--features voice", "-Fvoice", "--all-features", "--no-default-features"]
)
@pytest.mark.parametrize(
    "maturin_args",
    [
        None,
        "--target x86_64-unknown-linux-musl --compatibility musllinux_1_2",
        "--target powerpc64le-unknown-linux-gnu",
        "--target aarch64-unknown-linux-gnu",
    ],
)
def test_rust_cli_build_passes_explicit_cargo_features_through(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    flags: str,
    maturin_args: str | None,
) -> None:
    commands = _stage_rust_cli_commands(
        monkeypatch, tmp_path, platform="linux", flags=flags, maturin_args=maturin_args
    )

    [cargo] = commands
    feature_args = flags.split()
    start = cargo.index(feature_args[0])
    assert cargo[start : start + len(feature_args)] == feature_args
    assert cargo.count(feature_args[0]) == 1


def test_stage_rust_cli_skip_preserves_existing_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    bundled = tmp_path / "vibe/_bin" / backend._TUI_NAME
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"editable-rust-cli")
    monkeypatch.setattr(backend, "_BUNDLED_TUI", bundled)
    monkeypatch.setenv("VIBE_SKIP_RUST_TUI", "1")

    backend._stage_rust_cli()

    assert bundled.read_bytes() == b"editable-rust-cli"


def test_stage_rust_cli_failure_preserves_existing_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    project = tmp_path / "project"
    manifest = project / "vibe/cli-rust/Cargo.toml"
    target = project / ".native-build/vibe-rs-target"
    bundled = project / "vibe/_bin" / backend._TUI_NAME
    manifest.parent.mkdir(parents=True)
    manifest.write_text("[package]\nname='vibe-rs'\n")
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"editable-rust-cli")
    monkeypatch.setattr(backend, "_PROJECT_ROOT", project)
    monkeypatch.setattr(backend, "_TUI_MANIFEST", manifest)
    monkeypatch.setattr(backend, "_TUI_TARGET", target)
    monkeypatch.setattr(backend, "_BUNDLED_TUI", bundled)

    def fail_build(*_args: object, **_kwargs: object) -> None:
        raise OSError("compiler failed")

    monkeypatch.setattr(backend.subprocess, "run", fail_build)

    with pytest.raises(OSError, match="compiler failed"):
        backend._stage_rust_cli()

    assert bundled.read_bytes() == b"editable-rust-cli"


def _pe_importing(*dlls: str) -> bytes:
    header = 0x40
    optional_size = 112 + 16 * 8
    section_table = header + 24 + optional_size
    raw_offset = 0x200
    address = 0x1000
    descriptors_size = 20 * (len(dlls) + 1)
    names = b""
    descriptors = b""
    for dll in dlls:
        name_rva = address + descriptors_size + len(names)
        descriptors += struct.pack("<3I", 0, 0, 0) + struct.pack("<2I", name_rva, 0)
        names += dll.encode("ascii") + b"\0"
    section = descriptors + bytes(20) + names
    image = bytearray(raw_offset + len(section))
    image[:2] = b"MZ"
    struct.pack_into("<I", image, 0x3C, header)
    image[header : header + 4] = b"PE\0\0"
    struct.pack_into("<H", image, header + 6, 1)
    struct.pack_into("<H", image, header + 20, optional_size)
    struct.pack_into("<H", image, header + 24, 0x20B)
    struct.pack_into("<I", image, header + 24 + 112 + 8, address)
    struct.pack_into(
        "<4I", image, section_table + 8, len(section), address, len(section), raw_offset
    )
    image[raw_offset:] = section
    return bytes(image)


@pytest.mark.parametrize(
    ("binary", "imports"),
    [
        (
            _pe_importing("KERNEL32.dll", "VCRUNTIME140.dll"),
            ["KERNEL32.dll", "VCRUNTIME140.dll"],
        ),
        (_pe_importing(), []),
        (b"\x7fELF\0GLIBC_2.28\0", []),
    ],
)
def test_pe_imports_lists_the_imported_dlls(
    monkeypatch: pytest.MonkeyPatch, binary: bytes, imports: list[str]
) -> None:
    backend = _load_backend(monkeypatch)

    assert backend._pe_imports(binary) == imports


def _stage_windows_rust_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, binary: bytes
) -> tuple[ModuleType, list[dict[str, str]], Path]:
    backend = _load_backend(monkeypatch)
    project = tmp_path / "project"
    manifest = project / "vibe/cli-rust/Cargo.toml"
    target = project / ".native-build/vibe-rs-target"
    bundled = project / "vibe/_bin" / backend._TUI_NAME
    manifest.parent.mkdir(parents=True)
    manifest.write_text("[package]\nname='vibe-rs'\n")
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"previous-rust-cli")
    environments: list[dict[str, str]] = []

    def run(command: list[str], *, cwd: Path, env: dict[str, str], check: bool) -> None:
        environments.append(env)
        built = target / "release" / backend._TUI_NAME
        built.parent.mkdir(parents=True)
        built.write_bytes(binary)

    monkeypatch.setattr(backend, "_PROJECT_ROOT", project)
    monkeypatch.setattr(backend, "_TUI_MANIFEST", manifest)
    monkeypatch.setattr(backend, "_TUI_TARGET", target)
    monkeypatch.setattr(backend, "_BUNDLED_TUI", bundled)
    monkeypatch.setattr(backend.subprocess, "run", run)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", "--no-default-features")
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    return backend, environments, bundled


def test_stage_rust_cli_links_the_msvc_crt_statically(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    binary = _pe_importing("KERNEL32.dll", "api-ms-win-crt-runtime-l1-1-0.dll")
    backend, environments, bundled = _stage_windows_rust_cli(
        monkeypatch, tmp_path, binary
    )
    monkeypatch.setenv(
        "CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_RUSTFLAGS", "-C debuginfo=0"
    )
    monkeypatch.delenv("CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUSTFLAGS", raising=False)

    backend._stage_rust_cli()

    [environment] = environments
    assert environment["CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_RUSTFLAGS"] == (
        "-C target-feature=+crt-static"
    )
    assert environment["CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_RUSTFLAGS"] == (
        "-C debuginfo=0 -C target-feature=+crt-static"
    )
    assert bundled.read_bytes() == binary


@pytest.mark.parametrize(
    "dll", ["VCRUNTIME140.dll", "vcruntime140_1.dll", "MSVCP140.dll"]
)
def test_windows_rust_cli_importing_the_vc_runtime_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dll: str
) -> None:
    backend, _environments, bundled = _stage_windows_rust_cli(
        monkeypatch, tmp_path, _pe_importing("KERNEL32.dll", dll)
    )

    with pytest.raises(backend.NativeBuildError, match=f"imports {dll}"):
        backend._stage_rust_cli()
    assert bundled.read_bytes() == b"previous-rust-cli"


@pytest.mark.parametrize("from_sdist", [False, True])
def test_build_wheel_stages_both_native_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, from_sdist: bool
) -> None:
    backend = _load_backend(monkeypatch)
    calls: list[str] = []
    if from_sdist:
        (tmp_path / "PKG-INFO").write_text("")
    monkeypatch.setattr(backend, "_PROJECT_ROOT", tmp_path)

    @contextmanager
    def wheel_harness():
        calls.append("harness")
        yield

    monkeypatch.setattr(backend, "_HARNESS_TARGET", tmp_path / "harness-target")
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setattr(backend, "_stage_rust_cli", lambda: calls.append("tui"))
    monkeypatch.setattr(backend, "_require_cargo", nullcontext)

    def build_wheel(*args: object) -> str:
        calls.append("wheel")
        assert "--locked" in os.environ["MATURIN_PEP517_ARGS"]
        portable = not from_sdist
        assert ("manylinux_2_28" in os.environ["MATURIN_PEP517_ARGS"]) == portable
        assert ("--zig" in os.environ["MATURIN_PEP517_ARGS"]) == portable
        assert os.environ["CARGO_TARGET_DIR"].endswith("harness-target")
        entries = [
            *backend._RUNTIME_WHEEL_MARKERS,
            backend._TUI_WHEEL_ENTRY,
            "mistralai_vibe_local_harness/_native.abi3.so",
        ]
        _write_wheel(tmp_path / "dist" / "mistral_vibe.whl", entries)
        return "mistral_vibe.whl"

    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)

    assert backend.build_wheel(str(tmp_path / "dist")) == "mistral_vibe.whl"
    assert calls == ["harness", "tui", "wheel"]


@pytest.mark.parametrize(
    "missing_entry",
    [
        "mistralai_vibe_local_harness/protocol.py",
        "mistralai_vibe_local_harness/vibe/__init__.py",
    ],
)
def test_build_wheel_rejects_wheel_missing_harness_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing_entry: str
) -> None:
    backend = _load_backend(monkeypatch)

    @contextmanager
    def wheel_harness():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setattr(backend, "_stage_rust_cli", lambda: None)

    def build_wheel(wheel_directory: str, *_args: object) -> str:
        entries = [
            *backend._RUNTIME_WHEEL_MARKERS,
            backend._TUI_WHEEL_ENTRY,
            "mistralai_vibe_local_harness/_native.abi3.so",
        ]
        entries.remove(missing_entry)
        _write_wheel(Path(wheel_directory) / "wheel.whl", entries)
        return "wheel.whl"

    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)

    with pytest.raises(backend.NativeBuildError, match="missing bundled components"):
        backend.build_wheel(str(tmp_path))


def test_build_wheel_rejects_wheel_missing_rust_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)

    @contextmanager
    def wheel_harness():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setattr(backend, "_stage_rust_cli", lambda: None)
    monkeypatch.delenv("VIBE_SKIP_RUST_TUI", raising=False)

    def build_wheel(wheel_directory: str, *_args: object) -> str:
        entries = [
            *backend._RUNTIME_WHEEL_MARKERS,
            "mistralai_vibe_local_harness/_native.abi3.so",
        ]
        _write_wheel(Path(wheel_directory) / "wheel.whl", entries)
        return "wheel.whl"

    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)

    with pytest.raises(backend.NativeBuildError, match="missing bundled components"):
        backend.build_wheel(str(tmp_path))


def test_build_wheel_skip_rust_tui_accepts_wheel_without_rust_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)

    @contextmanager
    def wheel_harness():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setenv("VIBE_SKIP_RUST_TUI", "1")

    def build_wheel(wheel_directory: str, *_args: object) -> str:
        entries = [
            *backend._RUNTIME_WHEEL_MARKERS,
            "mistralai_vibe_local_harness/_native.abi3.so",
        ]
        _write_wheel(Path(wheel_directory) / "wheel.whl", entries)
        return "wheel.whl"

    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)

    assert backend.build_wheel(str(tmp_path)) == "wheel.whl"


def test_build_wheel_rejects_missing_wheel_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)

    @contextmanager
    def wheel_harness():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setattr(backend, "_stage_rust_cli", lambda: None)
    monkeypatch.setattr(
        backend.maturin, "build_wheel", lambda *_args: "wheel.whl", raising=False
    )

    with pytest.raises(backend.NativeBuildError, match="did not produce"):
        backend.build_wheel(str(tmp_path))


def test_stage_harness_rejects_bundled_runtime_without_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    public = tmp_path / "harness"
    (public / "core").mkdir(parents=True)
    (public / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (public / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    bundled_runtime = tmp_path / "mistralai_vibe_local_harness"
    bundled_runtime.mkdir()
    (bundled_runtime / "_native.abi3.so").write_bytes(b"stray-native")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", public)
    monkeypatch.setattr(backend, "_DASHBOARD_HARNESS_ROOT", tmp_path / "missing")
    monkeypatch.setattr(backend, "_STAGED_CORE", tmp_path / "staged-core")
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)
    monkeypatch.setattr(backend, "_BUILD_ROOT", tmp_path / "build")

    with pytest.raises(backend.NativeBuildError, match="no complete bundled copy"):
        backend._stage_harness()


_LOCK_PROBE = """
import os
import sys

with open(sys.argv[1], "a+b") as handle:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(1)
"""


def test_build_lock_excludes_other_processes_while_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    build_root = tmp_path / "build"
    monkeypatch.setattr(backend, "_BUILD_ROOT", build_root)
    lock_path = build_root / backend._BUILD_LOCK_NAME
    probe = [sys.executable, "-c", _LOCK_PROBE, str(lock_path)]

    with backend._exclusive_build_lock():
        # The probe locks byte 0 without writing: on Windows the build lock
        # covers that byte of an empty file, past its end.
        assert lock_path.stat().st_size == 0
        assert subprocess.run(probe).returncode == 1

    assert subprocess.run(probe).returncode == 0
    assert lock_path.read_bytes() == b""


def test_windows_build_lock_uses_byte_range_locking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.os, "name", "nt")
    monkeypatch.setattr(backend, "_BUILD_ROOT", tmp_path / "build")

    class FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        def __init__(self) -> None:
            self.calls: list[tuple[int, int, int]] = []

        def locking(self, fd: int, mode: int, nbytes: int) -> None:
            self.calls.append((fd, mode, nbytes))

    fake_msvcrt = FakeMsvcrt()
    monkeypatch.setattr(backend, "msvcrt", fake_msvcrt, raising=False)

    with backend._exclusive_build_lock():
        pass

    assert [call[1:] for call in fake_msvcrt.calls] == [
        (FakeMsvcrt.LK_NBLCK, 1),
        (FakeMsvcrt.LK_UNLCK, 1),
    ]
    assert (tmp_path / "build" / backend._BUILD_LOCK_NAME).read_bytes() == b""


def test_windows_build_lock_retries_only_on_contention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.os, "name", "nt")
    monkeypatch.setattr(backend, "_BUILD_ROOT", tmp_path / "build")
    monkeypatch.setattr(backend.time, "sleep", lambda _seconds: None)

    class FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        def __init__(self, failures: list[OSError]) -> None:
            self.failures = failures
            self.attempts = 0

        def locking(self, fd: int, mode: int, nbytes: int) -> None:
            if mode == self.LK_NBLCK:
                self.attempts += 1
                if self.failures:
                    raise self.failures.pop(0)

    contended = FakeMsvcrt([PermissionError(13, "locked"), PermissionError(13, "")])
    monkeypatch.setattr(backend, "msvcrt", contended, raising=False)
    with backend._exclusive_build_lock():
        pass
    assert contended.attempts == 3

    broken = FakeMsvcrt([OSError(9, "bad file descriptor")])
    monkeypatch.setattr(backend, "msvcrt", broken, raising=False)
    with pytest.raises(OSError, match="bad file descriptor"):
        with backend._exclusive_build_lock():
            pass
    assert broken.attempts == 1


def test_wheel_staging_restores_editable_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    dashboard = tmp_path / "dashboard-harness"
    source_runtime = dashboard / backend._RUNTIME_PACKAGE
    staged_core = tmp_path / "staged-core"
    bundled_runtime = tmp_path / "mistralai_vibe_local_harness"
    build_root = tmp_path / "build"
    (dashboard / "core/src").mkdir(parents=True)
    (dashboard / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (dashboard / "core/src/lib.rs").write_text("// core\n")
    (dashboard / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    source_runtime.mkdir(parents=True)
    (source_runtime / "__init__.py").write_text("SOURCE = 'fresh'\n")
    bundled_runtime.mkdir()
    (bundled_runtime / "__init__.py").write_text("SOURCE = 'editable'\n")
    (bundled_runtime / "_native.abi3.so").write_bytes(b"editable-native")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", tmp_path / "missing")
    monkeypatch.setattr(backend, "_DASHBOARD_HARNESS_ROOT", dashboard)
    monkeypatch.setattr(backend, "_STAGED_CORE", staged_core)
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)
    monkeypatch.setattr(backend, "_BUILD_ROOT", build_root)

    with backend._wheel_harness():
        assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'fresh'\n"
        assert not (bundled_runtime / "_native.abi3.so").exists()

    assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'editable'\n"
    assert (bundled_runtime / "_native.abi3.so").read_bytes() == b"editable-native"


@pytest.mark.parametrize("editable", [False, True])
def test_runtime_copy_failure_preserves_existing_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, editable: bool
) -> None:
    backend = _load_backend(monkeypatch)
    dashboard = tmp_path / "dashboard-harness"
    source_runtime = dashboard / backend._RUNTIME_PACKAGE
    bundled_runtime = tmp_path / "mistralai_vibe_local_harness"
    (dashboard / "core/src").mkdir(parents=True)
    (dashboard / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (dashboard / "core/src/lib.rs").write_text("// core\n")
    (dashboard / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    source_runtime.mkdir(parents=True)
    (source_runtime / "__init__.py").write_text("SOURCE = 'fresh'\n")
    bundled_runtime.mkdir()
    (bundled_runtime / "__init__.py").write_text("SOURCE = 'editable'\n")
    (bundled_runtime / "_native.abi3.so").write_bytes(b"editable-native")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", tmp_path / "missing")
    monkeypatch.setattr(backend, "_DASHBOARD_HARNESS_ROOT", dashboard)
    monkeypatch.setattr(backend, "_STAGED_CORE", tmp_path / "staged-core")
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)
    monkeypatch.setattr(backend, "_BUILD_ROOT", tmp_path / "build")

    def fail_copy(_source_runtime: Path, _destination: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(backend, "_copy_runtime", fail_copy)

    with pytest.raises(OSError, match="disk full"):
        if editable:
            backend._stage_harness()
        else:
            with backend._wheel_harness():
                raise AssertionError("context body must not run")

    assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'editable'\n"
    assert (bundled_runtime / "_native.abi3.so").read_bytes() == b"editable-native"


def test_require_cargo_fails_clearly_when_rust_install_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")

    with pytest.raises(backend.NativeBuildError, match="rustup"):
        with backend._require_cargo():
            pytest.fail("disabled Rust installation must not enter build")


def test_require_cargo_lets_maturin_install_rust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    monkeypatch.delenv("MATURIN_NO_INSTALL_RUST", raising=False)

    bootstrap = {**os.environ, "PATH": "/mock/rust/bin"}
    monkeypatch.setattr(backend.maturin, "_get_env", lambda: bootstrap)
    before = os.environ.copy()
    with backend._require_cargo():
        assert os.environ["PATH"] == "/mock/rust/bin"
    assert dict(os.environ) == before


@pytest.mark.parametrize("hook", ["wheel", "editable"])
@pytest.mark.parametrize(
    "machine", ["ppc64le", "s390x", "riscv64", "i686", "armv7l", "x86_64"]
)
@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize(
    ("arguments", "zig"),
    [
        ([], True),
        (["--target", "x86_64-unknown-linux-musl"], False),
        (["--zig"], True),
        (["--compatibility", "linux"], False),
    ],
)
def test_missing_rust_requirements_use_maturin_before_target_resolution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hook: str,
    machine: str,
    disabled: bool,
    arguments: list[str],
    zig: bool,
) -> None:
    # Maturin 1.14.1 __init__.py:169-183 returns puccinialin; _get_env:81-91
    # installs it later. Dependency discovery must never bootstrap/query rustc.
    backend = _load_backend(monkeypatch, mock_native=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[tool.maturin]\n")
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.platform, "machine", lambda: machine)
    monkeypatch.setattr(backend.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        backend, "_native_target", lambda: pytest.fail("requirements queried rustc")
    )
    monkeypatch.setattr(
        backend.maturin, "_get_env", lambda: pytest.fail("requirements installed Rust")
    )
    monkeypatch.setattr(
        backend.maturin,
        f"get_requires_for_build_{hook}",
        getattr(real_maturin, f"get_requires_for_build_{hook}"),
        raising=False,
    )
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--jobs 2")
    if disabled:
        monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")
    else:
        monkeypatch.delenv("MATURIN_NO_INSTALL_RUST", raising=False)
    settings = {"maturin.build-args": arguments}
    before = os.environ.copy()
    expected = [] if disabled else ["puccinialin"]
    if zig and (hook == "wheel" or "--zig" in arguments):
        expected.append("ziglang==0.16.0")
    assert getattr(backend, f"get_requires_for_build_{hook}")(settings) == expected
    assert dict(os.environ) == before
    assert settings["maturin.build-args"] == arguments


@pytest.mark.parametrize(
    "hook",
    [
        "build_wheel",
        "build_editable",
        "prepare_metadata_for_build_wheel",
        "prepare_metadata_for_build_editable",
    ],
)
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("disabled", [False, True])
def test_build_hooks_bootstrap_before_resolving_shared_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hook: str,
    failed: bool,
    disabled: bool,
) -> None:
    backend = _load_backend(monkeypatch, mock_native=False)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.platform, "machine", lambda: "ppc64le")
    monkeypatch.setattr(backend, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(backend, "_TUI_TARGET", tmp_path / "cli-target")
    monkeypatch.setattr(backend, "_BUNDLED_TUI", tmp_path / "bundle/vibe-rs")
    if disabled:
        monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")
    else:
        monkeypatch.delenv("MATURIN_NO_INSTALL_RUST", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", "--no-default-features")
    monkeypatch.setattr(backend.shutil, "which", lambda _: None)
    triple = "powerpc64le-unknown-linux-gnu"
    events = []
    before = os.environ.copy()
    bootstrap = {**before, "PATH": "/mock/rust/bin", "RUSTUP_HOME": "/mock/rustup"}

    def bootstrap_rust():
        events.append("bootstrap")
        return bootstrap

    # Exercise Maturin 1.14.1 _get_env itself; only its network installer is
    # replaced. The returned mapping must wrap target probing and both builds.
    installer = ModuleType("puccinialin")
    monkeypatch.setattr(installer, "setup_rust", bootstrap_rust, raising=False)
    monkeypatch.setitem(sys.modules, "puccinialin", installer)
    monkeypatch.setattr(backend.maturin, "_get_env", real_maturin._get_env)

    def run(command, **kwargs):
        assert os.environ["PATH"] == "/mock/rust/bin"
        if command == ["rustc", "-vV"]:
            events.append("resolve")
            return subprocess.CompletedProcess(command, 0, stdout=f"host: {triple}\n")
        events.append("cli")
        assert backend._cargo_target_triple(command) == triple
        built = backend._TUI_TARGET / triple / "release/vibe-rs"
        built.parent.mkdir(parents=True)
        built.write_bytes(b"cli")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(backend.subprocess, "run", run)

    @contextmanager
    def staging():
        assert os.environ["PATH"] == "/mock/rust/bin"
        yield

    monkeypatch.setattr(backend, "_wheel_harness", staging)
    monkeypatch.setattr(backend, "_exclusive_build_lock", staging)
    monkeypatch.setattr(backend, "_stage_harness", lambda: None)
    monkeypatch.setattr(backend, "_validate_wheel_contents", lambda _: None)

    def compile_hook(directory, settings, *args):
        events.append("maturin")
        assert backend._cargo_target_triple(get_maturin_pep517_args(settings)) == triple
        assert os.environ["RUSTUP_HOME"] == "/mock/rustup"
        if failed:
            raise RuntimeError("compiler failed")
        return "result.whl"

    monkeypatch.setattr(backend.maturin, hook, compile_hook, raising=False)
    if disabled:
        with pytest.raises(backend.NativeBuildError, match="rustup"):
            getattr(backend, hook)(str(tmp_path))
        assert not events
        assert dict(os.environ) == before
        return
    if failed:
        with pytest.raises(RuntimeError, match="compiler failed"):
            getattr(backend, hook)(str(tmp_path))
    else:
        assert getattr(backend, hook)(str(tmp_path)) == "result.whl"
    assert events == [
        "bootstrap",
        "resolve",
        *(["cli"] if hook == "build_wheel" else []),
        "maturin",
    ]
    assert dict(os.environ) == before


def test_build_editable_requires_cargo_before_staging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")
    staged: list[str] = []
    monkeypatch.setattr(backend, "_stage_harness", lambda: staged.append("staged"))

    with pytest.raises(backend.NativeBuildError, match="rustup"):
        backend.build_editable("dist")

    assert staged == []


def test_build_sdist_appends_harness_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    harness = tmp_path / "harness"
    runtime = harness / backend._RUNTIME_PACKAGE
    (harness / "core/src").mkdir(parents=True)
    runtime.mkdir(parents=True)
    for path in ["core/Cargo.toml", "core/Cargo.lock", "core/src/lib.rs"]:
        (harness / path).write_text("")
    (harness / "rust-toolchain.toml").write_text("")
    (runtime / "__init__.py").write_text("")
    (runtime / "_native.abi3.so").write_bytes(b"native")
    (runtime / "README.md").write_text("internal")

    def build_sdist(scratch: str, _settings: object) -> str:
        with tarfile.open(Path(scratch) / "mistral_vibe-1.0.tar.gz", "w:gz"):
            pass
        return "mistral_vibe-1.0.tar.gz"

    uv_build = ModuleType("uv_build")
    monkeypatch.setitem(sys.modules, "uv_build", uv_build)
    monkeypatch.setattr(uv_build, "build_sdist", build_sdist, raising=False)
    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", harness)

    assert backend.build_sdist(str(tmp_path)) == "mistral_vibe-1.0.tar.gz"
    with tarfile.open(tmp_path / "mistral_vibe-1.0.tar.gz") as sdist:
        names = sdist.getnames()
    runtime_name = f"mistral_vibe-1.0/harness/{backend._RUNTIME_PACKAGE.as_posix()}"
    assert "mistral_vibe-1.0/harness/core/src/lib.rs" in names
    assert "mistral_vibe-1.0/harness/rust-toolchain.toml" in names
    assert f"{runtime_name}/__init__.py" in names
    assert f"{runtime_name}/_native.abi3.so" not in names
    assert f"{runtime_name}/README.md" not in names


def _refuse_harness_staging() -> None:
    raise AssertionError("an external-Harness build must not stage the Harness")


def test_external_harness_editable_install_is_pure_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("VIBE_EXTERNAL_HARNESS", "1")
    uv_build = ModuleType("uv_build")
    monkeypatch.setitem(sys.modules, "uv_build", uv_build)
    calls: list[str] = []

    def prepare_metadata_for_build_editable(*args: object) -> str:
        calls.append("metadata")
        return "mistral_vibe.dist-info"

    def build_editable(*args: object) -> str:
        calls.append("editable")
        return "mistral_vibe-editable.whl"

    monkeypatch.setattr(
        uv_build,
        "prepare_metadata_for_build_editable",
        prepare_metadata_for_build_editable,
        raising=False,
    )
    monkeypatch.setattr(uv_build, "build_editable", build_editable, raising=False)
    monkeypatch.setattr(backend, "_stage_harness", _refuse_harness_staging)

    assert backend.get_requires_for_build_editable() == [backend._UV_BUILD_REQUIREMENT]
    assert (
        backend.prepare_metadata_for_build_editable("meta") == "mistral_vibe.dist-info"
    )
    assert backend.build_editable("dist") == "mistral_vibe-editable.whl"
    assert calls == ["metadata", "editable"]


@pytest.mark.parametrize("value", ["", "0", "true"])
def test_external_harness_needs_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("VIBE_EXTERNAL_HARNESS", value)
    monkeypatch.setattr(
        backend.maturin,
        "get_requires_for_build_editable",
        lambda _settings: ["maturin-runtime"],
        raising=False,
    )

    assert backend.get_requires_for_build_editable() == ["maturin-runtime"]


def test_wheel_build_ignores_external_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("VIBE_EXTERNAL_HARNESS", "1")
    calls: list[str] = []

    @contextmanager
    def wheel_harness():
        calls.append("harness")
        yield

    def build_wheel(wheel_directory: str, *_args: object) -> str:
        calls.append("wheel")
        _write_wheel(
            Path(wheel_directory) / "mistral_vibe.whl",
            [*backend._RUNTIME_WHEEL_MARKERS, backend._TUI_WHEEL_ENTRY],
        )
        return "mistral_vibe.whl"

    monkeypatch.setattr(backend, "_HARNESS_TARGET", tmp_path / "harness-target")
    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setattr(backend, "_stage_rust_cli", lambda: calls.append("tui"))
    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)

    assert backend.build_wheel(str(tmp_path / "dist")) == "mistral_vibe.whl"
    assert calls == ["harness", "tui", "wheel"]


def _write_file_wheel(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as wheel:
        for name, data in files.items():
            wheel.writestr(name, data)
    return path


def test_prebuilt_natives_assemble_the_combined_layout_without_compiling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    harness = _write_file_wheel(
        tmp_path
        / "mistralai_vibe_local_harness-0.5.1-cp312-abi3-manylinux_2_28_x86_64.whl",
        {
            "mistralai_vibe_local_harness/__init__.py": b"",
            "mistralai_vibe_local_harness/_native.abi3.so": b"native",
            "mistralai_vibe_local_harness-0.5.1.dist-info/WHEEL": b"Tag: x",
        },
    )
    rust_tui = tmp_path / "vibe-rs"
    rust_tui.write_bytes(b"tui")
    uv_build = ModuleType("uv_build")
    monkeypatch.setitem(sys.modules, "uv_build", uv_build)

    def build_wheel(directory: str, *args: object) -> str:
        name = "mistral_vibe-1.0.0-py3-none-any.whl"
        _write_file_wheel(
            Path(directory) / name,
            {
                "vibe/__init__.py": b"",
                "vibe/cli-rust/Cargo.toml": b"",
                "mistral_vibe-1.0.0.dist-info/METADATA": b"Name: mistral-vibe",
                "mistral_vibe-1.0.0.dist-info/WHEEL": b"Root-Is-Purelib: true",
                "mistral_vibe-1.0.0.dist-info/RECORD": b"",
            },
        )
        return name

    monkeypatch.setattr(uv_build, "build_wheel", build_wheel, raising=False)
    monkeypatch.setattr(backend, "_require_cargo", _refuse_harness_staging)
    monkeypatch.setenv("VIBE_PREBUILT_HARNESS_WHEEL", str(harness))
    monkeypatch.setenv("VIBE_PREBUILT_RUST_TUI", str(rust_tui))

    assert backend.get_requires_for_build_wheel() == [backend._UV_BUILD_REQUIREMENT]
    name = backend.build_wheel(str(tmp_path))

    assert name == "mistral_vibe-1.0.0-cp312-abi3-manylinux_2_28_x86_64.whl"
    with zipfile.ZipFile(tmp_path / name) as wheel:
        assert sorted(wheel.namelist()) == [
            "mistral_vibe-1.0.0.dist-info/METADATA",
            "mistral_vibe-1.0.0.dist-info/RECORD",
            "mistral_vibe-1.0.0.dist-info/WHEEL",
            "mistralai_vibe_local_harness/__init__.py",
            "mistralai_vibe_local_harness/_native.abi3.so",
            "vibe/__init__.py",
            "vibe/_bin/vibe-rs",
        ]
        assert wheel.getinfo("vibe/_bin/vibe-rs").external_attr >> 16 == 0o100755
        assert wheel.read("mistral_vibe-1.0.0.dist-info/WHEEL").decode().splitlines()[
            2:
        ] == ["Root-Is-Purelib: false", "Tag: cp312-abi3-manylinux_2_28_x86_64"]
        record = wheel.read("mistral_vibe-1.0.0.dist-info/RECORD").decode()
        assert "vibe/_bin/vibe-rs,sha256=" in record


def test_prebuilt_harness_needs_a_prebuilt_rust_tui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("VIBE_PREBUILT_HARNESS_WHEEL", "harness.whl")
    monkeypatch.delenv("VIBE_PREBUILT_RUST_TUI", raising=False)

    with pytest.raises(backend.NativeBuildError, match="VIBE_PREBUILT_RUST_TUI"):
        backend.build_wheel("dist")


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (None, ["--target", "x86_64-unknown-linux-musl", "--jobs", "2"]),
        (
            {"build-args": "--target=x86_64-unknown-linux-musl --jobs 3"},
            ["--target=x86_64-unknown-linux-musl", "--jobs", "3"],
        ),
        (
            {
                "maturin.build-args": [
                    "--target",
                    "x86_64-unknown-linux-musl",
                    "--jobs",
                    "4",
                ]
            },
            ["--target", "x86_64-unknown-linux-musl", "--jobs", "4"],
        ),
        (
            {
                "maturin.build-args": '--target x86_64-unknown-linux-musl --config "env.VALUE=hello world"',
                "build-args": "--target x86_64-unknown-linux-gnu",
            },
            [
                "--target",
                "x86_64-unknown-linux-musl",
                "--config",
                "env.VALUE=hello world",
            ],
        ),
        (
            {"build-args": ["--target", "x86_64-unknown-linux-musl"]},
            ["--target", "x86_64-unknown-linux-musl"],
        ),
    ],
)
def test_maturin_args_are_normalized_once_with_actual_helper(
    monkeypatch: pytest.MonkeyPatch, settings, expected: list[str]
) -> None:
    # Producer: Maturin 1.14.1 maturin/__init__.py:35-49. Lists are argv, not
    # repeated strings to split; config replaces env instead of appending.
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setenv(
        "MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-musl --jobs 2"
    )
    monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-unknown-linux-gnu")
    original = dict(settings or {})
    calls = []

    def resolve(settings):
        calls.append(settings)
        return get_maturin_pep517_args(settings)

    monkeypatch.setattr(backend.maturin, "get_maturin_pep517_args", resolve)
    with backend._maturin_environment(
        settings, portable_linux_wheel=True
    ) as normalized:
        args = get_maturin_pep517_args(normalized)
        assert args == [*expected, "--locked", "--compatibility", "musllinux_1_2"]
        assert not any("zig" in arg or "manylinux" in arg for arg in args)
        assert backend._cargo_target_triple(args) == "x86_64-unknown-linux-musl"
        assert "maturin.build-args" not in normalized
        assert "build-args" not in normalized
    assert calls == [settings]
    assert dict(settings or {}) == original
    assert os.environ["CARGO_BUILD_TARGET"] == "x86_64-unknown-linux-gnu"
    assert os.environ["MATURIN_PEP517_ARGS"].endswith("--jobs 2")


@pytest.mark.parametrize("args", ["", []])
def test_empty_config_replaces_environment_args(
    monkeypatch: pytest.MonkeyPatch, args
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setenv(
        "MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-musl --zig"
    )
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    with backend._maturin_environment({"maturin.build-args": args}) as normalized:
        assert get_maturin_pep517_args(normalized) == [
            "--target",
            "x86_64-unknown-linux-gnu",
            "--locked",
        ]


def _elf_with_loader(loader: str, *, bits: int = 64, endian: str = "<") -> bytes:
    # ELF PT_INTERP, as found in an Alpine CPython executable. Include a glibc
    # symbol string to ensure symbol heuristics cannot override the loader.
    header = bytearray(64 if bits == 64 else 52)
    header[:6] = b"\x7fELF" + bytes([2 if bits == 64 else 1, 1 if endian == "<" else 2])
    path = loader.encode() + b"\0"
    size = 56 if bits == 64 else 32
    offset = len(header) + size
    if bits == 64:
        struct.pack_into(endian + "Q", header, 32, len(header))
        struct.pack_into(endian + "HH", header, 54, size, 1)
        program = struct.pack(
            endian + "IIQQQQQQ", 3, 4, offset, 0, 0, len(path), len(path), 1
        )
    else:
        struct.pack_into(endian + "I", header, 28, len(header))
        struct.pack_into(endian + "HH", header, 42, size, 1)
        program = struct.pack(
            endian + "IIIIIIII", 3, offset, 0, 0, len(path), len(path), 4, 1
        )
    return bytes(header) + program + path + b"GLIBC_2.2.5\0"


@pytest.mark.parametrize(
    ("loader", "musl"),
    [("/lib/ld-musl-x86_64.so.1", True), ("/lib64/ld-linux-x86-64.so.2", False)],
)
@pytest.mark.parametrize(("bits", "endian"), [(64, "<"), (32, ">")])
def test_interpreter_libc_fallback_reads_the_real_elf_loader(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    loader: str,
    musl: bool,
    bits: int,
    endian: str,
) -> None:
    backend = _load_backend(monkeypatch, mock_native=False)
    interpreter = tmp_path / "python"
    interpreter.write_bytes(_elf_with_loader(loader, bits=bits, endian=endian))
    monkeypatch.setattr(backend.sys, "executable", str(interpreter))
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(backend.platform, "libc_ver", lambda: ("glibc", "2.2.5"))
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)

    def missing_rust(*args, **kwargs):
        raise FileNotFoundError("rustc")

    monkeypatch.setattr(backend.subprocess, "run", missing_rust)
    assert backend._interpreter_uses_musl() == musl
    with backend._maturin_environment(portable_linux_wheel=True):
        args = shlex.split(os.environ["MATURIN_PEP517_ARGS"])
        assert (
            backend._cargo_target_triple(args)
            == f"x86_64-unknown-linux-{'musl' if musl else 'gnu'}"
        )
        assert args[-2:] == (
            ["--compatibility", "musllinux_1_2"]
            if musl
            else ["manylinux_2_28", "--zig"]
        )


@pytest.mark.parametrize(
    "host",
    ["x86_64-unknown-linux-musl", "x86_64-unknown-linux-gnu", "aarch64-apple-darwin"],
)
def test_native_target_uses_rustc_host_before_interpreter_guess(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    backend = _load_backend(monkeypatch, mock_native=False)

    def rustc(command, **kwargs):
        assert command == ["rustc", "-vV"]
        return subprocess.CompletedProcess(
            command, 0, stdout=f"rustc 1.97.1\nhost: {host}\nrelease: 1.97.1\n"
        )

    monkeypatch.setattr(backend.subprocess, "run", rustc)
    monkeypatch.setattr(
        backend,
        "_interpreter_uses_musl",
        lambda: pytest.fail("loader must not override rustc"),
    )
    assert backend._native_target() == host


@pytest.mark.parametrize("source", ["native", "env", "config"])
def test_musl_wheel_requires_no_zig_build_dependency(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    # This tests installed-compiler target resolution, not bootstrap discovery.
    # The Vibe unit CI lane intentionally has no rustc on PATH.
    monkeypatch.setattr(backend.shutil, "which", lambda _: "/mock/rust/bin/rustc")
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    settings = None
    if source == "native":
        monkeypatch.setattr(
            backend, "_native_target", lambda: "x86_64-unknown-linux-musl"
        )
    elif source == "env":
        monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-unknown-linux-musl")
        monkeypatch.setattr(
            backend, "_native_target", lambda: pytest.fail("env overrides host")
        )
    else:
        settings = {"maturin.build-args": "--target x86_64-unknown-linux-musl"}
    monkeypatch.setattr(
        backend.maturin, "get_requires_for_build_wheel", lambda _: [], raising=False
    )
    assert backend.get_requires_for_build_wheel(settings) == []


@pytest.mark.parametrize("hook", ["wheel", "editable"])
def test_missing_rust_native_musl_requirements_use_interpreter_loader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hook: str
) -> None:
    # Maturin 1.14.1 declares puccinialin without Rust; native-musl detection
    # before bootstrap comes from the real ELF PT_INTERP contract, not rustc.
    backend = _load_backend(monkeypatch, mock_native=False)
    (tmp_path / "pyproject.toml").write_text("[tool.maturin]\n")
    interpreter = tmp_path / "python"
    interpreter.write_bytes(_elf_with_loader("/lib/ld-musl-x86_64.so.1"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.sys, "executable", str(interpreter))
    monkeypatch.setattr(backend.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        backend, "_native_target", lambda: pytest.fail("missing Rust must use loader")
    )
    monkeypatch.setattr(
        backend.maturin,
        f"get_requires_for_build_{hook}",
        getattr(real_maturin, f"get_requires_for_build_{hook}"),
        raising=False,
    )
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    monkeypatch.delenv("MATURIN_NO_INSTALL_RUST", raising=False)
    assert getattr(backend, f"get_requires_for_build_{hook}")() == ["puccinialin"]


@pytest.mark.parametrize(
    "flags", ["-- --cfg review_flag", "-- --target other", "-- --target=other"]
)
def test_cli_flags_reject_unsupported_cargo_build_trailing_arguments(
    monkeypatch: pytest.MonkeyPatch, flags: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", flags)
    before = os.environ.copy()
    # Cargo 1.97.1 `build` accepts options only, unlike `rustc` or `run`.
    # Real _stage_rust_cli probes reject all three forms with exit 1.
    with pytest.raises(backend.NativeBuildError, match="cargo build.*trailing"):
        backend._rust_cli_build_flags()
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    "flags", ["--target=x86_64-unknown-linux-gnu", "--target x86_64-unknown-linux-gnu"]
)
def test_contradictory_cli_target_fails_before_any_staging(
    monkeypatch: pytest.MonkeyPatch, flags: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", flags)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-musl")
    monkeypatch.setattr(
        backend, "_wheel_harness", lambda: pytest.fail("must fail before staging")
    )
    before = os.environ.copy()
    with pytest.raises(backend.NativeBuildError, match="contradicts.*Harness"):
        backend.build_wheel("dist")
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    "args",
    ["--target", "--target=", "--target custom.json", "--target one --target two"],
)
def test_unresolved_target_reports_actionable_error(
    monkeypatch: pytest.MonkeyPatch, args: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", args)
    with pytest.raises(backend.NativeBuildError, match="target"):
        with backend._maturin_environment():
            pytest.fail("invalid target must not start build")


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("equals_target", [False, True])
@pytest.mark.parametrize(
    "target", ["x86_64-unknown-linux-musl", "universal2-apple-darwin"]
)
def test_combined_wheel_uses_one_target_and_restores_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failed: bool,
    target: str,
    equals_target: bool,
) -> None:
    backend = _load_backend(monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(backend, "_PROJECT_ROOT", project)
    monkeypatch.setattr(backend, "_TUI_TARGET", project / "cli-target")
    monkeypatch.setattr(backend, "_BUNDLED_TUI", project / "vibe/_bin/vibe-rs")
    monkeypatch.setattr(backend, "_HARNESS_TARGET", project / "harness-target")
    monkeypatch.setattr(
        backend.sys, "platform", "linux" if "musl" in target else "darwin"
    )
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-gnu --zig")
    monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-unknown-linux-gnu")
    cli_target = f"--target={target}" if equals_target else f"--target {target}"
    monkeypatch.setenv("CARGO_BUILD_FLAGS", f"--no-default-features {cli_target}")
    monkeypatch.setenv("RUSTFLAGS", "-C debuginfo=0")
    monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", "-C\x1fopt-level=2")
    name = f"CARGO_TARGET_{target.upper().replace('-', '_')}_RUSTFLAGS"
    monkeypatch.setenv(name, "-C target-feature=+crt-static")
    before = os.environ.copy()
    settings = {"maturin.build-args": ["--target", target], "other": "retained"}
    commands = []

    @contextmanager
    def wheel_harness():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)

    def run(command, *, env, **kwargs):
        commands.append(command)
        assert env["RUSTFLAGS"] == before["RUSTFLAGS"]
        assert env["CARGO_ENCODED_RUSTFLAGS"] == before["CARGO_ENCODED_RUSTFLAGS"]
        assert env[name] == before[name]
        assert "-crt-static" not in " ".join(command)
        assert "--zig" not in os.environ["MATURIN_PEP517_ARGS"]
        if command[0] == "cargo":
            triple = backend._cargo_target_triple(command)
            built = backend._TUI_TARGET / triple / "release" / backend._TUI_NAME
        else:
            assert command[:2] == ["lipo", "-create"]
            assert command[2:4] == [
                str(backend._TUI_TARGET / architecture / "release" / backend._TUI_NAME)
                for architecture in ("aarch64-apple-darwin", "x86_64-apple-darwin")
            ]
            built = Path(command[-1])
        built.parent.mkdir(parents=True, exist_ok=True)
        built.write_bytes(b"cli")

    monkeypatch.setattr(backend.subprocess, "run", run)

    def build_wheel(directory, normalized, metadata):
        assert normalized == {"other": "retained"}
        args = get_maturin_pep517_args(normalized)
        assert backend._cargo_target_triple(args) == target
        assert args.count("--locked") == 1
        assert os.environ["CARGO_TARGET_DIR"] == str(backend._HARNESS_TARGET)
        assert backend._BUNDLED_TUI.read_bytes() == b"cli"
        if failed:
            raise RuntimeError("extension failed")
        _write_wheel(
            Path(directory) / "combined.whl",
            [*backend._RUNTIME_WHEEL_MARKERS, backend._TUI_WHEEL_ENTRY],
        )
        return "combined.whl"

    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)
    if failed:
        with pytest.raises(RuntimeError, match="extension failed"):
            backend.build_wheel(str(tmp_path), settings)
    else:
        assert backend.build_wheel(str(tmp_path), settings) == "combined.whl"
    expected = (
        [target]
        if "musl" in target
        else ["aarch64-apple-darwin", "x86_64-apple-darwin"]
    )
    assert [
        backend._cargo_target_triple(c) for c in commands if c[0] == "cargo"
    ] == expected
    assert dict(os.environ) == before
    assert settings["maturin.build-args"] == ["--target", target]


@pytest.mark.parametrize(
    "hook",
    [
        "prepare_metadata_for_build_wheel",
        "prepare_metadata_for_build_editable",
        "build_editable",
    ],
)
def test_metadata_and_editable_hooks_keep_normalized_config_args(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hook: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--zig --compatibility manylinux_2_28")
    monkeypatch.setenv("CARGO_TARGET_DIR", "original-target")
    settings = {
        "maturin.build-args": ["--target", "x86_64-unknown-linux-musl", "--frozen"]
    }
    before = os.environ.copy()

    @contextmanager
    def staging():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", staging)
    monkeypatch.setattr(backend, "_exclusive_build_lock", staging)
    monkeypatch.setattr(backend, "_stage_harness", lambda: None)

    def build(directory, normalized, *args):
        assert get_maturin_pep517_args(normalized) == [
            "--target",
            "x86_64-unknown-linux-musl",
            "--frozen",
        ]
        assert os.environ["CARGO_TARGET_DIR"] == str(backend._HARNESS_TARGET)
        return "result"

    monkeypatch.setattr(backend.maturin, hook, build, raising=False)
    assert getattr(backend, hook)(str(tmp_path), settings) == "result"
    assert dict(os.environ) == before


@pytest.mark.parametrize("bits", [32, 64])
def test_malformed_interpreter_is_not_treated_as_musl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bits: int
) -> None:
    backend = _load_backend(monkeypatch)
    interpreter = tmp_path / "python"
    interpreter.write_bytes(b"\x7fELF" + bytes([2 if bits == 64 else 1]))
    monkeypatch.setattr(backend.sys, "executable", str(interpreter))
    assert not backend._interpreter_uses_musl()


@pytest.mark.parametrize(
    "flags",
    ["--target=x86_64-unknown-linux-musl", "--target x86_64-unknown-linux-musl"],
)
def test_matching_cli_and_extension_targets_are_allowed(
    monkeypatch: pytest.MonkeyPatch, flags: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", flags)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-musl")
    with backend._maturin_environment():
        assert (
            backend._cargo_target_triple(shlex.split(os.environ["MATURIN_PEP517_ARGS"]))
            == "x86_64-unknown-linux-musl"
        )


@pytest.mark.parametrize("compatibility", ["musllinux_1_2", "linux"])
@pytest.mark.parametrize("flag", ["--compatibility", "--manylinux"])
@pytest.mark.parametrize("separator", [" ", "="])
def test_musl_explicit_compatibility_is_retained_without_adding_zig(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    compatibility: str,
    flag: str,
    separator: str,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.maturin]\n")
    monkeypatch.chdir(tmp_path)
    backend = _load_backend(monkeypatch)
    args = f"--target x86_64-unknown-linux-musl {flag}{separator}{compatibility}"
    monkeypatch.setenv("MATURIN_PEP517_ARGS", args)
    monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")
    with backend._maturin_environment(portable_linux_wheel=True) as settings:
        normalized = os.environ["MATURIN_PEP517_ARGS"]
        assert normalized == args.replace(f"{flag}=", f"{flag} ") + " --locked"
        commands = []

        def run(command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=b"/mock/result.whl\n")

        with monkeypatch.context() as patch:
            patch.setattr(real_maturin.subprocess, "run", run)
            patch.setattr(real_maturin.shutil, "copy2", lambda *args: None)
            assert real_maturin.build_wheel("dist", settings) == "result.whl"
        [command] = commands
        assert "off" not in command
        assert "--zig" not in command
        assert command[command.index(flag) + 1] == compatibility


@pytest.mark.parametrize(
    ("arguments", "target", "valid"),
    [
        (["--compatibility", "musllinux_1_2", "manylinux_2_28"], "musl", False),
        (["--manylinux=musllinux_1_2", "manylinux_2_28"], "musl", False),
        (
            ["--compatibility", "musllinux_1_2", "--manylinux=manylinux_2_28"],
            "musl",
            False,
        ),
        (["--compatibility", "manylinux_2_28", "musllinux_1_2"], "gnu", False),
        (["--compatibility", "linux", "--out", "/tmp/manylinux-wheels"], "musl", True),
        (["--compatibility", "linux", "--out", "/tmp/musllinux-wheels"], "gnu", True),
        (
            ["--compatibility", "linux", "--config", "env.VALUE=musllinux_1_2"],
            "gnu",
            True,
        ),
    ],
)
def test_wheel_libc_validation_reads_only_compatibility_values(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str], target: str, valid: bool
) -> None:
    # Maturin 1.14.1 src/build_options.rs:51-58 accepts multiple tag values.
    backend = _load_backend(monkeypatch)
    triple = f"x86_64-unknown-linux-{target}"
    if valid:
        assert backend._wheel_arguments(arguments, triple, True) == arguments + [
            "--locked"
        ]
    else:
        with pytest.raises(backend.NativeBuildError, match="compatibility contradicts"):
            backend._wheel_arguments(arguments, triple, True)


@pytest.mark.parametrize("target_source", ["env", "cargo-config", "explicit", "equals"])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize(
    "trailing",
    [
        ["--", "--cfg", "review_flag"],
        ["--", "--target", "x86_64-unknown-linux-gnu"],
        ["--", "--target=x86_64-unknown-linux-gnu"],
    ],
)
def test_maturin_environment_keeps_target_before_trailing_rustc_arguments(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    target_source: str,
    failed: bool,
    trailing: list[str],
) -> None:
    # Maturin 1.14.1 __init__.py:99-117 passes our normalized argv to its CLI;
    # src/cargo_options.rs:123-125 treats everything after -- as rustc args.
    backend = _load_backend(monkeypatch)
    (tmp_path / "pyproject.toml").write_text("[tool.maturin]\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(backend, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(backend, "_native_target", lambda: "x86_64-unknown-linux-gnu")
    monkeypatch.setattr(backend, "_TUI_TARGET", tmp_path / "cli-target")
    monkeypatch.setattr(
        backend, "_BUNDLED_TUI", tmp_path / "bundle" / backend._TUI_NAME
    )
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", "--no-default-features")
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--jobs 2")
    target = "x86_64-unknown-linux-musl"
    arguments = []
    if target_source == "env":
        monkeypatch.setenv("CARGO_BUILD_TARGET", target)
    elif target_source == "cargo-config":
        config = tmp_path / ".cargo/config.toml"
        config.parent.mkdir()
        config.write_text('[build]\ntarget = "aarch64-unknown-linux-musl"\n')
        target = "x86_64-unknown-linux-gnu"
    elif target_source == "explicit":
        arguments = ["--target", target]
    else:
        arguments = [f"--target={target}"]
    settings = {"maturin.build-args": arguments + trailing, "other": "retained"}
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[0] == "cargo":
            assert backend._cargo_target_triple(command) == target
            built = backend._TUI_TARGET / target / "release" / backend._TUI_NAME
            built.parent.mkdir(parents=True)
            built.write_bytes(b"cli")
            return subprocess.CompletedProcess(command, 0)
        assert command[:3] == ["maturin", "pep517", "build-wheel"]
        boundary = command.index("--")
        assert backend._cargo_target_triple(command[:boundary]) == target
        assert command[boundary:] == trailing
        if failed:
            raise RuntimeError("compiler failed")
        return subprocess.CompletedProcess(command, 0, stdout=b"/mock/result.whl\n")

    monkeypatch.setattr(backend.subprocess, "run", run)
    monkeypatch.setattr(real_maturin, "_get_env", lambda: None)
    before = os.environ.copy()

    def build() -> None:
        with backend._maturin_environment(settings) as normalized:
            assert normalized == {"other": "retained"}
            assert get_maturin_pep517_args(normalized)[-len(trailing) :] == trailing
            backend._stage_rust_cli()
            with monkeypatch.context() as patch:
                patch.setattr(real_maturin.shutil, "copy2", lambda *args: None)
                assert (
                    real_maturin.build_wheel(str(tmp_path), normalized) == "result.whl"
                )

    if failed:
        with pytest.raises(RuntimeError, match="compiler failed"):
            build()
    else:
        build()
    assert len(commands) == 2
    assert dict(os.environ) == before
    assert settings["maturin.build-args"] == arguments + trailing


def test_cli_build_failure_restores_invocation_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-musl")
    before = os.environ.copy()

    @contextmanager
    def staging():
        yield

    def fail_cli():
        raise RuntimeError("CLI build failed")

    monkeypatch.setattr(backend, "_wheel_harness", staging)
    monkeypatch.setattr(backend, "_stage_rust_cli", fail_cli)
    with pytest.raises(RuntimeError, match="CLI build failed"):
        backend.build_wheel("dist")
    assert dict(os.environ) == before


@pytest.mark.parametrize("target_source", ["native", "env", "config", "config-list"])
def test_windows_32bit_interpreter_target_is_shared_without_duplicates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target_source: str
) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.maturin]\n")
    monkeypatch.chdir(tmp_path)
    backend = _load_backend(monkeypatch)
    # Producer: Maturin 1.14.1 maturin/__init__.py:65-72 adds i686 for
    # 32-bit Python on AMD64 Windows, before user argv in _build_wheel:99-105.
    monkeypatch.setattr(real_maturin.platform, "system", lambda: "Windows")
    monkeypatch.setattr(real_maturin.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(real_maturin.struct, "calcsize", lambda _: 4)
    assert real_maturin._additional_pep517_args() == [
        "--target",
        "i686-pc-windows-msvc",
    ]
    monkeypatch.setattr(backend, "_native_target", lambda: "x86_64-pc-windows-msvc")
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", "--no-default-features")
    settings = None
    if target_source == "env":
        monkeypatch.setenv("CARGO_BUILD_TARGET", "i686-pc-windows-msvc")
    elif target_source == "config":
        settings = {"maturin.build-args": "--target=i686-pc-windows-msvc"}
    elif target_source == "config-list":
        settings = {"maturin.build-args": ["--target", "i686-pc-windows-msvc"]}
    monkeypatch.setattr(backend, "_TUI_TARGET", tmp_path / "cli-target")
    monkeypatch.setattr(
        backend, "_BUNDLED_TUI", tmp_path / "bundle" / backend._TUI_NAME
    )
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[0] == "cargo":
            assert backend._cargo_target_triple(command) == "i686-pc-windows-msvc"
            assert kwargs["env"]["CARGO_TARGET_I686_PC_WINDOWS_MSVC_RUSTFLAGS"] == (
                backend._STATIC_CRT_FLAG
            )
            built = (
                backend._TUI_TARGET / "i686-pc-windows-msvc/release" / backend._TUI_NAME
            )
            built.parent.mkdir(parents=True)
            built.write_bytes(b"cli")
            return subprocess.CompletedProcess(command, 0)
        assert command[:3] == ["maturin", "pep517", "build-wheel"]
        assert backend._cargo_target_triple(command) == "i686-pc-windows-msvc"
        return subprocess.CompletedProcess(command, 0, stdout=b"/mock/result.whl\n")

    monkeypatch.setattr(backend.subprocess, "run", run)
    monkeypatch.setattr(real_maturin, "_get_env", lambda: None)
    before = os.environ.copy()
    with backend._maturin_environment(settings) as normalized:
        backend._stage_rust_cli()
        # Call the real Maturin producer; only its compiler invocation/copy is mocked.
        with monkeypatch.context() as patch:
            patch.setattr(real_maturin.shutil, "copy2", lambda *args: None)
            assert real_maturin.build_wheel(str(tmp_path), normalized) == "result.whl"
    assert len(commands) == 2
    assert dict(os.environ) == before


@pytest.mark.parametrize("source", ["env", "config"])
def test_windows_interpreter_conflicting_target_is_actionable(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    backend = _load_backend(monkeypatch)
    # Same private producer shape as Maturin 1.14.1 __init__.py:65-72.
    monkeypatch.setattr(
        backend.maturin,
        "_additional_pep517_args",
        lambda: ["--target", "i686-pc-windows-msvc"],
    )
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    settings = None
    if source == "env":
        monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-pc-windows-msvc")
    else:
        settings = {"maturin.build-args": "--target x86_64-pc-windows-msvc"}
    before = os.environ.copy()
    with pytest.raises(backend.NativeBuildError, match="interpreter.*i686"):
        with backend._maturin_environment(settings):
            pytest.fail("conflicting target must fail before building")
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    "configured_target", ["aarch64-unknown-linux-musl", "custom.json"]
)
def test_native_target_explicitly_overrides_cargo_config_without_parsing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, configured_target: str
) -> None:
    backend = _load_backend(monkeypatch)
    project = tmp_path / "project"
    config = project / ".cargo/config.toml"
    config.parent.mkdir(parents=True)
    contents = f'[build]\ntarget = "{configured_target}"\n'
    config.write_text(contents)
    monkeypatch.setattr(backend, "_PROJECT_ROOT", project)
    monkeypatch.setattr(backend, "_native_target", lambda: "x86_64-unknown-linux-gnu")
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", "--no-default-features")
    monkeypatch.setattr(backend, "_TUI_TARGET", project / "cli-target")
    monkeypatch.setattr(backend, "_BUNDLED_TUI", project / "bundle" / backend._TUI_NAME)

    def run(command, **kwargs):
        # Cargo CLI --target overrides [build].target. No Cargo process is run.
        assert backend._cargo_target_triple(command) == "x86_64-unknown-linux-gnu"
        built = (
            backend._TUI_TARGET / "x86_64-unknown-linux-gnu/release" / backend._TUI_NAME
        )
        built.parent.mkdir(parents=True)
        built.write_bytes(b"cli")

    monkeypatch.setattr(backend.subprocess, "run", run)
    with backend._maturin_environment() as normalized:
        assert (
            backend._cargo_target_triple(get_maturin_pep517_args(normalized))
            == "x86_64-unknown-linux-gnu"
        )
        backend._stage_rust_cli()
    assert config.read_text() == contents
