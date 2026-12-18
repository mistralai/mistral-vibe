from __future__ import annotations

import importlib
from typing import Any


def _skip_acp_schema_docstrings() -> None:
    # acp's models set use_attribute_docstrings; reading their source dominates startup.
    try:
        fields: Any = importlib.import_module("pydantic._internal._fields")
    except ImportError:
        return
    original = getattr(fields, "extract_docstrings_from_cls", None)
    if original is None:
        return

    def extract_docstrings_outside_acp(
        cls: type[Any], *args: Any, **kwargs: Any
    ) -> dict[str, str]:
        if cls.__module__.startswith("acp."):
            return {}
        return original(cls, *args, **kwargs)

    fields.extract_docstrings_from_cls = extract_docstrings_outside_acp


_skip_acp_schema_docstrings()
