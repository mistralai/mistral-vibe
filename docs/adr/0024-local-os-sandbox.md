# 0024 Local OS Sandbox

The technical decisions behind the RFC [OS sandboxes in Vibe Code Local](https://app.notion.com/p/42b6ba59a7fe804f84afe0c8364c54e8). The RFC says why; this page says what the code does.

## Decision

**Settings and approvals**

- `[sandbox]`: `enabled` (off for now, and hidden behind the `experimental_enable_sandbox` flag), `auto_allow` (on), `allow_unsandboxed` (on), `filesystem`, `network`.
- Order: hooks → rules (`block` / `ask` / `allow`) → sandbox. `auto_allow` skips approval only while the sandbox is active, also over bash's default `ask` mode; ask rules (sensitive patterns, secrets) still prompt. Users who want every prompt set `auto_allow = false`.
- Hooks that match `bash` also match `bash_outside_sandbox`.
- Escaping: the model asks through a separate tool the app server provides, `bash_outside_sandbox` (the runtime's bash tool takes no extra argument). It is offered only when `allow_unsandboxed` is on and the sandbox is active.
- After a command fails with a file permission error, the model is told the sandbox may have blocked it. Network blocks don't get this hint yet.
- Escaping always asks a human. Allow rules, auto-approve and smart approve never grant it; "for this session" covers only the same command. Headless sessions refuse it. Background processes cannot escalate in V1.

**Filesystem**

- Base profile: read everything; write the project roots, `/tmp`, `$TMPDIR` and `/dev`.
- Protected: `.git`, `.vibe` and `.agents` at the top of every writable root (project roots, temp folders, any folder a rule makes writable), also when missing (they can't be created), a worktree's real git folder, and the Vibe home (`~/.vibe`). They are read-only, and only a rule on that exact path or inside it changes them; a parent rule (`~`, `.`) never does (unlike the RFC's layering). Nested ones are not protected.
- Otherwise rules follow the RFC's "Trust and configuration layers": the base is the lowest layer, so `~` = `read` makes the project read-only. Only config files set rules (user, project, admin), not environment variables or agent profiles.
- Patterns can only block. `*` stays in one folder, `**` crosses folders. A pattern not starting with `/` or `~/` matches at any depth: anywhere on disk on macOS, in the project roots and home on Linux.
- Secrets in the home folder (`~/.ssh`, `~/.aws`) stay readable; admins add deny rules. Environment variables are not filtered in V1.

**Network**

- Off by default; `allow_localhost` opens localhost while the network is blocked or filtered (a fully open network includes localhost). With allow or deny lists, or an open network without localhost, each session gets a local HTTP/SOCKS proxy and commands can only reach it. Fully open network: no proxy, so cloud metadata addresses are reachable.
- Deny wins over allow. `example.com` is exact, `*.example.com` covers subdomains only.
- The proxy forwards to the corporate proxy from the environment and never decrypts HTTPS.
- Unix sockets follow the network setting. The app server's own sockets are always hidden.
- `web_fetch` runs in the app server and follows the same rules: refused when the network is off, through the session proxy with lists.

**Where it runs**

- Target runtime sessions only, but all sandbox code lives in the app server (`vibe/app_server/sandbox/`); nothing waits on a runtime change. The policy reaches the tools through `_OpenState` → `_bind`, never `AgentConfig`.
- Foreground and background bash are wrapped where they spawn.
- File tools: the app server's `_HostTools` runs each `read_file`, `write_file` and `edit` in a helper process (Vibe's own Python, no site packages, a minimal environment) under the same profile; each call costs about 70 ms (about 200 ms in the packaged app). `.git`, `.vibe` and `.agents` stay read-only for them too. A failed call fails and is never retried outside. Approved writes outside the project come later.
- MCP servers, hooks, skills and images run on the host.
- If the sandbox cannot start, commands run on the host and the session is logged as unsupported. `fail_if_unavailable` (planned) stops Vibe instead.
- Config changes apply when the session is next bound (open, move, reload after idle), not mid-turn.

**Per OS**

- macOS first: Seatbelt. Patterns become regex denies, so files created later are covered too. An anchored pattern with `**` (`~/**/.env`) also blocks its tail anywhere on disk, so moving a folder out doesn't escape it. Known limit: an anchored pattern without `**` (`~/*/.env`) doesn't follow a symlinked folder. A blocked read default still lets system tools, developer tools, Homebrew and git (with your git config) work. When reads are blocked by default, the file tool helper gets its own profile with its Python and Vibe's file code added; commands get none of these.
- Linux: bubblewrap and seccomp. Patterns are scanned in the project roots and home when each command starts. With the network off, only `socketpair` works, and only for stream sockets. RHEL 7 needs user namespaces enabled by an admin.
- Windows: a sandbox user set up by an admin, or MXC. Patterns are scanned like on Linux with the sandbox user, and not supported with MXC. File tools stay off the sandbox until verified on a real host.

## Rationale

Approval prompts tire users and can't contain what a command really does. An OS sandbox limits every child process, so commands can run without asking and enterprises get guarantees.

## Agent Guidance

- Enforce rules where processes spawn, never by parsing command text.
- While a session is sandboxed, never run a call outside it without a human approval, and never fall back to the host for a single failed call. Unsandboxed sessions (sandbox unavailable, Windows file tools) are the only exception.
- Change this page in the same PR as any decision above.

## Flag To User When

- A change contradicts the RFC or this page.
