"""The hooks files the `/hooks` scenarios share."""

from __future__ import annotations

from e2e.app_server.hooks import PROJECT, USER, hook, hook_file, listing

LINT = hook(
    "lint", "post_agent", "make lint", match="main", description="Lint after each turn"
)
GUARD = hook(
    "guard", "pre_tool", "./guard.sh", match="re:bash|process_start", strict=True
)
NOTIFY = hook("notify", "notification", "say done", timeout=5.0)
DENY = hook("guard-kit:deny", "pre_tool", "./deny.sh")

PLUGIN = hook_file(
    "user_plugin",
    "/home/user/.vibe/plugins/guard-kit/ai.mistral.vibe/hooks.toml",
    [DENY],
    editable=False,
    plugin="guard-kit",
)


def listed(user_hooks: list | None = None, *, untrusted: str | None = None) -> dict:
    """The project file with lint and guard, the user file, then a plugin."""
    return listing(
        hook_file("project", PROJECT, [LINT, GUARD]),
        hook_file("user", USER, [NOTIFY] if user_hooks is None else user_hooks),
        PLUGIN,
        untrusted=untrusted,
    )
