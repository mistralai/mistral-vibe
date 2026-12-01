"""macOS: convert TLS trust anchors once instead of at every handshake."""

from __future__ import annotations

from collections.abc import Callable
import importlib
import sys
import threading
from typing import Any, cast

# Each conversion is ~500 ctypes calls that release the GIL: up to 1 s under load.
_MAX_CACHED = 16
_lock = threading.Lock()
_arrays: dict[tuple[bytes, ...], Any] = {}
_installed = False


def install() -> None:
    """Make truststore reuse converted certificate arrays. Idempotent."""
    global _installed
    if _installed or sys.platform != "darwin":
        return
    try:
        macos = cast(Any, importlib.import_module("truststore._macos"))
    except ImportError:
        return
    convert = getattr(macos, "_der_certs_to_cf_cert_array", None)
    core = getattr(macos, "CoreFoundation", None)
    if convert is None or core is None:
        return
    retain = core.CFRetain
    retain.argtypes = [macos.CFTypeRef]
    retain.restype = macos.CFTypeRef
    macos._der_certs_to_cf_cert_array = _cached(convert, retain, core.CFRelease)
    _installed = True


def _cached(
    convert: Callable[[list[bytes]], Any],
    retain: Callable[[Any], Any],
    release: Callable[[Any], None],
) -> Callable[[list[bytes]], Any]:
    def cached(certs: list[bytes]) -> Any:
        key = tuple(certs)
        with _lock:
            array = _arrays.pop(key, None)
            if array is not None:
                return _keep(key, array)
        # Converted outside the lock: other handshakes keep reading their cached arrays.
        converted = convert(certs)
        with _lock:
            array = _arrays.pop(key, None)
            if array is None:
                array = converted
            else:
                release(converted)
            if len(_arrays) >= _MAX_CACHED:
                release(_arrays.pop(next(iter(_arrays))))
            return _keep(key, array)

    def _keep(key: tuple[bytes, ...], array: Any) -> Any:
        # Least recently used goes first: the CA list every handshake reads must outlive server chains.
        _arrays[key] = array
        # truststore releases what it is given: the cache keeps its own reference.
        retain(array)
        return array

    return cached
