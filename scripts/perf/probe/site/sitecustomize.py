"""Starts the perf probe in a process that has this directory on ``PYTHONPATH``.

Active when ``VIBE_PERF_PROBE_DIR`` is set and the process looks like the app server
(``--multiplex`` in ``sys.argv``) or ``VIBE_PERF_PROBE_ALWAYS=1``. Then it runs the
``sitecustomize`` that would have been found without this one, so it never hides it.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys


def _start_probe() -> None:
    if not os.environ.get("VIBE_PERF_PROBE_DIR"):
        return
    if (
        "--multiplex" not in sys.argv
        and os.environ.get("VIBE_PERF_PROBE_ALWAYS") != "1"
    ):
        return
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    name = "_vibe_perf_probe"
    try:
        spec = importlib.util.spec_from_file_location(
            name,
            os.path.join(package, "__init__.py"),
            submodule_search_locations=[package],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"no probe package at {package}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        module.start_from_env()
    except Exception as exc:
        sys.stderr.write(f"vibe perf probe not started: {exc!r}\n")


def _chain() -> None:
    here = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    rest = [p for p in sys.path if os.path.realpath(p or os.getcwd()) != here]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    sys.modules["sitecustomize"] = module
    spec.loader.exec_module(module)


_start_probe()
_chain()
