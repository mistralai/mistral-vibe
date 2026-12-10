from __future__ import annotations

from pathlib import Path
import platform
import struct
import subprocess
import sys

import pytest

from vibe import _thread_stack as stack


def _elf(loader: bytes, bits: int, endian: str) -> bytes:
    # PT_INTERP producer contract: build_backend/maturin_backend.py:878 and
    # tests/test_maturin_backend.py's _elf_with_loader; libc symbols don't decide.
    header = bytearray(64 if bits == 64 else 52)
    header[:6] = b"\x7fELF" + bytes([2 if bits == 64 else 1, 1 if endian == "<" else 2])
    path = loader + b"\0"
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


@pytest.mark.parametrize("bits,endian", [(64, "<"), (64, ">"), (32, "<"), (32, ">")])
@pytest.mark.parametrize(
    "loader,expected",
    [
        (b"/lib/ld-musl-x86_64.so.1", True),
        (b"/lib/ld-musl-aarch64.so.1", True),
        (b"/lib64/ld-linux-x86-64.so.2", False),
        (b"/lib/other-ld-musl-fake.so.1", False),
    ],
)
def test_running_interpreter_loader_decides_musl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bits: int,
    endian: str,
    loader: bytes,
    expected: bool,
) -> None:
    interpreter = tmp_path / "python"
    interpreter.write_bytes(_elf(loader, bits, endian))
    # Installed musl alongside GNU Python must not turn the policy on.
    (tmp_path / "ld-musl-x86_64.so.1").touch()
    monkeypatch.setattr(sys, "executable", str(interpreter))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "libc_ver", lambda: ("libc", ""))
    assert stack.interpreter_uses_musl() is expected


@pytest.mark.parametrize("host", ["darwin", "win32"])
def test_non_linux_does_not_open_interpreter(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setattr(sys, "platform", host)
    monkeypatch.setattr(
        "builtins.open", lambda *_a, **_kw: pytest.fail("interpreter opened")
    )
    assert not stack.interpreter_uses_musl()


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"MachO",
        b"\x7fELF",
        b"\x7fELF\x02\x01" + bytes(50),
        b"\x7fELF\x02\x00" + bytes(60),
        _elf(b"/lib/ld-musl-x86_64.so.1", 64, "<")[:80],
    ],
)
def test_unknown_or_truncated_interpreter_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    path = tmp_path / "python"
    path.write_bytes(data)
    monkeypatch.setattr(sys, "executable", str(path))
    assert not stack.interpreter_uses_musl()


def test_unreadable_interpreter_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing"))
    assert not stack.interpreter_uses_musl()


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], list[int]]:
    current = [0]
    mutations: list[int] = []

    def stack_size(size: int | None = None) -> int:
        before = current[0]
        if size is not None:
            mutations.append(size)
        # CPython _thread.stack_size([size=0]) returns the old policy and
        # resets it even on a no-argument read (verified on Python 3.12).
        current[0] = size or 0
        return before

    monkeypatch.setattr(stack, "interpreter_uses_musl", lambda: True)
    monkeypatch.setattr(stack.threading, "stack_size", stack_size)
    monkeypatch.delenv(stack.MUSL_THREAD_STACK_SIZE_ENV, raising=False)
    return current, mutations


@pytest.mark.parametrize("existing", [0, 32_768, 1_048_576, 8_388_608])
def test_unset_default_preserves_larger_policy(policy, existing: int) -> None:
    current, mutations = policy
    current[0] = existing
    stack.configure_thread_stack()
    stack.configure_thread_stack()
    assert current[0] == max(existing, stack.DEFAULT_MUSL_THREAD_STACK_SIZE)
    assert mutations == [max(existing, stack.DEFAULT_MUSL_THREAD_STACK_SIZE)] * 2


@pytest.mark.parametrize("raw", ["0", "000", "32768", "262144", "2097152"])
def test_explicit_bytes_and_zero(
    policy, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    current, mutations = policy
    current[0] = 8_388_608
    monkeypatch.setenv(stack.MUSL_THREAD_STACK_SIZE_ENV, raw)
    stack.configure_thread_stack()
    stack.configure_thread_stack()
    assert current[0] == (int(raw) or 8_388_608)
    assert mutations == ([int(raw)] * 2 if int(raw) else [])


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "-1",
        "+32768",
        " 32768",
        "32768\n",
        "1MiB",
        "32_768",
        "1.5",
        "１２３４５",
        "١٢٣٤٥",
        "32767",
        "1",
        "9" * 5000,
    ],
)
def test_invalid_bytes_fail_before_mutation(
    policy, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(stack.MUSL_THREAD_STACK_SIZE_ENV, raw)
    with pytest.raises(
        ValueError, match="VIBE_MUSL_THREAD_STACK_SIZE.*bytes"
    ) as caught:
        stack.configure_thread_stack()
    assert str(caught.value) == (
        "VIBE_MUSL_THREAD_STACK_SIZE must be ASCII decimal bytes, at least "
        "32768, or 0 to leave the thread stack policy unchanged"
    )
    assert policy[1] == []


@pytest.mark.parametrize(
    "error",
    [
        ValueError("unsupported value"),
        RuntimeError("not supported"),
        OverflowError("too large"),
    ],
)
def test_python_rejection_is_visible(
    policy, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def reject(size: int | None = None) -> int:
        if size is None:
            return 0
        raise error

    monkeypatch.setenv(stack.MUSL_THREAD_STACK_SIZE_ENV, "1048576")
    monkeypatch.setattr(stack.threading, "stack_size", reject)
    with pytest.raises(
        ValueError, match="VIBE_MUSL_THREAD_STACK_SIZE.*bytes"
    ) as caught:
        stack.configure_thread_stack()
    assert str(caught.value) == (
        "VIBE_MUSL_THREAD_STACK_SIZE must be ASCII decimal bytes, at least "
        "32768, or 0 to leave the thread stack policy unchanged; "
        f"Python could not apply the requested size: {error}"
    )
    assert caught.value.__cause__ is error


@pytest.mark.parametrize(
    "error",
    [
        ValueError("unsupported value"),
        RuntimeError("not supported"),
        OverflowError("too large"),
    ],
)
def test_default_python_rejection_has_opt_out_hint(
    policy, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    calls: list[int | None] = []

    def reject(size: int | None = None) -> int:
        calls.append(size)
        if size is None:
            return 0
        raise error

    monkeypatch.setattr(stack.threading, "stack_size", reject)
    with pytest.raises(ValueError) as caught:
        stack.configure_thread_stack()
    assert str(caught.value) == (
        "Python could not apply the default musl thread stack size of "
        f"1048576 bytes: {error}. Set VIBE_MUSL_THREAD_STACK_SIZE=0 to leave "
        "the existing thread stack policy unchanged"
    )
    assert caught.value.__cause__ is error
    assert calls == [None, stack.DEFAULT_MUSL_THREAD_STACK_SIZE]


def test_huge_accepted_policy_does_not_create_probe_workers(
    policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    size = 2**48
    monkeypatch.setenv(stack.MUSL_THREAD_STACK_SIZE_ENV, str(size))
    monkeypatch.setattr(
        stack.threading.Thread, "start", lambda *_: pytest.fail("probe worker started")
    )
    stack.configure_thread_stack()
    assert policy == ([size], [size])


def test_non_musl_does_not_parse_or_read_policy(
    policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(stack.MUSL_THREAD_STACK_SIZE_ENV, "invalid")
    monkeypatch.setattr(stack, "interpreter_uses_musl", lambda: False)
    monkeypatch.setattr(
        stack.threading, "stack_size", lambda *_: pytest.fail("policy read")
    )
    stack.configure_thread_stack()


def test_helper_import_has_no_policy_mutation_or_heavy_imports() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import threading, sys; before = threading.stack_size(); "
            "import vibe._thread_stack; assert threading.stack_size() == before; "
            "assert not any(m in sys.modules for m in ('pydantic', 'mcp', 'maturin', 'subprocess', 'socket'))",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_real_host_policy_is_unchanged_off_musl() -> None:
    # CPython Modules/_threadmodule.c:1415-1445 (3.12.13): a no-argument
    # stack_size() resets the policy. Keep every real mutation out of pytest.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, threading
from vibe import _thread_stack as stack
if not stack.interpreter_uses_musl():
    before = threading.stack_size(1048576)
    try:
        os.environ[stack.MUSL_THREAD_STACK_SIZE_ENV] = 'invalid'
        stack.configure_thread_stack()
        assert threading.stack_size() == 1048576
    finally:
        threading.stack_size(before)
""",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_real_supported_size_is_restored() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, threading; from vibe import _thread_stack as s; "
            "s.interpreter_uses_musl = lambda: True; before = threading.stack_size(); "
            "os.environ[s.MUSL_THREAD_STACK_SIZE_ENV] = '1048576'; "
            "s.configure_thread_stack(); s.configure_thread_stack(); "
            "assert threading.stack_size() == 1048576; "
            "os.environ.pop(s.MUSL_THREAD_STACK_SIZE_ENV); threading.stack_size(8388608); "
            "s.configure_thread_stack(); s.configure_thread_stack(); "
            "assert threading.stack_size() == 8388608; "
            "threading.stack_size(before); assert threading.stack_size() == before",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
