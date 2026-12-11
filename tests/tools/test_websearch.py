from __future__ import annotations

import sys
from typing import Any

from pydantic import ValidationError
import pytest

from tests.conftest import build_test_vibe_config
from vibe.core.tools.builtins.web_search import (
    WebSearch,
    WebSearchArgs,
    WebSearchConfig,
)
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.models import ToolPermission
from vibe.utils import api_keys


def test_web_search_config_defaults() -> None:
    cfg = WebSearchConfig()
    assert cfg.permission is ToolPermission.ALWAYS
    assert cfg.timeout == 120
    assert cfg.model == "mistral-medium-latest"


def test_web_search_args_rejects_empty_blank_and_nul_bytes() -> None:
    assert WebSearchArgs(query="mistral").query == "mistral"
    with pytest.raises(ValidationError):
        WebSearchArgs(query="")
    with pytest.raises(ValidationError, match="blank"):
        WebSearchArgs(query="   \t\n  ")
    with pytest.raises(ValidationError, match="NUL bytes"):
        WebSearchArgs(query="hello\x00world")


def test_web_search_config_rejects_blank_model() -> None:
    with pytest.raises(ValidationError):
        WebSearchConfig(model="")
    with pytest.raises(ValidationError, match="blank"):
        WebSearchConfig(model="   ")


def test_web_search_is_available_reads_no_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirror PR #95033's guard: listing available tools must never touch credentials."""

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("Listing available tools must not resolve an API key")

    original = api_keys.resolve_api_key_with_origin
    for module in list(sys.modules.values()):
        for name, value in list(vars(module).items()):
            if value is original:
                monkeypatch.setattr(module, name, refuse)

    config = build_test_vibe_config()
    assert WebSearch.is_available(config) is True
    manager = ToolManager(lambda: config)
    assert "web_search" in manager.available_tools
