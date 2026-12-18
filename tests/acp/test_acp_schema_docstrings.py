from __future__ import annotations

import json
import subprocess
import sys

from pydantic import BaseModel, ConfigDict

import vibe.acp  # noqa: F401

_WIRE_SCRIPT = """
import json
from acp.schema import AgentCapabilities, Implementation, InitializeResponse

payload = {
    "protocolVersion": 1,
    "agentCapabilities": {
        "loadSession": True,
        "promptCapabilities": {"image": True, "embeddedContext": True},
        "mcpCapabilities": {"http": True, "sse": False},
    },
    "authMethods": [],
    "agentInfo": {"name": "vibe", "version": "1.0.0"},
}
response = InitializeResponse.model_validate(payload)
built = InitializeResponse(
    protocol_version=1,
    agent_capabilities=AgentCapabilities(load_session=True),
    agent_info=Implementation(name="vibe", version="1.0.0"),
)
print(json.dumps([
    response.model_dump(mode="json", by_alias=True),
    response.model_dump(mode="json", by_alias=True, exclude_none=True),
    built.model_dump(mode="json", by_alias=True, exclude_none=True),
    InitializeResponse.model_validate_json(response.model_dump_json(by_alias=True))
    == response,
]))
"""


def _run(code: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    return result.stdout


def test_acp_schema_fields_skip_docstring_descriptions() -> None:
    out = _run(
        "import vibe.acp\n"
        "from acp.schema import AgentCapabilities\n"
        "print(repr(AgentCapabilities.model_fields['load_session'].description))"
    )

    assert out.strip() == "None"


def test_non_acp_models_keep_docstring_descriptions() -> None:
    class Documented(BaseModel):
        model_config = ConfigDict(use_attribute_docstrings=True)

        value: int
        """Documented value."""

    assert Documented.model_fields["value"].description == "Documented value."


def test_acp_wire_format_is_unchanged_by_vibe_acp_import() -> None:
    without_vibe = json.loads(_run(_WIRE_SCRIPT))
    with_vibe = json.loads(_run("import vibe.acp\n" + _WIRE_SCRIPT))

    assert with_vibe == without_vibe
    assert with_vibe[-1] is True
