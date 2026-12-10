"""What the app server does with the harness it runs with: the reopen with only the newest
history needs a harness that offers it, and any other harness behaves as before.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from vibe.app_server import _target_tail_reads as tail_reads

_COLD_HISTORY = "mistralai.vibe.harness.app_server.session.cold_history"
_LOCAL_STORE = "mistralai.vibe.harness.app_server.session.local_store"
_LOCAL_SAVED = "mistralai.vibe.harness.app_server.session.local_saved"
_LOCAL_RECORD = "mistralai.vibe.harness.app_server.session.local_record"
_RESIDENCY = "mistralai.vibe.harness.runtime.hosts.local.residency"


@dataclass(frozen=True)
class _Policy:
    idle_timeout_seconds: float | None = 60.0
    resident_history_bytes: int | None = None
    restore_runtime_on_reopen: bool = True


@dataclass(frozen=True)
class _OlderPolicy:
    idle_timeout_seconds: float | None = 60.0


class _Cold:
    count = 0

    def entries(self, start: int = 0, stop: int | None = None) -> list[Any]:
        return []


class _ColdWithoutEntries:
    count = 0


@dataclass
class _Record:
    cold: Any = None


@dataclass
class _RecordWithoutCold:
    state: Any = None


class _Retired(Exception):
    pass


async def _resident_snapshot(
    path: Path, session_id: str, budget: int
) -> tuple[Any, Any]:
    return None, None


async def _journal_with_the_option(
    journal: Any, session_id: str, *, without_checkpoint: bool = False
) -> Any:
    return None


async def _journal_without_the_option(journal: Any, session_id: str) -> Any:
    return None


def _harness(**overrides: Any) -> Callable[[str], ModuleType]:
    """The modules of a harness that offers the reopen, less what ``overrides`` replaces:
    a name given ``None`` is left out, a module name given ``None`` cannot be imported.
    """
    attributes: dict[str, dict[str, Any]] = {
        _COLD_HISTORY: {"ColdHistory": _Cold, "ColdHistoryRetiredError": _Retired},
        _LOCAL_STORE: {"load_saved_resident_snapshot": _resident_snapshot},
        _LOCAL_SAVED: {"load_saved_journal": _journal_with_the_option},
        _LOCAL_RECORD: {"LocalSessionRecord": _Record},
        _RESIDENCY: {"LocalSessionResidencyPolicy": _Policy},
    }
    for name, value in overrides.items():
        module, _, attribute = name.partition(":")
        if not attribute:
            if value is None:
                attributes.pop(module)
            continue
        if value is None:
            attributes[module].pop(attribute)
        else:
            attributes[module][attribute] = value

    def import_module(name: str) -> ModuleType:
        if name not in attributes:
            raise ModuleNotFoundError(name)
        module = ModuleType(name)
        module.__dict__.update(attributes[name])
        return module

    return import_module


def test_a_harness_with_every_piece_offers_the_reopen_with_only_the_newest_history() -> (
    None
):
    """*Prepare*: A harness with cold history, a residency policy with a history budget and a
    lazy restore, a read of the saved record's tail and a journal read without its checkpoint.
    *Do*: Probe it.
    *Assert*: The reopen is offered, with a policy that keeps about 1 MiB of the newest
    history and restores the Runtime at its first command.
    """
    # Do
    reads = tail_reads.probe_tail_reads(_harness())

    # Assert
    assert reads is not None
    assert reads.residency_policy == _Policy(
        resident_history_bytes=1 << 20, restore_runtime_on_reopen=False
    )
    assert reads.cold_history is _Cold
    assert reads.retired_error is _Retired


@pytest.mark.parametrize(
    "missing",
    [
        pytest.param({_COLD_HISTORY: None}, id="no cold history module"),
        pytest.param(
            {f"{_COLD_HISTORY}:ColdHistory": None}, id="no cold history class"
        ),
        pytest.param(
            {f"{_COLD_HISTORY}:ColdHistoryRetiredError": None}, id="no retired error"
        ),
        pytest.param(
            {f"{_LOCAL_STORE}:load_saved_resident_snapshot": None}, id="no tail read"
        ),
        pytest.param(
            {f"{_RESIDENCY}:LocalSessionResidencyPolicy": _OlderPolicy}, id="no budget"
        ),
        pytest.param(
            {f"{_LOCAL_SAVED}:load_saved_journal": _journal_without_the_option},
            id="no journal read without the checkpoint",
        ),
    ],
)
def test_a_harness_missing_any_piece_does_not_offer_the_reopen(
    missing: dict[str, Any],
) -> None:
    """*Prepare*: A harness that lacks one piece of the reopen.
    *Do*: Probe it.
    *Assert*: The reopen is not offered, whichever piece is missing.
    """
    # Do
    reads = tail_reads.probe_tail_reads(_harness(**missing))

    # Assert
    assert reads is None


@pytest.fixture
def no_tail_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tail_reads, "TAIL_READS", None)


@pytest.mark.usefixtures("no_tail_reads")
class TestAHarnessWithoutTheReopen:
    def test_the_session_manager_keeps_its_default_residency(self) -> None:
        assert tail_reads.manager_residency_kwargs() == {}

    def test_an_open_session_has_no_cold_entries(self) -> None:
        record: Any = SimpleNamespace(cold=object())

        assert tail_reads.cold_of(record) is None
        assert issubclass(tail_reads.retired_error(), Exception)

    @pytest.mark.asyncio
    async def test_a_reopen_reads_the_whole_saved_record(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        reads: list[tuple[Path, str]] = []
        snapshot = object()

        async def load_saved_snapshot(path: Path, session_id: str) -> object:
            reads.append((path, session_id))
            return snapshot

        monkeypatch.setattr(tail_reads, "load_saved_snapshot", load_saved_snapshot)

        loaded = await tail_reads.load_reopen_snapshot(tmp_path / "journal.json", "s")

        assert loaded == (snapshot, None)
        assert reads == [(tmp_path / "journal.json", "s")]

    @pytest.mark.asyncio
    async def test_a_reopen_reads_the_journal_as_the_harness_reads_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        calls: list[str] = []

        async def load_saved_journal(journal: Any, session_id: str) -> str:
            calls.append(session_id)
            return "state"

        monkeypatch.setattr(tail_reads, "load_saved_journal", load_saved_journal)

        state = await tail_reads.load_reopen_state(tmp_path / "journal.json", "s")

        assert (state, calls) == ("state", ["s"])


@pytest.mark.target_tail_reads
class TestAHarnessWithTheReopen:
    def test_the_session_manager_keeps_about_a_megabyte_of_history_and_restores_lazily(
        self,
    ) -> None:
        policy = tail_reads.manager_residency_kwargs()["residency_policy"]

        assert policy.resident_history_bytes == 1 << 20
        assert policy.restore_runtime_on_reopen is False

    @pytest.mark.asyncio
    async def test_a_reopen_reads_the_journal_without_its_checkpoint(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        options: list[dict[str, Any]] = []

        async def load_saved_journal(
            journal: Any, session_id: str, **kwargs: Any
        ) -> str:
            options.append(kwargs)
            return "state"

        monkeypatch.setattr(tail_reads, "load_saved_journal", load_saved_journal)

        state = await tail_reads.load_reopen_state(tmp_path / "journal.json", "s")

        assert (state, options) == ("state", [{"without_checkpoint": True}])
