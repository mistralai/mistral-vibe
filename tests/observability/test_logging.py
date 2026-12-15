from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import stat
from textwrap import dedent

import pytest

from vibe.observability.logging import (
    LOG_LEVELS,
    LogLevelChain,
    OwnerOnlyRotatingFileHandler,
    StructuredLogFormatter,
    _VibeFileHandler,
    decode_log_message,
    encode_log_message,
    get_effective_log_level,
    get_log_level_chain,
    get_session_override,
    headless_run,
    init_file_logging,
    set_config_log_level,
    set_log_level,
    set_session_override,
)


@pytest.fixture
def log_file(tmp_path: Path) -> Path:
    return tmp_path / "vibe.log"


class TestStructuredFormatter:
    def test_format_contains_required_fields(self) -> None:
        formatter = StructuredLogFormatter()
        record = logging.LogRecord(
            name="test_logger",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="Test message",
            args=(),
            exc_info=None,
        )

        output = formatter.format(record)

        parts = output.split(" ", 4)
        assert len(parts) == 5
        assert "T" in parts[0]
        assert parts[1].isdigit()
        assert parts[2].isdigit()
        assert parts[3] == "INFO"
        assert parts[4] == "Test message"

    def test_format_includes_exception(self) -> None:
        formatter = StructuredLogFormatter()
        try:
            raise ValueError("test error")
        except ValueError:
            import sys

            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="test_logger",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg="Error occurred",
            args=(),
            exc_info=exc_info,
        )

        output = formatter.format(record)

        assert "Error occurred" in output
        assert "ValueError" in output
        assert "test error" in output

    def test_format_escapes_newlines_in_message(self) -> None:
        formatter = StructuredLogFormatter()
        multiline_msg = dedent("""
            Line one
            Line two
            Line three""")
        record = logging.LogRecord(
            name="test_logger",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg=multiline_msg,
            args=(),
            exc_info=None,
        )

        output = formatter.format(record)

        assert "\n" not in output
        assert "Line one\\nLine two\\nLine three" in output

    def test_format_names_the_headless_run(self) -> None:
        """*Prepare*: A record logged while a headless run's id is set, an id
        with a newline in it.
        *Do*: Format it.
        *Assert*: The line names the run, on one line.
        """
        record = logging.LogRecord(
            name="test_logger",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="Run started",
            args=(),
            exc_info=None,
        )
        token = headless_run.set("run-1\nforged")
        try:
            output = StructuredLogFormatter().format(record)
        finally:
            headless_run.reset(token)

        assert "\n" not in output
        assert output.endswith("run=run-1\\nforged Run started")

    def test_format_escapes_newlines_in_exception(self) -> None:
        formatter = StructuredLogFormatter()
        try:
            raise ValueError("test error")
        except ValueError:
            import sys

            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="test_logger",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg="Error occurred",
            args=(),
            exc_info=exc_info,
        )

        output = formatter.format(record)

        assert "\n" not in output
        assert "ValueError" in output
        assert "test error" in output
        assert "\\n" in output

    def test_format_output_is_single_line(self) -> None:
        formatter = StructuredLogFormatter()
        try:
            error_msg = dedent("""
                multi
                line
                error""")
            raise RuntimeError(error_msg)
        except RuntimeError:
            import sys

            exc_info = sys.exc_info()

        multiline_msg = dedent("""
            Something
            went
            wrong""")
        record = logging.LogRecord(
            name="test_logger",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg=multiline_msg,
            args=(),
            exc_info=exc_info,
        )

        output = formatter.format(record)
        lines = output.split("\n")

        assert len(lines) == 1


class TestInitFileLogging:
    def test_adds_handler_to_logger(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        test_logger = logging.getLogger("test_apply_logging")
        initial_handler_count = len(test_logger.handlers)

        init_file_logging(log_file, target_logger=test_logger)

        assert len(test_logger.handlers) == initial_handler_count + 1

    def test_also_captures_unified_harness_logger(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The experimental harness runtime logs under "mistralai_vibe_local_harness", which
        # is not a child of "vibe"; without explicit capture its diagnostics propagate
        # to the root logger and never reach vibe.log.
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        resolved = log_file.expanduser().resolve()
        harness_logger = logging.getLogger("mistralai_vibe_local_harness")

        def file_handlers() -> list[_VibeFileHandler]:
            return [
                handler
                for handler in harness_logger.handlers
                if isinstance(handler, _VibeFileHandler)
                and Path(handler.baseFilename) == resolved
            ]

        assert file_handlers() == []

        init_file_logging(
            log_file, target_logger=logging.getLogger("test_harness_capture")
        )

        assert len(file_handlers()) == 1

    def test_creates_log_file(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        test_logger = logging.getLogger("test_log_file")
        test_logger.setLevel(logging.DEBUG)

        init_file_logging(log_file, target_logger=test_logger)
        test_logger.info("Test log entry")

        assert log_file.exists()

    def test_log_entry_format(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        test_logger = logging.getLogger("test_format")
        test_logger.setLevel(logging.DEBUG)

        init_file_logging(log_file, target_logger=test_logger)
        test_logger.warning("Test warning message")

        content = log_file.read_text()

        assert "WARNING" in content
        assert "Test warning message" in content

    def test_respects_log_level(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "WARNING")
        test_logger = logging.getLogger("test_level_filter")
        test_logger.setLevel(logging.DEBUG)

        init_file_logging(log_file, target_logger=test_logger)
        test_logger.debug("Debug message")
        test_logger.info("Info message")
        test_logger.warning("Warning message")

        content = log_file.read_text()

        assert "Debug message" not in content
        assert "Info message" not in content
        assert "Warning message" in content

    def test_creates_log_directory_if_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log_dir = tmp_path / "nested" / "logs"
        test_logger = logging.getLogger("test_mkdir")
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")

        init_file_logging(log_dir / "vibe.log", target_logger=test_logger)

        assert log_dir.exists()

    def test_debug_mode_overrides_log_level(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "WARNING")
        monkeypatch.setenv("DEBUG_MODE", "true")
        test_logger = logging.getLogger("test_debug_mode")
        test_logger.setLevel(logging.DEBUG)

        init_file_logging(log_file, target_logger=test_logger)
        test_logger.debug("Debug message")

        content = log_file.read_text()

        assert "Debug message" in content

    def test_invalid_log_level_defaults_to_warning(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "INVALID")
        test_logger = logging.getLogger("test_invalid_level")
        test_logger.setLevel(logging.DEBUG)

        init_file_logging(log_file, target_logger=test_logger)
        test_logger.info("Info message")
        test_logger.warning("Warning message")

        content = log_file.read_text()

        assert "Info message" not in content
        assert "Warning message" in content

    def test_log_max_bytes_from_env(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_MAX_BYTES", "5242880")  # 5 MB
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        test_logger = logging.getLogger("test_max_bytes")

        init_file_logging(log_file, target_logger=test_logger)

        # Verify handler was added with correct maxBytes
        handler = test_logger.handlers[-1]
        assert isinstance(handler, RotatingFileHandler)
        assert handler.maxBytes == 5242880

    def test_log_file_rotates_to_one_backup_past_max_bytes(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_MAX_BYTES", "1000")
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        test_logger = logging.getLogger("test_rotation")
        init_file_logging(log_file, target_logger=test_logger)
        handler = test_logger.handlers[-1]
        try:
            for index in range(100):
                test_logger.info("entry %d %s", index, "x" * 50)

            backups = sorted(path.name for path in log_file.parent.iterdir())
            assert backups == ["vibe.log", "vibe.log.1"]
            assert log_file.stat().st_size <= 1000
            assert "entry 99 " in log_file.read_text()
        finally:
            test_logger.removeHandler(handler)
            handler.close()

    def test_rotation_the_os_refuses_keeps_appending_and_the_backup(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows will not rename a vibe.log another process holds open.
        def refuse(source: str, dest: str) -> None:
            raise PermissionError(source)

        backup = log_file.with_name("vibe.log.1")
        backup.write_text("older entries\n")
        monkeypatch.setattr(os, "replace", refuse)
        handler = _VibeFileHandler(log_file, maxBytes=100, encoding="utf-8")
        test_logger = logging.getLogger("test_refused_rotation")
        test_logger.addHandler(handler)
        try:
            for index in range(10):
                test_logger.warning("entry %d %s", index, "x" * 20)

            assert "entry 9 " in log_file.read_text()
            assert backup.read_text() == "older entries\n"
        finally:
            test_logger.removeHandler(handler)
            handler.close()

    def test_a_reopen_that_fails_once_recovers_on_the_next_record(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handler = _VibeFileHandler(log_file, maxBytes=100, encoding="utf-8")
        handler.handleError = lambda record: None  # quiet the expected error
        original_open = handler._open
        failures = iter([OSError("disk full")])

        def open_once_failing() -> object:
            for error in failures:
                raise error
            return original_open()

        monkeypatch.setattr(handler, "_open", open_once_failing)
        test_logger = logging.getLogger("test_failed_reopen")
        test_logger.addHandler(handler)
        try:
            for index in range(10):
                test_logger.warning("entry %d %s", index, "x" * 20)

            assert "entry 9 " in log_file.read_text()
        finally:
            test_logger.removeHandler(handler)
            handler.close()

    # Windows refuses the rename while another handle is open (covered above).
    @pytest.mark.skipif(os.name == "nt", reason="POSIX rename of an open file")
    def test_processes_sharing_the_log_keep_their_records_across_rotation(
        self, log_file: Path
    ) -> None:
        # Two handlers on one path behave like two processes appending to it.
        writers = [
            _VibeFileHandler(log_file, maxBytes=1000, encoding="utf-8")
            for _ in range(2)
        ]
        for writer in writers:
            writer.setFormatter(logging.Formatter("%(message)s"))
        try:
            for index in range(60):
                for name, writer in zip("ab", writers, strict=True):
                    writer.handle(
                        logging.makeLogRecord({"msg": f"{name}{index:02d} " + "x" * 20})
                    )

            current = log_file.read_text().splitlines()
            backup = log_file.with_name("vibe.log.1").read_text().splitlines()
            written = [line[:3] for line in backup + current]
            expected = [f"{name}{index:02d}" for index in range(60) for name in "ab"]
            # Both rotate on one file, so the kept records are the newest ones,
            # in order and with none dropped, and the backup is a full file.
            assert written == expected[-len(written) :]
            assert len(backup) >= 1000 // 30
            assert log_file.stat().st_size <= 1000
        finally:
            for writer in writers:
                writer.close()

    def test_unopenable_log_file_leaves_file_logging_off(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The app server must keep serving: Desktop otherwise respawns it.
        test_logger = logging.getLogger("test_unopenable_log_file")
        initial_handler_count = len(test_logger.handlers)

        init_file_logging(tmp_path, target_logger=test_logger)

        assert len(test_logger.handlers) == initial_handler_count
        assert "file logging is off" in capsys.readouterr().err

    def test_repeated_initialization_does_not_duplicate_handler(
        self, log_file: Path
    ) -> None:
        test_logger = logging.getLogger("test_idempotent_logging")
        initial_handler_count = len(test_logger.handlers)

        init_file_logging(log_file, target_logger=test_logger)
        init_file_logging(log_file, target_logger=test_logger)

        assert len(test_logger.handlers) == initial_handler_count + 1


class TestDecodeLogMessage:
    def test_plain_message_unchanged(self) -> None:
        assert decode_log_message("Hello world") == "Hello world"

    def test_decodes_escaped_newline(self) -> None:
        assert decode_log_message("hello\\nworld") == "hello\nworld"

    def test_decodes_escaped_backslash(self) -> None:
        assert decode_log_message("C:\\\\path") == "C:\\path"

    def test_decodes_escaped_backslash_before_n(self) -> None:
        # This is the bug case: C:\new encoded as C:\\new must decode back to C:\new
        assert decode_log_message("C:\\\\new") == "C:\\new"

    def test_roundtrip_with_newlines(self) -> None:
        original = "line one\nline two\nline three"
        encoded = encode_log_message(original)
        assert decode_log_message(encoded) == original

    def test_roundtrip_with_backslashes(self) -> None:
        original = "C:\\Users\\test\\file.txt"
        encoded = encode_log_message(original)
        assert decode_log_message(encoded) == original

    def test_roundtrip_with_backslash_n(self) -> None:
        original = "C:\\new folder\\notes.txt"
        encoded = encode_log_message(original)
        assert decode_log_message(encoded) == original

    def test_roundtrip_mixed(self) -> None:
        original = "path: C:\\new\nand a newline"
        encoded = encode_log_message(original)
        assert decode_log_message(encoded) == original

    def test_exception_encoding_escapes_backslashes(self) -> None:
        formatter = StructuredLogFormatter()
        try:
            raise ValueError("error in C:\\new\\path")
        except ValueError:
            import sys

            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg="fail",
            args=(),
            exc_info=exc_info,
        )

        output = formatter.format(record)

        assert "\n" not in output
        # The backslashes in the exception should be escaped
        assert "C:\\\\new\\\\path" in output


class TestRuntimeLogLevel:
    def test_log_levels_constant_has_all_five(self) -> None:
        assert LOG_LEVELS == frozenset({
            "DEBUG",
            "INFO",
            "WARNING",
            "ERROR",
            "CRITICAL",
        })

    def test_set_log_level_changes_handler_level(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "WARNING")
        test_logger = logging.getLogger("test_set_runtime")
        test_logger.handlers.clear()
        init_file_logging(log_file, target_logger=test_logger)

        returned = set_log_level("DEBUG", target_logger=test_logger)

        assert returned == "DEBUG"
        handler = next(
            h for h in test_logger.handlers if isinstance(h, _VibeFileHandler)
        )
        assert logging.getLevelName(handler.level) == "DEBUG"

    def test_set_log_level_normalizes_case(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "WARNING")
        test_logger = logging.getLogger("test_set_runtime_case")
        test_logger.handlers.clear()
        init_file_logging(log_file, target_logger=test_logger)

        assert set_log_level("info", target_logger=test_logger) == "INFO"

    def test_set_log_level_rejects_invalid(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "WARNING")
        test_logger = logging.getLogger("test_set_runtime_invalid")
        test_logger.handlers.clear()
        init_file_logging(log_file, target_logger=test_logger)
        original = get_effective_log_level(target_logger=test_logger)

        with pytest.raises(ValueError):
            set_log_level("VERBOSE", target_logger=test_logger)

        assert get_effective_log_level(target_logger=test_logger) == original

    def test_get_effective_log_level_no_handlers(self) -> None:
        test_logger = logging.getLogger("test_no_handlers")
        test_logger.handlers.clear()
        assert get_effective_log_level(target_logger=test_logger) == "WARNING"

    def test_session_override_round_trip(self) -> None:
        set_session_override(None)
        assert get_session_override() is None
        set_session_override("DEBUG")
        assert get_session_override() == "DEBUG"
        set_session_override(None)
        assert get_session_override() is None

    def test_chain_session_wins_over_env_and_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_session_override("DEBUG")
        set_config_log_level("INFO")
        monkeypatch.setenv("LOG_LEVEL", "ERROR")
        chain = get_log_level_chain()
        assert chain.session == "DEBUG"
        assert chain.env == "ERROR"
        assert chain.config == "INFO"
        assert chain.effective == "DEBUG"
        set_session_override(None)
        set_config_log_level(None)

    def test_chain_env_wins_over_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        set_session_override(None)
        set_config_log_level("INFO")
        monkeypatch.setenv("LOG_LEVEL", "ERROR")
        chain = get_log_level_chain()
        assert chain.session is None
        assert chain.env == "ERROR"
        assert chain.config == "INFO"
        assert chain.effective == "ERROR"
        set_config_log_level(None)

    def test_chain_config_when_no_env_no_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_session_override(None)
        set_config_log_level("INFO")
        monkeypatch.delenv("LOG_LEVEL", raising=False)
        chain = get_log_level_chain()
        assert chain.session is None
        assert chain.env is None
        assert chain.config == "INFO"
        assert chain.effective == "INFO"
        set_config_log_level(None)

    def test_chain_defaults_to_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        set_session_override(None)
        set_config_log_level(None)
        monkeypatch.delenv("LOG_LEVEL", raising=False)
        chain = get_log_level_chain()
        assert chain.session is None
        assert chain.env is None
        assert chain.config is None
        assert chain.effective == "WARNING"

    def test_chain_env_none_when_invalid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        set_session_override(None)
        set_config_log_level("INFO")
        monkeypatch.setenv("LOG_LEVEL", "VERBOSE")
        chain = get_log_level_chain()
        assert chain.env is None
        assert chain.effective == "INFO"
        set_config_log_level(None)

    def test_chain_returns_frozen_dataclass(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_config_log_level("WARNING")
        monkeypatch.delenv("LOG_LEVEL", raising=False)
        chain = get_log_level_chain()
        assert isinstance(chain, LogLevelChain)
        set_config_log_level(None)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
class TestOwnerOnlyLogFile:
    def test_creates_owner_only_log_file(
        self, log_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        test_logger = logging.getLogger("test_owner_only_log")
        test_logger.setLevel(logging.DEBUG)

        init_file_logging(log_file, target_logger=test_logger)
        test_logger.info("Test log entry")

        assert stat.S_IMODE(log_file.stat().st_mode) & 0o077 == 0

    def test_reopen_after_rotation_keeps_owner_only(self, log_file: Path) -> None:
        handler = OwnerOnlyRotatingFileHandler(
            log_file, maxBytes=100, backupCount=0, encoding="utf-8"
        )
        try:
            assert stat.S_IMODE(log_file.stat().st_mode) & 0o077 == 0

            log_file.unlink()
            stream = handler._open()
            stream.close()

            assert stat.S_IMODE(log_file.stat().st_mode) & 0o077 == 0
        finally:
            handler.close()
