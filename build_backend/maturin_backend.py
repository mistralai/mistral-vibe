"""Build one Vibe wheel containing both Rust delivery artifacts.

An editable install with ``VIBE_EXTERNAL_HARNESS=1`` leaves the Harness out
instead: it builds pure-Python ``vibe`` from source and expects
``mistralai-vibe-local-harness`` to be installed separately, as a wheel built
from ``agents/harness/harness/runtimes/python`` -- the same package this backend
otherwise bundles. CI uses it so one job compiles the Harness and every Vibe
job installs that wheel, instead of each job compiling it during ``uv sync``.
Wheel builds ignore the variable: a wheel always carries the Harness.

A wheel build with ``VIBE_PREBUILT_HARNESS_WHEEL`` and ``VIBE_PREBUILT_RUST_TUI``
compiles nothing: it packages pure-Python ``vibe`` with the Harness wheel's
contents and the given vibe-rs binary, in the layout the Maturin build produces.
CI builds and caches each Rust artifact by its own sources, so a Python-only
change repackages them instead of recompiling.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import hashlib
import importlib
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
from types import ModuleType
from typing import IO, Any
import zipfile

if os.name == "nt":
    import msvcrt
else:
    import fcntl

import maturin

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_DASHBOARD_HARNESS_ROOT = _PROJECT_ROOT.parent / "agents" / "harness" / "harness"
_PUBLIC_HARNESS_ROOT = _PROJECT_ROOT / "harness"
_BUILD_ROOT = _PROJECT_ROOT / ".native-build"
_STAGED_CORE = _BUILD_ROOT / "harness-core"
_HARNESS_TARGET = _BUILD_ROOT / "harness-target"
_RUNTIME_PACKAGE = Path("runtimes/python/python/mistralai_vibe_local_harness")
_BUNDLED_RUNTIME = _PROJECT_ROOT / "mistralai_vibe_local_harness"
# Keep in sync with key_inputs in tools/buildkite-pipeline/steps/units/vibe_sdist.py.
_SDIST_HARNESS_PARTS = (
    "core/Cargo.toml",
    "core/Cargo.lock",
    "core/src",
    "rust-toolchain.toml",
    _RUNTIME_PACKAGE.as_posix(),
)
_TUI_MANIFEST = _PROJECT_ROOT / "vibe" / "cli-rust" / "Cargo.toml"
_TUI_TARGET = _BUILD_ROOT / "vibe-rs-target"
_TUI_NAME = "vibe-rs.exe" if sys.platform == "win32" else "vibe-rs"
_BUNDLED_TUI = _PROJECT_ROOT / "vibe" / "_bin" / _TUI_NAME
_EXTERNAL_HARNESS_ENV = "VIBE_EXTERNAL_HARNESS"
_PREBUILT_HARNESS_ENV = "VIBE_PREBUILT_HARNESS_WHEEL"
_PREBUILT_TUI_ENV = "VIBE_PREBUILT_RUST_TUI"
# Same range as the repository's other uv_build projects.
_UV_BUILD_REQUIREMENT = "uv_build>=0.9.7,<0.10.0"
# Exact pin: uv_build builds the published sdist.
_UV_BUILD_SDIST_REQUIREMENT = "uv_build==0.9.30"
_BUILD_LOCK_NAME = "build.lock"
_TUI_WHEEL_ENTRY = f"vibe/_bin/{_TUI_NAME}"
# The default wheel's manylinux glibc, and where vibe-rs is linked for it.
_MANYLINUX_GLIBC = (2, 28)
_ZIG_WRAPPERS = _BUILD_ROOT / "vibe-rs-zig"
_ZIG_ARCHITECTURES = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}
# Windows does not ship the VC++ runtime, and pip and uv do not put it next to
# vibe-rs.exe, so a vibe-rs.exe that imports it fails to start (0xC0000135).
_MSVC_TARGETS = (
    "i686-pc-windows-msvc",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
)
_STATIC_CRT_FLAG = "-C target-feature=+crt-static"
_PE32_PLUS_MAGIC = 0x20B
_ELFCLASS32 = 1
_ELFCLASS64 = 2
_PT_INTERP = 3
_VC_REDIST_DLL = re.compile(r"(?:vcruntime|msvcp)\d+(?:_\w+)?\.dll", re.IGNORECASE)
# Maturin's platform tag option and its alias.
_COMPATIBILITY_FLAGS = frozenset({"--compatibility", "--manylinux"})
# Maturin's legacy manylinux tags and the glibc each allows (PEP 600).
_LEGACY_MANYLINUX_GLIBC = {
    "manylinux1": (2, 5),
    "manylinux2010": (2, 12),
    "manylinux2014": (2, 17),
}
_RUNTIME_WHEEL_MARKERS = (
    "mistralai_vibe_local_harness/__init__.py",
    "mistralai_vibe_local_harness/protocol.py",
    "mistralai_vibe_local_harness/runtime.py",
    "mistralai_vibe_local_harness/session_protocol.py",
    "mistralai_vibe_local_harness/vibe/__init__.py",
)
_CARGO_MISSING = (
    "Building Vibe from source requires the Rust toolchain, but `cargo` was not "
    "found on PATH. Install it with rustup, then open a new shell and retry:\n\n"
    "    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh\n\n"
    "On Windows, download rustup-init.exe from https://rustup.rs instead.\n"
    "See https://rust-lang.org/tools/install/ and CONTRIBUTING.md "
    '("Building distributions") for details.'
)


class NativeBuildError(RuntimeError):
    """The combined native wheel inputs cannot be prepared."""


def get_requires_for_build_wheel(
    config_settings: Mapping[str, Any] | None = None,
) -> list[str]:
    if _prebuilt_natives() is not None:
        return [_UV_BUILD_REQUIREMENT]
    return _maturin_requirements(config_settings, editable=False)


def get_requires_for_build_editable(
    config_settings: Mapping[str, Any] | None = None,
) -> list[str]:
    if _external_harness():
        return [_UV_BUILD_REQUIREMENT]
    return _maturin_requirements(config_settings, editable=True)


def _maturin_requirements(
    config_settings: Mapping[str, Any] | None, *, editable: bool
) -> list[str]:
    hook = (
        maturin.get_requires_for_build_editable
        if editable
        else maturin.get_requires_for_build_wheel
    )
    portable = not editable and not _from_sdist()
    if shutil.which("rustc") is None:
        # Maturin 1.14.1 __init__.py:169-183 declares puccinialin before its
        # _get_env bootstraps Rust. No host triple is needed to discover it.
        requirements = hook(config_settings)
        arguments = list(maturin.get_maturin_pep517_args(config_settings))
        if "--" in arguments:
            arguments = arguments[: arguments.index("--")]
        target = _cargo_target_triple(arguments) or os.environ.get("CARGO_BUILD_TARGET")
        if not target and sys.platform.startswith("linux"):
            # Dependency discovery cannot require rustc. The guessed Linux
            # target needs only the interpreter libc, not a supported CPU.
            libc = "musl" if _interpreter_uses_musl() else "gnu"
            target = f"{platform.machine().lower()}-unknown-linux-{libc}"
        arguments = _wheel_arguments(arguments, target, portable)
        if "--zig" in arguments:
            requirements.append("ziglang==0.16.0")
        return requirements
    with _maturin_environment(
        config_settings, portable_linux_wheel=portable
    ) as settings:
        requirements = hook(settings)
        if "--zig" in shlex.split(os.environ["MATURIN_PEP517_ARGS"]):
            requirements.append("ziglang==0.16.0")
        return requirements


def get_requires_for_build_sdist(
    config_settings: Mapping[str, Any] | None = None,
) -> list[str]:
    del config_settings
    return [_UV_BUILD_SDIST_REQUIREMENT]


def prepare_metadata_for_build_wheel(
    metadata_directory: str, config_settings: Mapping[str, Any] | None = None
) -> str:
    if _prebuilt_natives() is not None:
        return _uv_build().prepare_metadata_for_build_wheel(
            metadata_directory, config_settings
        )
    with (
        _require_cargo(),
        _maturin_environment(config_settings) as settings,
        _wheel_harness(),
    ):
        return maturin.prepare_metadata_for_build_wheel(metadata_directory, settings)


def prepare_metadata_for_build_editable(
    metadata_directory: str, config_settings: Mapping[str, Any] | None = None
) -> str:
    if _external_harness():
        return _uv_build().prepare_metadata_for_build_editable(
            metadata_directory, config_settings
        )
    with (
        _require_cargo(),
        _maturin_environment(config_settings) as settings,
        _exclusive_build_lock(),
    ):
        _stage_harness()
        return maturin.prepare_metadata_for_build_editable(metadata_directory, settings)


def build_wheel(
    wheel_directory: str,
    config_settings: Mapping[str, Any] | None = None,
    metadata_directory: str | None = None,
) -> str:
    prebuilt = _prebuilt_natives()
    if prebuilt is not None:
        return _assemble_wheel(*prebuilt, Path(wheel_directory), config_settings)
    with (
        _require_cargo(),
        _maturin_environment(
            config_settings, portable_linux_wheel=not _from_sdist()
        ) as settings,
        _wheel_harness(),
    ):
        _stage_rust_cli()
        wheel_name = maturin.build_wheel(wheel_directory, settings, metadata_directory)
    _validate_wheel_contents(Path(wheel_directory) / wheel_name)
    return wheel_name


def build_editable(
    wheel_directory: str,
    config_settings: Mapping[str, Any] | None = None,
    metadata_directory: str | None = None,
) -> str:
    if _external_harness():
        return _uv_build().build_editable(
            wheel_directory, config_settings, metadata_directory
        )
    with (
        _require_cargo(),
        _maturin_environment(config_settings) as settings,
        _exclusive_build_lock(),
    ):
        _stage_harness()
        return maturin.build_editable(wheel_directory, settings, metadata_directory)


def _external_harness() -> bool:
    # Exactly "1", so a stray "0" or "false" keeps the default combined build.
    return os.environ.get(_EXTERNAL_HARNESS_ENV) == "1"


def _from_sdist() -> bool:
    # Only an unpacked sdist has PKG-INFO; such local builds (e.g. Homebrew)
    # need neither zig nor a manylinux tag.
    return (_PROJECT_ROOT / "PKG-INFO").is_file()


def _uv_build() -> ModuleType:
    # Resolved at call time: only sdist, external-Harness editable and
    # prebuilt-native wheel builds list uv_build as a requirement.
    return importlib.import_module("uv_build")


def _prebuilt_natives() -> tuple[Path, Path] | None:
    harness_wheel = os.environ.get(_PREBUILT_HARNESS_ENV)
    if not harness_wheel:
        return None
    rust_tui = os.environ.get(_PREBUILT_TUI_ENV)
    if not rust_tui:
        raise NativeBuildError(
            f"{_PREBUILT_HARNESS_ENV} also needs {_PREBUILT_TUI_ENV}"
        )
    return Path(harness_wheel), Path(rust_tui)


def _assemble_wheel(
    harness_wheel: Path,
    rust_tui: Path,
    wheel_directory: Path,
    config_settings: Mapping[str, Any] | None,
) -> str:
    """Package pure-Python vibe with prebuilt Harness and vibe-rs artifacts."""
    tag = harness_wheel.name.removesuffix(".whl").split("-", 2)[2]
    with tempfile.TemporaryDirectory() as scratch:
        pure_name = _uv_build().build_wheel(scratch, config_settings)
        if not pure_name.endswith("-py3-none-any.whl"):
            raise NativeBuildError(f"expected a pure-Python wheel, got {pure_name}")
        name = pure_name.replace("-py3-none-any.whl", f"-{tag}.whl")
        with (
            zipfile.ZipFile(Path(scratch) / pure_name) as python,
            zipfile.ZipFile(harness_wheel) as harness,
            zipfile.ZipFile(wheel_directory / name, "w") as wheel,
        ):
            dist_info = next(
                path.split("/")[0]
                for path in python.namelist()
                if path.split("/")[0].endswith(".dist-info")
            )
            records: list[str] = []

            def add(path: str, data: bytes, mode: int = 0o644) -> None:
                info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
                info.external_attr = (0o100000 | mode) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                wheel.writestr(info, data)
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                records.append(
                    f"{path},sha256={digest.rstrip(b'=').decode()},{len(data)}"
                )

            # Maturin leaves the Rust sources out, and vibe-rs is added below.
            skipped = (
                "vibe/cli-rust/",
                "vibe/_bin/",
                f"{dist_info}/RECORD",
                f"{dist_info}/WHEEL",
            )
            for path in python.namelist():
                if not path.endswith("/") and not path.startswith(skipped):
                    add(path, python.read(path))
            for info in harness.infolist():
                if not info.is_dir() and ".dist-info/" not in info.filename:
                    mode = (info.external_attr >> 16) & 0o777 or 0o644
                    add(info.filename, harness.read(info), mode)
            add(f"vibe/_bin/{_TUI_NAME}", rust_tui.read_bytes(), 0o755)
            python_tag, abi_tag, platform_tag = tag.split("-")
            tags = [
                f"Tag: {py}-{abi}-{platform}"
                for py in python_tag.split(".")
                for abi in abi_tag.split(".")
                for platform in platform_tag.split(".")
            ]
            metadata = ["Wheel-Version: 1.0", "Generator: mistral-vibe"]
            metadata += ["Root-Is-Purelib: false", *tags, ""]
            add(f"{dist_info}/WHEEL", "\n".join(metadata).encode())
            wheel.writestr(
                f"{dist_info}/RECORD",
                "\n".join([*records, f"{dist_info}/RECORD,,", ""]),
            )
    return name


def build_sdist(
    sdist_directory: str, config_settings: Mapping[str, Any] | None = None
) -> str:
    harness = _harness_root()
    with tempfile.TemporaryDirectory() as scratch:
        name = _uv_build().build_sdist(scratch, config_settings)
        root = name.removesuffix(".tar.gz")
        with (
            tarfile.open(Path(scratch) / name) as base,
            tarfile.open(Path(sdist_directory) / name, "w:gz") as sdist,
        ):
            for member in base.getmembers():
                sdist.addfile(member, base.extractfile(member))
            # Same harness/ layout and file set the public release sync writes.
            for part in _SDIST_HARNESS_PARTS:
                source_only = (
                    _runtime_source_only
                    if part == _RUNTIME_PACKAGE.as_posix()
                    else _source_only
                )
                sdist.add(harness / part, f"{root}/harness/{part}", filter=source_only)
    return name


def _source_only(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if member.name.endswith(("/__pycache__", ".pyc", ".so", ".pyd")):
        return None
    return member


def _runtime_source_only(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if member.isdir() or member.name.endswith((".py", ".pyi", "/py.typed")):
        return member
    return None


@contextmanager
def _require_cargo() -> Iterator[None]:
    # Maturin 1.14.1 __init__.py:81-91 returns bootstrap PATH/RUSTUP_HOME
    # overrides; it does not mutate os.environ. Share them with both components.
    if os.environ.get("MATURIN_NO_INSTALL_RUST") and shutil.which("cargo") is None:
        raise NativeBuildError(_CARGO_MISSING)
    environment = maturin._get_env()
    original = {name: os.environ.get(name) for name in environment or {}}
    if environment:
        os.environ.update(environment)
    try:
        yield
    finally:
        for name, value in original.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _harness_root() -> Path:
    for candidate in (_PUBLIC_HARNESS_ROOT, _DASHBOARD_HARNESS_ROOT):
        if (candidate / "core" / "Cargo.toml").is_file():
            return candidate
    raise NativeBuildError("Unified Harness source is missing")


def _stage_harness() -> None:
    harness_root = _harness_root()
    _stage_core(harness_root)
    source_runtime = _runtime_source(harness_root)
    if source_runtime is None:
        return
    _replace_runtime(source_runtime)


def _stage_core(harness_root: Path) -> None:
    source_core = harness_root / "core"
    toolchain = harness_root / "rust-toolchain.toml"
    if not toolchain.is_file():
        raise NativeBuildError(f"Harness Rust toolchain pin is missing: {toolchain}")
    shutil.rmtree(_STAGED_CORE, ignore_errors=True)
    _STAGED_CORE.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source_core,
        _STAGED_CORE,
        symlinks=True,
        ignore=shutil.ignore_patterns("target", ".cache"),
    )
    shutil.copy2(toolchain, _STAGED_CORE / toolchain.name)


def _runtime_source(harness_root: Path) -> Path | None:
    source_runtime = harness_root / _RUNTIME_PACKAGE
    if source_runtime.is_dir():
        return source_runtime
    if (_BUNDLED_RUNTIME / "__init__.py").is_file():
        return None
    raise NativeBuildError(
        f"Harness Python runtime is missing: no source at {source_runtime} and "
        f"no complete bundled copy at {_BUNDLED_RUNTIME}. Restore the Harness "
        "source, or rebuild from a complete checkout"
    )


def _copy_runtime(source_runtime: Path, destination: Path) -> None:
    shutil.copytree(
        source_runtime,
        destination,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_native.*"),
    )


def _prepare_runtime(source_runtime: Path) -> tuple[Path, Path]:
    _BUILD_ROOT.mkdir(parents=True, exist_ok=True)
    swap_root = Path(tempfile.mkdtemp(prefix="runtime-swap-", dir=_BUILD_ROOT))
    staged_runtime = swap_root / "staged"
    try:
        _copy_runtime(source_runtime, staged_runtime)
    except Exception:
        shutil.rmtree(swap_root, ignore_errors=True)
        raise
    return swap_root, staged_runtime


def _replace_runtime(source_runtime: Path) -> None:
    swap_root, staged_runtime = _prepare_runtime(source_runtime)
    backup = swap_root / "original"
    moved_original = False
    activation_started = False
    try:
        if _BUNDLED_RUNTIME.is_dir():
            shutil.move(_BUNDLED_RUNTIME, backup)
            moved_original = True
        activation_started = True
        shutil.move(staged_runtime, _BUNDLED_RUNTIME)
    except Exception:
        if activation_started:
            shutil.rmtree(_BUNDLED_RUNTIME, ignore_errors=True)
        if moved_original:
            shutil.move(backup, _BUNDLED_RUNTIME)
        raise
    finally:
        shutil.rmtree(swap_root, ignore_errors=True)


def _validate_wheel_contents(wheel: Path) -> None:
    if not wheel.is_file():
        raise NativeBuildError(f"Maturin did not produce {wheel}")
    with zipfile.ZipFile(wheel) as archive:
        names = frozenset(archive.namelist())
    required: list[str] = list(_RUNTIME_WHEEL_MARKERS)
    if not os.environ.get("VIBE_SKIP_RUST_TUI"):
        required.append(_TUI_WHEEL_ENTRY)
    missing = [entry for entry in required if entry not in names]
    if missing:
        raise NativeBuildError(
            f"Combined wheel is missing bundled components {', '.join(missing)} "
            f"in {wheel}: a concurrent or interrupted build clobbered the staged "
            "artifacts. Recover with: uv cache clean mistral-vibe, then reinstall; "
            "rebuilds restage the runtime from source automatically"
        )


@contextmanager
def _exclusive_build_lock() -> Iterator[None]:
    # The runtime swap moves directories in place while maturin reads them, so
    # two builds sharing one checkout must not overlap: the loser's restore
    # deletes the winner's staged package mid-build and ships a stripped wheel.
    _BUILD_ROOT.mkdir(parents=True, exist_ok=True)
    with open(_BUILD_ROOT / _BUILD_LOCK_NAME, "a+b") as lock_file:
        _acquire_build_lock(lock_file)
        try:
            yield
        finally:
            _release_build_lock(lock_file)


def _acquire_build_lock(lock_file: IO[bytes]) -> None:
    if os.name == "nt":
        # Byte 0, past the end of an empty file: Windows locks it all the
        # same, so the file is never written.
        while True:
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except PermissionError:
                # EACCES is contention: another build holds the lock. Any
                # other error is real and must not spin forever.
                time.sleep(0.5)
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)


def _release_build_lock(lock_file: IO[bytes]) -> None:
    if os.name == "nt":
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextmanager
def _wheel_harness() -> Iterator[None]:
    with _exclusive_build_lock():
        harness_root = _harness_root()
        _stage_core(harness_root)
        source_runtime = _runtime_source(harness_root)
        if source_runtime is None:
            yield
            return

        swap_root, staged_runtime = _prepare_runtime(source_runtime)
        backup = swap_root / "original"
        had_bundled_runtime = _BUNDLED_RUNTIME.is_dir()
        moved_original = False
        activation_started = False
        try:
            if had_bundled_runtime:
                shutil.move(_BUNDLED_RUNTIME, backup)
                moved_original = True
            activation_started = True
            shutil.move(staged_runtime, _BUNDLED_RUNTIME)
            yield
        finally:
            if activation_started:
                shutil.rmtree(_BUNDLED_RUNTIME, ignore_errors=True)
            if moved_original:
                shutil.move(backup, _BUNDLED_RUNTIME)
            shutil.rmtree(swap_root, ignore_errors=True)


def _stage_rust_cli() -> None:
    if os.environ.get("VIBE_SKIP_RUST_TUI"):
        return

    environment = os.environ.copy()
    environment["CARGO_TARGET_DIR"] = str(_TUI_TARGET)
    _link_msvc_crt_statically(environment)
    build_flags = _rust_cli_build_flags()
    _link_rust_cli_with_zig(environment, build_flags)
    triple = _cargo_target_triple(
        shlex.split(os.environ.get("MATURIN_PEP517_ARGS", ""))
    ) or os.environ.get("CARGO_BUILD_TARGET")
    _check_rust_cli_target(build_flags, triple)
    if triple and not _cargo_target_triple(build_flags):
        build_flags.extend(["--target", triple])
    command = [
        "cargo",
        "build",
        "--release",
        "--locked",
        "--manifest-path",
        str(_TUI_MANIFEST),
        "--bin",
        "vibe-rs",
        *build_flags,
    ]
    try:
        built = _build_rust_cli(command, environment)
    except FileNotFoundError as error:
        raise NativeBuildError(_CARGO_MISSING) from error
    if not built.is_file():
        raise NativeBuildError(f"Rust CLI build did not produce {built}")
    promised = _wheel_manylinux_glibc()
    if promised is not None:
        floor = _glibc_floor(built.read_bytes())
        if floor is not None and floor > promised:
            raise NativeBuildError(
                f"{built} needs glibc {floor[0]}.{floor[1]}, newer than the "
                f"wheel's manylinux_{promised[0]}_{promised[1]} tag allows"
            )
    redist = [
        dll for dll in _pe_imports(built.read_bytes()) if _VC_REDIST_DLL.fullmatch(dll)
    ]
    if redist:
        raise NativeBuildError(
            f"{built} imports {', '.join(redist)}, which Windows does not ship; "
            f"link it with `{_STATIC_CRT_FLAG}` (a RUSTFLAGS variable overrides it)"
        )
    staged = _TUI_TARGET.parent / f"staged-{_TUI_NAME}"
    staged.unlink(missing_ok=True)
    _BUNDLED_TUI.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(built, staged)
        staged.replace(_BUNDLED_TUI)
    finally:
        staged.unlink(missing_ok=True)


def _build_rust_cli(command: list[str], environment: dict[str, str]) -> Path:
    triple = _cargo_target_triple(command)
    release_dir = _TUI_TARGET / triple if triple else _TUI_TARGET
    built = release_dir / "release" / _TUI_NAME
    if triple == "universal2-apple-darwin":
        # Maturin 1.14.1 src/cargo_options.rs:26 treats this as a virtual
        # target; Cargo needs the two real targets, and lipo joins them.
        targets = ("aarch64-apple-darwin", "x86_64-apple-darwin")
        for target in targets:
            replacements = {triple: target, f"--target={triple}": f"--target={target}"}
            thin_command = [replacements.get(arg, arg) for arg in command]
            subprocess.run(thin_command, cwd=_PROJECT_ROOT, env=environment, check=True)
        built.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "lipo",
                "-create",
                *[str(_TUI_TARGET / t / "release" / _TUI_NAME) for t in targets],
                "-output",
                str(built),
            ],
            cwd=_PROJECT_ROOT,
            env=environment,
            check=True,
        )
    else:
        subprocess.run(command, cwd=_PROJECT_ROOT, env=environment, check=True)
    return built


def _link_msvc_crt_statically(environment: dict[str, str]) -> None:
    # Target rustflags, unlike a .cargo/config.toml, apply whatever cwd cargo runs in.
    for triple in _MSVC_TARGETS:
        name = f"CARGO_TARGET_{triple.upper().replace('-', '_')}_RUSTFLAGS"
        existing = environment.get(name)
        environment[name] = (
            f"{existing} {_STATIC_CRT_FLAG}" if existing else _STATIC_CRT_FLAG
        )


def _link_rust_cli_with_zig(
    environment: dict[str, str], build_flags: list[str]
) -> None:
    """Link vibe-rs for the manylinux glibc when Maturin links the Harness so.

    Plain cargo links against the build machine's glibc, so a wheel built on a
    newer Linux would carry a vibe-rs that the manylinux tag (manylinux_2_28 by
    default) promises to older hosts but cannot run there. On a Linux host,
    this builds it for the host's gnu target and the tag's glibc with Maturin's
    zig wrappers, as `maturin --zig` does for the Harness.
    """
    arch = _zig_rust_cli_arch(build_flags)
    if arch is None:
        return
    maturin_command = shutil.which("maturin")
    if maturin_command is None:
        raise NativeBuildError("Linking vibe-rs with zig needs `maturin` on PATH")
    triple = f"{arch}-unknown-linux-gnu"
    # Maturin's zig links for the wheel's manylinux tag, so vibe-rs does too.
    glibc = _wheel_manylinux_glibc() or _MANYLINUX_GLIBC
    zig_target = f"{arch}-linux-gnu.{glibc[0]}.{glibc[1]}"
    _ZIG_WRAPPERS.mkdir(parents=True, exist_ok=True)
    tools = {}
    for tool, arguments in (
        ("cc", f"cc -- -target {zig_target}"),
        ("c++", f"c++ -- -target {zig_target}"),
        ("ar", "ar --"),
    ):
        wrapper = _ZIG_WRAPPERS / tool
        wrapper.write_text(
            f'#!/bin/sh\nexec {shlex.quote(maturin_command)} zig {arguments} "$@"\n'
        )
        wrapper.chmod(0o755)
        tools[tool] = str(wrapper)
    target = triple.replace("-", "_")
    environment[f"CARGO_TARGET_{target.upper()}_LINKER"] = tools["cc"]
    environment[f"CC_{target}"] = tools["cc"]
    environment[f"CXX_{target}"] = tools["c++"]
    environment[f"AR_{target}"] = tools["ar"]
    build_flags.extend(["--target", triple])


def _zig_rust_cli_arch(build_flags: list[str]) -> str | None:
    """The architecture to link vibe-rs for with zig, or None without zig.

    Zig links it in a Linux build with Maturin's `--zig`, on x86_64 or
    aarch64, for the host's gnu target: no cargo target is set.
    """
    if not sys.platform.startswith("linux"):
        return None
    arguments = shlex.split(os.environ.get("MATURIN_PEP517_ARGS", ""))
    if "--zig" not in arguments:
        return None
    arch = _ZIG_ARCHITECTURES.get(platform.machine().lower())
    if arch is None:
        return None
    triple = _cargo_target_triple(arguments)
    if triple and triple != f"{arch}-unknown-linux-gnu":
        return None
    if _cargo_target_triple(build_flags) or os.environ.get("CARGO_BUILD_TARGET"):
        return None
    return arch


def _wheel_manylinux_glibc() -> tuple[int, int] | None:
    """The glibc the wheel's manylinux tag lets a Linux build need, if tagged.

    Read from the Maturin arguments, so it covers vibe-rs however it was
    linked: with zig, or with plain cargo for a `--target` or unknown machine.
    """
    if not sys.platform.startswith("linux"):
        return None
    arguments = shlex.split(os.environ.get("MATURIN_PEP517_ARGS", ""))
    if (
        "--zig" in arguments
        and not _has_compatibility(arguments)
        and platform.machine().lower() in _ZIG_ARCHITECTURES
    ):
        # Maturin's `--zig` then tags it manylinux2014, its x86_64/aarch64 minimum.
        return _LEGACY_MANYLINUX_GLIBC["manylinux2014"]
    tags = []
    for tag in _compatibility_tags(arguments):
        if match := re.fullmatch(r"manylinux_(\d+)_(\d+)", tag):
            tags.append((int(match[1]), int(match[2])))
        elif tag in _LEGACY_MANYLINUX_GLIBC:
            tags.append(_LEGACY_MANYLINUX_GLIBC[tag])
    return min(tags, default=None)


def _has_compatibility(arguments: list[str]) -> bool:
    return any(
        argument in _COMPATIBILITY_FLAGS
        or argument.startswith(tuple(f"{flag}=" for flag in _COMPATIBILITY_FLAGS))
        for argument in arguments
    )


def _compatibility_tags(arguments: list[str]) -> list[str]:
    # Maturin 1.14.1 src/build_options.rs:51-58 accepts repeated compatibility
    # options and multiple values; --manylinux is an alias.
    tags = []
    reading_tags = False
    for argument in arguments:
        if argument == "--":
            break
        flag, equals, value = argument.partition("=")
        if flag in _COMPATIBILITY_FLAGS:
            reading_tags = True
            if equals:
                tags.append(value)
        elif argument.startswith("-"):
            reading_tags = False
        elif reading_tags:
            tags.append(argument)
    return tags


def _glibc_floor(binary: bytes) -> tuple[int, int] | None:
    """The newest glibc symbol version an ELF binary needs, if any."""
    versions = {
        (int(major), int(minor))
        for major, minor in re.findall(rb"GLIBC_(\d+)\.(\d+)", binary)
    }
    return max(versions, default=None)


def _pe_imports(binary: bytes) -> list[str]:
    if binary[:2] != b"MZ":
        return []
    (header,) = struct.unpack_from("<I", binary, 0x3C)
    if binary[header : header + 4] != b"PE\0\0":
        return []
    (section_count,) = struct.unpack_from("<H", binary, header + 6)
    (optional_size,) = struct.unpack_from("<H", binary, header + 20)
    optional = header + 24
    (magic,) = struct.unpack_from("<H", binary, optional)
    directories = optional + (112 if magic == _PE32_PLUS_MAGIC else 96)
    (import_rva,) = struct.unpack_from("<I", binary, directories + 8)
    if not import_rva:
        return []
    sections = [
        struct.unpack_from("<4I", binary, optional + optional_size + index * 40 + 8)
        for index in range(section_count)
    ]

    def file_offset(rva: int) -> int:
        for virtual_size, address, raw_size, raw_offset in sections:
            if address <= rva < address + max(virtual_size, raw_size):
                return raw_offset + rva - address
        raise NativeBuildError(f"PE address {rva:#x} is outside every section")

    imports = []
    descriptor = file_offset(import_rva)
    while binary[descriptor : descriptor + 20].strip(b"\0"):
        (name_rva,) = struct.unpack_from("<I", binary, descriptor + 12)
        name = file_offset(name_rva)
        imports.append(binary[name : binary.index(b"\0", name)].decode("ascii"))
        descriptor += 20
    return imports


def _rust_cli_build_flags() -> list[str]:
    arguments = shlex.split(os.environ.get("CARGO_BUILD_FLAGS", ""))
    if "--" in arguments:
        raise NativeBuildError(
            "CARGO_BUILD_FLAGS contains cargo build options, not trailing rustc "
            "arguments. Pass rustc options through RUSTFLAGS instead."
        )
    return arguments


def _cargo_target_triple(arguments: list[str]) -> str | None:
    targets = []
    for index, argument in enumerate(arguments):
        # Maturin 1.14.1 forwards everything after -- to rustc.
        if argument == "--":
            break
        if argument.startswith("--target="):
            targets.append(argument.removeprefix("--target="))
        elif argument == "--target":
            value = arguments[index + 1 : index + 2]
            if not value or value[0].startswith("-"):
                raise NativeBuildError("--target needs a Rust target triple")
            targets.append(value[0])
    if len(targets) > 1 or targets == [""]:
        raise NativeBuildError("Set exactly one nonempty --target for both components")
    return targets[0] if targets else None


def _check_rust_cli_target(build_flags: list[str], target: str | None) -> None:
    cli_target = _cargo_target_triple(build_flags)
    if cli_target and target and cli_target != target:
        raise NativeBuildError(
            f"CARGO_BUILD_FLAGS target {cli_target!r} contradicts the Harness "
            f"target {target!r}. Set --target in maturin.build-args (or "
            "MATURIN_PEP517_ARGS) for both components; remove the CLI-only target."
        )


def _interpreter_uses_musl() -> bool:
    """Probe Python's actual ELF loader, not platform.libc_ver's symbol guess."""
    try:
        with open(sys.executable, "rb") as executable:
            header = executable.read(64)
            if (
                len(header) < 52  # noqa: PLR2004 -- ELF32 header size
                or header[:4] != b"\x7fELF"
                or header[4] not in {_ELFCLASS32, _ELFCLASS64}
            ):
                return False
            endian = "<" if header[5] == 1 else ">"
            if header[4] == _ELFCLASS64:
                offset = struct.unpack_from(endian + "Q", header, 32)[0]
                size, count = struct.unpack_from(endian + "HH", header, 54)
                program_format = endian + "IIQQQQQQ"
            else:
                offset = struct.unpack_from(endian + "I", header, 28)[0]
                size, count = struct.unpack_from(endian + "HH", header, 42)
                program_format = endian + "IIIIIIII"
            for index in range(count):
                executable.seek(offset + index * size)
                program = struct.unpack(program_format, executable.read(size))
                if program[0] == _PT_INTERP:
                    executable.seek(
                        program[2] if header[4] == _ELFCLASS64 else program[1]
                    )
                    loader = executable.read(
                        program[5] if header[4] == _ELFCLASS64 else program[4]
                    )
                    return b"ld-musl-" in loader
    except (OSError, struct.error):
        pass
    return False


def _native_target() -> str | None:
    try:
        result = subprocess.run(
            ["rustc", "-vV"],
            cwd=_PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        for line in result.stdout.splitlines():
            if line.startswith("host: "):
                return line.removeprefix("host: ").strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    if sys.platform.startswith("linux"):
        arch = _ZIG_ARCHITECTURES.get(platform.machine().lower())
        if arch:
            libc = "musl" if _interpreter_uses_musl() else "gnu"
            return f"{arch}-unknown-linux-{libc}"
        raise NativeBuildError(
            "Cannot resolve the native Rust target. Install rustc or set --target "
            "in maturin.build-args (or MATURIN_PEP517_ARGS) for both components."
        )
    return None


def _resolved_target(arguments: list[str]) -> str | None:
    # Maturin 1.14.1 src/cargo_options.rs:69 and src/target/mod.rs:267:
    # explicit --target, CARGO_BUILD_TARGET, then rustc's host triple.
    target = _cargo_target_triple(arguments) or os.environ.get("CARGO_BUILD_TARGET")
    if target and (target.endswith(".json") or "/" in target or "\\" in target):
        raise NativeBuildError(
            f"Cannot consistently resolve custom Cargo target {target!r}. "
            "Use a Rust target triple in maturin.build-args or MATURIN_PEP517_ARGS."
        )
    # Maturin 1.14.1 __init__.py:65-72 injects i686 for 32-bit Python on
    # AMD64 Windows. It precedes user argv in both wheel and metadata hooks.
    interpreter_target = _cargo_target_triple(maturin._additional_pep517_args())
    if interpreter_target:
        if target and target != interpreter_target:
            raise NativeBuildError(
                f"Maturin's interpreter target {interpreter_target!r} conflicts "
                f"with {target!r}. Use a matching Python interpreter or remove "
                "the conflicting --target / CARGO_BUILD_TARGET."
            )
        return interpreter_target
    return target or _native_target()


@contextmanager
def _maturin_environment(
    config_settings: Mapping[str, Any] | None = None,
    *,
    portable_linux_wheel: bool = False,
) -> Iterator[dict[str, Any]]:
    original_arguments = os.environ.get("MATURIN_PEP517_ARGS")
    original_target = os.environ.get("CARGO_TARGET_DIR")
    original_strip = os.environ.get("CARGO_PROFILE_RELEASE_STRIP")
    original_build_target = os.environ.get("CARGO_BUILD_TARGET")
    # Maturin 1.14.1 maturin/__init__.py:35-49: config replaces env; the
    # namespaced key wins, strings are shlex-split, lists are already argv.
    arguments = list(maturin.get_maturin_pep517_args(config_settings))
    rustc_arguments = []
    if "--" in arguments:
        boundary = arguments.index("--")
        rustc_arguments = arguments[boundary:]
        arguments = arguments[:boundary]
    target = _resolved_target(arguments)
    _check_rust_cli_target(_rust_cli_build_flags(), target)
    interpreter_target = _cargo_target_triple(maturin._additional_pep517_args())
    if interpreter_target:
        # Leave Maturin's own --target injection as the only copy, including
        # when the caller supplied the same target. Cargo gets it via env below.
        if explicit_target := _cargo_target_triple(arguments):
            if "--target" in arguments:
                index = arguments.index("--target")
                del arguments[index : index + 2]
            else:
                arguments.remove(f"--target={explicit_target}")
    elif target and not _cargo_target_triple(arguments):
        # Deliberately override Cargo [build].target, even for native builds:
        # both components must use this resolved triple, not separate configs.
        arguments.extend(["--target", target])
    arguments = _wheel_arguments(arguments, target, portable_linux_wheel)
    arguments.extend(rustc_arguments)
    # Remove config build-args after normalization so Maturin reads the adjusted
    # environment, not the original config that would discard our defaults.
    settings = dict(config_settings or {})
    settings.pop("maturin.build-args", None)
    settings.pop("build-args", None)
    os.environ["MATURIN_PEP517_ARGS"] = shlex.join(arguments)
    os.environ["CARGO_TARGET_DIR"] = str(_HARNESS_TARGET)
    if interpreter_target:
        os.environ["CARGO_BUILD_TARGET"] = interpreter_target
    # Maturin src/compile.rs:526 adds -crt-static only for the musl extension.
    # Do not set RUSTFLAGS here: the CLI must keep Cargo's flag precedence.
    # rustc's Mach-O strip writer currently misaligns the symbol string table.
    # rust-lang/rust#157750. Drop once the pinned toolchain carries the fix.
    if sys.platform == "darwin" and original_strip is None:
        os.environ["CARGO_PROFILE_RELEASE_STRIP"] = "none"
    try:
        yield settings
    finally:
        for name, original in (
            ("MATURIN_PEP517_ARGS", original_arguments),
            ("CARGO_TARGET_DIR", original_target),
            ("CARGO_PROFILE_RELEASE_STRIP", original_strip),
            ("CARGO_BUILD_TARGET", original_build_target),
        ):
            if original is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = original


def _wheel_arguments(
    arguments: list[str], target: str | None, portable_linux_wheel: bool
) -> list[str]:
    # Maturin 1.14.1 __init__.py:112-114 recognizes only standalone flags
    # before injecting its default compatibility, so normalize equals forms.
    arguments = [
        part
        for argument in arguments
        for part in (
            argument.split("=", 1)
            if argument.partition("=")[0] in _COMPATIBILITY_FLAGS
            else [argument]
        )
    ]
    if "--locked" not in arguments and "--frozen" not in arguments:
        arguments.append("--locked")
    if not target or "-linux-" not in target:
        return arguments
    musl = "-linux-musl" in target
    tags = _compatibility_tags(arguments)
    if (musl and any(tag.startswith("manylinux") for tag in tags)) or (
        not musl and any(tag.startswith("musllinux") for tag in tags)
    ):
        raise NativeBuildError(
            f"Wheel compatibility contradicts target {target!r}. Set a matching "
            "--target and --compatibility in maturin.build-args or MATURIN_PEP517_ARGS."
        )
    if not portable_linux_wheel:
        return arguments
    if not _has_compatibility(arguments):
        arguments.extend([
            "--compatibility",
            "musllinux_1_2" if musl else "manylinux_2_28",
        ])
    native_linux_wheel = "linux" in tags
    if not musl and not native_linux_wheel and "--zig" not in arguments:
        arguments.append("--zig")
    return arguments
