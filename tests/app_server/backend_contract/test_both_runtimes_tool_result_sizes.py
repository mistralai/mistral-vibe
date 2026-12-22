"""What the model and a program read of a tool result, at the size edges, on both runtimes.

The tests pin today's behavior: a change that moves a result below an edge, or the text
the model reads at one, fails them. Tools answer with ``sized_text``, so a cut or a change
shows at either end and in the Adler-32 sum.

Three edges are pinned:

- 16,000 characters: Core's large-output limit for a direct call, in characters of the
  pretty-printed result. Both runtimes turn on large-output handling: above the limit the
  result is saved to a file and the model reads a receipt.
- 8 MiB: the serialized result a program gets from a nested call. A larger one becomes
  ``tool_result_too_large`` (on the local runtime the message also names the file the result
  was saved to and shows an excerpt; a direct call gets a receipt for that file). Up to 8 MiB
  Core lets the result through, but the program's 16 MiB memory holds a result of 4 MiB and not
  one of 5 MiB (``MemoryLimitError``). The serialized size is the text plus a fixed wrapper, which
  differs per runtime and per tool, so each edge below is the largest text that fits.
- 64,000 bytes: the output a target ``bash`` call keeps.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any
import zlib

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    until_idle,
    wait_for_background_integrations,
)
from vibe.app_server._client_provided_tools import (
    ClientToolCall,
    ClientToolDefinition,
    ClientToolResult,
    ClientTools,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = [pytest.mark.one_path, pytest.mark.timeout(60)]

MIB = 1024 * 1024
SIZED_SERVER = Path(__file__).parent.parent / "fixtures" / "fake_sized_mcp_server.py"
FAILED = "run_typescript failed: "
TOO_LARGE_MESSAGE = (
    "The tool ran, but its result is too large to return to run_typescript: "
    "it exceeds the 8 MiB limit. Request a smaller result by filtering, paginating, "
    "or narrowing the query, or split the work across multiple run_typescript calls."
)

# The longest text, in characters, whose nested result serializes to 8 MiB or less, per runtime.
# A client tool's text is sent twice (content and structured content), an MCP text block's once,
# so 2 x 4_194_264 + 80 = 8 MiB and 8_388_552 + 56 = 8 MiB on the target runtime. The local
# runtime's wrapper is longer (174 and 176 bytes).
CLIENT_TOOL_EDGE = {"local": 4_194_217, "target": 4_194_264}
MCP_EDGE = {"local": 8_388_432, "target": 8_388_552}


def _load_sized_text() -> Callable[[int], str]:
    spec = importlib.util.spec_from_file_location("fake_sized_mcp_server", SIZED_SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.sized_text


sized_text = _load_sized_text()


def seen_by_program(result: str | dict[str, str]) -> dict[str, Any]:
    """What ``_program`` returns for a nested call whose result is ``result``: a string, or an
    object that the program measures as the JSON it serializes to.
    """
    text = (
        result if isinstance(result, str) else json.dumps(result, separators=(",", ":"))
    )
    return {
        "type": "string" if isinstance(result, str) else "object",
        "length": len(text),
        "head": text[:12],
        "tail": text[-12:],
        "adler32": zlib.adler32(text.encode()),
    }


def _program(call: str) -> str:
    return f"""
const r = await {call};
const s = typeof r === 'string' ? r : JSON.stringify(r);
let a = 1, b = 0;
for (let i = 0; i < s.length; i++) {{ a = (a + s.charCodeAt(i)) % 65521; b = (b + a) % 65521; }}
return {{type: typeof r, length: s.length, head: s.slice(0, 12), tail: s.slice(-12),
  adler32: ((b << 16) | a) >>> 0}};
"""


@pytest.fixture(params=["local", "target"])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME",
        "true" if request.param == "target" else "false",
    )
    return request.param


@dataclass
class Ran:
    """A one-call Turn: how it ended, what the model read of the tool's result, and where files were saved."""

    status: str
    error: dict[str, Any] | None
    message: str | None
    saved: Path


class _Model:
    def __init__(
        self,
        route: respx.Route,
        build: Callable[..., httpx.Response],
        name: str,
        arguments: dict[str, Any],
    ) -> None:
        self._steps = iter([
            build(
                "",
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ],
            ),
            build("done"),
        ])
        self.requests: list[httpx.Request] = []
        route.mock(side_effect=self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return next(self._steps)

    def tool_message(self) -> str | None:
        """The tool message of the last model request, None when the Turn failed before it."""
        messages = [
            item["content"]
            for item in json.loads(self.requests[-1].content)["messages"]
            if item["role"] == "tool"
        ]
        return messages[0] if messages else None


@dataclass
class Harness:
    client: AppServerClient
    session_id: str
    saved: Path
    route: respx.Route
    build: Callable[..., httpx.Response]

    async def run(
        self, name: str, arguments: dict[str, Any], *, timeout: float = 10
    ) -> Ran:
        model = _Model(self.route, self.build, name, arguments)
        await self.client.request(
            "turn/start",
            TurnStartParams(
                session_id=self.session_id, message=[TextContentBlock(text="go")]
            ),
        )
        await until_idle(self.client, self.session_id, timeout)
        turns = (await read_session(self.client, self.session_id)).state.turns
        assert turns
        turn = turns[-1]
        error = turn.error.model_dump(mode="json") if turn.error else None
        return Ran(turn.status.value, error, model.tool_message(), self.saved)

    async def run_program(self, call: str) -> str:
        ran = await self.run("run_typescript", {"code": _program(call)})
        assert ran.message is not None
        return ran.message


@asynccontextmanager
async def _open(
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
    *,
    client_tools: ClientTools | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
    config_dir: Path | None = None,
) -> AsyncIterator[Harness]:
    if mcp_servers:
        assert config_dir is not None
        config_file = config_dir / "config.toml"
        config = tomllib.loads(config_file.read_text(encoding="utf-8"))
        config["mcp_servers"] = mcp_servers
        config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=HarnessProcess(services=process_services, client_tools=client_tools),
    )
    try:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(
                        cwd=str(workspace), approval_policy="auto-approve"
                    )
                ),
            )
        )
        await wait_for_background_integrations()
        yield Harness(
            client, started.state.session.id, tmp_path / "sessions", target_model, build
        )
    finally:
        await client.close()


def _error_of(message: str) -> tuple[dict[str, Any], str]:
    """The error object of a failed program, and the text that follows it."""
    assert message.startswith(FAILED), message[:200]
    error, end = json.JSONDecoder().raw_decode(message, len(FAILED))
    return error, message[end:]


def assert_program_saw(message: str, result: str | dict[str, str]) -> None:
    assert json.loads(message) == seen_by_program(result)


def _saved_results(saved: Path) -> list[Path]:
    return sorted(saved.rglob("tool-results/*.json"))


def assert_too_large(
    message: str, *, runtime: str, saved: Path, text: str | None = None
) -> None:
    """What a program gets for a result above 8 MiB: the same error code and message as before.

    The local runtime saves the result as it received it and adds, to the message, where it is
    and the start and the end of it. The target runtime says no more.
    """
    error, _ = _error_of(message)
    assert error["name"] == "ToolError"
    if runtime == "target":
        assert error["message"] == TOO_LARGE_MESSAGE
        return
    [file] = _saved_results(saved)
    raw = file.read_text(encoding="utf-8")
    assert json.loads(raw)["type"] == "success"
    assert text is None or text in raw
    assert error["message"].startswith(TOO_LARGE_MESSAGE + "\n")
    assert (
        f"The full result ({len(raw)} characters) was saved to {file}."
        in error["message"]
    )
    # The excerpt is half of a direct call's: the failure holds it twice and stays under the
    # 16,000 characters above which Core saves a result.
    assert raw[:2_000] in error["message"]
    assert raw[-2_000:] in error["message"]
    assert f"[... {len(raw) - 4_000} characters omitted ...]" in error["message"]
    assert len(error["message"]) < len(TOO_LARGE_MESSAGE) + 4_700
    assert error["message"].endswith("</truncated-output>")
    if sys.platform != "win32":
        assert (file.stat().st_mode & 0o777) == 0o600


def assert_saved_receipt(ran: Ran, text: str) -> None:
    """What a direct call above 8 MiB got on the local runtime: the Turn completes, the result is
    in a file as the runtime received it, and the model reads where, how long it is and its ends.
    """
    assert ran.status == "completed", ran.error
    [file] = _saved_results(ran.saved)
    raw = file.read_text(encoding="utf-8")
    assert json.loads(raw)["type"] == "success"
    assert text in raw
    assert ran.message is not None
    assert ran.message.startswith(
        f"<system>The tool output is large. To preserve your context window, it was saved to "
        f"the file system under {file}.\nOutput size: {len(raw)} characters\n"
    )
    assert (
        f"<truncated-output>\n{raw[:4_000]}\n[... {len(raw) - 8_000} characters omitted ...]\n"
        f"{raw[-4_000:]}\n</truncated-output>"
    ) in ran.message
    assert f"<system>Remember: The full content was saved to {file}." in ran.message
    assert len(ran.message) < 8_700 + len(str(file)) * 2


def assert_out_of_memory(message: str, call: str) -> None:
    """The result fits Core's limit but not the program's 16 MiB memory."""
    error, rest = _error_of(message)
    assert error == {
        "name": "MemoryLimitError",
        "message": (
            "run_typescript exceeded its 16 MiB memory limit with 1 recorded operations. "
            "Retry with fewer tool calls in each run_typescript block, request smaller tool "
            "results, or split the work across multiple run_typescript calls. Return only "
            "the fields needed for the next step instead of every full tool result."
        ),
        "details": {"memoryLimitMiB": 16, "operationCount": 1},
    }
    assert rest.strip() == (
        f"Calls, in order:\n{call} 1: done\nDo not repeat done calls; continue with the rest."
    )


# --- A client-provided tool -------------------------------------------------------------


class _Runner:
    def __init__(self, size: int) -> None:
        self.size = size

    async def call_tool(self, call: ClientToolCall) -> ClientToolResult:
        del call
        return ClientToolResult(output=sized_text(self.size))


def _lookup(size: int) -> ClientTools:
    """``client.lookup``: the model calls it directly or from a program; it answers ``size`` characters."""
    return ClientTools(
        definitions=[
            ClientToolDefinition(
                name="lookup", input_schema={"type": "object"}, model_access="both"
            )
        ],
        runner=_Runner(size),
    )


_RECEIPT_HEAD = (
    "<system>The tool output is large. To preserve your context window, it was saved "
    "to the file system under {path}.\n"
    "Output size: {size} characters\n"
    "Max size before saving: 16000 characters\n"
    "The excerpt below keeps about 8000 characters of the tool response: the start and "
    "end of each long text field, or of the whole response, with the middle omitted."
    "</system>\n<truncated-output>\n"
)
_RECEIPT_TAIL = (
    "\n</truncated-output>\n<output-type>{output_type}\n</output-type>\n"
    "<system>Remember: The full content was saved to {path}.\n"
    "Read the JSON's inferred type definition from the <output-type> tag first. To see "
    "an omitted part, extract the field you need with `jq` and search or slice it with "
    "`grep`, or page through the file with `read_file` using `offset` and `limit`."
    "</system>"
)


def assert_receipt(
    ran: Ran, tool: str, content: str, *, omitted: int, output_type: str
) -> None:
    """The receipt a direct call to ``tool`` got, and the file it names.

    The file holds the pretty-printed result, ``content``, under a name made of the tool, the
    call and the first 16 hex digits of its SHA-256 (the target runtime gives the call an ID of
    its own). The receipt keeps the start and the end of ``content`` and says how many
    characters it left out.
    """
    [saved] = list(ran.saved.rglob("tool-results/*"))
    digest = hashlib.sha256(content.encode()).hexdigest()[:16]
    assert re.fullmatch(rf"{tool}-\w+-{digest}\.json", saved.name), saved.name
    assert saved.read_text(encoding="utf-8") == content
    if sys.platform != "win32":
        assert (saved.stat().st_mode & 0o777) == 0o600
    head_text = _RECEIPT_HEAD.format(path=saved, size=len(content))
    tail_text = _RECEIPT_TAIL.format(path=saved, output_type=output_type)
    assert ran.message is not None
    assert ran.message.startswith(head_text)
    assert ran.message.endswith(tail_text)
    excerpt = ran.message[len(head_text) : len(ran.message) - len(tail_text)]
    # The excerpt is a JSON string, so its newlines are the two characters backslash and n.
    [(head, left_out, tail)] = re.findall(
        r"^(.*)\\n\[\.\.\. (\d+) characters omitted \.\.\.\]\\n(.*)$",
        excerpt,
        re.DOTALL,
    )
    assert int(left_out) == omitted
    assert content.startswith(head)
    assert content.endswith(tail)
    assert len(head) + omitted + len(tail) == len(content)
    assert len(excerpt) < 8_100


# A string serializes as its text and two quotes.
INLINE_TEXT_LIMIT = 16_000 - 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "size", [INLINE_TEXT_LIMIT - 1, INLINE_TEXT_LIMIT], ids=["15999", "16000"]
)
async def test_a_direct_result_up_to_16000_characters_reaches_the_model_whole(
    runtime: str,
    size: int,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A direct client tool answering 15,999 or 16,000 characters once serialized.
    *Do*: Have the model call it.
    *Assert*: Both runtimes give the model the text itself and save no file.
    """
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        client_tools=_lookup(size),
    ) as harness:
        ran = await harness.run("lookup", {})

    assert ran.message == sized_text(size)
    assert list(ran.saved.rglob("tool-results")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "omitted"),
    [
        # (text length, characters the excerpt leaves out): the excerpt keeps about 8,000 characters.
        (INLINE_TEXT_LIMIT + 1, 8_038),
        # 100,000 and 100,001 once marked Core's hard inline limit on the target runtime; they no
        # longer mark an edge there and still exercise the local runtime.
        (100_000 - 2, 92_038),
        (100_000 - 1, 92_039),
        (MIB - 2, 1_040_616),
    ],
    ids=["16001", "100000", "100001", "1MiB"],
)
async def test_a_larger_direct_result_is_saved_and_the_model_reads_a_receipt(
    runtime: str,
    size: int,
    omitted: int,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A direct client tool answering 16,001, 100,000, 100,001 characters or 1 MiB once serialized.
    *Do*: Have the model call it.
    *Assert*: Both runtimes save the result and give the model a receipt with an excerpt.
    """
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        client_tools=_lookup(size),
    ) as harness:
        ran = await harness.run("lookup", {})

    assert_receipt(
        ran,
        "lookup",
        json.dumps(sized_text(size)),
        omitted=omitted,
        output_type="export type Output = string",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "size", [8 * MIB - 3, 8 * MIB - 2, 8 * MIB - 1], ids=["8MiB-1", "8MiB", "8MiB+1"]
)
async def test_a_direct_result_above_8_mib_is_saved_on_the_local_runtime(
    runtime: str,
    size: int,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A direct client tool answering 8 MiB less one, exactly and plus one, once serialized.
    *Do*: Have the model call it.
    *Assert*: The local runtime writes the result, which is above 8 MiB, to a file as it received
    it and gives the model a receipt with the start and the end; the Turn completes. The target
    runtime saves it and gives the model a receipt, as for 1 MiB. Core's 8 MiB limit is for a
    program's nested calls, not for this call.
    """
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        client_tools=_lookup(size),
    ) as harness:
        ran = await harness.run("lookup", {})

    if runtime == "local":
        assert_saved_receipt(ran, sized_text(size))
    else:
        assert_receipt(
            ran,
            "lookup",
            json.dumps(sized_text(size)),
            # The result is the text and two quotes; the receipt keeps 7,960 characters of it.
            omitted=size + 2 - 7_960,
            output_type="export type Output = string",
        )


# --- A program's nested calls -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "size", [15_999, 16_000, 16_001, MIB], ids=["15999", "16000", "16001", "1MiB"]
)
async def test_a_program_reads_a_client_tool_result_whole_below_the_8_mib_edge(
    runtime: str,
    size: int,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A client tool, offered to programs, answering 15,999, 16,000, 16,001 characters or 1 MiB.
    *Do*: Run a program that calls it and returns the length, ends and Adler-32 sum of what it got.
    *Assert*: The program got the text whole on both runtimes: Core's 16,000-character limit does
    not apply to nested calls.
    """
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        client_tools=_lookup(size),
    ) as harness:
        message = await harness.run_program("tools.client.lookup({})")

    assert_program_saw(message, sized_text(size))


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-1, 0, 1], ids=["edge-1", "edge", "edge+1"])
async def test_a_program_gets_a_client_tool_result_up_to_8_mib_serialized_and_a_failure_above(
    runtime: str,
    offset: int,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A client tool answering the longest text whose result serializes to 8 MiB or
    less, one character less, and one more. The result carries the text twice, as content and as
    structured content, so a character is two bytes.
    *Do*: Run a program that calls it.
    *Assert*: Up to the edge the program gets the text; one character more fails the call with
    ``tool_result_too_large``.
    """
    size = CLIENT_TOOL_EDGE[runtime] + offset
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        client_tools=_lookup(size),
    ) as harness:
        message = await harness.run_program("tools.client.lookup({})")

    if offset <= 0:
        assert_program_saw(message, sized_text(size))
    else:
        assert_too_large(
            message, runtime=runtime, saved=harness.saved, text=sized_text(size)
        )


# --- An MCP server's tool ---------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _lost_the_port(output: str) -> bool:
    """Whether the server's output says its port was taken: Linux and macOS say "address already
    in use", Windows "WinError 10048" and "only one usage of each socket address".
    """
    lowered = output.lower()
    return any(
        text in lowered
        for text in (
            "address already in use",
            "winerror 10048",
            "only one usage of each socket",
        )
    )


def _start_http_server() -> tuple[subprocess.Popen[bytes], str]:
    """Start the HTTP server on a free port. It says it is serving on its own stderr once it has
    bound the port, so a listener of someone else on that port is never taken for it. When it
    exits because the port was taken between the choice and its bind, start it on another one.
    """
    for _ in range(5):
        port = _free_port()
        with tempfile.TemporaryFile() as log:
            process = subprocess.Popen(
                [sys.executable, str(SIZED_SERVER), "http", str(port)],
                stdout=subprocess.DEVNULL,
                stderr=log,
            )
            output = ""
            try:
                for _ in range(400):
                    log.seek(0)
                    output = log.read().decode(errors="replace")
                    if f"running on http://127.0.0.1:{port}" in output:
                        return process, f"http://127.0.0.1:{port}/mcp"
                    if process.poll() is not None:
                        break
                    time.sleep(0.05)
                else:
                    raise AssertionError(
                        f"The HTTP MCP server was not serving in 20 s: {output[-500:]}"
                    )
            except BaseException:
                _stop(process)
                raise
            _stop(process)
            if not _lost_the_port(output):
                raise AssertionError(f"The HTTP MCP server exited: {output[-500:]}")
    raise AssertionError("The HTTP MCP server could not bind a free port in 5 tries")


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


@pytest.fixture
def sized_http_url() -> Iterator[str]:
    process, url = _start_http_server()
    try:
        yield url
    finally:
        _stop(process)


@pytest.fixture(params=["stdio", "http"])
def mcp_server(
    request: pytest.FixtureRequest, respx_mock: respx.MockRouter
) -> dict[str, Any]:
    """The ``sized`` MCP server, over stdio and over streamable HTTP; its tools are ``tools.mcp_sized.*``."""
    if request.param == "stdio":
        return {
            "name": "sized",
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(SIZED_SERVER)],
        }
    url = request.getfixturevalue("sized_http_url")
    respx_mock.route(host="127.0.0.1").pass_through()
    return {"name": "sized", "transport": "streamable-http", "url": url}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "size",
    [15_999, 16_000, 16_001, MIB, 4 * MIB],
    ids=["15999", "16000", "16001", "1MiB", "4MiB"],
)
async def test_a_program_reads_an_mcp_text_result_whole_up_to_4_mib(
    runtime: str,
    mcp_server: dict[str, Any],
    size: int,
    process_services: ProcessServices,
    tmp_path: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: An MCP server whose tool answers 15,999, 16,000, 16,001 characters, 1 MiB or 4 MiB as
    one text block.
    *Do*: Run a program that calls it and returns the length, ends and Adler-32 sum of what it got.
    *Assert*: The program got the text whole, over stdio and HTTP, on both runtimes.
    """
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        mcp_servers=[mcp_server],
        config_dir=config_dir,
    ) as harness:
        message = await harness.run_program(f"tools.mcp_sized.plain({{size: {size}}})")

    assert_program_saw(message, sized_text(size))


@pytest.mark.asyncio
async def test_a_program_reads_an_mcp_structured_result_as_an_object(
    runtime: str,
    mcp_server: dict[str, Any],
    process_services: ProcessServices,
    tmp_path: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: An MCP server whose tool returns a string, which the SDK wraps as structured content.
    *Do*: Run a program that calls it for 1 MiB.
    *Assert*: The program got ``{"result": <the text>}`` on both runtimes, over stdio and HTTP.
    """
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        mcp_servers=[mcp_server],
        config_dir=config_dir,
    ) as harness:
        message = await harness.run_program(f"tools.mcp_sized.text({{size: {MIB}}})")

    assert_program_saw(message, {"result": sized_text(MIB)})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "offset", [None, -1, 0, 1], ids=["5MiB", "8MiB-1", "8MiB", "8MiB+1"]
)
async def test_a_program_cannot_hold_an_mcp_text_result_above_4_mib_and_gets_too_large_above_8_mib(
    runtime: str,
    mcp_server: dict[str, Any],
    offset: int | None,
    process_services: ProcessServices,
    tmp_path: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: An MCP tool answering one text block of 5 MiB, and one that serializes to
    8 MiB less one byte, exactly 8 MiB, and 8 MiB plus one byte (the wrapper is 176 bytes on the
    local runtime and 56 on the target, so each runtime has its own sizes).
    *Do*: Run a program that calls it.
    *Assert*: The program's 16 MiB memory holds 4 MiB but not 5 MiB: it fails with
    ``MemoryLimitError``, also for a result Core lets through (up to 8 MiB). One byte above 8 MiB,
    the call fails with ``tool_result_too_large``.
    """
    edge = MCP_EDGE[runtime]
    size = 5 * MIB if offset is None else edge + offset
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        mcp_servers=[mcp_server],
        config_dir=config_dir,
    ) as harness:
        message = await harness.run_program(f"tools.mcp_sized.plain({{size: {size}}})")

    if offset is None or offset <= 0:
        assert_out_of_memory(message, "tools.mcp_sized.plain")
    else:
        assert_too_large(
            message, runtime=runtime, saved=harness.saved, text=sized_text(size)
        )


@pytest.mark.asyncio
async def test_an_mcp_tool_is_not_offered_to_the_model_and_a_direct_call_is_refused(
    runtime: str,
    mcp_server: dict[str, Any],
    process_services: ProcessServices,
    tmp_path: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: An MCP server with a ``plain`` tool, and a model that calls it by its name.
    *Do*: Run the Turn.
    *Assert*: On both runtimes the model is offered ``run_typescript`` and no MCP tool, and the
    direct call fails with ``InvalidToolCall``: an MCP result reaches the model only through a
    program, so the direct-call edges are pinned with a client tool and ``bash``.
    """
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        mcp_servers=[mcp_server],
        config_dir=config_dir,
    ) as harness:
        ran = await harness.run("mcp_sized_plain", {"size": 20_000})

    offered = {
        tool["function"]["name"]
        for tool in json.loads(harness.route.calls[0].request.content)["tools"]
    }
    assert "run_typescript" in offered
    assert not {name for name in offered if "sized" in name}
    assert json.loads(ran.message or "") == {
        "result": {
            "type": "error",
            "error": {
                "name": "InvalidToolCall",
                "message": 'unsupported top-level tool "mcp_sized_plain"',
            },
        }
    }


# --- A built-in tool: bash --------------------------------------------------------------


_BASH_OUTPUT_TYPE = (
    "export interface Output {\ncommand: string\nreturncode: number\nstderr: string\n"
    "stdout: string\ntimed_out: boolean\nwas_truncated: boolean\n}"
)


def _bash_command(size: int) -> str:
    return rf"head -c {size} /dev/zero | tr '\0' x"


def _local_bash_result(size: int) -> str:
    """The local ``bash`` result as Core measures and saves it: pretty-printed, keys in order."""
    return json.dumps(
        {
            "command": _bash_command(size),
            "returncode": 0,
            "stderr": "",
            "stdout": "x" * size,
            "timed_out": False,
            "was_truncated": False,
        },
        indent=2,
    )


def _size_where(measure: Callable[[int], int], target: int) -> int:
    """The one output size, within 200 below ``target``, whose result ``measure`` gives ``target``."""
    sizes = [size for size in range(target - 200, target) if measure(size) == target]
    if len(sizes) != 1:
        raise ValueError(f"{len(sizes)} sizes measure {target}, expected exactly one")
    return sizes[0]


def _bash_size_serializing_to(chars: int) -> int:
    """The output size whose local ``bash`` result is ``chars`` characters pretty-printed."""
    # The command names the size, so the wrapper grows with the number of digits.
    return _size_where(lambda size: len(_local_bash_result(size)), chars)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the commands are POSIX pipelines")
@pytest.mark.parametrize("offset", [-1, 0, 1], ids=["15999", "16000", "16001"])
async def test_a_bash_result_is_saved_on_the_local_runtime_above_16000_characters(
    runtime: str,
    offset: int,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A ``bash`` call whose result, pretty-printed on the local runtime, is 15,999,
    16,000 and 16,001 characters.
    *Do*: Have the model call it.
    *Assert*: Up to 16,000 characters the model reads the result as compact JSON. The local
    runtime saves one character more and gives the model a receipt. The target runtime's own
    edge is at another size, which is not pinned here (LATER); at these sizes it gives the model
    the result whole.
    """
    size = _bash_size_serializing_to(16_000 + offset)
    async with _open(
        process_services, tmp_path, target_model, backend_contract_mistral_response
    ) as harness:
        ran = await harness.run("bash", {"command": _bash_command(size)})

    if runtime == "local" and offset > 0:
        assert_receipt(
            ran,
            "bash",
            _local_bash_result(size),
            omitted=8_038,
            output_type=_BASH_OUTPUT_TYPE,
        )
        return
    assert ran.message is not None
    result = json.loads(ran.message)
    assert result["stdout"] == "x" * size
    assert result["command"] == _bash_command(size)
    assert result["returncode"] == 0
    assert list(ran.saved.rglob("tool-results")) == []


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the commands are POSIX pipelines")
async def test_a_local_bash_keeps_a_70000_byte_output_whole_and_saves_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A ``bash`` call that prints 70,000 bytes, on the local runtime.
    *Do*: Have the model call it.
    *Assert*: The local runtime keeps all of it, saves the result and gives the model a receipt;
    the target runtime cuts it at 64,000 bytes (next test).
    """
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "false")
    async with _open(
        process_services, tmp_path, target_model, backend_contract_mistral_response
    ) as harness:
        ran = await harness.run("bash", {"command": _bash_command(70_000)})

    assert_receipt(
        ran,
        "bash",
        _local_bash_result(70_000),
        omitted=62_192,
        output_type=_BASH_OUTPUT_TYPE,
    )


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the commands are POSIX pipelines")
@pytest.mark.parametrize(
    "size", [63_999, 64_000, 64_001], ids=["63999", "64000", "64001"]
)
async def test_a_target_bash_keeps_64000_bytes_of_output(
    size: int,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A ``bash`` call that prints 63,999, 64,000 and 64,001 bytes, on the target runtime.
    *Do*: Have the model call it.
    *Assert*: The result is large, so the model reads a receipt and the file it names holds the
    result. Up to 64,000 bytes the output in that file is whole. One byte more is cut in the
    middle: the first and the last 32,000 bytes, a note of what was left out, and a truncated flag.
    """
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    async with _open(
        process_services, tmp_path, target_model, backend_contract_mistral_response
    ) as harness:
        ran = await harness.run("bash", {"command": _bash_command(size)})

    # The target ``bash`` keeps at most 64,000 bytes of an output in memory, and Core saves that
    # cut text above 16,000 characters. Once the shell runner saves the whole output (#104226),
    # the file will hold all of it and this test must change.
    assert ran.message is not None
    assert ran.message.startswith("<system>The tool output is large.")
    [saved] = list(ran.saved.rglob("tool-results/*"))
    assert ran.message.count(str(saved)) == 2
    assert re.fullmatch(r"bash-\w+-[0-9a-f]{16}\.json", saved.name), saved.name
    if sys.platform != "win32":
        assert (saved.stat().st_mode & 0o777) == 0o600
    result = json.loads(saved.read_text(encoding="utf-8"))
    if size <= 64_000:
        assert (result["stdout"], result["was_truncated"]) == ("x" * size, False)
    else:
        assert result["stdout"] == (
            "x" * 32_000 + "\n[... 1 bytes omitted ...]\n" + "x" * 32_000
        )
        assert result["was_truncated"] is True


# --- Far beyond the edges ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.xdist_group("huge_tool_result")
@pytest.mark.timeout(120)
async def test_a_program_gets_a_too_large_error_for_a_120_mib_result_on_the_local_runtime(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
) -> None:
    """*Prepare*: A client tool answering 120 MiB, on the local runtime.
    *Do*: Run a program that calls it.
    *Assert*: The Turn completes and the program gets ``tool_result_too_large``, as for a result of
    9 MiB, with where the result was saved.
    """
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "false")
    async with _open(
        process_services,
        tmp_path,
        target_model,
        backend_contract_mistral_response,
        client_tools=_lookup(120 * MIB),
    ) as harness:
        ran = await harness.run(
            "run_typescript", {"code": _program("tools.client.lookup({})")}, timeout=60
        )

    assert ran.error is None, ran.error
    assert ran.status == "completed"
    assert ran.message is not None
    assert_too_large(
        ran.message, runtime="local", saved=harness.saved, text=sized_text(120 * MIB)
    )


@pytest.mark.parametrize(
    ("measure", "found"), [(lambda size: 0, 0), (lambda size: 5, 200)]
)
def test_a_size_that_is_not_unique_is_named_in_the_error(
    measure: Callable[[int], int], found: int
) -> None:
    """*Prepare*: A measure that gives the target for no size, and one that gives it for 200.
    *Do*: Look for the size that measures 5.
    *Assert*: The error names the target and the number of sizes found.
    """
    with pytest.raises(
        ValueError, match=f"{found} sizes measure 5, expected exactly one"
    ):
        _size_where(measure, 5)


@pytest.mark.parametrize(
    ("output", "lost"),
    [
        (
            "OSError: [Errno 98] error while attempting to bind on address: address already in use",
            True,
        ),
        ("[Errno 48] Address already in use", True),
        (
            "[winerror 10048] only one usage of each socket address (protocol/network address/port) "
            "is normally permitted",
            True,
        ),
        ("ModuleNotFoundError: No module named 'mcp'", False),
    ],
    ids=["linux", "macos", "windows", "other"],
)
def test_a_bind_failure_is_recognised_on_every_platform(
    output: str, lost: bool
) -> None:
    """*Prepare*: The last lines a server prints when it cannot bind its port, per platform, and
    the line of an unrelated failure.
    *Do*: Ask whether the port was lost to someone else.
    *Assert*: Every platform's bind failure is, the unrelated failure is not.
    """
    assert _lost_the_port(output) is lost
