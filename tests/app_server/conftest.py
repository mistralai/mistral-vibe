from __future__ import annotations

from collections.abc import AsyncIterator
import os
from pathlib import Path
import tomllib

import pytest
import pytest_asyncio
import tomli_w

from tests.stubs import process_services as stub_process_services
from tests.stubs.background_worker import FakeBackgroundWorker
from tests.stubs.process_services import (
    FakeModelCatalogServer,
    FakeOrgConfigServer,
    fake_process_services,
)
from vibe.app_server import (
    _left_turns,
    _process_services,
    _target_session_transport,
    _target_tail_reads,
)
from vibe.app_server._process_services import ProcessServices


@pytest.fixture(autouse=True)
def _direct_path_tests_turn_the_session_api_off(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turn the Session API switch off for the tests written for the direct path."""
    if request.path.name == "test_unified_harness_backend_direct.py":
        monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", "false")


@pytest.fixture(autouse=True)
def _left_turns_listing_without_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests' channels rarely list first: their left turns resume at once."""
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 0.0)
    monkeypatch.setattr(_left_turns, "STARTUP_GRACE_S", 0.0)
    monkeypatch.setattr(_left_turns, "LAUNCH_STAGGER_S", 0.0)


# Asserts what the skill store cleanup left behind through a session, so it
# keeps the worker process.
_KEEPS_THE_WORKER_PROCESS = frozenset({
    "test_a_session_s_sync_clears_the_store_of_versions_nobody_needs"
})

# Besides ``backend_contract``: the session tests whose services would
# otherwise start a worker process per test.
_RUN_BACKGROUND_JOBS_IN_PROCESS = frozenset({
    "test_announced_event_ids.py",
    "test_held_session_routing.py",
    "test_idle_session_release.py",
    "test_parked_sessions.py",
    "test_pending_callbacks.py",
    "test_server_resumes_left_turns.py",
    "test_unified_harness_backend_adapter.py",
})


def _runs_background_jobs_in_process(request: pytest.FixtureRequest) -> bool:
    if request.node.name in _KEEPS_THE_WORKER_PROCESS:
        return False
    return (
        "backend_contract" in request.path.parts
        or request.path.name in _RUN_BACKGROUND_JOBS_IN_PROCESS
    )


@pytest.fixture(autouse=True)
def _built_services_run_background_jobs_in_process(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patched in both modules because, for the services these tests build
    themselves, ``ProcessServices.create()`` (``serve_stdio`` calls it) and
    ``fake_process_services()`` without ``background`` would each start a
    worker process.
    """
    if not _runs_background_jobs_in_process(request):
        return
    monkeypatch.setattr(_process_services, "BackgroundWorker", FakeBackgroundWorker)
    monkeypatch.setattr(stub_process_services, "BackgroundWorker", FakeBackgroundWorker)


@pytest_asyncio.fixture
async def process_services(
    request: pytest.FixtureRequest,
    org_server: FakeOrgConfigServer,
    model_catalog_server: FakeModelCatalogServer,
) -> AsyncIterator[ProcessServices]:
    """Runs background jobs in process for the tests that do not need the worker.

    Every session the ``backend_contract`` and ``_RUN_BACKGROUND_JOBS_IN_PROCESS``
    tests open starts the registry skill store cleanup, so a worker process
    would start for each test, and closing the services would wait for it to
    finish starting: ``BackgroundWorker.close_now`` gives it up to 2 s (≈0.7–2 s
    a test). They test the app server, not the worker: ``test_background_worker.py``,
    the skill store cleanup tests and the tests asserting
    ``process_services.background.pid`` cover the worker process.
    """
    services = fake_process_services(
        org_server,
        model_catalog_server=model_catalog_server,
        background=(
            FakeBackgroundWorker()
            if _runs_background_jobs_in_process(request)
            else None
        ),
    )
    yield services
    await services.close()


_FAKE_MODEL_CONFIG = """
active_model = "fake-model"
include_project_context = false
[experiments]
enable = false
[telemetry]
enable = false
[[providers]]
name = "fake"
api_base = "http://127.0.0.1:1/v1"
api_key_env_var = "TEST_FAKE_API_KEY"
api_style = "openai"
[[models]]
name = "fake-model"
provider = "fake"
alias = "fake-model"
thinking = "off"
"""


@pytest.fixture
def fake_model_config(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A user config with a keyed model that never answers: sessions open, and
    no request leaves the machine.
    """
    monkeypatch.setenv("TEST_FAKE_API_KEY", "test")
    (config_dir / "config.toml").write_text(_FAKE_MODEL_CONFIG)


@pytest.fixture
def explore_off(config_dir: Path) -> None:
    """Turn off the built-in ``explore`` subagent, as ``disabled_agents`` lets a
    user do, for a test about the subagents a user or a plugin declares.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["disabled_agents"] = [*config.get("disabled_agents", []), "explore"]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip the tests that need a harness feature the installed harness lacks; a run that sets
    ``VIBE_REQUIRE_TARGET_TAIL_READS`` (the CI lane that installs this tree's target harness)
    fails instead of skipping them.
    """
    lacking = {
        "target_tail_reads": (
            _target_tail_reads.TAIL_READS is None,
            "the reopen with only the newest history",
        ),
        "target_compact_pages": (
            not {"history", "turns"}
            <= set(
                _target_session_transport.target_procedures.SessionCompactParams.model_fields
            ),
            "a compaction that takes page requests",
        ),
    }
    for marker, (missing, feature) in lacking.items():
        needing = [item for item in items if item.get_closest_marker(marker)]
        if not missing or not needing:
            continue
        if os.environ.get("VIBE_REQUIRE_TARGET_TAIL_READS"):
            raise pytest.UsageError(
                f"VIBE_REQUIRE_TARGET_TAIL_READS is set but the installed harness lacks {feature}"
            )
        skip = pytest.mark.skip(reason=f"the installed harness lacks {feature}")
        for item in needing:
            item.add_marker(skip)
