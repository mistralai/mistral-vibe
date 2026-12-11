"""Validate an installed Vibe wheel owns both native delivery components.

It also checks that the target runtime dependency installed with it loads its
native extension in the same process as the bundled Harness.
"""

from __future__ import annotations

from importlib import metadata
import os
from pathlib import Path
import subprocess
import sys

import mistralai.vibe.harness.core._native as target_runtime_native

import mistralai_vibe_local_harness._native as harness_native
import mistralai_vibe_local_harness.protocol as harness_protocol
import vibe


def main() -> None:
    vibe_version = metadata.version("mistral-vibe")
    installed_distributions = {
        distribution.metadata["Name"] for distribution in metadata.distributions()
    }
    if "mistralai-vibe-local-harness" in installed_distributions:
        raise RuntimeError("standalone Harness distribution is installed")

    license_files = {
        file.name
        for file in metadata.distribution("mistral-vibe").files or []
        if file.parent.name == "licenses"
    }
    if not {"LICENSE", "NOTICE"} <= license_files:
        raise RuntimeError(f"license files are missing: {sorted(license_files)}")

    native_path = Path(harness_native.__file__ or "")
    if not native_path.is_file():
        raise RuntimeError("Harness native extension is missing")

    protocol_path = Path(harness_protocol.__file__ or "")
    if not protocol_path.is_file():
        raise RuntimeError("Harness Python runtime is missing")

    target_native_path = Path(target_runtime_native.__file__ or "")
    if not target_native_path.is_file():
        raise RuntimeError("Target runtime native extension is missing")

    vibe_module_path = vibe.__file__
    if vibe_module_path is None:
        raise RuntimeError("Vibe package location is unavailable")

    rust_cli_name = "vibe-rs.exe" if os.name == "nt" else "vibe-rs"
    rust_cli_path = Path(vibe_module_path).parent / "_bin" / rust_cli_name
    if not rust_cli_path.is_file():
        raise RuntimeError("Rust CLI is missing")
    if os.name != "nt" and not os.access(rust_cli_path, os.X_OK):
        raise RuntimeError("Rust CLI is not executable")

    print(f"mistral-vibe {vibe_version}")
    print(f"Harness extension: {native_path.name}")
    print(f"Harness runtime: {protocol_path.name}")
    print(
        f"Target runtime {metadata.version('mistralai-vibe-harness')}: "
        f"{target_native_path.name}"
    )
    print(f"Rust CLI: {rust_cli_path.name}")

    from vibe._thread_stack import interpreter_uses_musl

    if interpreter_uses_musl():
        subprocess.run(
            [sys.executable, str(Path(__file__).with_name("vibe-musl-turn-smoke.py"))],
            check=True,
            timeout=210,
        )


if __name__ == "__main__":
    main()
