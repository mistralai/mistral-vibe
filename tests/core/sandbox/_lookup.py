from __future__ import annotations

from pathlib import PurePath

from vibe.core.config.models import SandboxFilesystemAccess
from vibe.core.sandbox import SandboxPolicy


def access(policy: SandboxPolicy, path: PurePath) -> SandboxFilesystemAccess:
    # The deepest path rule containing a canonical path decides, as a backend would.
    rules = [
        (len(rule_path.parts), rule.access)
        for rule in policy.filesystem.paths
        if path.is_relative_to(rule_path := type(path)(rule.path))
    ]
    return (
        max(rules, key=lambda rule: rule[0])[1] if rules else policy.filesystem.default
    )
