from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import threading

import pytest

from vibe.core.config import EnvValueOrigin, env_value_origin, load_dotenv_values
import vibe.core.config.vibe_schema as vibe_schema


@pytest.fixture(autouse=True)
def _restore_env_value_origins() -> Iterator[None]:
    """The origin record is process-global; a test that records a key must
    not leave it behind for whichever test reads the record next.
    """
    snapshot = dict(vibe_schema._ENV_VALUE_ORIGINS)
    yield
    vibe_schema._ENV_VALUE_ORIGINS.clear()
    vibe_schema._ENV_VALUE_ORIGINS.update(snapshot)


def _write_env_file(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def test_skips_missing_file(tmp_path: Path) -> None:
    environ = {"EXISTING": "1"}
    missing_path = tmp_path / "missing.env"

    load_dotenv_values(env_path=missing_path, environ=environ)

    assert environ == {"EXISTING": "1"}


def test_adds_missing_values_without_overriding_existing(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    _write_env_file(
        env_path,
        "\n".join([
            "MISTRAL_API_KEY=new-key",
            "HTTPS_PROXY=https://local-proxy:8080",
            "OTHER=from-env",
            "NEW_KEY=added",
            "FOO=replace",
        ])
        + "\n",
    )
    environ = {
        "MISTRAL_API_KEY": "old-key",
        "HTTPS_PROXY": "old-https",
        "OTHER": "keep",
        "FOO": "keep",
    }

    load_dotenv_values(env_path=env_path, environ=environ)

    # An explicit process/shell value wins over the .env file.
    assert environ["MISTRAL_API_KEY"] == "old-key"
    assert environ["HTTPS_PROXY"] == "old-https"
    assert environ["OTHER"] == "keep"
    assert environ["FOO"] == "keep"
    # Keys absent from the process env are still loaded from the .env file.
    assert environ["NEW_KEY"] == "added"


def test_does_not_inject_lowercase_vibe_key_when_uppercase_is_set(
    tmp_path: Path,
) -> None:
    env_path = tmp_path / ".env"
    _write_env_file(
        env_path,
        "\n".join([
            "vibe_enable_telemetry=true",
            "vibe_experiments__enable=true",
            "vibe_other_setting=from-dotenv",
        ])
        + "\n",
    )
    environ = {"VIBE_ENABLE_TELEMETRY": "false", "VIBE_EXPERIMENTS__ENABLE": "false"}

    load_dotenv_values(env_path=env_path, environ=environ)

    assert environ == {
        "VIBE_ENABLE_TELEMETRY": "false",
        "VIBE_EXPERIMENTS__ENABLE": "false",
        "vibe_other_setting": "from-dotenv",
    }


def test_adds_dotenv_value_when_process_env_is_empty(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    _write_env_file(env_path, "MISTRAL_API_KEY=file-key\n")
    environ = {"MISTRAL_API_KEY": ""}

    load_dotenv_values(env_path=env_path, environ=environ)

    assert environ["MISTRAL_API_KEY"] == "file-key"


def test_ignores_empty_values(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    _write_env_file(
        env_path, "\n".join(["EMPTY=", "MISTRAL_API_KEY=", "NO_VALUE"]) + "\n"
    )
    environ: dict[str, str] = {}

    load_dotenv_values(env_path=env_path, environ=environ)

    assert "EMPTY" not in environ
    assert "MISTRAL_API_KEY" not in environ
    assert "NO_VALUE" not in environ


def test_reads_from_fifo(tmp_path: Path) -> None:
    fifo_path = tmp_path / ".env.fifo"
    os.mkfifo(fifo_path)
    environ: dict[str, str] = {}

    def write_to_fifo() -> None:
        with open(fifo_path, "w") as f:
            f.write("FIFO_KEY=fifo-value\n")

    writer = threading.Thread(target=write_to_fifo)
    writer.start()

    load_dotenv_values(env_path=fifo_path, environ=environ)

    writer.join()
    assert environ["FIFO_KEY"] == "fifo-value"


def test_injected_keys_record_only_process_environment_injections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record answers "did this environment value come from
    $VIBE_HOME/.env or from the parent shell?", which only an injection into
    the real process environment can answer.
    """
    env_path = tmp_path / ".env"
    _write_env_file(env_path, "DOTENV_RECORD_PROBE=injected\n")
    private: dict[str, str] = {}

    load_dotenv_values(env_path=env_path, environ=private)

    assert private == {"DOTENV_RECORD_PROBE": "injected"}
    assert env_value_origin("DOTENV_RECORD_PROBE") is None

    monkeypatch.delenv("DOTENV_RECORD_PROBE", raising=False)
    load_dotenv_values(env_path=env_path)

    assert os.environ["DOTENV_RECORD_PROBE"] == "injected"
    assert env_value_origin("DOTENV_RECORD_PROBE") is EnvValueOrigin.VIBE_HOME_ENV_FILE


def test_injected_keys_skip_a_value_the_shell_already_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key the parent shell exported keeps reporting as a
    process-environment credential: the file value lost, so nothing was
    injected.
    """
    env_path = tmp_path / ".env"
    _write_env_file(env_path, "DOTENV_RECORD_SHELL=from-file\n")
    monkeypatch.setenv("DOTENV_RECORD_SHELL", "from-shell")

    load_dotenv_values(env_path=env_path)

    assert os.environ["DOTENV_RECORD_SHELL"] == "from-shell"
    assert env_value_origin("DOTENV_RECORD_SHELL") is None
