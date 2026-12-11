"""Size future Python workers before startup on musl-linked interpreters."""

from __future__ import annotations

import os
import struct
import sys
import threading

MUSL_THREAD_STACK_SIZE_ENV = "VIBE_MUSL_THREAD_STACK_SIZE"
DEFAULT_MUSL_THREAD_STACK_SIZE = 1_048_576
_MIN_THREAD_STACK_SIZE = 32_768


def interpreter_uses_musl() -> bool:
    """Read the running ELF's PT_INTERP, not installed libraries or libc symbols.

    This is the same ELF contract as build_backend/maturin_backend.py's probe.
    uv's musl CPython 3.12 reports ``('libc', '')`` from ``platform.libc_ver``;
    its PT_INTERP names ``/lib/ld-musl-<arch>.so.1`` instead.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        with open(sys.executable, "rb") as executable:
            header = executable.read(64)
            if (
                len(header) < 52  # noqa: PLR2004 -- ELF32 header size
                or header[:4] != b"\x7fELF"
                or header[4] not in {1, 2}
                or header[5] not in {1, 2}
            ):
                return False
            endian = "<" if header[5] == 1 else ">"
            elf64 = header[4] == 2  # noqa: PLR2004 -- ELFCLASS64
            if elf64:
                offset = struct.unpack_from(endian + "Q", header, 32)[0]
                size, count = struct.unpack_from(endian + "HH", header, 54)
                program_format = endian + "IIQQQQQQ"
            else:
                offset = struct.unpack_from(endian + "I", header, 28)[0]
                size, count = struct.unpack_from(endian + "HH", header, 42)
                program_format = endian + "IIIIIIII"
            program_size = struct.calcsize(program_format)
            if size < program_size:
                return False
            for index in range(count):
                executable.seek(offset + index * size)
                program = struct.unpack(program_format, executable.read(program_size))
                if program[0] == 3:  # noqa: PLR2004 -- PT_INTERP
                    executable.seek(program[2] if elf64 else program[1])
                    loader = executable.read(program[5] if elf64 else program[4])
                    name = loader.rstrip(b"\0").rsplit(b"/", 1)[-1]
                    return name.startswith(b"ld-musl-") and name.endswith(b".so.1")
    except (OSError, OverflowError, struct.error):
        pass
    return False


def configure_thread_stack() -> None:
    """Apply the musl-only byte policy; zero leaves all existing policy alone."""
    if not interpreter_uses_musl():
        return
    raw = os.environ.get(MUSL_THREAD_STACK_SIZE_ENV)
    error = (
        f"{MUSL_THREAD_STACK_SIZE_ENV} must be ASCII decimal bytes, at least "
        f"{_MIN_THREAD_STACK_SIZE}, or 0 to leave the thread stack policy unchanged"
    )
    if raw is None:
        size = DEFAULT_MUSL_THREAD_STACK_SIZE
    else:
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError(error)
        try:
            size = int(raw)
        except ValueError as exc:
            raise ValueError(error) from exc
        if size == 0:
            return
        if size < _MIN_THREAD_STACK_SIZE:
            raise ValueError(error)
    try:
        # CPython's _thread.stack_size() uses a default size argument of zero:
        # reading returns the old size but also resets the policy. Reapply it,
        # including a preserved larger size, before creating any workers.
        current = threading.stack_size()
        threading.stack_size(max(current, size) if raw is None else size)
    except (ValueError, RuntimeError, OverflowError) as exc:
        if raw is None:
            raise ValueError(
                f"Python could not apply the default musl thread stack size of "
                f"{DEFAULT_MUSL_THREAD_STACK_SIZE} bytes: {exc}. "
                f"Set {MUSL_THREAD_STACK_SIZE_ENV}=0 to leave the existing "
                "thread stack policy unchanged"
            ) from exc
        raise ValueError(
            f"{error}; Python could not apply the requested size: {exc}"
        ) from exc
