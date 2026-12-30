# 0024 Local OS Sandbox

The technical decisions behind the RFC [OS sandboxes in Vibe Code Local](https://app.notion.com/p/42b6ba59a7fe804f84afe0c8364c54e8). The RFC says why; this page says what the code does.

## Decision

**Settings and approvals**

- `[sandbox]`: `enabled` (off for now, and hidden behind the `experimental_enable_sandbox` flag), `auto_allow` (on), `allow_unsandboxed` (on), `filesystem`, `network`.
- Order: hooks → rules (`block` / `ask` / `allow`) → sandbox. `auto_allow` skips approval only while the sandbox is active, also over bash's default `ask` mode; ask rules (sensitive patterns, secrets) still prompt. Users who want every prompt set `auto_allow = false`.
- Hooks that match `bash` also match `bash_outside_sandbox`.
- Escaping: the model asks through a separate tool the app server provides, `bash_outside_sandbox` (the runtime's bash tool takes no extra argument). It is offered only when `allow_unsandboxed` is on and the sandbox is active.
- After a command fails with a permission error ("Operation not permitted", "Permission denied", "Read-only file system"), or dies from SIGSYS (seccomp) on Linux, the model is told the sandbox may have blocked it. This is a hint, not proof: the original output is kept and nothing retries. Network blocks can trigger the same hint. There is no separate check for them.
- Escaping always asks a human. Allow rules, auto-approve and smart approve never grant it; "for this session" covers only the same command. Headless sessions refuse it. Background processes cannot escalate in V1.

**Filesystem**

- Base profile: read everything; write the project roots, `/tmp`, `$TMPDIR` and `/dev`.
- After config layers are resolved, the deepest literal path wins. For the same path, deny beats write and write beats read. Unmatched paths and the filesystem root are read-only. Literal lookup resolves only a top-level system alias (`/tmp` → `/private/tmp`); it does not follow other symlinks, fold case, or enforce access.
- Protect `.git`, `.vibe` and `.agents` at the top of every project and writable root, even before they exist. This includes the Vibe home, metadata link targets and Git's worktree and shared storage. No write rule can override this protection, even inside a protected folder. Writes require escalation. Keep denied reads denied.
- Protect intermediate entries along metadata links and Git pointers from replacement, not their siblings. Check writes against both the literal path and the destination. An ordinary exclusion on a link does not restrict direct access to its destination.
- On macOS, ignore case and equivalent Unicode spellings for write exclusions, but keep grants exact. Refuse all writes if overlapping project roots and write grants disagree on spelling, or if a writable root (including an inherited project) crosses a symlink or Windows junction below the top-level system aliases.
- Otherwise rules follow the RFC's "Trust and configuration layers": the base is the lowest layer, so `~` = `read` makes the project read-only. Only config files set rules (user, project, admin), not environment variables or agent profiles.
- Patterns can only block. `*` stays in one folder, `**` crosses folders. A pattern not starting with `/` or `~/` matches at any depth: anywhere on disk on macOS, in the project roots and home on Linux.
- Secrets in the home folder (`~/.ssh`, `~/.aws`) stay readable; admins add deny rules. Environment variables are not filtered in V1.

**Network**

- Off by default; `allow_localhost` opens localhost while the network is blocked or filtered (a fully open network includes localhost). With allow or deny lists, or an open network without localhost, each session gets a local HTTP/SOCKS proxy and commands can only reach it. Fully open network: no proxy, so cloud metadata addresses are reachable.
- Validate the effective lists when constructing `NetworkPolicyEngine`, not while loading configuration layers. Deny wins over allow, including for localhost.
- Both lists accept exact hostnames and IP addresses, not ports. `*.example.com` matches subdomains at any depth; `**.example.com` also matches `example.com`. Wildcards never grant access to localhost or IP addresses.
- IPv4, IPv4-mapped IPv6 and well-known NAT64 addresses share denials, not grants.
- For direct connections, check the name before lookup and every returned address before connecting. Reject failed, empty or partially blocked answers. Connect only to the checked addresses without resolving again.
- In a filtered policy, `allow_localhost` grants only localhost and loopback literals. Other non-public destinations require an exact IP grant, not a hostname resolving to that address.
- The proxy forwards to the corporate proxy from the environment and never decrypts HTTPS.
- Unix sockets follow the network setting. The app server's own sockets are always hidden.
- `web_fetch` runs in the app server and follows the same rules: refused when the network is off, through the session proxy with lists.

**Where it runs**

- Target runtime sessions only, but all sandbox code lives in the app server (`vibe/app_server/sandbox/`); nothing waits on a runtime change. The policy reaches the tools through `_OpenState` → `_bind`, never `AgentConfig`.
- Foreground and background bash are wrapped where they spawn. Every backend takes the same launch request and returns a wrapped command, working directory and environment; the caller runs it. The request names the project roots, the blocked patterns, the network mode (off, open, or proxy) and the hidden socket folders explicitly, with no defaults.
- Backend availability is checked once, when the session is bound. An unavailable backend raises `SandboxUnavailableError` instead of returning a host command, and the session falls back as described below.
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
