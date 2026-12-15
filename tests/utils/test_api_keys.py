"""What a child process inherits after setup changed ``$VIBE_HOME/.env``,
without ``os.environ`` ever being written.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextvars
import os
from pathlib import Path
import subprocess
import sys
import threading

from dotenv import set_key, unset_key
import keyring
import pytest

from tests.conftest import forget_env_value_origin
from vibe.core.config import (
    EnvValueOrigin,
    ProviderConfig,
    env_value_origin,
    load_dotenv_values,
)
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.core.types import Backend
from vibe.core.utils.shell import _shell_environment
from vibe.setup.auth.api_key_persistence import persist_api_key, remove_api_key
from vibe.utils import api_keys, env_names
from vibe.utils.api_keys import (
    child_process_environ,
    env_file_value,
    environ_with_env_file_now,
)

_ENV_VAR = "CHILD_TEST_PROVIDER_VAR"


def _provider() -> ProviderConfig:
    return ProviderConfig(
        name="custom",
        api_base="https://custom.example/v1",
        api_key_env_var=_ENV_VAR,
        backend=Backend.GENERIC,
    )


@pytest.fixture
def loaded_from_env_file(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """``$VIBE_HOME/.env`` holds the key, and the process loaded it at start."""
    monkeypatch.delenv(_ENV_VAR, raising=False)
    env_file = GLOBAL_ENV_FILE.path
    env_file.parent.mkdir(parents=True, exist_ok=True)
    set_key(env_file, _ENV_VAR, "loaded-key")
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)
    load_dotenv_values(env_file)
    try:
        yield env_file
    finally:
        os.environ.pop(_ENV_VAR, None)
        forget_env_value_origin(_ENV_VAR)


@pytest.mark.usefixtures("loaded_from_env_file")
def test_a_key_the_env_file_still_holds_reaches_children() -> None:
    assert child_process_environ()[_ENV_VAR] == "loaded-key"
    assert _shell_environment()[_ENV_VAR] == "loaded-key"


@pytest.mark.usefixtures("loaded_from_env_file")
def test_a_key_signed_out_of_the_env_file_never_reaches_children() -> None:
    remove_api_key(_provider())

    assert os.environ[_ENV_VAR] == "loaded-key"
    assert _ENV_VAR not in child_process_environ()
    assert _ENV_VAR not in _shell_environment()


@pytest.mark.usefixtures("loaded_from_env_file")
def test_a_key_a_new_sign_in_replaced_never_reaches_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new sign-in moves the key to the keyring: children get the new key,
    never the one ``.env`` supplied at start.
    """
    monkeypatch.setattr(keyring, "set_password", lambda s, u, p: None)

    assert persist_api_key(_provider(), "new-key") == "completed"

    assert child_process_environ().get(_ENV_VAR) == "new-key"


@pytest.mark.usefixtures("loaded_from_env_file")
def test_a_variable_edited_in_the_env_file_reaches_children_as_edited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another terminal edits a ``.env`` variable (a proxy setting, say): the
    next child gets the new value, not the one loaded at start and not none.
    """
    set_key(GLOBAL_ENV_FILE.path, _ENV_VAR, "edited-value")

    assert os.environ[_ENV_VAR] == "loaded-key"
    assert child_process_environ()[_ENV_VAR] == "edited-value"


def test_a_parent_exported_key_always_reaches_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV_VAR, "shell-key")
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: None)

    remove_api_key(_provider())

    assert child_process_environ()[_ENV_VAR] == "shell-key"


def test_a_child_environment_reads_the_env_file_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every variable a child gets comes from one read of ``.env``, so a file
    another process rewrites meanwhile never mixes two versions of it.
    """
    second = f"{_ENV_VAR}_SECOND"
    env_file = GLOBAL_ENV_FILE.path
    env_file.parent.mkdir(parents=True, exist_ok=True)
    for name in (_ENV_VAR, second):
        monkeypatch.delenv(name, raising=False)
        set_key(env_file, name, f"{name}-value")
    load_dotenv_values(env_file)
    reads: list[object] = []
    read = api_keys.env_file_values

    def counted(path):
        reads.append(path)
        return read(path)

    monkeypatch.setattr(api_keys, "env_file_values", counted)
    try:
        child = child_process_environ()
    finally:
        for name in (_ENV_VAR, second):
            os.environ.pop(name, None)
            forget_env_value_origin(name)

    assert child[_ENV_VAR] == f"{_ENV_VAR}-value"
    assert child[second] == f"{second}-value"
    assert len(reads) == 1


def test_on_windows_a_lowercase_env_file_key_is_known_as_the_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows a ``.env`` line written in lowercase sets the uppercase
    variable: it is still known as loaded from the file, read from the file
    under the provider's name, and gone from resolution once the file loses it.
    """
    lowercase = _ENV_VAR.lower()
    monkeypatch.setattr(env_names, "names_ignore_case", lambda: True)
    monkeypatch.delenv(_ENV_VAR, raising=False)
    monkeypatch.delenv(lowercase, raising=False)
    env_file = GLOBAL_ENV_FILE.path
    env_file.parent.mkdir(parents=True, exist_ok=True)
    set_key(env_file, lowercase, "loaded-key")
    load_dotenv_values(env_file)
    try:
        origin = env_value_origin(_ENV_VAR)
        before = env_file_value(_ENV_VAR)
        unset_key(env_file, lowercase)
        after = env_file_value(_ENV_VAR)
    finally:
        os.environ.pop(lowercase, None)
        forget_env_value_origin(lowercase)

    assert origin is EnvValueOrigin.VIBE_HOME_ENV_FILE
    assert before == "loaded-key"
    assert after is None


def test_on_windows_a_removed_env_file_variable_is_dropped_whatever_its_case() -> None:
    """Windows upper-cases the environment's names: an ``https_proxy`` line
    the loader set as ``HTTPS_PROXY`` is still dropped once the file loses it.
    """
    environ = {"HTTPS_PROXY": "http://old", "PATH": "/bin"}

    child = environ_with_env_file_now(
        environ, {"https_proxy": ("http://old", None)}, windows=True
    )

    assert child == {"PATH": "/bin"}


def test_on_windows_an_edited_env_file_variable_replaces_it_whatever_its_case() -> None:
    environ = {"FOO_API_KEY": "old", "PATH": "/bin"}

    child = environ_with_env_file_now(
        environ, {"Foo_Api_Key": ("old", "new")}, windows=True
    )

    assert child == {"PATH": "/bin", "Foo_Api_Key": "new"}


def test_off_windows_names_differing_in_case_are_different_variables() -> None:
    environ = {"HTTPS_PROXY": "http://shell", "https_proxy": "http://old"}

    child = environ_with_env_file_now(
        environ, {"https_proxy": ("http://old", None)}, windows=False
    )

    assert child == {"HTTPS_PROXY": "http://shell"}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
@pytest.mark.usefixtures("loaded_from_env_file")
def test_after_a_sign_out_harness_commands_and_hooks_lose_the_key(
    tmp_path: Path,
) -> None:
    """The app server gives the harness ``child_process_environ`` as the base
    of every host command, read at each start. After a sign-out, a running
    session's next bash command (with its login shell) and its next hook start
    without the key, though ``os.environ`` still holds it.
    """
    from mistralai_vibe_local_harness.protocol import (
        RustHookToolCall,
        RustPreToolCallHookInput,
        RustProvidedToolCall,
    )
    from mistralai_vibe_local_harness.vibe._foreign_hooks import (
        build_pre_tool_call_handler,
    )
    from mistralai_vibe_local_harness.vibe._local_actions import HookContext
    from mistralai_vibe_local_harness.vibe._runtime_config import (
        LocalRuntimeAdapterConfig,
    )
    from mistralai_vibe_local_harness.vibe._shell_tools import BashArgs, run_bash

    config = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, shell="/bin/sh", base_env=child_process_environ
    )
    show = f'printf %s "${{{_ENV_VAR}-unset}}"'
    seen_by_hook = tmp_path / "seen.txt"
    hook = build_pre_tool_call_handler(
        name="hook-x", command=f"{show} > {seen_by_hook}"
    )
    hook_input = RustPreToolCallHookInput(
        tool_call=RustHookToolCall(
            action_id="a1",
            call_id="call-1",
            call=RustProvidedToolCall(group_name="g", tool_name="t", arguments={}),
        )
    )

    async def command_and_hook() -> tuple[str, str]:
        bash = await run_bash(BashArgs(command=show), config)
        await hook(hook_input, HookContext(config=config, messages=(), session_id="s"))
        return bash.stdout, seen_by_hook.read_text()

    before = asyncio.run(command_and_hook())
    remove_api_key(_provider())
    after = asyncio.run(command_and_hook())

    assert before == ("loaded-key", "loaded-key")
    assert os.environ[_ENV_VAR] == "loaded-key"
    assert after == ("unset", "unset")


@pytest.fixture
def mistral_key_loaded_from_env_file(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """``$VIBE_HOME/.env`` holds a ``MISTRAL_API_KEY`` the process loaded at start."""
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    env_file = GLOBAL_ENV_FILE.path
    env_file.parent.mkdir(parents=True, exist_ok=True)
    set_key(env_file, "MISTRAL_API_KEY", "cli-key")
    load_dotenv_values(env_file)
    try:
        yield
    finally:
        os.environ.pop("MISTRAL_API_KEY", None)
        forget_env_value_origin("MISTRAL_API_KEY")


@pytest.fixture
def mistral_key_from_the_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shell that started the process exports a ``MISTRAL_API_KEY``."""
    monkeypatch.setenv("MISTRAL_API_KEY", "cli-key")


@pytest.mark.parametrize(
    "source", ["mistral_key_loaded_from_env_file", "mistral_key_from_the_shell"]
)
def test_a_desktop_session_s_children_never_get_an_ambient_mistral_key(
    request: pytest.FixtureRequest, source: str
) -> None:
    """*Prepare*: ``MISTRAL_API_KEY`` is in the process environment, put there
        by the ``.env`` loader at start or by the shell.
    *Do*: Start a real child from a Desktop session's environment (through
        the connection policy) and from a CLI one's.
    *Assert*: Only the CLI session's child sees the key, as resolution only
        lets the CLI use it.
    """
    # Prepare
    request.getfixturevalue(source)
    show = [
        sys.executable,
        "-c",
        "import os; print(os.environ.get('MISTRAL_API_KEY', 'unset'))",
    ]

    def child_sees(env: dict[str, str]) -> str:
        return subprocess.run(
            show, env=env, capture_output=True, text=True, check=True
        ).stdout.strip()

    # Do
    with api_keys.connection_api_key_policy(allow_ambient_mistral_api_key=False):
        by_policy = child_sees(child_process_environ())
        shell = _shell_environment().get("MISTRAL_API_KEY")
    cli = child_sees(child_process_environ())

    # Assert
    assert (by_policy, shell) == ("unset", None)
    assert cli == "cli-key"
    assert os.environ["MISTRAL_API_KEY"] == "cli-key"


def test_a_kept_policy_applies_again_where_its_context_is_not_inherited(
    mistral_key_from_the_shell: None,
) -> None:
    """*Prepare*: Keep the policy of a Desktop connection with a client
        environment.
    *Do*: Apply it in an empty context, as a process-wide task does.
    *Assert*: What runs there has the connection's environment, no CLI OIDC
        and no ambient ``MISTRAL_API_KEY`` for its children.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        current_session_environment,
    )

    # Prepare
    environment = SessionEnvironment.from_client({"GH_TOKEN": "a"})
    with api_keys.connection_api_key_policy(
        allow_cli_oidc=False,
        allow_ambient_mistral_api_key=False,
        environment=environment,
    ):
        kept = api_keys.current_api_key_policy()

    def in_task() -> tuple[object, bool, bool]:
        with api_keys.using_api_key_policy(kept):
            return (
                current_session_environment(),
                api_keys.is_cli_oidc_allowed(),
                "MISTRAL_API_KEY" in child_process_environ(),
            )

    # Do
    seen = contextvars.Context().run(in_task)

    # Assert
    assert seen == (environment, False, False)
    assert "MISTRAL_API_KEY" in child_process_environ()


def test_the_desktop_drop_matches_the_name_whatever_its_case_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(env_names, "names_ignore_case", lambda: True)

    assert env_names.without(
        {"mistral_api_key": "a", "Mistral_Api_Key": "b", "PATH": "/bin"},
        "MISTRAL_API_KEY",
    ) == {"PATH": "/bin"}


def test_a_plain_thread_reads_this_process_s_api_keys() -> None:
    """*Prepare*: Setup holds a key in this process.
    *Do*: Read the held key from a plain thread (no copied context).
    *Assert*: The thread reads the held key.
    """
    # Prepare
    api_keys.hold_process_api_key(_ENV_VAR, "held-key")
    seen: list[str | None] = []

    # Do
    thread = threading.Thread(
        target=lambda: seen.append(api_keys.held_process_api_key(_ENV_VAR))
    )
    thread.start()
    thread.join()

    # Assert
    assert seen == ["held-key"]
