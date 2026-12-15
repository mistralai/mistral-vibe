"""The messages other sessions left for a session no process could open.

They live in ``inbox.json`` beside the session's ``meta.json``, not in it:
``meta.json`` is read by listings and rewritten by every metadata update, and
a session that cannot open may keep collecting messages. Only the paths that
leave a message (under the session's lease) and the open that queues them read
or write this file, and a session with no inbox costs the open a ``stat``, not
a file open. Every method does file I/O: run it on a worker thread.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
import time
from typing import Final, Literal

from pydantic import JsonValue

from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock

INBOX_FILENAME: Final = "inbox.json"
_LOCK_FILENAME: Final = "inbox.lock"
MAX_INBOX_MESSAGES: Final = 50
MAX_INBOX_BYTES: Final = 2_000_000
_LOCK_WAIT_SECONDS: Final = 5.0
_LOCK_POLL_SECONDS: Final = 0.01

type StoredMessage = dict[str, JsonValue]
type Appended = Literal["kept", "duplicate", "full"]

_THREADS: dict[Path, Lock] = {}
_THREADS_GUARD = Lock()


def _thread_lock(path: Path) -> Lock:
    with _THREADS_GUARD:
        return _THREADS.setdefault(path, Lock())


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


class SessionInbox:
    def __init__(self, session_dir: Path) -> None:
        self._path = session_dir / INBOX_FILENAME
        self._lock_path = session_dir / _LOCK_FILENAME

    def read(self) -> list[StoredMessage]:
        """Raises ``OSError`` for an inbox that is not a list of messages, which
        a newer build may have written: it is never read as empty.
        """
        if not self._path.exists():
            return []
        return self._read()

    def append(self, message: StoredMessage) -> Appended:
        """Kept unless one with its idempotency key is already there, or the
        inbox is at its caps.
        """
        key = message.get("idempotencyKey")
        with self._exclusive():
            kept = self._read_if_any()
            if any(m.get("idempotencyKey") == key for m in kept):
                return "duplicate"
            if len(kept) >= MAX_INBOX_MESSAGES or (
                _size(message) + sum(_size(m) for m in kept) > MAX_INBOX_BYTES
            ):
                return "full"
            self._write([*kept, message])
            return "kept"

    def replace(self, key: object, replacement: StoredMessage) -> None:
        self._rewrite(
            lambda kept: [
                replacement if m.get("idempotencyKey") == key else m for m in kept
            ]
        )

    def drop(self, key: object) -> None:
        self._rewrite(lambda kept: [m for m in kept if m.get("idempotencyKey") != key])

    def _rewrite(
        self, change: Callable[[list[StoredMessage]], list[StoredMessage]]
    ) -> None:
        with self._exclusive():
            self._write(change(self._read_if_any()))

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Excludes the other threads, and the other processes that leave a
        message once this one has closed the session.
        """
        with _thread_lock(self._lock_path):
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock_path.open("a+b") as file:
                deadline = time.monotonic() + _LOCK_WAIT_SECONDS
                while True:
                    try:
                        acquire_file_lock(file)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise OSError(
                                f"Session inbox {self._path} is locked"
                            ) from None
                        time.sleep(_LOCK_POLL_SECONDS)
                try:
                    yield
                finally:
                    release_file_lock(file)

    def _read_if_any(self) -> list[StoredMessage]:
        return self._read() if self._path.exists() else []

    def _read(self) -> list[StoredMessage]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError as exc:
            raise OSError(f"Unreadable session inbox at {self._path}") from exc
        # Never overwritten: whatever else it holds may be a newer build's.
        if not isinstance(raw, list) or not all(isinstance(m, dict) for m in raw):
            raise OSError(f"Unreadable session inbox at {self._path}")
        return raw

    def _write(self, messages: list[StoredMessage]) -> None:
        if not messages:
            self._path.unlink(missing_ok=True)
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".tmp",
                dir=self._path.parent,
                delete=False,
                encoding="utf-8",
            ) as handle:
                temporary = handle.name
                json.dump(messages, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._path)
            temporary = None
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
