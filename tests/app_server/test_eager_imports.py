"""The shared app server imports, once it serves, every module its packages
import inside a function (``vibe.app_server._eager_imports``).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import functools
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

import pytest

import mistralai_vibe_local_harness
from tests.app_server._shared_servers import (
    SharedServers,
    connect_when_listening,
    short_vibe_home,
)
from vibe import VIBE_ROOT
from vibe.app_server._eager_imports import (
    EAGER_IMPORTS,
    NOT_EAGER,
    PLATFORM_EAGER_IMPORTS,
    eager_imports,
    import_eagerly,
    importing_eagerly,
)
from vibe.core.build_id import current_build_id

_HARNESS_ROOT = Path(mistralai_vibe_local_harness.__file__).parent
_FIRST_PARTY = {"vibe": VIBE_ROOT, "mistralai_vibe_local_harness": _HARNESS_ROOT}
# What the app server process runs: not the ACP bridge, the Rust CLI or the
# plugins' own scripts.
_SCANNED = (
    *(
        VIBE_ROOT / package
        for package in ("app_server", "cli", "core", "observability", "setup", "utils")
    ),
    *VIBE_ROOT.glob("*.py"),
    _HARNESS_ROOT,
)


def _module_name(path: Path) -> str:
    for top, root in _FIRST_PARTY.items():
        if path.is_relative_to(root):
            parts = [top, *path.relative_to(root).with_suffix("").parts]
            return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
    raise AssertionError(path)


def _is_first_party_module(name: str) -> bool:
    top, *rest = name.split(".")
    if top not in _FIRST_PARTY:
        return False
    path = _FIRST_PARTY[top].joinpath(*rest)
    return path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()


def _targets(node: ast.Import | ast.ImportFrom, package: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    base = node.module or ""
    if node.level:
        parent = package.split(".")[: len(package.split(".")) - node.level + 1]
        base = ".".join([*parent, *([node.module] if node.module else [])])
    modules = [
        f"{base}.{alias.name}"
        if _is_first_party_module(f"{base}.{alias.name}")
        else _lazy_exports(base).get(alias.name)
        for alias in node.names
    ]
    return [module for module in modules if module] or [base]


@functools.cache
def _lazy_exports(package: str) -> dict[str, str]:
    """The submodule a first-party package's ``__getattr__`` imports for each
    name it serves, read from its module-level ``{name: module}`` or
    ``{name: (module, attribute)}`` tables.
    """
    top, *rest = package.split(".")
    init = (
        _FIRST_PARTY[top].joinpath(*rest, "__init__.py")
        if top in _FIRST_PARTY
        else None
    )
    if init is None or not init.is_file():
        return {}
    tree = ast.parse(init.read_text(encoding="utf-8"))
    if not any(
        isinstance(n, ast.FunctionDef) and n.name == "__getattr__" for n in tree.body
    ):
        return {}
    exports: dict[str, str] = {}
    for statement in tree.body:
        value = (
            statement.value
            if isinstance(statement, ast.Assign | ast.AnnAssign)
            else None
        )
        if not isinstance(value, ast.Dict):
            continue
        for key, target in zip(value.keys, value.values, strict=True):
            if isinstance(target, ast.Tuple) and target.elts:
                target = target.elts[0]
            if not (isinstance(key, ast.Constant) and isinstance(target, ast.Constant)):
                continue
            if not (isinstance(key.value, str) and isinstance(target.value, str)):
                continue
            for module in (target.value, f"{package}.{target.value.lstrip('.')}"):
                if _is_first_party_module(module):
                    exports[key.value] = module
                    break
    return exports


def _python_files() -> Iterator[Path]:
    for scanned in _SCANNED:
        files = [scanned] if scanned.is_file() else scanned.rglob("*.py")
        yield from (path for path in files if "tests" not in path.parts)


@functools.cache
def _lazy_imports() -> dict[str, str]:
    """Each module imported inside a function, but the standard library's,
    with one place that imports it.
    """
    found: dict[str, str] = {}
    for path in _python_files():
        module = _module_name(path)
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.Import | ast.ImportFrom):
                    for name in _targets(node, package):
                        if name.split(".")[0] not in sys.stdlib_module_names:
                            found.setdefault(name, f"{path}:{node.lineno}")
    return found


def _listed() -> set[str]:
    platforms = PLATFORM_EAGER_IMPORTS.values()
    return {
        *EAGER_IMPORTS,
        *(name for names in platforms for name in names),
        *NOT_EAGER,
    }


@pytest.mark.timeout(120)
def test_every_lazy_import_is_eager_or_left_lazy_with_a_reason() -> None:
    missing = {
        name: where for name, where in _lazy_imports().items() if name not in _listed()
    }

    assert not missing, (
        "Imported inside a function, so a shared server started before an update "
        "would import it from the new version. Add it to EAGER_IMPORTS (or "
        "PLATFORM_EAGER_IMPORTS), or to NOT_EAGER with the reason, in "
        "vibe/app_server/_eager_imports.py:\n"
        + "\n".join(f"  {name}  ({where})" for name, where in sorted(missing.items()))
    )


@pytest.mark.timeout(120)
def test_every_listed_module_is_still_imported_lazily() -> None:
    stale = _listed() - _lazy_imports().keys()

    assert not stale, f"No longer imported inside a function: {sorted(stale)}"


def test_a_name_a_package_serves_lazily_resolves_to_its_submodule() -> None:
    assert _lazy_exports("vibe.core.config")["MCPStdio"] == "vibe.core.config.models"
    assert _lazy_exports("vibe.core.plugins")["PluginMCPDiscovery"] == (
        "vibe.core.plugins._catalog"
    )
    assert _lazy_exports("vibe.core.tools.builtins") == {}


def test_no_module_is_both_eager_and_left_lazy() -> None:
    eager = {*EAGER_IMPORTS, *(n for ns in PLATFORM_EAGER_IMPORTS.values() for n in ns)}

    assert not eager & NOT_EAGER.keys()
    assert len(set(EAGER_IMPORTS)) == len(EAGER_IMPORTS)


@pytest.mark.timeout(120)
def test_otel_observability_modules_are_not_eager() -> None:
    eager = {*EAGER_IMPORTS, *(n for ns in PLATFORM_EAGER_IMPORTS.values() for n in ns)}
    otel_prefixes = (
        "opentelemetry.exporter",
        "opentelemetry.sdk",
        "mistralai.observability",
    )
    assert "vibe.setup.auth._oidc_otel" not in eager
    assert not [name for name in sorted(eager) if name.startswith(otel_prefixes)]

    script = (
        "import sys, threading\n"
        "from vibe.app_server._eager_imports import EAGER_IMPORTS, import_eagerly\n"
        "import_eagerly(lambda: False, threading.Event(), EAGER_IMPORTS)\n"
        "prefixes = ('opentelemetry.sdk', 'opentelemetry.exporter', 'mistralai.observability')\n"
        "leaked = sorted(m for m in sys.modules if m.startswith(prefixes))\n"
        "print('\\n'.join(leaked))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "VIBE_TEST_DISABLE_KEYRING": "1"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", (
        f"Eager imports loaded OTel modules:\n{result.stdout}"
    )


@pytest.mark.timeout(120)
def test_the_eager_imports_load_every_listed_module_and_the_builtin_tools() -> None:
    script = (
        "import sys, threading\n"
        "from vibe.app_server._eager_imports import eager_imports, import_eagerly\n"
        "from vibe.core.paths import DEFAULT_TOOL_DIR\n"
        "import_eagerly(lambda: False, threading.Event())\n"
        "tools = [f'vibe.core.tools.builtins.{path.stem}'\n"
        "         for path in DEFAULT_TOOL_DIR.path.glob('*.py')\n"
        "         if not path.name.startswith('_')]\n"
        "wanted = [*eager_imports(sys.platform), *tools]\n"
        "print('\\n'.join(name for name in wanted if name not in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "VIBE_TEST_DISABLE_KEYRING": "1"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", f"Not imported:\n{result.stdout}"


@pytest.fixture
def fake_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    (tmp_path / "eager_fake_a.py").write_text("")
    (tmp_path / "eager_fake_b.py").write_text("")
    (tmp_path / "eager_fake_broken.py").write_text("raise ImportError('missing')\n")
    monkeypatch.syspath_prepend(os.fspath(tmp_path))
    yield
    for name in ("eager_fake_a", "eager_fake_b", "eager_fake_broken"):
        sys.modules.pop(name, None)


@pytest.mark.usefixtures("fake_modules")
def test_a_module_that_fails_to_import_does_not_stop_the_others() -> None:
    import_eagerly(
        lambda: False,
        threading.Event(),
        ("eager_fake_a", "eager_fake_broken", "eager_fake_b"),
    )

    assert "eager_fake_a" in sys.modules
    assert "eager_fake_b" in sys.modules
    assert "eager_fake_broken" not in sys.modules


@pytest.mark.usefixtures("fake_modules")
def test_imports_stop_once_the_install_changed() -> None:
    checks = iter((False, True))

    import_eagerly(
        lambda: next(checks), threading.Event(), ("eager_fake_a", "eager_fake_b")
    )

    assert "eager_fake_a" in sys.modules
    assert "eager_fake_b" not in sys.modules


@pytest.mark.usefixtures("fake_modules")
def test_imports_stop_once_asked_to() -> None:
    stop = threading.Event()
    stop.set()

    import_eagerly(lambda: False, stop, ("eager_fake_a",))

    assert "eager_fake_a" not in sys.modules


def test_a_server_that_stops_before_the_delay_imports_nothing() -> None:
    with importing_eagerly(lambda: False, delay_s=60):
        [thread] = [t for t in threading.enumerate() if t.name == "vibe-eager-imports"]

    thread.join(timeout=5)
    assert not thread.is_alive()


def test_the_platform_lists_add_to_the_common_one() -> None:
    assert eager_imports("darwin")[: len(EAGER_IMPORTS)] == EAGER_IMPORTS
    assert eager_imports("sunos5") == EAGER_IMPORTS


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shared server")
@pytest.mark.timeout(120)
@pytest.mark.usefixtures("host_platform")
def test_a_shared_server_imports_them_once_it_serves() -> None:
    build = current_build_id()
    assert build is not None
    with short_vibe_home() as vibe_home:
        servers = SharedServers(vibe_home, build)
        try:
            servers.start(env={"LOG_LEVEL": "INFO"})
            connect_when_listening(servers.endpoint.socket).close()
            log = vibe_home / "logs" / "vibe.log"
            deadline = time.monotonic() + 90
            while not (
                log.is_file()
                and re.search(r"Imported \d+ modules eagerly", log.read_text())
            ):
                assert time.monotonic() < deadline, "no eager imports logged"
                time.sleep(0.2)
        finally:
            servers.stop_all()
