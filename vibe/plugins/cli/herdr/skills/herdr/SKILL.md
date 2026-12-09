---
name: "herdr"
description: "Reference for the built-in `herdr` plugin, which reports the Vibe CLI session to the herdr pane it runs in: what it reports, how to turn it on, its requirements and its limits.\n\nLOAD when the user asks about herdr, the herdr pane state (working, blocked, idle), resuming a pane after a herdr restart, or `HERDR_REPORT`."
user-invocable: false
---

# herdr

The built-in `herdr` plugin reports the session to the
[herdr](https://herdr.dev) pane Vibe runs in: `working` during a turn,
`blocked` on an approval or a question, `idle` otherwise, and the
`vibe --resume <id>` command herdr runs to restore the pane after a restart.
It releases the pane when Vibe quits. It is off by default: turn it on from
`/plugins` (highlight it under `Off` and press `e`), or with
`enabled_plugins = ["herdr"]` in `config.toml`. It needs `python3` on `PATH`
and a POSIX shell, so not native Windows without Git Bash, and does nothing
outside herdr. `HERDR_REPORT=0` silences it for one run, such as a `vibe -p`
started from another agent's pane. Before a session's first message, herdr
restores a new session instead. Hooks cannot see everything: an interrupted
turn leaves `working` until the next message, an approved tool shows
`blocked` until it finishes, and a tool finishing alongside an open approval
or question shows `working`.
