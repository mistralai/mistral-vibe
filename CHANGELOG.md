# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [3.2.10] - 2026-12-30

### Added

- `/export [path]` saves the whole conversation as a Markdown file, by default `vibe-session-<id>.md` in the session folder
- Vim mode: `W`, `B`, `E`, `gE`, `ge` and `g_` motions, with counts, in Normal and Visual mode and after `d`, `c` and `y`.
- The loading line counts the tokens the model has generated this turn next to the elapsed time, as in `(12s ↓1.2k esc to interrupt)`
- `p` in the `/loop` manager pauses the highlighted loop so it stops firing, and `p` again resumes it with the same prompt and schedule.
- `smart_approve_classifier_timeout_seconds` sets how long smart approve waits for its classifier model (default 10).
- Support standard ACP `session/set_title` to rename open and saved sessions in `vibe-acp`.
- The agent can give each background process a short description, such as `Run dev server`, which clients show in place of the command.
- `!` shell commands run at once, beside a running turn and beside each other.
- A `!` command that ends while a turn runs says its output was not added to the model's context.
- `/sandbox` opens the Sandbox setting in Permissions when the experimental sandbox is available.
- Plugins can set `annotations` in the ai.mistral.vibe extension without the CLI warning about an unknown field
- Vim Visual-mode `Y`, `D`/`X` and `C`/`S`/`R`, which yank, delete or change the selected lines

### Changed

- On Mistral models, a session sends as many images as the model takes in one request, and lowers that limit if the API refuses too many images, keeping it when you resume.
- When you answer the agent's question with a question of your own or ask to discuss first, it replies in the conversation instead of asking again.
- Configs with non-positive (including `api_timeout = 0`), non-finite, boolean, or above-cap (`> 10^9` s) timeout values now fail at load time instead of failing mid-turn
- Triple-clicking a code block selects and copies the whole block, with its indentation
- Shell approvals show the command first and group outside paths by directory (`p` expands them).
- If the terminal is too small to show the command and warnings, enlarge it to approve or choose Deny.
- `/config` gives descriptions below the settings list more room and hides the scroll hint.
- Vibe now tries to resolve ambiguity and verify the work in `--prompt` runs without waiting for a reply.
- Headless runs now omit interactive guidance and bundled self-help plugins from the prompt.
- Esc or Ctrl+C interrupts every running `!` command at once, after the turn when one runs.
- File read prompts now show the requested lines in plain language and avoid repeating the same path.
- The shared app server no longer keeps the variables of the terminal that started it, such as tokens, beyond system, proxy and `VIBE_*` settings
- A shared app server's own requests outside a session, such as telemetry, use your sign-in, `$VIBE_HOME/.env` or the keyring instead of the `MISTRAL_API_KEY` of the terminal that started it. Sessions still use the key their own terminal exports
- While Vibe starts, the banner shows "Loading model…" and the default agent and approval policy until the session is ready, instead of the previous launch's values.
- Older messages load faster when browsing long saved sessions.
- User messages render on a gray background instead of a rule below them
- On ANSI themes, the navigation mode cursor is bright black so it stands apart from user messages
- `vibe-acp` starts faster by loading web fetch, plugin, and session backend code only when first needed
- `vibe status` lists the sessions of a shared app server still draining after an update, and `vibe stop` can stop it

### Fixed

- On a server that advertises a larger context window than it serves, Vibe learns the real window from the first refusal and sizes later requests to it, and says when a model's window is too small for Vibe.
- A `config.toml` that writes `mcp_servers` or `connectors` as a table (`[mcp_servers.<name>]`) is now reported as a configuration error, not an internal error.
- Goal notices and continuation notices are no longer emitted twice when a subagent update runs concurrently.
- A crashed local MCP server restarts on a later request after a short backoff. Vibe does not resend an interrupted tool call.
- Headless runs with `--output text` or `json` no longer fail with "app-server response too large" when many history entries together exceed the response size limit.
- Require approval for symlink-following traversal flags (`find -L`, `du -L`, `tree -l`), shell line-continuation variants, opaque `cd` targets, `jq` `$ ENV` reads and file-reading `tree` options.
- Require approval for side-effecting `find` predicates after `--` and for read-only `git` commands in repositories or submodules with executable hooks.
- Ignore credential-routing base URLs and global tool-approval bypass settings in project `.vibe/config.toml` files and agent profiles.
- vibe-acp now withdraws a permission request from the editor when the approval times out, and keeps the session going.
- Answering a late approval or question in `vibe-acp` after the turn already dropped it no longer fails the prompt with an internal error.
- `vibe-acp` questions now let ACP editors offer a free-text "Other" answer, and hide it when the agent asks for options only.
- A question answered elsewhere or closed by an interrupted turn now closes, so `/sessions` stops showing the session as waiting for you
- Only you can read the app server's loopback registry in `~/.vibe/active/app-servers` (files `0600`, directory `0700`); one other users could write in is refused
- A session no longer fails to start when two plugins provide the same skill file.
- Session starts on Windows are less likely to fail with a lock timeout when several Vibe processes start at the same time.
- Queued messages steered into a running turn no longer briefly disappear or get applied twice.
- Listing sessions no longer fails when a saved project folder becomes a symlink loop
- The shared app server now reads static MCP tokens named `MCP_*` from `$VIBE_HOME/.env` when the shell does not export them
- Re-authenticating in `vibe-acp` after an HTTP 401 now launches sign-in instead of looping on a revoked credential, and cleans up confirmed dead legacy Vibe API keys after Mistral sign-in completes.
- ACP: when Vibe's installation mixes package versions, vibe-acp now exits with a message asking to reinstall Vibe instead of crashing without explanation
- In `vibe-acp`, requests for an unknown session now fail with the ACP `-32002` (Resource not found) error instead of an internal error, and closing an unknown or already closed session succeeds.
- ACP: an editor disconnecting on Windows no longer sends a crash report
- Avoid fork() fallback in macOS Keychain security subprocess calls when no extra inheritable descriptors exist
- A rewind refused while a turn is in flight now reports a retryable conflict instead of an internal error
- A shared app server that stops responding now ends itself after a minute and is replaced for new terminals, so new CLIs and `vibe --resume` no longer wait on it.
- Long sessions with many file edits no longer retain duplicate file snapshots across turns in memory
- A shared app server that always has a turn running no longer keeps growing in memory as sessions close
- The app server no longer runs out of open files when running several sessions with subagents
- `vibe` and `vibe-acp` now release session locks and file descriptors when session startup or teardown fails
- Custom-console (`VIBE_CUSTOM_CONSOLE_URL`) and `credential_command` Mistral setups no longer pick up browser OIDC sessions, and sign-out clears dormant OIDC sessions even when OIDC environment overrides are invalid.
- Reading or attaching a PNG that was cut off before its end now fails with a clear message, and sessions that already hold one no longer fail every later turn
- Prevent sign-in and credential writes on Linux from hanging when the Secret Service keyring is locked or has no default collection
- A terminal is no longer turned away from the shared app server as started by a session when the server was briefly busy; when the server takes too long to check a terminal, the terminal now says so and points to `vibe.log`
- The `/goal` notice in the conversation keeps the line breaks of a multi-line objective instead of joining them into one line.
- The experimental shared app server setting no longer carries over from one account to another when you switch API key or organization.
- Vibe no longer hangs at startup or when starting a subagent when an OAuth MCP server's access token expires or its token endpoint is down
- Links in replies no longer stop at an underscore or turn part of the URL into italics
- Hardened custom OIDC sign-in with stricter origin parsing, `oidc_headers` destination checks and audience validation for workspace discovery and listing
- vibe-acp: attaching an animated GIF now tells the editor to use one frame as a PNG or JPEG, instead of failing with an internal error
- If the project folder is deleted while the ACP agent starts, the agent now says the folder no longer exists instead of asking you to reinstall Vibe.
- Launching Vibe from a folder that holds many repositories no longer grows its memory by hundreds of megabytes: the @ file index stops at 250,000 entries
- Keep the bundled `herdr` CLI plugin available when the `minimal_harness_prompt` experiment is active.
- Smart approve turns reasoning off on a local or uncataloged classifier model whose `thinking_levels` lists `off` and at least one other level, instead of timing out.
- Editing a UTF-8 file that holds a stray invalid byte keeps it UTF-8 instead of rewriting new text in another encoding.
- Overwriting a file keeps its encoding and byte-order mark, and says so when the new content forces UTF-8.
- Built-in `herdr` plugin now releases the pane only when Vibe exits, not on `/clear` or session replacement.
- In `vibe-acp`, prompt content blocks whose `annotations.audience` excludes `assistant` are no longer forwarded to the model.
- Settle turns left in progress by a crashed process when `vibe-acp` cold-loads or resumes a session, instead of resurrecting them in the background and blocking new prompts.
- In `vibe-acp`, `session/load` and `session/resume` reject a mismatched `cwd` instead of opening or reusing the session in its original workspace while returning trust metadata for the requested directory.
- Include tool call title, kind, locations, arguments, and approval reason in main-session ACP permission requests.
- In ACP editors that track plans by ID, the todo list stays one plan across turns and disappears when cleared or rewound.
- A todo update that fails or is still running no longer replaces the plan shown in ACP editors.
- When another live Vibe process holds a session, `vibe-acp` now names that process's PID instead of pointing to another Vibe window that may not exist.
- In `vibe-acp`, a streamed answer is no longer sent to the client a second time when the model splits it around its reasoning.
- On the local runtime, Vibe's approval record is no longer counted or saved as part of a tool result: a result over 8 MiB is measured and saved as the tool returned it
- On the local runtime, a tool call whose result was saved to a file, or whose `_meta` a hook removed, keeps its approval in the session history
- Python `post_tool_call` handlers still see Vibe’s approval record on the local runtime, but editing it no longer changes what the session shows about the approval
- Shell approval prompts show the command that will run, including a `grep` or `rg` command shown as a search and an approval shown again after a client reattaches.
- Always-thinking models no longer advertise an `off` thinking level.
- Prevented freezes from redundant file diffing when finishing turns or refreshing edit reviews
- PageUp and PageDown no longer skip settings on short `/config` screens.
- `vibe` no longer asks you to sign in again at every launch after a sign-in made in another Vibe window
- Idle terminal sessions use less CPU on Linux
- Strip custom headers on cross-origin MCP HTTP discovery redirects and prevent double-closing file descriptors in the MCP descriptor cache.
- The first turn after a background process stops no longer uses a plugin you switched off while it was running.
- `read_session` now pages a long session back to its first message, instead of repeating its latest pages.
- Running tools no longer show “Waiting for approval” when no approval is needed.
- When the shared app server crashes or stops responding, the CLI reconnects and resumes the session instead of ending or hanging it
- MCP servers whose tools are all excluded by `enabled_tools` or `disabled_tools` are no longer started at session startup, avoiding spurious connection errors, and start automatically if the filter is relaxed.
- Tips use the same muted gray as the other secondary text
- Prevent concurrent hook runs from stalling the shared app server
- `vibe status` and `vibe stop` no longer print control characters from a session's title to the terminal
- Connectors now warn when no provider uses the Mistral backend, instead of loading none in silence.

## [3.2.9] - 2026-12-23

### Added

- Sign in with a device code from its own option in `vibe --setup`, or press `d` on any browser sign-in waiting screen to switch to it in place

### Changed

- On Unix, services started through the local background process tool survive a successful headless CLI run. Set `headless_keep_processes = false` to stop them on exit.
- Display math (`$$…$$`) written inside a sentence now renders as inline math instead of raw TeX

### Fixed

- Sessions on Mistral models that hold an animated GIF, such as one an MCP tool returned, no longer fail every later turn: the model sees a placeholder instead
- A `/goal` keeps working through long tasks instead of stopping as blocked after a few automatic turns that only report progress.
- Fall back to the private local token file when the Linux keyring is locked in headless or SSH sessions
- Allowlisted `git log -L`, `git log --stdin` and `git diff` or `git log` with pathspec wildcards or `attr:` magic now ask before running, as they can read `.env` without naming it
- `git diff`, `git log` and `git show` after value-less global options such as `--no-pager` now get the same sensitive-file checks
- Allowlisted `git diff`, `git log` and `git show` now ask before reading a sensitive file such as `.env` or a file outside the working directory
- `diff` and `git diff` comparing two directories now ask for approval of the exact command
- Triple-clicking a wrapped paragraph selects and copies all of its rows, not only the clicked one
- Esc from a shared skill's page in `/skills` goes back to the Shared tab after adding it, instead of jumping to My Skills
- With the experimental target runtime and Smart Approve, a call held for a protected file, a write outside the writable roots or a secret print asks every time, as on the default runtime: "Allow for this session" no longer covers it later, and an allowlist or session grant no longer runs a shell write outside the writable roots unasked.
- The bash tool asks before running a glob that expands to an option-like file name or to a path outside the working directory.

## [3.2.8] - 2026-12-22

### Added

- Added `/login` slash command to sign in or re-authenticate with a Mistral account in-app (browser or device code) and automatically reload connectors into the live session.
- Vim mode: `d`, `c` and `y` work with `j`, `k`, `G` and `gg` (`dj`, `yk`, `dG`, `cgg`), taking whole lines as in Vim
- Drag across table cells to copy them as tab-separated values.
- `vibe-acp` `/usage` shows the weekly limit of the Vibe plan, with its usage and reset time, when the platform reports it
- `/usage` shows the weekly limit next to the month, with when it resets and when Vibe Code runs again
- `vibe-acp` names the window that ran out, and when it resets, when the platform's out-of-allowance message says so
- Export opt-in OpenTelemetry GenAI traces (agent, model, and tool spans) for sessions when `enable_telemetry` and `enable_otel` are enabled.

### Changed

- Vibe now selects summary instructions for the model that summarizes a long conversation, even when a different model handles the conversation.
- If a conversation holds more images than the model takes in one request, Vibe now compacts it before the next request, unless the latest messages alone hold more images than the model takes.
- Markdown replies highlight emphasis in theme colors, show task checkboxes, and respect table column alignment.
- Markdown replies use distinct theme colors for H3 headings, bold/italic emphasis, inline code, and list markers.
- Hovered links keep their color, turning bold and underlined over a faint tint instead of switching colors.
- On exit, `vibe --continue` and `vibe --resume <id>` each print alone on their own line, so selecting the line copies only the command
- A Vibe plan past its included usage reads "You've used your weekly included Vibe usage · resets Mon 09:00 UTC. Enable pay-as-you-go at admin.mistral.ai to keep going." instead of "Your account has no credit left. Add credit", which stays for API-key accounts
- A goal billing stopped on a Vibe plan reads "Goal stopped: out of usage"; on an API-key account it still reads "Goal stopped: no credit left"
- The ML4 system prompt asks the agent to look at its own screenshots with `read_file` when checking visual work, for models that can see images
- OpenTelemetry tracing now configures its exporter once at process startup; changing `otel_endpoint` requires a restart.
- A tool result above 8 MiB is now saved to a file and the model gets its path and an excerpt, instead of the turn failing or running out of memory
- A model that reads images now sees the images tools return, such as `read_file` on a PNG, on any provider unless the provider sets `tool_result_images = false`, falling back to `[Image]` placeholders when the provider refuses them.

### Fixed

- On a self-hosted server, Vibe no longer reads the account and billing from Mistral's console, and shows no plan or usage there.
- A `config.toml` whose `tools` or `tools.bash` is not a table no longer crashes at startup with `'list' object has no attribute 'get'`.
- With the experimental target runtime, `--auto-approve` and a matching `read_file`, `write_file` or `edit` allowlist entry now skip the approval for files outside the working directory, as they do on the default runtime.
- `vibe-acp` on the experimental target runtime can now allow a file read, write or edit outside the workspace once, instead of denying every answer.
- `vibe-acp` no longer reports a turn whose model connection dropped, or whose model stream the provider aborted, as a crash
- Under every approval policy, auto-approve included, Vibe now refuses a shell command that pipes a password to `sudo -S` or sets `SUDO_ASKPASS`, and starting a background process, or typing a command into one, that would wait at a sudo, doas, su, pkexec or run0 password prompt.
- Opening a session no longer fails while another session is closing
- Startup and sign-in no longer fail when the system keyring configuration is unreadable or malformed
- You can type, edit and submit prompts while the shared app server starts, just as you can with a private server.
- Closing a session while an MCP server is still starting no longer leaves that server starting in the background
- Enter on the main conversation in the subagent list now closes the list instead of doing nothing
- vibe-acp: a message sent while the conversation is being compacted now waits for the compaction to finish instead of failing with an internal error
- ACP: when compaction fails, or a request is still too long after it, the editor now gets a "compaction failed" or context-too-long error that says what to do, instead of an internal error
- On Linux 6.5 and later, the shared app server no longer refuses every terminal when Vibe runs on a Python build without `signal.pidfd_send_signal`
- vibe-acp on Windows names the Vibe folder to repair when Windows denies access to a session's history, instead of an internal error
- ACP: a config the user can fix no longer reaches crash reporting at startup, and other config load failures are reported with their layer and causes
- vibe-acp: starting in a folder that was deleted now asks you to reopen the project instead of to reinstall Vibe
- `/release-notes` lists every release: one without highlights shows "Bug fixes and improvements"
- Reading or attaching an animated GIF now fails with a clear message instead of breaking every later turn of the session
- When a Mistral sign-in expires, Vibe now offers in-app re-login on startup or resume, and warns instead of silently dropping connectors.
- When the shared app server fails while checking a terminal, the terminal now says so and points to `vibe.log`, instead of claiming it was started by a session
- Selecting text in a table cell now follows the pointer with wide characters, emoji and accents.
- A table cell selection no longer drops when its table scrolls out of view during a drag.
- Double-clicking a space in a table cell no longer selects the word before it.
- With the experimental target runtime, accept-edits and edit grants no longer let `write_file` or `edit` change `.vibe/config.toml`, `.vibe/hooks.toml` or another file that decides what runs later without asking, as on the default runtime.
- With the experimental target runtime and Smart Approve, Vibe's own tools (such as starting, archiving or moving sessions, and turning on auto-merge for someone else's pull request) now ask you when their permission rules ask, as they do on the default runtime, instead of letting Smart Approve run them.
- `/clear` clears the screen again instead of keeping the previous conversation
- Denied tool calls now show `Denied` in the transcript instead of past-tense verbs like `Created`, `Edited`, or `Ran`.
- `/config` shows the hint to scroll a long setting description as soon as the page opens, and no longer shows it when the description is off screen
- Smart approve works on models that refuse temperature or top_p, including Mistral 5 Flash and Nano
- Mistral 5 Flash and Nano now use their known context window, image limits and reasoning efforts, fixing HTTP 400 errors during compaction.
- Dragging the `/sessions` list's scrollbar scrolls the list, down to its last session
- The `/hooks` details pane scrolls with the wheel and its scrollbar when a hook's details do not fit
- A prompt typed after a message from another session is no longer read as part of that message
- On macOS and Linux, stopping a CLI session no longer terminates other terminals connected to the shared app server

### Removed

- Temporary `VIBE_CLI_OIDC_ENABLED` rollback environment variable; default Mistral browser sign-in now always uses OIDC

## [3.2.7] - 2026-12-18

### Added

- `s` in the subagents window or a subagent's view stops the highlighted subagent, and `a` stops all of them
- The MCP and connector sign-in lists scroll with the mouse wheel and show a scrollbar
- Vim `d`/`c`/`y` with `h`, `l` and Backspace (`dl`, `yl`, `cl`, `dh`, `d<BS>`...), with counts; Backspace reaches the line above, so `d<BS>` at a line start joins it to the previous one
- Shell approvals show the agent’s short description above the command when available

### Changed

- On the experimental target runtime, a large tool result is saved to a file in the Session's folder and the model reads its start, its end and the file's path, as on the local runtime
- In a subagent's view, `Ctrl+C` interrupts that subagent as it does the main turn
- Typing `/` or `!` as the first character of a prompt opens command or shell mode and keeps the text, with the command popup filtered on it; typed anywhere else, they stay literal text
- An error that ends the CLI now shows its underlying cause
- Updating a uv install is faster: Vibe downloads a pending update in the background, so installing it takes about a second

### Fixed

- MCP servers now start in the right folder: `vibe-acp` runs stdio servers without a `cwd` in the session's folder, and a relative `cwd` resolves under the project that declares it
- Two projects, or two folders of one project, whose MCP servers run the same command (`uv run server.py`) no longer share cached tools
- A relative stdio MCP command that is not executable now reports that it cannot run, instead of a generic start error
- Background cleanups and scans no longer fail when Vibe runs from a Nix-wrapped Python
- vibe-acp: the first session on a fresh start now lists every model instead of only the default one
- The MCP and connector sign-in box no longer crashes Vibe in a short terminal
- Opening a subagent's conversation just after it finishes now shows its latest turn.

## [3.2.6] - 2026-12-18

### Added

- `/scratchpad` opens a panel to browse and read the agent's scratchpad notes, or open one read-only in your editor, without a model call
- Vim `f`/`F`/`t`/`T` to a character on the line, `;`/`,` to repeat that search, with counts, `d`/`c`/`y` and Visual mode
- Vim text objects for brackets (`i(`, `a{`, `ib`, `iB`, `i[`, `i<`, ...), quoted strings (`i"`, `a'`, ...) and paragraphs (`ip`, `ap`), after `d`/`c`/`y` and in Visual mode

### Changed

- Prompts queued while the agent works are now sent one at a time, each as its own turn, instead of merged into a single turn
- An empty Enter on a busy session steers only the oldest queued prompt into the running turn; the others stay queued
- `/config` now describes `enable_notifications` when you open it.
- Alias rows in the `/` command menu, such as `/new`, now say which command they alias

### Fixed

- Linux Secret Service keyring errors crashing credential storage, session startup, or server initialization when the keyring is unavailable or its config file is unreadable
- Linux OIDC sign-in now falls back to a private 0600 token file in auto mode when Secret Service fails, while keeping locked keyrings and `VIBE_TOKEN_STORE=keyring` fail-closed
- `/compact` no longer fails on very long sessions, and compacting a long reopened session no longer reads its whole saved history back into memory
- Vim `Esc` after `r` in Visual mode now cancels it and keeps the selection
- Vim `v`/`V` keep the column `j`/`k` aim at, and Visual-mode `j`/`k`/`Up`/`Down` no longer jump to the line start or end on the first or last line
- Vim undo after `2cc` puts the caret where Vim does
- Vim `r` followed by `Tab` now replaces with a Tab, in Normal and Visual mode
- `/btw` no longer fails on models that refuse `top_p`

## [3.2.5] - 2026-12-17

### Added

- Expand a running bash command (Ctrl+X, then Space) to watch its output as it prints, instead of waiting for it to end
- Interactive Mistral account sign-in recovery prompt when a stored API key or sign-in fails with HTTP 401
- A `/goal` shows its estimated cost next to its tokens when the models it used have prices in their config (`~` marks an estimate that leaves out cached input tokens or unpriced models), and can have a cost budget in US dollars: the goal stops at `budget_limited` once its estimated cost reaches it
- Vim mode in the composer: Visual (`v`) and Visual Line (`V`) modes, the `y` operator (`yw`, `yiw`, `yy`, `Y`), `p`/`P` to put the last delete, change or yank, `iw`/`aw`/`iW`/`aW` word objects, counts (`3w`, `2dd`, `d3w`, `3p`, `3ia`), and `.` to repeat the last change
- `/btw [question]` answers quick side questions about the conversation, with follow-ups, even while the agent works, without interrupting it or adding to its history
- `/usage` opens a view with your Vibe plan usage, reset date and pay-as-you-go status, plus the session's agent statistics; click the footer's usage gauge or press `u` in navigation mode to open it too
- An agent file can set `thinking`, the level its model runs at, next to `active_model`; a level that model does not offer is reported and ignored
- A model in the configuration can set `max_images`, the most images one request may hold. It wins over the count that Vibe knows for the model.
- An empty **Enter** on a `/compact` heading the queue interrupts the running turn and compacts right away
- The app server tells each client what a session supports (a `capabilities` block on the session state)
- `/org` (alias `/workspace`) switches the active Mistral organization and workspace mid-session from a searchable picker
- Live progress and cancellation (`c`) during `/storage` leftover cleanup

### Changed

- Legacy Vibe API key holders can now be prompted with a mandatory Mistral account sign-in migration screen during rollout; setups where a corporate or custom Mistral proxy reuses MISTRAL_API_KEY fail closed for both soft and forced migration while equivalent public Mistral API base URLs remain eligible
- A blank row separates the conversation from the status row above the prompt box again
- The built-in Vibe guide explains how an MCP server's `prompt` helps the agent find its tools
- The Generating line ends the conversation above the prompt box and stays visible while you scroll up
- The pinned prompt shows only while you scroll up through the conversation
- A brief notice like "Copied to clipboard" takes the blank row above the status row instead of adding a new row
- Vibe no longer sends temperature or top_p to Mistral Large 4; the server picks them for each reasoning effort
- With telemetry on, crash reports now also cover startup failures of interactive `vibe` (except when resuming a session with `--continue` or `--resume`) and of `vibe-acp`; they wait on disk until your settings are read, and are deleted unsent if telemetry is off
- Smart approve now asks before running a command that names `authorized_keys`, `~/.ssh/rc`, `~/.ssh/environment`, `sshd_config` or `sudoers`, or runs `ssh-copy-id` or `visudo`, and before a file edit writes one of these files, since they grant lasting access to the machine. It asks every time, unless you approved that exact call earlier in the session.
- File edits to config that a package manager or build tool runs code from, such as `.npmrc`, `.cargo/config.toml` or `.pre-commit-config.yaml`, now always ask first.
- A session now keeps each request within the image limit of more models and providers. When a conversation holds more images than the model accepts, the oldest images are replaced by a short note, so the provider no longer refuses the request.
- Routes outside the Mistral format had no image limit before. Now a model that Vibe does not know, on a llama.cpp, Ollama, gateway or other compatible server, takes 8 images per request unless its `max_images` is set.
- The agent removing a pull request from the session no longer turns off its auto-merge on GitHub
- `vibe -p` and vibe-acp no longer offer the agent the tools to add or remove the session's pull requests: they have no PR list
- Prompts and slash commands submitted while a `!` command runs are queued behind it instead of being rejected, and the agent sees the command's output
- `vibe-acp` starts faster by skipping unused field documentation in ACP protocol types
- `/config` is a full-screen page that groups settings by theme in a sidebar, with readable names, On/Off values, where each value comes from, and a one-pane layout for narrow terminals
- Editing a `/config` setting happens in the details pane instead of a popup, and warns when a higher layer, such as the project config, would keep the saved value from taking effect
- Mistral sign-in on Windows now uses browser OIDC by default again (set `VIBE_CLI_OIDC_ENABLED=0` to use the legacy API-key flow)
- On Windows, sign out before going back to Vibe 3.2.3 or older.
- `/storage` cleanup no longer stops checking large leftover worktrees at a time or file-count limit
- macOS Keychain OIDC credential errors now suggest unlocking the Keychain or switching token storage with `VIBE_TOKEN_STORE`

### Fixed

- On a self-hosted Mistral server without a model catalog, Vibe now lists the server's own models and defaults to one it serves, instead of a model the server refuses.
- The model's `wait` now fails at once, telling the model to end its turn, when nothing can end it (no subagent, attached session owing a report or background process), instead of blocking the turn until its timeout; a second such wait in the same turn stops it. A message you send after such a wait starts the next turn instead of joining the waiting one
- Model and thinking picks made in an ACP editor now apply to that session only, instead of changing your saved default model and other sessions
- On Windows, a `bash.exe`, `pwsh.exe` or `git.exe` in the working folder is no longer used to find the shell; only absolute `PATH` entries and Git install folders are searched
- Report expired or revoked Mistral account sign-ins as `sign_in_expired` instead of `invalid_api_key` on HTTP 401 turn failures
- Worktrees Vibe made of the session's repository no longer count as outside the working directory, so editing them no longer prompts or, with `outside_workdir = "deny"`, gets refused
- "Always allow" on an edit inside the workspace no longer auto-approves edits in every project: edits are allowed for the session only
- The agent now tells you before adding an MCP server opens a browser sign-in, and passes on the sign-in URL right away
- MCP OAuth login now offers protocol version 2025-11-25 in its initialize request, so servers that reject 2026-07-28 still start the login
- Restoring a removed worktree now puts its saved work back as uncommitted changes on the branch's last commit, instead of leaving Vibe's unsigned snapshot commit as the branch tip, which repositories requiring signed commits refuse to push.
- `/whoami` and account identity reads no longer fall back to a browser-session organization or workspace when using a non-Mistral model or when credential type cannot be verified
- Vim `dw`, `de`, `db`, `cw` and `c^` now match Vim across line breaks and blank lines, and undo or redo puts the caret where Vim does
- `vibe-acp` answers a prompt with too many file mentions, or a session load or resume without a session ID, as invalid params instead of an internal error
- ACP `session/fork` now forks a saved session without resuming it first, and no longer answers "open in another window" for a session this process is still resuming
- Messages sent right after `/cd` wait for the move to finish instead of failing and being lost
- `vibe-acp` exits cleanly when the editor stops it again while it is shutting down
- `vibe-acp` no longer fails a prompt with an internal error when another turn is still running in the session
- `vibe-acp` no longer gets stuck with "A turn is already running" when the editor fails to receive an update or answer a permission request
- Listing sessions no longer runs out of memory on very long sessions
- Background jobs no longer report a crash after Vibe is updated under a running `vibe-acp`; they ask to restart it instead
- Path allow and deny rules now match accented folder names whatever Unicode form macOS uses for them
- Stopping a session no longer fails with "Timed out cancelling app-server background task(s)" once the session has closed
- Older session history still loads when the latest window holds only hidden entries, and `/rewind` pages back through it instead of reporting no user message.
- Redact `gen_ai.system_instructions` on exported OpenTelemetry spans when `otel_redaction` is set to `strict`.
- `vibe-acp` release binaries for Intel Macs are published again
- `/clear` and rewind no longer keep a question or approval from the session they leave
- Resuming a session whose turn is still running no longer misses the messages, turn end or rename that arrive while Vibe starts
- Slash commands typed while Vibe is busy or starting all wait and run in order, instead of the last one replacing the others
- Tab no longer runs a waiting `/clear` that would drop the prompts queued behind the turn
- `/compact`, `/clear` and `/retry` no longer leave Vibe stuck busy, or replace a session you switched to meanwhile, when their answer arrives late
- Queued prompts the server removed, or that ran during a reconnect, no longer stay shown as queued or keep the loader spinning
- The loader no longer flickers idle between a finished turn and the queued prompt that starts next
- Escape before a prompt starts now interrupts its turn even when the turn starts more than 30 seconds later
- Editing a queued prompt now holds it in the queue until you save or discard the edit, instead of asking to resend it as a new prompt
- `vibe-acp` now starts stdio MCP servers from the editor in the session's working directory
- `vibe-acp` no longer breaks session updates when a tool call has an invalid file path
- Agents can start the built-in read-only `explore` subagent again: it can read files and load skills, but not write, edit or run commands.
- GPT-6.3 Astra and GPT-6.2 Sol now get their 1,050,000-token context window, image input and thinking levels by default, and thinking `off` lowers their reasoning.
- Automatically fall back to OIDC device-code sign-in when the local browser callback port cannot be bound
- A session started in, or moved with `/cd` to, a linked git worktree no longer lists a merged or closed pull request of a reused branch name
- A pull request a subagent opens right after it starts now shows in the session's PR list
- The `vibe --resume` command printed on exit and after `/clear` now names the full session ID, so it no longer fails as ambiguous after a rewind or fork.
- Reset stale organization attributes and re-evaluate experiments after switching authentication or tenant mid-session.
- Incomplete Windows OIDC sign-out no longer resurrects or silently deletes unrevoked legacy Credential Manager sessions
- Inline code, italics and links in table headers keep their own colors and styles
- **Tab** running a slash command that waits behind a started turn no longer drops a queued `/compact`
- A slash command waiting behind a queued `/compact` no longer shows a second `» Waiting` header
- `vibe --worktree` no longer fails with "ambiguous object name" when the repository has a local branch or tag named like a remote branch, such as `origin/main`.
- On macOS, Vibe no longer asks for Keychain access to an API key an older version saved just to check that the key exists. That check showed an unexplained dialog at startup, and again after you denied it.
- On the experimental target runtime, `enter_worktree` now moves a session that was saved without its working folder
- An MCP stdio server whose command is a relative path (such as `./mcp.sh`) now lists and runs the file in each project's folder instead of another project's cached tools, and reports a missing file as not found in its working folder.
- Automatically fall back to a `0600` token file under `$VIBE_HOME` when macOS Keychain is unavailable over SSH during OIDC sign-in
- A pull request a background command opens or checks out by URL (`gh pr create` or `gh pr checkout <url>` started in the background) now shows in the session's PR list
- Allowlisting a command wrapper such as `env` or `timeout` no longer skips the option checks and denylist for the command it runs, such as `find -delete`
- The install script works again with uv older than 0.9.8, using Python 3.13 there
- Models on Vertex AI no longer fail with a missing `thought_signature` on the step after a tool call
- A subagent's `start_session` call is refused instead of starting a session nested under it

## [3.2.4] - 2026-12-15

### Added

- Load read-only MDM-deployed managed configuration (`managed_config.toml`) and managed hooks (`hooks.toml` and `hooks.d/*.toml`) from the platform managed directory
- `/model` lists the models your plan does not include under "Upgrade to use", with a link to the Vibe Pro plans page
- OIDC sign-in and soft migration now let multi-organization users choose their organization and workspace (auto-matching the existing API key's workspace during migration when possible).
- The agent can add a GitHub pull request to the session's PR list, or remove one, when you ask it to follow, review or stop following it, or after it opens one Vibe cannot detect (a script, a skill, `gh api`, the browser). Adding one turns on no automation.
- A session started in, or moved with `/cd` to, a linked git worktree lists the pull request of the worktree's branch, unless it comes from a fork.
- `u` on the Sessions page marks the highlighted session unread, or read again
- Split a large user config into `~/.vibe/config.d/*.toml` files, merged below `~/.vibe/config.toml`.
- Vim Normal mode `r<char>` command to replace the character under the cursor

### Changed

- Environment variables without the `VIBE_` prefix, such as `ENABLE` or `TITLE`, no longer change the experiment, utility model, session logging or project context settings.
- Self-hosted deployments, and API keys that were rejected, no longer get the "Upgrade to Vibe Pro" offer
- A model set to `temperature = 0` with a `top_p` below 1 now gets the API's error instead of having its `top_p` replaced by 1
- CLI tips are muted, appear less often, and disappear when the agent finishes its reply.
- Any text on screen can be selected with a drag, including buttons, links, the input box's model and mode, and the footer's path
- While a selection covers a link, a fold or a button, it shows the default pointer and the next click on it only clears the selection
- A pull request removed from the session leaves the PR chip and `/pr` list at once.
- Only the main session can remove a pull request: a subagent can add one, not remove one.
- The `AGENTS.md` files that reading one file brings in now share 1 MiB, outermost first. A file past that is cut, or left out, with a note telling the model where to read the rest, and comes again with the next read below it.
- In a sandbox, an `AGENTS.md` that is a symbolic link is now read when the file it points to is in the same open folder, and only the 32 folders nearest the file that was read are looked in.
- In a sandbox, finding the `AGENTS.md` files below the open folder now needs `sh`, `base64` and `head` there, and a session stops looking for them after three failed lookups, which it logs.
- `/config` now describes the popular settings, `providers` and `models` when you open one.
- Scrolling back through a long session reads one page of older history at a time (about 256 KiB), so it no longer loads the whole history above the page.
- When the model server states how many images a request may hold, a session now uses that limit, also after you resume it.
- Sessions that message or start each other more than 32 times without you writing no longer stop: past that, each send or start waits until 30 seconds after the message that started the turn arrived, so a slow chain of work carries on.
- Messaging an idle session with `send_to_session` no longer blocks for the full reopen: after 10 seconds it reports delivery in progress, and resending the same text waits instead of sending it twice.
- Cancel pending Vim Normal-mode operators (`d`, `c`, `g`) on any non-motion key without forwarding composer shortcuts
- With `VIBE_CLI_OIDC_ENABLED=1` on Windows, sign-in tokens are stored encrypted, with only their key in Windows Credential Manager
- On Windows, sign out before going back to an older version

### Fixed

- `list_sessions` finds a session started in a new worktree while the worktree is still being set up, instead of answering `not_found`.
- Loading the configuration on Windows no longer fails with a `KeyError` when a git command runs at the same time.
- On macOS and Linux, a turn whose model request fails while the computer sleeps keeps retrying and carries on after it wakes, instead of ending with a provider error
- Git operations no longer fail with "not found" after Homebrew or Nix upgrades Git while Vibe is running.
- Archiving, restoring, and renaming older sessions no longer fails with session not found
- Retry transient HTTP 5xx responses during MCP session setup and tool listing without crashing the transport
- Files the agent creates get the usual permissions from your umask instead of being readable only by you.
- Approving a tool call permanently no longer leaves the turn stuck when the config is invalid. The approval then holds for the session only
- The app server uses about a third of the memory for a session's replayable events and frees a closed session's memory shortly after it closes.
- On Windows, commands run in Git Bash when the WSL `bash.exe` comes first on `PATH`, instead of failing with "no Git Bash shell found"
- Smart approve no longer asks every time you run or print a file in the session's scratchpad
- Smart approve no longer asks before the agent reads back one of the session's saved tool outputs with a single read-only shell command or a file read
- A built-in prompt missing from the installation now reports that Vibe should be restarted or reinstalled, instead of an invalid prompt id error
- A failed update now shows the package manager's actual error instead of a download progress line
- When a failed update leaves Vibe uninstalled, Vibe says so and prints the command to reinstall it
- A locked keychain no longer freezes every terminal connected to the shared app server while it reads your Mistral sign-in or decides how the CLI signs in: only the action that needs it waits
- A terminal started in a folder the shared app server cannot resolve, such as a symlink loop, can now connect, and resolving a terminal's folder no longer stalls the other terminals.
- A stdio MCP server `command` can now start with an unquoted absolute path containing spaces, optionally followed by arguments
- Approval prompts for a chained shell command no longer repeat "this exact command" in the session option
- Your Mistral plugin library is no longer deleted from this machine when the keychain is slow, locked or fails to answer: only a keychain that answers that nobody is signed in counts as a sign-out
- `~/.vibe/logs/vibe.log` now rotates to `vibe.log.1` at its size limit instead of growing without bound. On Windows it rotates once no other Vibe process holds it open
- `/whoami` now displays the active OIDC organization and workspace (or hides them, along with the connectors link, when they cannot be verified) instead of falling back to a different browser session organization
- Keep using the existing API key when Mistral account sign-in migration resolves a different organization
- Repeated scheduled-loop warnings from subagents whose session history cannot be replayed.
- On the host, an `AGENTS.md` that links to a pipe, a device or a huge file no longer hangs the read or is read whole: only the first 1 MiB of a regular file is read.
- A session's worktree is now cleaned up on a shallow clone when a commit in it has no parent stored locally, with the session's work saved first
- In a repository you trust, a session's worktree is now cleaned up when the commit it started from is missing locally, with its whole checkout saved first
- Pull request lookups pass the branch, number or URL after `--` to `gh pr view` and `glab mr view`, so a branch named like a flag is read as a branch.
- With the experimental target runtime, answering an approval as soon as a resumed session asks it again no longer fails.
- Scrolling back in the terminal UI keeps loading older messages past a page of messages it already shows, and reads the session again when its history changed under the paging cursor.
- With a model that can't take images, the notice "This model can't take images, so it gets [Image] in place of each one." now also appears for an embedded image whose media type is in upper case, and for one queued while you switch models
- A message sent to another session is no longer refused because a worktree that session left is being removed
- A message to a session that cannot be opened is kept and queued when the session next opens, instead of being refused
- Switching to a model on another provider during a turn no longer fails the running turn with an authentication error
- The Nix package no longer keeps about 530 MiB of vendored Rust crate sources in its runtime closure
- A refused plugin pin now leaves a warning in the log.

### Removed

- The `enable_auto_update` setting, which had no effect: Vibe asks at launch before installing a newer version
- The footer's copy icon after a shortened path: a click on the path still copies all of it

## [3.2.3] - 2026-12-10

### Added

- When background processes are running, "Summarize from here" and "Summarize up to here" in the rewind panel offer to stop them first, as a rewind does
- A `pre_agent` hook that blocks a message can also hide it with `hook_specific_output.hide_message`: nothing shows on the CLI's screen, and the message stays out of the public conversation history and the session preview (on the target runtime, it still acts as a plain deny)
- `vibe --session-id UUID` starts a new session under an ID you pick, so a launcher can resume it later with `--resume UUID`
- Provider configurations can read custom HTTP headers from environment variables via `env_http_headers`
- Support Mistral OIDC sign-in when using the EU and US regional API endpoints (`api.eu.mistral.ai`, `api.us.mistral.ai`)
- Math in answers (`$…$`, `$$…$$`, `\(…\)`, `\[…\]`) now shows as readable Unicode text instead of raw LaTeX
- Log the active session runtime type at debug level when attaching a session adapter
- Click a sent prompt's `[Pasted N characters]` placeholder to show that paste in full, and click it again to collapse it; in `Ctrl+X` navigation mode, `Space`/`Enter` on the prompt show or collapse all its pastes
- Conversation search via `Ctrl+/`, `/find [query]`, `Ctrl+X` then `/`, or the `⌕ search` chip on the status rail, with match previews, transcript highlighting, and automatic unfolding of collapsed turns and tool outputs
- Added a hardened local `web_fetch` tool with SSRF protection, DNS pinning, origin-scoped approvals, and configurable source selection (`tools.web_fetch.source`).
- Native `web_search` tool backed by the Mistral Conversations API, returning synthesized answers with citations.

### Changed

- The update dialog shows what the package manager is doing
- Spawning an unknown subagent now suggests the closest name and lists the available ones
- In your home folder and its standard user folders such as Documents and Downloads, and in system folders such as `/` and `/usr/`, `@` only lists paths you type starting with `./`, `../`, `~/` or `/`
- Show device-code sign-in copy in onboarding when OIDC runs the device flow over SSH or headless Linux
- Guide CLI OIDC users to `vibe --setup` or `MISTRAL_API_KEY` when targeting an unsupported API host
- Default the prompt box and status row above it to one line each, expanding automatically as input wraps or notices appear
- Explicit Mistral account (OIDC) sign-in now takes precedence over an exported shell `MISTRAL_API_KEY` in interactive CLI and `vibe-acp` sessions while leaving your shell configuration untouched.
- CI runs, `vibe -p`, and `VIBE_AUTH_MECHANISM=api_key` continue to honor `MISTRAL_API_KEY`, and `/logout` or switching back to an API key restores it immediately.
- Soft OIDC sign-in migration now includes eligible users whose API key is exported in the shell, switching Vibe to OIDC without modifying shell rc files.
- In `!` shell mode, the `@` popup offers only files, accepting one inserts its path without `@`, quoted for the shell when needed, and Enter runs the command as typed unless the arrows picked an entry or the typed path names the highlighted one
- Temporarily default Mistral sign-in on Windows to the API-key browser flow (set `VIBE_CLI_OIDC_ENABLED=1` to opt into OIDC)
- `/clear` starts the new conversation instantly instead of waiting for the old session to close
- `Ctrl+X` navigation mode starts on the newest message on screen instead of scrolling to the bottom of the conversation
- Copying a selection no longer animates on the ANSI themes when the terminal does not report its palette
- Scrollbar thumbs are a neutral gray in every theme, easier to spot while scrolling
- With the experimental target runtime, resuming a long session takes far less memory: only its newest history stays loaded, and older history is read from disk when a page needs it. This needs a Harness release that has it; with an earlier one, a session resumes as before.
- Opening or reading a session with large messages or tool outputs loads about 256 KiB of its newest history (more when a single entry is larger); older entries load as you scroll back.
- Native `web_search` now runs with `permission = "always"` by default (set `[tools.web_search]` `permission = "ask"` to prompt before each search, or `permission = "never"` / `disabled_tools = ["web_search"]` to disable it).
- Legacy search tools from the built-in `web_search` connector are filtered out in favor of native `web_search` (while `open_url` remains available).

### Fixed

- With the experimental target runtime, Smart Approve no longer asks before running a shell command that redirects its output to /tmp or into the workspace
- With the experimental target runtime, a shell command that exits non-zero, such as a grep that finds nothing, shows as a command that did not succeed, as on the default runtime, instead of a failed tool call.
- `/mcp login` no longer fails on Windows when the server's OAuth tokens are too large for Windows Credential Manager
- Crash on Alpine and other musl-based Linux systems during the first turn when an MCP server exposes nested tool schemas.
- `/retry` after an interrupt runs again while prompts are queued, instead of failing with "turn/start failed"; the queued prompts are sent once the retry completes.
- The first file the agent reads in a folder with its own AGENTS.md now reaches the model along with those instructions, instead of being replaced by them
- The agent now sees your custom subagents and their descriptions, so it delegates to them without being asked (in new sessions)
- Show the Mistral sign-in expiry or rejection message instead of 'Invalid API key' when a mid-turn HTTP 401 cannot refresh the session
- Starting Vibe in your home folder no longer indexes and watches the whole folder for `@` completion, which grew memory while idle
- On Windows, the CLI now sends OSC 7501 program status reports, so terminals and tools that read them see when Vibe is working, waiting or idle
- A model whose context window is too small for Vibe's prompt and tools, or for an optional tool group the model calls directly, now fails with a configuration error naming the settings to change, instead of an internal error about tools or a session that opens without that group
- Reading a large tool output Vibe saved this session with `read_file`, `grep` or `jq` no longer asks for outside-workdir approval.
- A locked keychain no longer freezes every terminal connected to the shared app server while it looks up a provider API key: only the action that needs the key waits
- A click on an approval dialog or list option is no longer dropped when the pointer drifts a cell or two before release
- A `config.toml` saved by Windows tools with a byte-order mark or as UTF-16 now loads instead of failing at line 1
- `vibe --setup` no longer warns that your shell's API key overrides the saved one when both are the same key
- MCP servers now see Mistral Vibe and its version as the client, instead of a generic `mcp` client
- Point `vibe -p` to `vibe --setup` (or `MISTRAL_API_KEY`) when a Mistral OIDC sign-in has expired or is missing
- Signing out of a first-party Mistral API-key session in `vibe-acp` clears `auth_mechanism.json` and clears/revokes any stored OIDC session so signing back in uses OIDC when enabled, while leaving Mistral OIDC credentials untouched when signing out of non-Mistral providers
- Show a callback-port error (with a `VIBE_CLI_OIDC_FLOW=device` fallback hint when applicable) when browser sign-in cannot open or bind its local callback port
- Prevent pressing `Esc` during "Finishing setup..." in the sign-in wizard from leaving the setup screen out of sync, while keeping `Ctrl+C quit` visible in the footer
- Tab on a folder in `/cd` completion now keeps the list open on its subfolders, like `@` mentions
- Opening another session from the Sessions page no longer shows a question or approval left over from the previous session
- A message a hook blocks no longer reports the task as done to the terminal: no "new message" indicator in terminals and multiplexers that read Vibe's program status, no bell and no "Task Complete" title
- A message a hook blocks no longer marks its session as having unseen activity in the sessions list
- `vibe-acp` now tells editors to fix the Vibe folder's permissions when Windows denies access to it, and shows invalid config errors as configuration errors instead of a generic internal error
- Allow choosing "Use an API key" during CLI setup even when browser OIDC sign-in is enabled
- Browser sign-in works on Windows when the sign-in tokens are too large for Windows Credential Manager
- Queued prompts are now held on the server while you edit them, so they no longer get sent before you finish editing.
- A session stays usable after the model makes a tool call with invalid arguments, such as an `ask_user_question` call whose question has a single option: it reopens, takes messages and lists again, including sessions that could no longer be opened.
- Smart approve no longer asks for every shell command that names a projectless session's scratch folder
- Saved target-runtime sessions now include their saved model and last measured token and context usage in session listings. Unpinned sessions retain the default-model display.
- Tips no longer push the conversation up when it fills the screen

## [3.2.2] - 2026-12-08

### Added

- Highlight recommended options in `ask_user_question` via an optional `recommended` flag on choices
- Show optional per-question `context` below the prompt in `ask_user_question`.
- Added `/logout` slash command and `vibe logout` CLI subcommand to sign out of Mistral Vibe and clear stored credentials
- PageUp/PageDown page the conversation, and Ctrl+Home/End (or Home/End on an empty prompt) jump to its top or bottom
- `/compact` typed while the agent works is queued and runs when the turn ends, before the prompts typed after it
- "Summarize from here" and "Summarize up to here" in the rewind panel replace one side of a message with a summary, with optional instructions to guide it
- In tmux, a one-time startup warning shows the `~/.tmux.conf` line that makes links clickable
- The agent can compact the conversation's context when you ask it to, instead of telling you to run /compact
- `/plugins` lists installed plugins that are off: `e` turns one on, `d` turns a running one off
- A warning when your config still runs Mistral Medium 3.5 on a plan that no longer includes it
- New builds for x86_64 musl Linux, including Alpine Linux, and Windows ARM64 (aarch64)
- `vibe-acp` sign-in now works in remote, SSH, container and headless sessions through the OIDC device flow
- The terminal now follows the session folder (OSC 7): new tabs open where Vibe works after `/cd`, and go back to the launch folder when Vibe exits
- Tool entries show your approval decision and its note, live and after reopening a session
- In `Ctrl+X` navigation mode, Enter on an interrupted turn's marker resumes it, as `/retry` does
- Vim Normal mode now supports `s` and `S` to substitute a character or line

### Changed

- When an MCP tool or connector call fails before the tool runs, the agent is told so, and whether calling it again can help
- A session lists only the pull requests it or its subagents created, checked out or continued in a worktree, not ones opened by hand or by a script
- In a sandboxed `vibe -p` run, a skill whose `SKILL.md` is over 512 KiB (was 2 MiB) is not copied into the sandbox
- Mistral sign-in in the CLI and `vibe-acp` now uses OIDC by default instead of minting a long-lived API key (set `VIBE_CLI_OIDC_ENABLED=0` to revert to the legacy API-key sign-in flow).
- Smart approve always asks before a git command skips the repo's hooks (`--no-verify` on commit, push, merge, pull, am and rebase, or `-n` on `git commit` and `git am`), whatever the classifier says; the answer covers only that exact call.
- Manual compaction now appears in session history while the summary is being written.
- A change to your organization's managed configuration applies to an idle session as soon as Vibe downloads it, and the model list shows it without waiting for your next message
- A key in your shell now keeps priority over a key saved during setup
- After you sign in or out, commands, hooks and background processes in running sessions get the new key at once, unless your shell sets the variable
- A folder trusted or untrusted in another terminal, or by editing trusted_folders.toml, now applies to running sessions without a restart
- `/log-level` now says which level applies to this terminal only and which is saved for new terminals
- Confirm which credential was saved on `vibe --setup` exit and repeat the shell-override warning when a shell environment variable shadows it
- Name the active credential source in the Vibe Pro plan banner and note when a shell environment variable overrides a saved sign-in
- `Ctrl+X` navigation mode and the status rail's letters and chips now work while a question or tool approval waits; `Esc` or `Ctrl+C` comes back to it
- With `auth.scopes` set, add `offline_access` to it if your MCP server needs that scope to issue refresh tokens
- Tips start with a `?` marker, and tips shown during a long turn now sit under the reply and scroll with it, instead of squeezed against `Generating…`, and stay after the turn until you type
- Tips shown after a turn stay on the status row beside the rail chips
- Clicking the outline of an expanded tool group or `Worked for` section folds it, and the pointer turns into a hand over it
- Tips no longer suggest a command you ran in your last 100 prompts
- Tips always stay on one line: a tip too wide for its row ends with an ellipsis instead of wrapping
- Vibe uses less memory and fewer threads in interactive sessions
- In `/plugins`, a click highlights a plugin and a click on the highlighted one opens it
- Crash reports and experiments are off when Vibe is set up with a self-hosted console, even before the tenant's API address is known
- Saved sessions take less disk space: each finished tool call keeps its output once instead of twice.
- When the agent edits your Vibe config files, it backs them up, checks them for mistakes and tells you how the change applies
- Every clickable item now shows a hover background and the hand pointer, including `ask_user_question` options and tabs, `/skills` tabs, tool approval options and debug console lines
- Unfocused empty form fields and search rows now show the hover background and the hand, and text inputs show the text cursor
- The footer's `← sessions` hint is now a button that opens Sessions, and a click anywhere on the footer path copies it
- The Jump to bottom chip now shows the key that jumps there: End on an empty prompt, Ctrl+End over a draft
- `--approval-policy`, `--agent` naming a policy and `--auto-approve`/`--yolo` now apply when you resume or continue a session, instead of its saved policy; a session opened later from the sessions page keeps its saved policy
- `!` shell commands and the agent's bash commands no longer run with `CI=true`, so tools behave as in your own shell, such as `bk auth login` using the OS keychain; prefix a command with `CI=true` to get the CI behavior back
- A Bedrock provider reads `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` together from one place (the shell, `~/.vibe/.env` or the keyring), so a key pair split across those places no longer authenticates
- `/status` now says when a key set in your shell overrides a different key saved by setup
- `/status`, `/whoami` and the Vibe Pro offer name a key setup keeps in memory as such, not as a key from your shell

### Fixed

- An HTTP MCP tool that ran is no longer reported as failed, and run again, when its server then fails to list its tools
- A session's pull request list now shows the ones its subagents open, and no longer shows ones another session opened or checked out in the same folder
- Repositories that use SHA-256 object ids are no longer treated as having no commits
- With `experimental_target_runtime`, resumed sessions now use the current `max_context_length` and `auto_compact_threshold` settings.
- `/context` reads unmeasured instead of 0% after a compaction until the next response measures it
- The footer context gauge shows `–` instead of 0% after a compaction until the next response measures it
- Thinking from Mistral models on a provider with the generic backend and the chat completions API style is shown as thinking, not as raw `{'type': 'thinking', ...}` text in the reply
- While Vibe is starting, `/exit` quits at once, and another slash command waits under the queue header, which says it runs once Vibe has started and that Esc cancels it, instead of vanishing from the input
- A slash command that cannot run during a turn, such as `/config`, now waits for the turn and the queued prompts instead of being refused: the queue header names it, Esc cancels it and Tab interrupts the turn to run it now
- `/rewind` now lists where a goal was set, and rewinding to before a goal removes it instead of leaving it paused
- A rewind into a new session no longer shows Vibe's hidden goal messages as messages you sent
- `vibe-acp` now advertises session resume, so editors can reopen a session without replaying its history, and resume returns the session's modes and options
- A failed subagent now shows its error and how to resume it in its own view, not only in the main conversation
- `vibe --setup` now shows its completion confirmation on exit in terminals like iTerm2 and xterm.js
- With `collapse_turn_details`, a reply to your message stays shown when a subagent's result arrives afterwards and the session continues, instead of folding into the `Worked for` group
- `/compact` in ACP editors now shows the compaction summary instead of a fixed message
- `vibe-acp` answers a prompt sent while another is still running with a clear "already running" error instead of an internal error
- `vibe-acp`: a prompt sent while a scheduled loop or goal turn runs now waits for that turn to end, then runs, instead of failing
- The interrupt and narrator stop hints now show only keys that interrupt or stop: no Ctrl+C while the input holds text, and neither key while a tool approval or question is open
- Reopening a conversation the editor already has open no longer fails, and opening one held by another Vibe window now says so
- `vibe-acp` keeps sending session updates during slow or retried model calls, so editors no longer cancel the turn as stalled
- `/mcp login` requests the scopes set in an MCP server's `auth.scopes` instead of every scope the server advertises
- An OAuth MCP server without `scopes` no longer makes every later settings change fail; omitted scopes request the server's defaults
- An API key with a non-ASCII character is now reported as an invalid key instead of failing account and identity reads
- `vibe-acp` started outside an editor, with stdin or stdout redirected to a file, now exits with a clear error instead of crashing
- `vibe --help` now lists the approval policies under `--agent` and `--approval-policy`, and no longer mentions custom approval policies or an auto-approve agent
- The output of a `!` shell command shows right away instead of being folded like the agent's tool calls
- An agent file whose `instructions`, `description` or `display_name` is not a string now gives a config error naming the file instead of breaking session start
- Closing a session no longer fails when its saved journal file was removed from disk
- The `/sessions` preview of the current session names the model it runs, not the default model
- A session whose question to the user has no readable answer opens again, with the question shown as cancelled
- The welcome banner names a paid API key's plan Pay-as-you-go instead of the retired Scale plan
- Deleting a session open in another Vibe window now says so, instead of failing with an internal error
- Vibe over SSH or in multiplexers such as Herdr no longer lags when typing, scrolling or moving the mouse, or floods the terminal with repeated link data
- `/reload` shows a "Reloading…" spinner while it runs, instead of no feedback for several seconds
- `vibe --setup` and ACP sign-in now recover cleanly when an OIDC sign-in token was permanently revoked
- API-key setup now works with regional and private-cloud Mistral hosts such as `api.eu.mistral.ai` and `api.us.mistral.ai`
- OIDC sign-in now tolerates up to 5 minutes of system clock skew, and beyond that asks you to sync your clock
- The background task output view shows the whole command, wrapped above the output, when its title has to cut it
- `vibe-acp` now asks you to start a new session when its session has ended, instead of failing with an internal error, and cancelling such a session no longer errors
- In ACP editors, a prompt on a model that needs a plan upgrade now asks you to pick another model instead of failing with an internal error
- An allowlisted `tee` writing outside the working directory now asks for approval, or is refused under `outside_workdir = "deny"`
- Vibe no longer holds a large response in memory while it waits for the next message
- With `enable_system_trust_store = false`, the context window of a self-hosted model is read from the server's model catalogue again when chat requests to that server already work, instead of falling back to 262,144 tokens
- GLM 5.4 now gets its 1,048,576-token context window and thinking levels by default, and thinking `off` lowers its reasoning.
- A list item's later paragraphs now show on their own rows in source order, instead of joined to its first line
- Lists, code blocks and headings inside a quote keep its bar, and nested quotes show one bar per level
- Raw HTML blocks, such as a `<details>` summary, now show as written instead of disappearing
- Remote MCP tool results and tool lists over 1 MiB, such as a long file or an image, no longer fail to load
- Copying a selection again shows a smooth highlight on ANSI themes when the terminal reports its colors.
- Subagents that finish while their parent is mid-turn no longer lose their results when together they exceed what the parent takes at once: each result reaches the parent as it makes room, and the subagents stay usable
- With `experimental_target_runtime`, a session started by another session stays under its starter in session lists after it is closed, read, moved or resumed; sessions saved before this change keep no starter
- Copies from a terminal started from a tmux pane now reach that terminal's clipboard instead of the tmux client's
- In a very long conversation, the transcript no longer stops at an older message: new replies show at the bottom again and scrolling down reaches them
- A symlinked or non-regular `~/.vibe/.env`, such as a FIFO, is kept when Vibe saves or clears an API key or migrates to OIDC sign-in, instead of being replaced or blocking Vibe
- Requests to Mistral models at `temperature = 0` no longer fail with HTTP 400 because of `top_p`
- Enabling a tool in `/mcp` that your `enabled_tools` or `disabled_tools` setting hides now says which setting to change, instead of silently staying off
- A refused toggle in `/mcp` now shows the reason instead of only "toggle failed"
- A tool call to a tool Vibe does not have now shows as a failed tool call with its error, including in `vibe-acp` editors
- Opening a session no longer fails when the client offers tool groups Vibe does not support: they are skipped with a warning
- An MCP server is no longer suspended twice when an organization policy update arrives as a turn ends
- A blank entry in `enabled_tools`, such as `enabled_tools = [""]`, no longer turns off every tool
- Resuming a session after a restart shows the question it was waiting on again, instead of staying on "Waiting for user input"
- In `/config`, Enter on a setting your organization's admin config sets now opens it read-only, with its layers and a note that your administrator sets it, instead of doing nothing
- The code preview of a file link with a reversed range such as `#L50-L42` or `:50-42` now shows lines 42-50 instead of line 50 alone, and `#L42C3` links preview line 42
- A message another session sends to a session that is compacting its context or moving now waits for it to finish instead of being refused
- Vibe saves a local session's new project before showing the session under that project
- `Worked for` no longer counts the time spent waiting for your answer to a question or with the session stopped before a restart

### Removed

- Mistral Medium 3.5 is no longer a built-in model: without the model catalog, a pin on `mistral-medium-3.5` now runs Mistral Large 4 with a notice; Team and Enterprise plans can keep it by defining it under `[[models]]`

## [3.2.1] - 2026-12-03

### Added

- Built-in `herdr` plugin, off by default: once turned on with `enabled_plugins = ["herdr"]`, herdr shows whether Vibe is working, waiting for you or idle, and resumes the session after a restart
- Unanswered tool approval prompts now time out automatically in Smart Approve mode (default 5 minutes, configurable via `approval_timeout_seconds` / `VIBE_APPROVAL_TIMEOUT_SECONDS`, `0` to disable), auto-denying immediately after 3 consecutive unanswered prompts until you respond or send a message
- File-backed token store for OIDC and MCP OAuth when no OS keyring backend is available, with `VIBE_TOKEN_STORE` to force keyring, file, or memory storage
- `vibe-acp` supports the standard ACP `session/delete`, so editors can delete sessions
- `vibe-acp` supports the standard ACP `logout` method, so editors can sign out of Vibe
- Occasional tips for Vibe CLI shortcuts and commands while waiting on a long turn or after a reply (`enable_user_hints = false` disables them live in `/config`)
- Edit a scheduled loop's prompt or recurrence by ID with the cron tool.
- A cron tool edit names the loop as the agent last listed it, so it never overwrites a loop changed since.
- In `Ctrl+X` navigation mode, `e`, `i` and `a` open the model, thinking and mode pickers, `x` opens `/context` and `w` copies the working directory.
- Closing a window or picker opened with a navigation-mode letter returns the cursor to the message, chip or target it was on.
- The `/sessions` preview lists the highlighted session's short ID, as `vibe --resume` takes it
- The `/sessions` page title, filters and preview facts can be selected and copied with the mouse
- `/effort` as an alias of `/thinking`: it opens the thinking-level picker, and `/effort <level>` saves a level directly
- `/model` lists models whose provider API key is missing under `Add an API key to use`; picking one asks for the key and saves it, so the model works without a restart

### Changed

- Smart approve: "Allow for this session" on a gh command that only reads from GitHub (gh pr view, checks, list or diff, gh run view or list, gh issue view or list, gh api GET or a graphql query) covers that command's later reads, so a babysit loop no longer asks every tick; a write such as gh pr merge, gh api -X DELETE or a graphql mutation still asks, and approving one for the session covers only that exact command
- Smart approve: "Allow for this session" now covers the class of call the prompt names: reading files under the same folder outside the workspace (including tool folders such as ~/.vibe, but never a credential folder such as ~/.ssh), or commands starting with a read-only command such as grep
- Smart approve: commands that run code or write files are remembered exactly as approved, and "Always allow" never widens a smart approve answer
- Smart approve now always asks before a risky git push, even when your allowlist allows git push: force-pushes, deleting or pruning remote branches, pushing every branch, and pushes to main, master or release/*. A command that is not itself a git push but mentions one, such as bash -c, env, xargs or a git alias, is always asked about too. A --force-with-lease push to an unprotected branch can be approved for the session
- Smart approve still asks every time about writes to protected paths, shell writes outside the workspace and credential reads, even after a matching approval
- Reduced unnecessary Smart Approve prompts on explicitly requested workspace scripts and routine repo build/test/lint scripts (including in delegated sessions)
- `vibe-acp` now honors `$/cancel_request`: a cancelled prompt stops its turn
- `vibe-acp` now answers a refused API key or sign-in during a prompt with `auth_required` (`-32000`), and a sign-in that can't be checked right now with a retryable `-31009` error.
- A model whose `thinking_levels` differ from the default five (off, low, medium, high, max) and that sets no `thinking` key now starts on `high` when the list has it, else on the list's last entry as written, instead of its lowest level; a level you picked still wins
- `/model` and `/thinking` now open while a turn runs, saving picks to apply when the turn ends
- Up and Down keep the cursor's column when they move past shorter lines in the input
- The `/loop` form no longer saves over a loop changed elsewhere since you opened it, and asks you to reopen it.
- A loop now runs at least once a year: longer intervals are refused.
- Navigation mode's jump letters now stay shown for the whole mode instead of hiding after the first key.
- In a resumed session, `Up` on the oldest loaded item in navigation mode loads older history, as scrolling to the top does.
- `/reload-plugins` says "Plugins will reload once the session is idle." when the session cannot take the reload yet.
- Tab and Shift+Tab switch between the agent's questions, and a click on a question's tab opens it; the tabs now look like the `/skills` tabs
- Opening a session with many subagents no longer reads every subagent: they are listed from their saved summaries, and each is read when you open it
- Search fields now show the same neutral cursor as the prompt input instead of a colored block
- Long values in the `/sessions` preview, such as the first prompt or the folder, wrap instead of being cut
- `/reload` no longer fails when your organization's managed configuration can't be applied: it shows why, keeps the configuration already in place, and still reloads your config files and the model list
- `/reload` waits at most 5 seconds for the model list; a slower refresh applies from your next message
- Vibe's tmux integration, such as following the `mouse off` setting, now needs tmux 3.2 or later and no longer applies to a terminal started from a tmux pane
- `--agent lean` and `system_prompt_id = "lean"` now fail, since Lean is no longer built in
- A config with `default_agent = "lean"` now starts on the default agent with a warning
- Resuming a session that ran the Lean agent continues on the default agent, with a notice in the terminal UI

### Fixed

- Connectors are no longer marked as needing authorization when you sign in again or switch accounts while a connector call is running
- `vibe -p` no longer repeats the name of a failed app-server request in its errors and warnings
- ACP permission requests from sub-agents now name the tool and its input
- Vibe CLI now dismisses open tool approval prompts when they are resolved or expire on the server instead of leaving them open
- Smart approve now judges a call against what was asked, not against a runtime notification, a subagent message or a compaction summary that arrived after the request
- Smart approve now holds any shell command that could print a secret file's contents, and reports write-only commands as changing the file rather than printing it
- Smart approve no longer takes another session's message or a loop the agent scheduled as your request: a brief from the session that started this one counts as delegated, and never lets a high-risk call run without asking you; a loop the agent scheduled, a `/loop` you typed included, is judged against the request in force when it was scheduled
- Smart approve reads the request a call is judged against, and the answers you gave since, from what the session's conversation holds, including a message you sent while the agent was working: a loop the agent scheduled names the message that was the request then, and its fires keep the answers you gave under it, a later "don't do that" included
- Loops scheduled before this change name no request: when they fire, smart approve keeps judging calls against the request already in force. So does a loop whose request a rewind removed
- Messages from other sessions recorded before this change carry no sender role: after a reopen, smart approve takes them as another session's, not as the brief of the session that started this one
- A message sent while `/compact` runs is queued and sent once it finishes, instead of failing with "Context compaction is already running"
- Local subagent tool calls and compactions now retain their own session attribution in usage telemetry
- Browser sign-in opens the self-hosted console set in `console_base_url` instead of console.mistral.ai, and the setup sign-in screen preselects that console under Other
- `/resume` lists sessions made with `/branch`
- The Sessions page shows each session's own model and reasoning level instead of the default model
- Selecting transcript text while a reply streams no longer scrolls the text away from the pointer
- `/usage` in `vibe-acp` no longer tells Team plan members they need a Vibe plan, and asks to switch to a Mistral model when another model is active
- `vibe-acp`: closing a session mid-prompt now ends the prompt as cancelled instead of failing with an internal error
- The trust prompt keeps its question and options visible in short terminals
- After `/cd`, `@` file suggestions and `/cd -` now follow the new folder instead of staying in the one you left
- The ansi-light theme shows selected text in black, so it stays readable
- The copy animation is now clearly visible on the ANSI themes
- `/cd` before the first message no longer fails when connectors or hooks are configured
- The `/pr` list colors a PR by its state, like GitHub, and marks one needing action with a red ✗ and its reason (`open · ✗ CI failing`)
- Resuming a session whose worktree was cleaned up no longer fails with "missing but already registered worktree" in repositories using fsmonitor.
- The input cursor moves to the next row when a row is full, instead of sitting in the terminal's last column
- A space typed at the end of a full input row shows on the next row instead of seeming ignored
- A `skills.toml` edit made just as a session opens is no longer missed until `/reload`.
- Settings saved for a model hidden from your model list no longer trigger the "are ignored" warning at startup, and apply again if the model comes back
- In a resumed session, rewind (double `Esc`, or `Left` on the oldest loaded prompt) now loads older history and moves to the previous prompt instead of doing nothing.
- Vibe no longer tells the model that a plugin's tools have an interactive UI when that UI belongs to an MCP server the plugin's mcp.json does not declare.
- A plugin turned on or off while a session still has a background process running now applies to that session's turns once the process has ended, instead of its reload failing with an internal error.
- Dragging a scrollbar slowly skips fewer lines in terminals that report the mouse in pixels
- After steering, a folded tool block whose command is still running keeps its running indicator, and the loading line keeps saying `Running command` instead of `Generating`
- A folded tool block counts its running calls apart from finished ones, e.g. `Running 1 command, ran 2 commands`, instead of reading `Ran 3 commands`
- Inside tmux, Shift+Enter now inserts a new line once `extended-keys` is on, and a startup warning lists the `~/.tmux.conf` lines it still needs
- Inside tmux, notifications now fire when another window, pane or session is shown, and the `auto` theme follows the terminal's background
- Selecting a line that follows a line break in a list item no longer copies its indentation

### Removed

- The built-in Lean agent and its `/leanstall` and `/unleanstall` commands

## [3.2.0] - 2026-12-01

### Added

- Type `@` to mention a plugin that is on: the agent then prefers that plugin's skills and tools for the request
- Plugins can declare the files they open (`opens` in the ai.mistral.vibe extension); the CLI validates it instead of warning about an unknown field
- `/hooks` lists the hooks a session runs, grouped by the file that declares them (project, user or plugin), and adds, edits or deletes them without leaving Vibe
- `vibe --model ALIAS` and `--thinking LEVEL` now start an interactive session on that model and level, without changing your default
- When a subagent fails or is stopped, the conversation shows it with the reason; a failed subagent keeps its work, so you can ask the main agent to resume it.
- `vibe-acp` lists the thinking levels each model supports on the model picker options
- Mutual TLS (mTLS): `client_cert`, `client_key` and `client_key_passphrase` (or `VIBE_CLIENT_CERT`, `VIBE_CLIENT_KEY` and `VIBE_CLIENT_KEY_PASSPHRASE`) present a PEM client certificate to model providers, MCP servers and Mistral's HTTPS services that require one.
- `enable_builtin_models = false` hides Mistral Large 4 and Mistral Medium 3.5, for self-hosted deployments that do not serve them
- On Linux and BSD, web links opened from the terminal UI use the command in the `BROWSER` environment variable when set, so SSH and tmux sessions can forward them to your local machine
- Paste a clipboard image on Linux (with `wl-clipboard` or `xclip`), Windows and WSL, with `Ctrl+V`, `Alt+V` or `/paste-image`
- Image files copied in the file manager, and pasted image `file://` URLs, become `[Image #N]` placeholders
- Show a `← sessions` hint to the left of the working directory in the footer whenever the prompt is empty and `←` opens the Sessions page (including vim Normal mode).
- `/usage` command in ACP editors shows your Vibe plan usage and reset date
- `Ctrl+X` navigation mode now starts on the conversation: walk messages, tool calls and `Worked for` groups with the arrows, unfold and fold them with → and ←, Space or Enter, copy with `c` (or `m` for an answer's Markdown) and rewind a prompt with `r`
- `Ctrl+X` navigation mode: arrow keys reach the model, thinking level, mode, working directory and context gauge, as well as the status rail
- Mode picker, opened from navigation mode or a click on the mode, to switch the approval policy and save it as the default, or with `s` for this session only
- On Linux filesystems that support copy-on-write (Btrfs subvolume snapshots and XFS/Btrfs/bcachefs reflinks), new worktrees of a trusted repository are now cloned from a template checkout by default.
- `list_sessions` takes `started_by_me` to list only the sessions this session started, attached or detached, and marks each listed session it started, and the one that started it, with `relation`
- Support OSC 7577 Program Resume Protocol so compatible terminals can reopen Vibe sessions after terminal restarts
- A provider can set `credential_command` to read its API token from a command, which Vibe runs again when the provider refuses the token
- Press `Ctrl+F` in a status rail window (tasks, subagents, loops, PRs, goal, todo) to grow it to the terminal's height.
- `request_answer`: a session working on another session's task can ask it a question and end its turn; it is listed as waiting for an answer until the answer starts its next turn
- A finished tool group's header shows the time from its first call to its last result, such as `Ran 2 commands · 1m 12s`

### Changed

- A plugin is on or off as the highest config layer that lists it says (admin, `VIBE_*` environment, a trusted project's `.vibe/config.toml`, then yours): a project can now turn on a plugin you turned off. Within one layer `disabled_plugins` still wins
- A tool an MCP server marks as callable only by its app is no longer offered to the model or listed in /mcp
- A plugin's `${PLUGIN_DATA}` folder now belongs to the installed plugin, as the Agent Plugins spec asks: it is kept across sessions, restarts and plugin updates, and when the plugin is turned off, removed or you sign out, and sessions running at once share it. A local plugin gets one folder per install path under `~/.vibe/plugin-data`, and library plugins one per account under `~/.vibe/plugin-data/.library`. A session resumed after the update no longer finds what its plugins wrote in their per-session folder before it
- The built-in `vibe` skill now covers only what every Vibe app shares (config, sessions, agents, skills, hooks, MCP, plugins). The CLI's flags, slash commands, keybindings and terminal UI moved to a new built-in `vibe-cli:cli` skill, which only the CLI loads. Like `vibe`, it stays on: `disabled_plugins` does not turn it off.
- The built-in vibe plugin is described as "Skills and capabilities shipped with Vibe" in /plugins
- A plugin's MCP App is reported as not supported only when one of its tools shows a UI: a UI resource no tool uses no longer counts
- Subagents no longer get generated titles: a subagent shows its agent name, or its ID when its agent is unknown
- Subagents are now offered `ask_user_question` too, and get an error if they call it
- Subagents are now offered the goal and project tools, and get an error if they call one
- A question the client cannot show now fails the question's tool call instead of the whole turn
- A question still open when Vibe updates is asked again
- A tool call cut off by a restart now reaches the model as `interrupted` and is never run again
- On macOS and Windows, voice and read-aloud follow the default audio device when it changes, such as when headphones are plugged in
- Under smart approve, starting or messaging another session is judged by the classifier instead of always asking.
- Smart approve always asks before a command prints, or a file read returns, a whole shell startup file, git config, `~/.vibe/.env`, Vibe's logs or prompt history, or a file your `sensitive_patterns` cover (a project `.env` by default), and before it prints a git remote URL with credentials in it; filtered reads such as `grep -n PORT .env`, `git config --get user.email` or a file read of up to 50 lines still run on their own. `~/.git-credentials` and `~/.netrc` ask for any read of their contents. Templates such as `.env.example`, copying with `cp`, `--env-file` and `source` (without tracing) do not ask on that account
- `jq` runs without approval by default, like `cat` and `grep`; `sed` asks before editing a file in place or running a script that writes or runs commands, even when allowlisted; an approved `rg` command no longer covers `rg --pre`; an allowed `sed`, `rg` or `tree` still asks before reading sensitive files or outside the working directory, like `cat`
- Answered questions show one row per answer and sit outside `Worked for` groups, like your own messages; click to fold them to a short summary
- A model list that arrives after the session started (network back, or turned on by your organization) no longer delays your first message; its models show in `/model` once it arrives
- Goal tool calls that set or end the goal are no longer shown, since the goal notice already reports them; a refused one still shows
- Subagents no longer ask you questions directly: they ask the agent that started them, which answers or asks you itself
- Vibe starts faster, especially with many stored sessions, and the first session list no longer waits on resuming turns left running at the last exit
- Shell commands and the project list no longer stall the app server while many sessions run.
- The app server spends less CPU on garbage collection and pauses less when many sessions run at once.
- An idle app server holding many sessions now uses almost no CPU: checking which turns are still running no longer reads every open session
- Stop spawning or keeping idle background housekeeping processes open for every session
- Avoid starting pull-request cache watcher threads in sessions with no tracked pull requests
- New sessions start faster and their first message reaches the model sooner
- Plugins whose `connectors.json` gives a connector's `server` URL now load; connectors still resolve by `id`.
- Status rail windows grow up to a third of the screen.
- Resuming a long session reads only its recent history and the model's context, so it opens faster however old the session is
- Rewinding while background processes run now offers to stop them and rewind, instead of refusing
- Busy sessions write much less to disk, and the session list no longer re-reads whole histories, so opening and listing sessions stay fast while others run
- Opening a session no longer waits on `git status`. With automatic worktrees on, the agent runs `git status` before its first edit and keeps editing the checkout in place when the request is about its work in progress
- Answers default to concise prose and use trees, tables or flows only when they make the answer easier to read
- The prompt pinned at the top of the transcript now takes a single row, cut with `…`

### Fixed

- A worktree kept because its repository's Git filters or submodules are untrusted is no longer retried and logged again on every new session; the warning now says which repository to trust so Vibe can clean it up
- Deleting a session now also removes its plugin data and its subagents' plugin data, and no longer leaves its folder behind.
- Resuming a session that used tools shows all of its recent history again, not fewer entries
- A session's saved settings (pin, archive, title) are no longer lost when its metadata file is damaged or was written by a newer Vibe; a damaged file is kept aside as meta.json.unreadable-<time>
- GLM 5.3 Flash and DeepSeek V4.1 Flash get their 1,048,576-token context window, image input and thinking levels, and thinking `off` now lowers their reasoning instead of being ignored
- A transient Mistral API error in the middle of a response is now retried instead of failing the turn with a validation error
- A session's reply to the session that started it no longer says the user stopped its turn when the turn was stopped for another reason
- A local session's failed or stopped turn now reaches its Vibebot thread as failed or cancelled, not as completed
- ACP editors no longer show a failed tool's error twice when reopening a session
- ACP editors no longer show your prompt twice
- Editors connected through ACP now show hook output, live and when loading a session
- Voice dictation and read-aloud work again on Linux with the standard install, with no audio development packages to install
- When account services cannot be reached, as in air-gapped and self-hosted installs, Vibe's startup waits 5 seconds for them instead of 10
- `/mcp login` now works with MCP servers that only require authentication after the initial handshake
- "Always allow" for a shell command now saves only that command, as `allowlist_extra`, instead of copying the whole default allowlist into `config.toml`. A shell allowlist in your user config that holds the whole default is turned back into your additions, so you get later changes to the defaults.
- A command reading a glob such as `cat **/*.txt` no longer stalls the approval check on a large tree; past a walk limit it asks for the exact command.
- Smart approve no longer asks before shell commands that only read your shell startup files, `.vibe` config or git hooks: a line made only of reading commands (`cat`, `grep`, `head`, `sed -n`, `jq`, `ls`, `find`, `sort`, `git log` and the like, with no redirect but to `/dev/null`) or a `python3 -` script that only reads; any other command that mentions those paths still asks, as do writes to `~/.gitconfig`, `~/.ssh/config`, `.envrc` and `.husky/`, and setting `core.hooksPath`
- Keys typed before the `--resume` session picker opens no longer send a message to a new session
- Hook messages shown before a turn now sit under the prompt they ran on, and long ones wrap under their own text
- Adding a block such as `[[models]]` to a `config.toml` that Vibe saved no longer makes the file fail to load, or makes Vibe ignore the thinking levels it saved there. A file that already shows `models.<name>.models is not a Vibe setting` still needs that nested `models = [...]` removed by hand.
- Models your organization allows but you have not configured no longer show a warning at startup
- Goal notices now wrap to show the whole objective, and stay visible outside "Worked for" groups
- Starting on a model from your organization's managed config without its API key keeps the managed config and names the variable to set, instead of dropping the whole config
- Rewinding to an earlier message no longer stalls on long sessions
- Held prompts you send while `/retry` runs are no longer held again when the retry fails; interrupting the retry still holds them
- Requests no longer fail with "maximum recursion depth exceeded" when `pip-system-certs` is installed alongside Vibe
- Each subagent view now shows that subagent's own final answer instead of the answer of the subagent viewed first.
- On Linux, a corporate intermediate CA in `SSL_CERT_FILE` or `SSL_CERT_DIR` is trusted again with the system trust store, on by default since 3.1.4
- Parallel Vibe sessions no longer log each other out of OAuth MCP servers that rotate refresh tokens, such as Buildkite
- A subagent's question now closes when the subagent stops, instead of staying open and failing every answer with `callback_closed`
- `vibe-acp` now advertises HTTP MCP server support, so ACP clients can pass their MCP servers to sessions
- Text in the `vibe --setup` onboarding UI is now selectable and copyable without structural border characters, with a clipboard copy notice.
- Vibe skills now appear in the `$` menu of ACP editors that have one, and run when picked
- Standalone `vibe-acp` builds can start terminal commands on macOS and Linux
- `vibe-acp` reports running out of Vibe allowance as a rate-limit error with the reset date, instead of an internal error
- `vibe-acp` reports rate limits without provider details as a rate-limit error, instead of an internal error
- `vibe-acp` context-too-long errors suggest `/compact` or a new session instead of `/rewind`, which editors lack
- `vibe-acp` prompt responses now report the tokens used by that turn instead of the session total
- ACP editors such as Zed now show the thinking level selector, which uses the standard `thought_level` category
- Quitting over SSH no longer leaves mouse codes like `^[[<35;…M` typed into the shell
- Everything in the conversation, prompts and tool output included, now ends one column before the scrollbar instead of running into it, and no longer shifts when the scrollbar appears
- Large images no longer break a session: files over about 7.5 MiB are refused with a clear message when read, attached or pasted, others are scaled down to what the model accepts, and stuck sessions work again
- A slash or shell command refused during a running turn now leaves the input, cursor and completion list as typed
- Mistral Large 4 no longer appears twice in the model picker, once as `mistral-large-4-0-3`, when a config file still uses that old name: Vibe renames it to `mistral-large-4-0` and keeps its settings, such as the thinking level
- A session's own message to the session that started it, such as a loop reporting CI, no longer gets that session's next reply, written for its user, sent back to it
- Opening a session the app server keeps running on its own, such as a turn it resumed after a restart, now marks it as read instead of failing with "Another process has the session open"
- A session's first message no longer waits for a failing MCP server, and waits at most a few seconds for MCP servers or connectors with nothing cached; tools that load later join at the next message
- Session folders left by a session that ended before its first save no longer fill the log with warnings on every session list, and are removed after an hour
- Signing in to another account no longer applies its organization's admin settings to the sessions of the account you left
- Images pasted in a session that was mid-turn when the app quit are no longer refused with 'Image file is outside the workspace or session attachments'
- A turn the app carries on by itself after a restart now runs with the project settings, trust and folders the session was opened with
- When a provider refuses images for a model configured to accept them, the error now says how to fix it instead of showing the provider's raw error
- An app server client that cannot show the agent's question, or that answers it with a malformed answer, keeps its connection and its session: the question is declined, or the bad answer refused so the question can be answered again
- A session left mid-turn by an update now resumes and takes messages again; the new build's tools reach it once that turn ends
- A session left mid-turn shows one "Resumed after a restart" entry per turn, however many times its reopening is retried
- `/rewind`: confirming twice before the rewind answers no longer sends a second rewind and shows an error after it succeeded
- A session the app runs with no window open, such as one carried on after a restart or kept open for its loops, can now list, read, message and manage other sessions
- A message to a large session that is not open is now delivered once it opens, instead of being dropped after 20 seconds
- A message to another session sent again after it was not confirmed in time is no longer delivered twice
- A session's id from before a /clear now reaches the conversation the clear started, whether or not that session is open
- A session that reports back to the session that gave it work with `send_to_session` no longer sends the same report twice, nor makes the other session reply back to it: while a turn owes a session its final message, `send_to_session` to that session is refused
- A tool group header no longer flickers between running and settled wording while calls stream in: only its count changes
- Up on the first row of the subagent list wraps to the last subagent instead of closing the list
- An agent waiting on a subagent when the app restarts now keeps waiting and reads its answer, instead of moving on without it
- A session or subagent open in a client when the app server restarts now shows its new events, instead of staying on its last state

## [3.1.5] - 2026-11-24

### Added

- Experimental: with `experimental_enable_remote_plugins`, the plugins that are on in your Mistral plugin library are downloaded to `~/.vibe/remote-plugins` and load in sessions. A synced plugin is read-only: a copy changed on disk is downloaded again. A local plugin named like one in your library is not loaded and is reported until you rename it
- Sessions page: press ← on an empty prompt (or `/sessions`) to browse every folder's sessions with a conversation preview, search, sorting, archived sessions, rename and archive; it reopens where you left it
- `/cd [path]` moves the current session to another folder and keeps the conversation, asking to trust the folder first when needed
- `tool_result_images` provider setting: set it to `true` for a Chat Completions endpoint that takes images in tool results, so its models see the images tools return, such as `read_file` on a PNG or MCP screenshots (default `false`)
- `@` completion lists paths outside the project, such as `@~/`, `@../` or `@/`, one directory at a time
- The `/loop` manager edits the highlighted loop with `Enter` or `e`: change its title, schedule or instructions without deleting and recreating it
- The `/loop` manager runs the highlighted loop now with `r`, keeping its schedule
- Press `Enter` on a background task to see its live output, and `/` to search it.
- Show when a GitHub pull request is queued to merge in the PR window.
- The loading line once again sometimes replaces `Generating` or `Thinking` with a playful label, such as "Eating a chocolatine", with extra ones on Halloween and in December

### Changed

- A plugin's Views, the MCP Apps of its own MCP servers and its volumes are not supported yet: the model is now told so for each, so it does not call a `render_*` tool that does not exist
- `/resume` and `vibe --resume` open the Sessions page, which lists sessions from every folder instead of only the current one
- A goal that cannot go on (its model needs a plan upgrade, its next turn fails to start, or the session is archived) is now marked blocked, with the reason, instead of waiting active
- Tab on a folder in the `@` popup opens it and keeps the popup open, with the folder itself listed first so Enter keeps it
- `@` completion quotes paths that contain spaces
- The next scheduled loop now shows as a chip on the status rail instead of a line above the input box; click it, or press Ctrl+X then `o`, to open `/loop`
- The model picker now lists the models Mistral offers for your plan, downloaded from Mistral, for everyone with a Mistral API key or sign-in. Set `enable_model_catalog = false` to keep only the models built into Vibe
- `experimental_enable_model_catalog` is renamed `enable_model_catalog`. If you had set it to `false`, Vibe updates your config file and the setting stays `false`
- `VIBE_EXPERIMENTAL_ENABLE_MODEL_CATALOG` is no longer read; use `VIBE_ENABLE_MODEL_CATALOG` instead
- The status rail's `Ctrl+X to navigate` hint hides for 7 days once you use the rail, by `Ctrl+X` or a chip click
- Subagents and PRs stay on the status rail when the row is narrow; other items drop first.
- While the agent waits for background work, the empty prompt reads "Send a message to steer"; on a narrow row the waiting line shortens before any rail chip shrinks.
- A session is no longer limited to 128 subagents over its lifetime
- `agents.list` shows only live subagents; reusing a closed subagent's name now says it belongs to a closed subagent
- The held queue's header lists its shortcuts, including Ctrl+C to cancel the last queued message, and the interrupt row suggests `/retry` while it can still resume
- A message steered into a running turn now shows as `↳` inside the turn, without a separator
- With `collapse_turn_details`, a steer splits the turn's `Worked for` group into one group before it and one after it
- Scrolled past a steer, the pinned prompt shrinks to one row with the latest steer on a second row, which a click jumps to

### Fixed

- After a failed experiment or model list fetch, new sessions wait for the retry again instead of skipping it until restart
- A model list your organization turns on mid-session is available from the next turn and after `/reload`
- After a plan upgrade, opening `/model` now shows the newly included models without `/reload` or a restart
- Models served through a LiteLLM gateway now keep their signed reasoning from earlier turns
- `/reload` now picks up subagent profiles added or edited since the session started, so they can be launched without restarting Vibe.
- A loop scheduled before the first prompt of a `vibe --worktree` session no longer loses the session or the loop on close, and `vibe --resume` reopens both
- A `[tools.<name>]` `permission` other than `always`, `never` or `ask` is now reported as a configuration error naming the tool, instead of failing startup with "Invalid request parameters"
- Vibe no longer fails to start when the selected model's provider is not configured: it starts on the default model and names the missing provider
- Picking a model from your organization's admin configuration, or changing its thinking level, no longer copies the whole model into your `config.toml`
- The install script no longer fails when `vibe` was installed with Homebrew, pip or pipx, and upgrades Homebrew installs with `brew upgrade`
- A model answer that breaks off mid-stream with a transient server, overload, rate-limit or timeout error is now retried instead of failing the turn
- Opening or resuming a session in a Vibe-managed worktree no longer waits while other old worktrees are being cleaned up; resuming a worktree waits only while that worktree itself is being removed
- Tool output no longer shows stray escape-code text such as `(B` from `tput sgr0`, `7`/`8` from cursor saves, or inline image data
- Background tasks and loops no longer vanish from the screen after a compaction or `/clear`
- `/retry` and other slash commands now run while queued prompts are held after an interrupt or a failure; the held prompts are sent once the retry completes
- Long sessions no longer get slower with each streamed update and each new turn

## [3.1.4] - 2026-11-20

### Added

- `/mcp <source>` has a search field that filters its tools by name and description
- `/thinking <level>` sets the thinking level directly, without opening the picker
- Each rail item opens a window in place of the input box: subagents, background tasks (`s` stops one), pull requests, the goal and its actions, and the todo list
- `collapse_turn_details = true` collapses a settled turn's intermediate messages, reasoning and tool calls into a `Worked for` group above its final answer; a click or Ctrl+O expands it
- `keep_awake` setting that keeps the machine from idle-sleeping while a turn runs or waits for your answer
- Links in `/release-notes` open on click
- Emacs `Ctrl+P` / `Ctrl+N` move to the previous / next line of the prompt (recalling history at its edges) and `Ctrl+B` / `Ctrl+F` move the caret by one character
- Hovering a link to a local file previews its code in a popup
- Clicking a `zed://` editor link opens it in Zed
- Copying a selection plays a short, subtle animation: a soft band sweeps across it
- `disable_selection_animation` turns the copy animation off
- `/skills` lists the skills that failed to load, with their file and the reason
- `/skills` shows each skill's file, opens a local skill in your editor with `e`, and deletes it with `x` after a confirmation naming its folder
- `n` in `/skills` starts a new skill with the skill creator
- `a` in the `/skills` Shared tab adds the highlighted skill, and `r` removes a shared skill at once
- `--approval-policy` and the `default_approval_policy` setting choose how tool calls are approved (ask, accept-edits, smart-approve, auto-approve), independently of the agent.
- `/agent` lists your agents and switches to one, keeping the current approval policy.
- Vibe is now also available as a desktop app: [download it](https://mistral.ai/products/vibe)

### Changed

- The agent now explains what its questions are about, so they make sense without scrolling back
- Local sessions now run on the Session API engine by default; set `experimental_local_runtime_session_api = false` (or `VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API=false`) to go back to the previous engine
- `/mcp` keeps every server, connector and tool on one line: tool descriptions show dimmed after the name and end with an ellipsis, and narrow terminals drop columns before shortening names
- Text typed while Vibe starts is now sent as soon as the session is ready when it ends with Enter, instead of waiting in the input
- Vibe now trusts the operating system's certificates as well as its own by default, so it works behind corporate proxies without extra setup.
- The agent asks about every decision it needs from you in one question dialog, no longer stopping at four
- Subagents, background tasks, pull requests, the goal and the todo list now share one status rail of compact chips above the input box, replacing the goal and todo lines, the always-open subagent list and the footer's PR link
- Waiting subagents stay in the subagent list instead of hiding behind `a`
- The subagent list shows running subagents first and ready ones last
- Press Ctrl+X then a letter, or click a chip, to open a rail item's window, even while another one is open
- In the subagent and PR lists, Shift+Tab now moves to the previous rail window instead of cycling approval policies
- The queue's Enter steer and Ctrl+C cancel hints moved from the loading line to the `» Queued` header
- The tmux `mouse off` startup warning now hides with Ctrl+X then `h`, since Ctrl+X opens the status rail
- The `/branch` and `/fork` panel now says its command opens the forked session
- Dialogs, panels and onboarding screens now draw square border corners, matching the rest of the interface
- Models that don't set `temperature` now use 1.0 instead of 0.2
- Interrupting with `Esc` or `Ctrl+C` before Vibe answers takes the turn back and puts your prompt back in the input to edit and resend
- Clarified task authorization and removed conflicting chat confirmation rules.
- The scrollbar shows only its thumb, without a track.
- `/skills` opens while the agent works; a change made during a turn applies when the turn ends
- The `/skills` list shows the highlighted skill's description above its rows instead of its body, and the tabs show their counts and switch with `Tab`, `Shift+Tab`, `←` and `→`
- A skill's page in `/skills` opens on its description, then its status, source, scope and file, then its `SKILL.md` rendered as markdown; the arrows scroll it when there is no row to move to
- My Skills in `/skills` is sorted by name, and the box keeps the height it opened with
- A plugin's page in `/plugins` leads with its description, then its facts under dim labels, then its components by kind, and long paths wrap instead of being cut
- Keyboard hints wrap onto more rows in a narrow terminal instead of being cut off, in every dialog, the loading line and the history search
- Each session now runs an agent (`default`, `lean`, or a custom one) and an approval policy, changed independently: Shift+Tab cycles approval policies only, and the composer shows the agent next to the policy when it is not the default.
- Old settings keep working: `default_agent`, `--agent` and saved sessions that name ask, accept-edits, smart-approve or auto-approve now set the approval policy.
- An agent no longer decides what runs without asking: its `safety`, `bypass_tool_permissions` and `permission = "always"` settings are ignored, and a session runs your `default_approval_policy` whatever its agent. To keep a custom agent running in auto-approve, set `default_approval_policy = "auto-approve"` or pass `--approval-policy auto-approve`. An agent can still narrow a tool to `ask` or `never`. Other settings an agent may not set (such as a tool `allowlist`, `sensitive_patterns`, `enabled_agents` or `enable_auto_approve`) are ignored and listed as config issues.
- A project's `.vibe/agents/` can no longer redefine an approval policy (`ask.toml`, `auto-approve.toml`, ...): the file is ignored with a config issue. Overrides in `~/.vibe/agents/` still apply.
- An `enabled_agents` list that names only agents allows only those agents, the `default` one included; one that also names approval policies, as lists from before the split do, keeps the `default` agent; one that names no approval policy allows only `ask`.
- Under auto-approve, tools a custom agent sets to `permission = "never"` are disabled rather than auto-run.
- A model picked for a new session no longer overrides the model its agent names, such as leanstral for `lean`.
- Sessions started by another session, and forks, run the approval policy of the session they come from; a start that asks for another policy or for auto-approve is refused.
- A reopened session whose approval policy is no longer available continues in `ask` rather than the default policy, and says so.
- Switching agents mid-session keeps the session and its history: the next turn runs the new agent's model, tools and instructions, with its system prompt rebuilt.
- Hooks with `match` select agents only; a `match` naming an approval policy no longer matches.
- Tool result and tool group borders now render the same in every terminal
- `/reload-plugins` during a turn says the plugins will reload when the turn ends, instead of reporting that nothing changed; `plugin/reload` answers `deferred: true` in that case
- Quitting with Ctrl+D or `/exit` while the agent is replying no longer ends its turn: resuming the session carries the turn on, asking the model again and keeping an open question or approval waiting for your answer, unless `--max-tokens` or `--max-price` is already spent; Ctrl+C still stops the turn
- After a resume, the agent is told which background processes the restart stopped, or that a crash may have left them running, so it can start them again
- A resumed turn is marked in the conversation, and the agent is told the app restarted so it checks the current state before repeating actions

### Fixed

- Vibe starts when it cannot write its log file, and runs without file logging
- On Windows, Vibe no longer locks the user out of the folders under `~/.vibe` that it creates while running as administrator
- A session with many images, such as screenshots, no longer fails with "Total number of images exceeds the maximum allowed" on Mistral models: only the 8 most recent images are sent to the model
- Approving or reverting review hunks no longer changes a file's line endings when its original content had no line break
- A file revert or rewind that fails while writing now leaves the file unchanged instead of empty or partial
- Clicking anywhere on the footer's copy-path icon now copies the path, not only its left half
- The cat on the update screen no longer freezes after one round: it keeps animating until the update finishes
- A long working directory no longer overflows the `/resume` picker border
- A loop scheduled in a new session before its first prompt now keeps the session: closing it no longer loses the session or the loop, and `vibe --resume` reopens both. A session started in a worktree is still saved by its first prompt
- Subagents whose start failed or that were closed, as happens after losing the network, no longer stay listed forever
- `vibe-acp` no longer occasionally hangs when its editor stops it
- Reopening a local session no longer waits to re-download a picked cloud skill, and retries one that failed to download, warning when it gives up
- A finished web fetch shows the full URL and page size and marks unreadable pages, and a finished web search shows its source count
- The scrollbar no longer leaves a notch in the window padding of terminals that fill it with the edge colors.
- A skill whose `metadata` or `allowed-tools` frontmatter has the wrong type is reported instead of breaking plugin loading or a sandboxed session
- Adding or removing a shared skill no longer erases the other pins of a `skills.toml` that cannot be parsed; the file is reported instead
- A skill edited from `/skills` shows its new content once the editor closes
- Deleting a wide character such as `萎` in the input no longer leaves a stray shaded cell next to the caret

### Removed

- `Ctrl+X` no longer cuts the prompt selection or line; copy with `Ctrl+Shift+C` then delete, or kill and yank within the prompt with `Ctrl+K` and `Ctrl+Y`
- Custom compaction prompts: `compaction_prompt_id` no longer has an effect, and Vibe now warns when a config sets it

## [3.1.3] - 2026-11-17

### Added

- `Ctrl+S` stashes the input box draft, which comes back after you send another message
- `/goal <objective>` sets a goal Vibe keeps working on across turns until it is done. `/goal edit`, `/goal pause`, `/goal resume` and `/goal clear` manage it
- `max_goal_token_budget` in `config.toml` caps the token budget a goal may set, and is the budget of a goal set without one
- The `/model` picker has a `/` fuzzy search row that filters the model list as you type. Arrows and Enter keep working while searching, and `Esc` leaves the search, clears the filter, then closes
- `vibe -p --thinking LEVEL` sets the model's thinking level for one run, without saving it
- `/raw [on|off]` shows agent messages as raw Markdown, so a selection copies their source text
- `pre_llm` hooks run before each call to the model and can stop the turn
- `post_llm` hooks run after each model response, tool calls included, and can ask the model to try again, within a budget of 3 retries per turn shared with `post_agent` hooks
- `/loop` on its own opens a loop manager that lists the scheduled loops with their schedule and next run, deletes one with `d`, and adds one from a title, an interval or cron, and instructions with `n`. While the session is idle, the row above the input shows the next scheduled loop and its title
- Inside tmux with `mouse off`, a startup warning explains how to scroll the conversation, and `Ctrl+N` hides it for good
- `/trusted-folders` lists trusted and untrusted folders, flips or forgets a decision, and trusts a new folder with path completion
- The `post_agent` hook payload includes `turn_id` and `response_text`, the turn's final answer
- `show_dangerous_directory_warning = false` hides the startup warning shown when Vibe runs in the home directory or another risky folder

### Changed

- When Vibe quits, it waits for `session_end` and `notification` hooks still running for 2s at most, instead of 5s
- A project's `.vibe/config.toml` or an agent profile can turn usage telemetry off but no longer turn it back on: its `enable_telemetry = true` is ignored with a warning
- `post_agent` hooks now share their 3 retries per turn with `post_llm` hooks. A retry the turn has no step left for fails the turn, naming the hook, instead of an internal error
- `vibe -p` prints the reason when a hook ends the turn without the model's answer
- Image paths are only turned into image placeholders when pasted or dropped on their own, never while typing or when recalling a prompt. Pasting a path again right after it became an image placeholder or `@` mention keeps it as plain text
- Picking a model's default thinking level no longer pins it in your config, so the model follows later changes of that default
- A pause inside a script the agent runs now reads "Script in progress, next step in 5s" instead of "Sleeping"
- When your API key does not use your Vibe Pro plan, a box under the banner now says so on every start and explains how to switch keys, and `/whoami` explains it too. The Vibe Pro upgrade offer now shows in its own box under the release notes
- Vibe no longer shows a warning when a provider's model catalog has no entry for the model or cannot be reached, since it falls back to its built-in model table. The warning is only written to `vibe.log`
- When you return to an answered question, a green `›` marks the answer you gave
- On a question you answered with your own text, ←→ keep switching questions and `e` edits the answer
- After interrupting a turn, ↑ selects the queued messages so you can edit or remove them before sending the queue
- When your Mistral provider's `api_base` is outside `mistral.ai` and its subdomains (a self-hosted deployment), Vibe no longer contacts Mistral's experiment service and no longer sends crash reports to Mistral, even with telemetry on
- Voice dictation and read-aloud now use the server of your Mistral provider's `api_base` instead of `api.mistral.ai` (except `api.eu.mistral.ai` and `api.us.mistral.ai`, which keep `api.mistral.ai`), unless `transcribe_providers` or `tts_providers` in your config set another address
- A model's own `auto_compact_threshold`, such as the one the model catalog sets, now wins over a top-level one, including one from your organization's admin config. To apply one value to every model, an admin adds a `[[models]]` entry per model with its `name`, `provider` and `auto_compact_threshold`
- The welcome banner cat plays one animation round on start and stops. A click on it replays the round
- Voice features are now installed by default on ARM64 Linux, so the `voice` and `voice-aarch64` extras are no longer needed
- Shell commands that read protected files now ask for approval even when the reading command is otherwise allowed, in POSIX shells and PowerShell. When Vibe cannot tell exactly which files a read touches (variables, brace expansion, recursive or piped reads, a change of directory, an interpreter wrapper), the approval covers only that exact command
- `/resume` shows a `Resuming` spinner while the picked session loads
- Mistral Large 4 is now the default model. To stay on Mistral Medium 3.5, or if your own Mistral server does not offer Large 4, set `active_model = "mistral-medium-3.5"`

### Fixed

- With tool calls made together, each `pre_tool` hook line shows above its own tool instead of all of them above the first tool
- Undo now restores a prompt draft cleared with `Ctrl+C` or a double `Esc`
- Approving permanently no longer fails after the directory Vibe was started in is deleted
- `vibe.log` no longer reports a model provided by an experiment as unavailable at startup, and reports a model that is really missing only once per process
- Allowing a tool for the session or permanently now also approves the parallel calls it covers, instead of asking for each one
- Reaching `max_subagents` no longer blocks new subagents: the one that has waited longest is closed to make room, up to 128 subagents per session
- On a first run, `--model` naming a model from Mistral's model list no longer fails with "Unknown model" while that list is still loading
- Installing or upgrading Vibe on Python 3.15 no longer fails building `cffi` or `rpds-py` from source, and the documented install commands now pass `--python 3.14`
- A pasted image that cannot be attached now shows why, such as a full disk or a missing file, instead of failing with 'Image file is outside the workspace or session attachments'
- Third-party providers that add `name` to streamed chunks after the first one (such as OVHcloud AI Endpoints) no longer fail every call
- On Windows, auto-approved file reads and writes on Git Bash paths like `/c/Users/...` no longer land in a stray `C:\c\...` directory
- Sessions with many images or large tool results no longer become impossible to resume with "stored JSON document is at capacity: runtime-state.json"
- Smart approve no longer asks for approval on every tool call when the session uses a model that rejects temperature 0, such as some reasoning models
- Subagents no longer fail with "child Session does not retain the requested generation" when a `pre_agent` hook is configured
- A subagent's view now names the model its `active_model` selects instead of the main session's model
- Resuming a session that used many subagents no longer takes minutes to show the prompt
- First run on Linux without an API key no longer hangs at "Starting the app server…" waiting on a keyring unlock prompt
- A `VIBE_*` environment variable Vibe cannot use now shows a warning naming the wrong fields, instead of being ignored silently
- Tool filters naming a former tool, such as `grep` or `web_fetch`, now show a warning saying what replaced it, rather than silently matching nothing
- The install script and `vibe update` now work behind TLS-inspecting corporate proxies (uv 0.11+): the install script makes uv trust the system certificate store, and `vibe update` does so when `enable_system_trust_store` is on
- A third-party provider that ends its answer without any content is now retried twice, then fails the turn with a clear error instead of being retried for minutes
- A folder whose only project config is `.vibe/hooks.toml` or `.vibe/skills.toml` now asks to be trusted, and `vibe -p` warns that it is ignored until `--trust`, instead of skipping it silently
- On Windows, creating a new file in a git worktree or a repository with `.gitattributes` no longer hangs
- On Windows, Enter and Ctrl shortcuts keep working after a command run by the agent changes the console's input mode
- Question tabs wrap onto several rows in narrow terminals instead of being cut off
- Removing the oldest of several queued messages no longer shows the remaining one twice once it is sent
- `@` file completion now finds files anywhere in large repositories, not only those sorted among the first 32,000 paths
- `vibe --setup` onboarding screens no longer go blank in small terminals: the theme picker and the sign-in options render in short terminals, with an enlarge-terminal notice only when nothing fits
- A trusted folders file that cannot be read or parsed is now kept instead of being reset to empty at startup
- Plugins are no longer listed under "Not loaded" in `/plugins` by mistake: plugin knowledge no longer fails with a permission error, and plugins that loaded are no longer listed there or warned about at startup because of informational notes
- A turn that was running while the computer slept now continues after the wake instead of failing with an invalid API key error: it waits up to two minutes for your Mistral sign-in, and retries once with a refreshed one
- A config list entry missing its `name`, such as an empty `[[mcp_servers]]`, now shows a configuration error saying what to fix instead of an internal error
- `mistral-large-latest` is treated as the model the Mistral API serves under it, today Mistral Large 4: a 1,048,576-token window, low, medium and high thinking (`off` uses low), and earlier reasoning kept in its requests
- Payment refusals now say why: a turn refused because the account has no credit left says so instead of a generic backend error, and an HTTP 402 refusal, such as a reached spending limit, shows the reason without the raw error body and no longer offers `/retry`
- Requests no longer fail with `process() takes no keyword arguments` when an old `brotli` package is installed, as in some conda environments
- Connectors exposing more than 128 tools now load with all their tools instead of being dropped
- Moving a local session to another project right after its turn ends no longer fails with "Session is already open"
- Quitting while the session is still shutting down no longer crashes the app server
- Plugins that ship manifests for several agents, such as Superpowers, now load instead of being rejected as ambiguous
- Under OIDC sign-in, model calls now use the session's own organization and workspace instead of the first one your account can reach, which could be an organization without access to the model
- A model your plan does not include no longer makes every later message fail with "credential was rejected" until a restart
- When the provider refuses a model call for a reason other than the API key, such as the model not being in your subscription tier, Vibe now shows the provider's reason instead of calling it an invalid API key
- Pull request status keeps syncing between Vibe sessions on Linux when the file watcher limit is reached
- Typing `/teleport` or `/remote-project` now shows that the command was removed instead of sending it to the model

### Removed

- The "Hello <name>, how can I help you?" greeting under the startup banner, and its `show_greeting` setting. Configs that still set `show_greeting` load without a warning

## [3.1.2] - 2026-11-10

### Added

- Installed plugins can be turned off with the `disabled_plugins` setting: a disabled plugin stays installed but contributes nothing to sessions
- Plugins can be off by default (`defaultEnabled: false` in their `ai.mistral.vibe` extension) and turned on with the `enabled_plugins` setting
- `/skills` lists your installed skills, one row per name, with search, a Space toggle to turn each one on or off, and the highlighted skill's body under the list or beside it on wide terminals.
- With registry skills on, `/skills` lists shared skills to add on a Shared tab and lets you pin a version or alias per scope, preview each version, unpin a scope, or remove the skill.

### Changed

- With registry skills on, a project's skills, files or pins, win over global ones of the same name, including skills from `skill_paths`.
- With registry skills on, cached shared skill versions unused for 30 days are deleted when the registry can still serve them.
- While the agent only waits for background work, the status line says what it waits for and that a message reaches it at once.
- A tool group header now counts the calls still running apart from the settled ones ("Calling 1 tool, called 2 tools").
- Opening a session no longer fetches the model catalog: it is cached on disk and refreshed in the background, and running sessions pick up the refresh when their turn ends
- Crash reports now cover app-server and session resume errors, and no longer include routine error logs or network outages.

### Fixed

- Headless --max-tokens and --max-price limits now stop the run before another root or subagent completion starts. Models priced at 0 count as free under --max-price.
- With registry skills on, sessions fetch the pinned skills missing from this machine again when they start, sandboxed sessions included.
- A message sent while the agent waits for its subagents or background processes now reaches it at once instead of staying queued until the wait ends.
- The "Interrupted" marker no longer jumps below later messages when the agent starts a background process

## [3.1.1] - 2026-11-09

### Added

- `vibe-acp` notifies the client when the administrator changes the organization's Vibe Code configuration.
- Vim Normal and Insert modes in the prompt input, enabled with the `vim_keybindings` config option
- The prompt of the conversation section at the top of the screen stays pinned while you scroll, and a click jumps back to it
- `enable_sticky_prompt = false` turns the pinned prompt off
- `pre_agent` hooks run before the model reads a user message: they can block it, rewrite its text, or add context for the model.
- `notification` hooks run in the background when Vibe needs your approval or an answer, or when a turn completes or fails.
- `session_start` hooks run when a session starts, resumes, is cleared or forked, and can add context for the model to the next message.
- `session_end` hooks run in the background when a session ends, with the reason (`exit`, `clear` or `other`).
- Built-in `/vibe:import` skill that finds your setup from other coding agents and imports instructions, skills, subagents, commands, hooks, MCP servers and permissions into Vibe
- `vibe -p` reports each denied tool call on stderr and in the export's `warnings`
- `vibe -p` says on stderr when the agent finishes without an answer
- Commands the agent runs get `VIBE_SESSION=1` in their environment, so scripts can detect they run under Vibe
- On macOS and Linux, with nothing selected, `Ctrl+Y` pastes back the text last deleted with `Ctrl+K`, `Ctrl+U`, `Ctrl+W` or `Alt+D`.
- App servers offer a new `agentWorktrees` client capability: its sessions get the `enter_worktree` tool, and before editing the user's checkout the agent asks whether to work in a new git worktree or in place. A session can hold several worktrees; each is listed in `artifacts/list` and cleaned up when the session is archived.
- With the model catalog enabled, a model's old name (its catalog aliases) now works everywhere a model is named: `[models.<old name>]` settings apply to the model, and `--model <old name>` or the ACP `model` option picks it
- `/pr` lists the session's pull and merge requests with their number, title and state (green open, grey draft, purple merged, red closed).
- In `/pr`, `c` opens the first failing CI check and `f` drafts a prompt asking the agent to fix what blocks the PR.

### Changed

- Session ids shown for `vibe --resume` now use the last 8 characters of the id; the first 8 still resume older sessions.
- Quitting Vibe waits up to 5 seconds for `notification` and `session_end` hooks still running.
- On macOS and Linux, what a `bash` command or a hook starts with `&` is stopped when it exits: long-running commands go through background processes.
- `/branch` now works while the agent is running, forking the conversation as it was before the current turn, and shows the command that resumes the copy in a panel instead of the conversation.
- Errors from pickers and keyboard actions (session resume, model, thinking, log level, agent switch, MCP browser, image paste, voice, external editor, queued-message edits) now show above the input until the next key instead of staying in the conversation.
- The startup Warnings box now goes away after your first message or when you resume another session.
- Markdown tables wider than the terminal size their columns to render as few lines as possible, keeping words whole where they can.
- `--yolo` / `--auto-approve` on a new session now starts the `auto-approve` agent instead of a hidden bypass on `ask`, `accept-edits` or `smart-approve`, so Shift+Tab can leave it; the session resumes on that agent.
- Hovering the model, the PR link or the context gauge now tints and bolds them instead of painting them blue
- The footer's copy-path icon now appears only when the working directory is shortened.
- Prompts sent by a scheduled loop now show only the loop's title, with its instructions and fired-at line folded until clicked or expanded with Ctrl+O, and scheduling a loop shows only its title.
- A model pick now saves `active_model` under the name the config file already uses for that model (during the catalog rollout), so older versions sharing the file still resolve it
- When the model catalog is turned on for your account, the model list no longer shows a second copy of a catalog model, and the catalog's recommended model is the default.
- With the model catalog enabled and listing at least one model, the built-in default model is not available anymore: the pickers show one row per catalog model, and a catalog alias can take the built-in's name (e.g. a pin on `mistral-medium-3.5` runs the catalog's `mistral-medium-latest` when the catalog lists that alias)
- `allowed_models` patterns now also match a model's catalog aliases, so an allowlist written against a retired built-in's name (e.g. `mistral-vibe-cli-*`) keeps matching the catalog model that replaces it
- Pull requests and merge requests of a session are now tracked by default (with `gh` or `glab`); set `enable_pr_monitoring = false` (or `VIBE_ENABLE_PR_MONITORING=false`) to turn this off
- Sessions of one account and client now share one experiment evaluation per app server, kept on disk, so opening a session no longer waits on it after the first run
- The footer shortens a long working directory one word at a time instead of jumping to its last folder.
- An unreachable MCP server is retried after a growing delay instead of by every session that opens, and a server due a refresh is refreshed once for every session.
- When Mistral refuses your sign-in again right after renewing it, Vibe now asks you to update Vibe or sign in again.
- Plugin skills, knowledge and agents are named after the plugin as written (`my-plugin:review`) instead of its tool namespace (`my_plugin:review`)
- Custom agents whose `enabled_skills` or `disabled_skills` name plugin skills by the tool namespace (`my_plugin:*`) need the plugin name instead (`my-plugin:*`)
- Clicking the footer's PR/MR link opens `/pr` and refreshes the statuses; clicking it again closes the list.
- The footer's PR/MR status names its cause (`CI failing`, `changes requested`, `conflicts`, `CI running`, `review required`), prefers the open PR over merged or closed ones, and reads bold until a new status has been seen.
- A refused rewind or fork now says what is still running, such as a background process or a subagent, and a refused rewind shows as a notice instead of a conversation row.
- In vibe-acp and headless runs, the agent no longer assumes its replies are shown in a terminal, and writes markdown that reads well in any client

### Fixed

- Rust CLI: moving the mouse outside the terminal window no longer highlights the subagent row or footer item on the same line.
- The update prompt no longer reports a failed update when uv shows a download progress bar
- Links in the transcript and onboarding open with your terminal's own link click (such as Cmd+click), including over SSH.
- New files follow the line endings the repository's .gitattributes sets for them.
- The agent no longer stops editing a file because of Windows (CRLF) line endings.
- Queued messages run again after a turn fails on a storage error such as a full disk, once the disk has space.
- On Windows, the agent writes paths in PowerShell and Git Bash commands so backslashes no longer break them.
- Update checks work again with uv older than 0.10.10 instead of silently finding no new version
- A subagent's scheduled prompts now run in that subagent, and it can only list, cancel or clear its own, not the main session's.
- Reading a log full of control characters no longer floods the context window.
- A model whose auto-compaction threshold does not fit its context window now compacts at the closest threshold that fits, with a warning, instead of failing to start or to be picked
- Release notes no longer stay pinned below the conversation when the first prompt is sent at startup
- The input caret no longer disappears when your text reaches the right edge of the input.
- The context gauge keeps its unused part visible while hovered
- `vibe -p --agent` with an unknown or unavailable agent exits as a usage error (exit 1), and `--agent plan` says it was removed and names its replacement
- A `default_agent` in the config that cannot start is reported as a configuration error
- Mistral Large 4's thinking picker offers Low, Medium and High, the levels the API now takes, instead of Low, High and Max when its config lists no levels.
- On Windows, multi-line pastes in terminals that send LF line breaks, such as WezTerm, no longer submit a prompt at each line.
- A provider error echoing a large payload, such as a rejected image, no longer freezes the terminal UI.
- `/clear` now starts a conversation with no scheduled prompts; the cleared session keeps its own and runs them again when resumed.
- Picking a model or thinking level no longer shows a false "A turn is already running" error when you send a prompt right after.
- Connectors no longer all fail to load with "Connector bootstrap cache projection exceeds 2 MiB" on accounts with many connectors
- Fixed sessions that failed and could not be resumed after a script passed a tool something other than an object
- A resumed session uses the model and agent it last ran, instead of the current default.
- Sessions start again when a cache file in `~/.vibe` contains invalid UTF-8 bytes.
- Commands run by Vibe no longer inherit `GIT_PYTHON_GIT_EXECUTABLE`, which broke `import git` in containers or remote jobs where Git lives elsewhere.
- Subagent spawns no longer fail as often because the model left out the task message.
- `/compact` no longer fails and blocks the session when a warning arrives during the compaction, such as a cut-off summary.
- Skills whose frontmatter values contain an unquoted colon now load instead of failing with an invalid YAML error
- `vibe` doing nothing on Windows machines without the Visual C++ Redistributable
- On dedicated deployments where only `api_base` is set, the admin-managed config and account links now use the deployment's chat URL instead of `chat.mistral.ai`
- Ctrl+Z on Linux no longer occasionally hangs without returning to the shell prompt.
- File autocomplete no longer rescans the whole folder when dependencies change ignore files, such as during `npm install`.
- Clicking the footer's context gauge again now closes `/context`.
- Clicking a footer link or the context gauge no longer starts a text selection.
- A turn interrupted right after it starts no longer stays shown as running.
- Interrupting or messaging a subagent no longer fails when the parent turn ends while the request is still running.
- A managed worktree whose checkout lost its `.git` is reported once in the log instead of every few seconds.
- Plugins with an unknown top-level `plugin.json` field now load, with a warning, instead of being skipped.
- Plugins whose `ai.mistral.vibe` extension has an unknown key or declares `volumes` now keep their hooks, knowledge, and agents.
- A pull request the agent opens after writing its description in a heredoc that contains an apostrophe now shows up on the session.
- The same pull request no longer shows twice in the footer's PR list.
- A command that creates several PRs/MRs now records all of them.
- Rewinding no longer fails after a background process finishes between turns.

### Removed

- The `/teleport` command is gone from `vibe-acp`.
- The `/remote-project` command is gone.
- The `/teleport` command, the `&` prompt prefix and the `--teleport` flag are gone; passing `--teleport` is now an error.
- The `experimental_enable_pr_monitoring` and `experimental_enable_pr_discovery` settings and the `VIBE_EXPERIMENTAL_ENABLE_PR_MONITORING` variable are gone and now ignored; use `enable_pr_monitoring`
- A skill named `pr` can no longer be run as `/pr`, which now opens the built-in PR list.

## [3.1.0] - 2026-11-03

### Added

- New enable_file_autocomplete setting (and VIBE_ENABLE_FILE_AUTOCOMPLETE) turns off @ file completion and its background file index.
- A Jump to bottom button appears over a scrolled-up conversation and returns to the latest message.
- Ctrl+C closes the PR/MR list, and Home, End, PageUp and PageDown move its highlight.
- New `/context` command (also opened by clicking the footer's token counter) shows what fills the context window: system prompt, tool definitions, skills, conversation, free space and the auto-compaction buffer, with per-category token estimates.
- A copy icon after the footer's working directory copies the whole path.
- The footer shows how much of your monthly Vibe Code usage is spent, turning yellow then red as it runs out, or marked PAYG when pay-as-you-go covers usage past it.
- The Nix flake exposes `packages.mistral-vibe`, an overlay and `nix flake check` checks
- The agent can open an image file with `read_file` and see it, on a model that reads images.
- `Ctrl+R` searches your prompt history and loads the selected prompt into the input.
- Experimental: the Mistral MCP built-in connector, behind the `experimental_enable_mistral_mcp_connector` setting
- New `mistral-dark` and `mistral-light` themes built from the Mistral brand palette.

### Changed

- On macOS, new worktrees of a trusted repository are now cloned from a template checkout by default; set `worktree_copy_on_write = false` to turn this off
- `experimental_worktree_copy_on_write` is renamed to `worktree_copy_on_write`, and existing configs are updated on startup
- Connector tools meant only for their MCP App are no longer offered to the model
- Errors, warnings and startup config issues now appear as lines in the conversation instead of pop-ups
- Refused inputs show a notice above the input that stays until the next key
- Experimental browser sign-in now authenticates first-party CLI requests without an API key.
- Experimental browser sign-in reads account and tenant information from the account-context endpoint.
- The Rust CLI now honors file_watcher_for_autocomplete: turned off, the file index is built once without watching the filesystem.
- PR/MR rows lead with a dot colored by their state, and CI checks show a colored ✓, ✗ or ○ with failures first.
- Inside a tmux session with `mouse off` (the default before tmux 3.8), Vibe leaves the mouse to the terminal, so its native selection and copy work without holding a modifier key.
- The footer's PR/MR link now sits after the working directory, led by a dot colored by its state, and the context gauge reads `ctx 23k/600k`.
- On narrow terminals the footer first turns its gauges into one-cell levels and drops the PR status, then shortens the working directory.
- The footer's context window reads as a bar, and both gauges are the first to shrink to a one-cell level on narrow terminals.
- The input box borders stay neutral; only the mode label is colored.
- The plan name reads Free, Pro or Team.
- The model and its thinking level moved from the footer to the top border of the input box, where a click opens /model.
- A generic subagent now runs the instructions its parent writes for its task
- The Nix package no longer rebuilds when unrelated files such as tests or docs change
- A pull request's status counts only its required checks and their latest run; skipped and neutral checks pass
- A pull request whose optional checks failed no longer reads as blocked
- The pull requests of open sessions refresh every minute, at about one GitHub API point per minute
- Voice recording moved from `Ctrl+R` to `Ctrl+T`.
- `/whoami` now shows the last 4 characters of the API key instead of the first ones, matching Studio
- Brand accents now use the Mistral palette, and the loading animation cycles through three softer oranges.
- Under the `ansi-dark` and `ansi-light` themes, the input box and popup borders are dimmed so they stand out less.

### Fixed

- Interrupting a `!` shell command now also stops the processes it started, instead of hanging until they exit
- Saving a setting, an MCP server change, an agent install, or an "always allow" approval no longer erases config.toml changes made by hand or by another Vibe session.
- Saving settings no longer replaces a symlinked `config.toml` with a regular file
- Sessions no longer crash, or fail to start or resume, when a tool result or MCP tool schema contains an integer above 2^53.
- MCP servers whose sign-in is hosted elsewhere (Cloudflare Access, Keycloak, Consensus) now renew their login silently instead of asking you to sign in again each time it expires
- OIDC-authenticated model requests no longer forward tenant headers through redirects.
- OIDC refresh no longer restores cleared or replaced credentials, and rejected model tokens require renewed authentication.
- OIDC account and tenant switches no longer reuse another account’s cached settings or connector catalog.
- `/retry` now works after interrupting a response with Esc, and says so when there is nothing to retry instead of doing nothing.
- A retried response replaces the unfinished one instead of being appended to it, which showed the same text twice.
- Smart approve no longer asks for approval on every tool call when its model cannot turn reasoning off, such as GLM 5.3 or Mistral Large 4.
- On Linux, starting Vibe in a folder with symlinked directories no longer pins a CPU core and grows memory without limit.
- The PR/MR list keeps its height and its highlight, and its CI checks stay readable at any length and width.
- After `/clear`, `/resume`, a rewind or a compaction, the footer and the PR/MR list show the new session's PRs and MRs.
- A `default_agent` set in your config (for example `auto-approve`) is no longer replaced by smart approve when new sessions start.
- Starting several worktree sessions in the same repository at once no longer fails one of them with "could not lock config file".
- On Windows, sessions no longer fail with "Access is denied" (WinError 5) when an antivirus or indexer briefly holds a session file open.
- Copying inside tmux now goes through tmux's own clipboard forwarding, so it reaches the terminal clipboard without enabling passthrough and also fills the tmux paste buffer.
- Subagents can be spawned from a session forked with `/branch`.
- A connector connected, disconnected or revoked now reaches every open session at its next turn, without a restart
- Listing or opening sessions with a Vibe config that breaks a rule now says which setting to fix, instead of an internal error
- Mistral Large 4 turns with no thinking level set no longer fail with a 400, and its thinking picker offers Low, High and Max when its config lists no levels.
- `nix develop` builds again and ships the Rust toolchain it needs
- Pull request titles come from GitHub or GitLab instead of the creation command, so heredoc and variable titles show correctly
- A GitLab merge request with skipped or allowed-to-fail jobs no longer shows failing or pending checks
- Starting a queued message no longer stalls for up to a few hundred milliseconds when many MCP or connector tools are loaded.
- `read_file` refuses a binary file instead of returning it as unreadable text.
- Resuming a session that was closed mid-turn opens right away, and the interrupted turn keeps running so you can follow it, approve its tools or interrupt it
- The welcome banner cat now uses the theme's text color instead of the terminal default.

### Removed

- Floating notification popups in the bottom-right corner
- The `smart_approve_default` setting: set `default_agent = "smart-approve"` instead.

## [3.0.4] - 2026-10-30

### Added

- `/release-notes` (alias `/whatsnew`) browses the release notes of every Vibe version in a searchable, full-screen view.
- Provider option `preserve_api_base = true` keeps a custom `api_base` that `/whoami` would otherwise overwrite (split-horizon / proxied deployments)
- `VIBE_TERMINAL_KEY` names the terminal `--continue` uses; an empty value makes it ignore the terminal
- Setup warns when an API key set in your shell overrides the key it saves.
- `/whoami` shows which credential source (shell, `.env`, or keyring) is in use.
- `vibe -p --system-prompt-file PATH` replaces Vibe's own instructions in the system prompt with the file's text.
- `agent_max_output_tokens` and `compaction_max_output_tokens` cap the output of every agent and compaction request on any provider, held to what the model and its context window leave room for; at 0, the default, a cap is still sent only where the provider requires one.
- `vibe -p --model ALIAS` runs with that model without changing your default.
- New `/fork` alias for the `/branch` command, which forks the current conversation into a new resumable session.
- Experimental `experimental_worktree_copy_on_write` setting on macOS: new worktrees of a trusted repository are cloned from a template checkout, so they use less disk and are created faster
- A model's thinking_levels can list levels of its own, such as ["low", "turbo"]: each one is offered in /thinking and sent to the provider as written. On a Mistral provider, a config warning flags a level the Mistral SDK does not support, which the SDK leaves out of the request

### Changed

- Sessions open faster: Vibe reuses the loaded config until a config file, trust decision or environment variable changes.
- After an upgrade, a new session lists what is new in every release since your last visit, not only the latest one; resumed sessions no longer show it below the conversation.
- Opening or resuming a session no longer waits for your organization's settings when a copy is cached; Vibe checks for changes every 10 minutes in the background and retries a failed check after a delay.
- A change to your organization's settings now reaches open sessions at their next turn, taking away tools, connectors, MCP servers or a mode it disables.
- `/mcp` always opens its panel, showing empty sections when nothing is configured or connectors fail to load.
- Slash commands no longer echo in the transcript, and pickers no longer print open or close messages.
- Command outcomes and errors show as `✓`, `⚠` or `✕` status rows, and content commands such as `/help` and `/status` render like an assistant reply under their own heading.
- Hooks imported from other agents' plugins are reported as not supported yet instead of being silently ignored.
- Markdown in assistant messages is easier to read on every theme: headings rank by style, links and inline code stand out, quotes are muted, and table, rule and quote lines share one subtle color.
- Code blocks show their language in the top border, and highlighted code is easier to read: function names are no longer underlined, plain identifiers keep the body color, and token colors stay readable on light themes.
- Links and plain code text outside markdown (diffs, file bodies, approvals, bottom bar) use the new link and body text colors.
- `vibe-acp --setup` now runs the same onboarding wizard as `vibe --setup`.
- Image descriptions, worktree names, teleport summaries, turn narration and the fast-model check now need a provider that reports token usage and a finish reason, like agent turns.
- Without such a provider, utility features stay on the active model.
- The subagent list now hides waiting subagents once their work ends, behind a `N subagents waiting` row; press `a` on the focused list to show all subagents.
- Vibe no longer loads custom Python tools from `~/.vibe/tools/` or `.vibe/tools/`: each file now shows a warning at startup. Ask Vibe to migrate it to a skill.
- Settings under a built-in tool's name, such as `[tools.web_fetch] proxy_host`, are now checked even when a custom tool of that name used them.
- A user skill named vibe or skill-creator is no longer silently skipped
- Opening a stored session reads only its latest history, so long sessions open faster
- An unknown thinking_levels value is kept instead of ignored: any word is a level. A value that is not a word, such as a blank, is still ignored with a warning
- A thinking level that is neither a standard level nor in the model's thinking_levels is now sent as written with a config warning, instead of being dropped
- Levels the Mistral model catalog lists are kept as written, including ones Vibe has no name for
- On providers that use the Chat Completions or Responses API, a model whose thinking_levels lists minimal sends minimal instead of low

### Fixed

- Teleport and worktrees work in repositories that use Git's reftable ref format
- Messages the model writes before calling a tool now show in the transcript instead of staying hidden.
- On Windows, choosing "Update now" prints the upgrade command to run after closing Vibe instead of upgrading in place, which could leave the install broken
- A follow-up prompt queued while busy no longer reappears below newer messages.
- `vibe --continue` reopens the last session of the current terminal in the current folder again, instead of the folder's most recent session from any terminal
- `vibe -c -p` continues a session of the current folder instead of the most recent session anywhere on the machine
- A SOCKS proxy in the shell environment no longer breaks session creation.
- Hooks shipped in a native Vibe plugin's `ai.mistral.vibe/hooks.toml` now run, from the session's copy of the plugin with `PLUGIN_ROOT` and `PLUGIN_DATA` set, like the plugin's MCP servers.
- Inline code is readable on light themes, and ANSI themes pick link, code and function colors that suit a light or dark terminal.
- Diffs highlight edited lines inside multi-line strings and comments correctly.
- On ANSI themes, selecting a tool group or thought header now uses the same background color as the rest of the selection.
- Text after a nested blockquote stays inside its outer quote.
- `--setup` with a non-Mistral model (litellm, local) now offers Mistral browser sign-in alongside the provider's API key.
- A shell `default_timeout` set without `max_timeout_seconds` loads again when it is at most 300 seconds, and runs under Vibe's 300-second maximum.
- Rust CLI on Windows: moving the mouse no longer types escape sequences into the prompt in terminals such as IntelliJ's.
- Model requests send a `Mistral-Vibe/<version>` User-Agent again instead of the HTTP library default, unless `extra_headers` sets one.
- An idle Vibe no longer burns CPU, and session locks left by killed Vibe processes are cleaned up
- Answering a subagent's question now reaches the subagent instead of leaving it stuck.
- Questions asked by several subagents at once are shown one after another instead of the latest replacing the others.
- A question answer the server rejects now shows a warning and reopens the question instead of failing silently.
- Answered questions from the agent now stay in the transcript when you reopen a session.
- Image descriptions and compaction on Mistral Large 4 no longer fail with a 400 when its config lists no thinking levels.
- The built-in `vibe:` skills are now available in the standalone `vibe-acp` binaries.

### Removed

- The `api_connect_timeout`, `api_write_timeout` and `api_pool_timeout` settings no longer have any effect: connecting to the provider is now bounded by `api_timeout`.
- The `tool_paths` setting: Vibe removes it from `config.toml` at startup and leaves the folders it listed on disk.

## [3.0.3] - 2026-10-26

### Added

- Skills added or edited on disk are picked up by running sessions without `/reload`
- The footer shows the active model and its thinking level next to the token counter, and updates after `/model`, `/thinking` or a resume.
- Clicking the model in the footer opens `/model` while no turn is running, keeping the prompt being typed.
- The `/` menu starts each skill's description with its scope (project, user or vibe), setting skills apart from built-in commands.
- `post_agent` hooks accept `match` to run only after a given agent, or after the main agent with `match = "main"`.
- The `post_agent` hook payload includes `agent_name`, the configuration name of the agent that finished its turn.
- `outside_workdir = "deny"` (global or per tool) refuses file and shell access outside the working directory with a tool error instead of a prompt, so the agent keeps working.
- Vibe now shows a warning when the model refuses a request as too long or a compaction has to shorten its inputs or summary
- Vibe now warns at startup about settings in your config that it does not use, such as misspelt keys, and suggests the right name
- Set `strict_config = true` (or `VIBE_STRICT_CONFIG=1`) to make Vibe refuse to start when your config has settings it does not use. A `VIBE_STRICT_CONFIG` value that is not on or off, such as `2`, is refused too
- `vibe config schema` prints a JSON schema of every setting, including each built-in tool's settings
- Administrators can set `VIBE_CUSTOM_CONSOLE_URL` to pin the console URL: VS Code and Vibe CLI sign-in is prefilled with that console, redirected into its normal login flow, and the domain can no longer be changed. The value may be a full URL or a bare domain; scheme-less values are upgraded to `https://` (an explicit `http://` is kept) and trailing slashes are stripped. A split-horizon API base configured for the pinned console is preserved.
- New `artifacts/markViewed` app-server RPC: marks a session's artifacts (PRs/MRs) as viewed, persists `viewed_at` into the session logs, and announces each newly marked artifact with an `artifacts/updated` notification (Phase 3, Desktop artifact panel)
- Session artifacts (experimental): open pull requests and merge requests linked to the session's current branch (`gh pr list --head` / `glab mr list --source-branch`) are now discovered at session load and recorded in the session logs, behind the `experimental_enable_pr_monitoring` feature flag (shared with PR/MR creation detection)
- The bottom bar shows the session's pull requests and merge requests: a single one as a centered, clickable link (`PR #123` / `MR !7`) that opens it in your browser, or a `PRs (n)` count link that opens a modal listing every artifact with its link
- Session artifacts (experimental): pull requests and merge requests created during a session (`gh pr create` / `glab mr create`) are now detected and recorded in the session logs, behind the `experimental_enable_pr_monitoring` feature flag
- Session artifacts (experimental): PR/MR artifacts now sync from the provider — lifecycle state, title, branches, author, timestamps, merge commit, CI checks, and an aggregated actionability status — at session start, after each turn, and on a new `artifacts/sync` RPC; the bottom bar and artifacts modal render the status and the per-check list

### Changed

- `/theme`, `/log-level`, `/voice`, `/proxy-setup` and `/remote-project` now work while the agent is busy or prompts are queued.
- An agent file named `main` is no longer loaded: the name is reserved for hook matching.
- Shell tools set to `permission = "always"` now ask before reaching paths outside the working directory, like file tools.
- Shell tools now treat a bare file name that is a symlink or a Windows junction, such as `cat link`, as a path, so a link pointing outside the working directory asks or is denied like any outside path.
- On platforms without a prebuilt audio library, such as OpenBSD, editor dictation and narration are no longer installed by default; install the `voice` extra to build them from source.
- Sending a message no longer waits for connectors or MCP servers that have cached tools: it runs on those, and they refresh in the background. A message waits only for ones with nothing cached yet, and only a call to a server still loading waits for it.
- The app server started by the CLI and Desktop fetches the connector catalog as it starts, before any session opens.
- Sessions opened at the same time contact each MCP server once and share what it returns.
- New sessions start with the connectors from the last successful load instead of none.
- Vibe now shows a warning naming each connector or MCP server that could not load, including in `vibe -p` runs and their export. A server without a connector service (self-hosted, Private Cloud) has no connectors rather than a failure to load them.
- An MCP server found to need a login after the session starts is named with the `/mcp login` command to run.
- MCP server tools older than six hours are refreshed in the background, and the cached tools are kept if the refresh fails.
- **[Breaking — config]** `auto_compact_threshold = 0` is now a config error; set a positive threshold or remove it to use the model's default
- `auto_compact_threshold` must fit the model's range; an old `-1` is removed when the config loads, so the model's default applies
- **[Breaking — models]** A reply without token usage fails the turn; third-party model servers must support `stream_options.include_usage`
- Context window, maximum output, image input and thinking levels come from your config, then the provider's model list, then a built-in table; unknown models use a 262,144-token window and show a warning
- An unset `thinking` uses the model's lowest level; `off` is refused on models that always reason, such as gpt-6-astra and GLM 5.3
- With third-party models that can turn thinking off, thinking `off` turns thinking off
- The `xhigh` thinking level is offered for models that list it
- **[Breaking — config]** A model's `max_output_tokens` no longer caps replies; it is only sent to providers that require an output limit
- A model reply waits up to 12 minutes for its first output and retries once after 5 minutes without output
- A reply stopped by a full context window counts as cut off
- A model that can't take images gets `[Image]` in place of each image, followed by the image's file link when it has one, so the agent can open it; opening or switching to such a model in a session that holds images shows a warning. Images stay in the session, so switching to a model that reads images sends them again
- **[Breaking — sessions]** Images in sessions saved by Vibe 3.0.2 reach a model without image input as `[Image]`, without their file link
- Chat code blocks now sit inside a thin keyline box, making them easier to spot in the transcript.
- A thinking level the model does not take now fails with the provider's error
- When a model's config lists thinking_levels, the picker offers those, plus the configured thinking level if it is outside them
- With background processes on, the model starts long builds and servers as background processes.
- **[Breaking — shell timeouts]** Shell timeout settings that are invalid, set one without the other, or clash with the `lean` profile are now refused as config errors. An agent file with such a setting, or any other invalid one, now gives that error when you choose it, instead of "Agent not found".
- Old user configs whose only bash timeout is `default_timeout = 300`, written by Vibe's first run, keep loading: Vibe drops that line and uses its default bash timeouts.
- Under the `lean` profile, the shell runs commands with 1200 s by default and at most 1200 s, on Windows too.
- A Linux wheel built from a checkout is portable (manylinux) and leaves out voice mode, even with the ALSA development files installed. For voice mode, build a wheel for your machine only with MATURIN_PEP517_ARGS="--compatibility linux".
- The self-awareness skill now documents allowed_models gotchas: full-match regexes, hiding server-routed models, and the silent fallback of a hidden default model

### Fixed

- vibe-acp now exits when its client stops it, instead of sometimes running on in the background.
- The `/` menu no longer lists a skill named like a built-in command, such as `/retry`, which always ran the built-in.
- Allowlisted paths, both `vibe-path:` grants and path globs, now cover paths reached through system symlinks, such as `/tmp` on macOS.
- Calling a connector or MCP server that needs (re)authorization no longer fails with "Core rejected durable input"; the tool reports that authorization is required and the turn continues.
- Vibe installs again on OpenBSD and other platforms where the audio library used by editor voice features has no prebuilt package.
- Sign-in works again behind a Windows proxy, honoring system proxy settings, proxy environment variables, and the configured local-address bypass.
- Sign-in and update-check errors now name the underlying network failure and the effective proxy instead of an opaque request error.
- A permission change applied with `/reload` now reaches custom subagents that are already running, on their next tool call.
- An agent file Vibe cannot use is now reported with the failing field, as a TUI toast and on stderr with `-p`, instead of being dropped silently.
- Spawning a rejected subagent type now says why it was rejected instead of reporting an unknown type.
- Custom subagents now run on the model their `active_model` selects instead of the session's model; a model they cannot use is reported instead of silently replaced.
- Backspace works in terminals that send Ctrl+H, such as QTerminal, and Ctrl+Alt+H, Alt+D, Alt+Enter and Ctrl+M get their usual editing meaning in the prompt.
- The app server no longer exits with an uncaught exception when a session stops
- Rust CLI: mouse clicks and selections in VS Code and Cursor terminals land on the pointed line instead of a line below.
- `/clear` no longer fails with `plugin_pin_mismatch` when an installed plugin was upgraded while the CLI was running; the cleared session carries its pinned plugin environment forward.
- Long lines of a running tool call now wrap inside its header instead of spilling to the left edge of the terminal
- `@` file completion no longer hangs on a stuck git fsmonitor daemon, and no longer runs a repository's `core.fsmonitor` command
- Long conversations now compact instead of failing when the summary or the rebuilt context doesn't fit
- A session resumed on a model with a smaller context window is no longer refused because one large tool result doesn't fit: the next turn compacts it
- A conversation larger than the model's context window fails as a context overflow instead of a generic model error
- Switching from a reasoning model to a Mistral model without reasoning no longer fails
- A session resumed on a model whose context window cannot hold the conversation is refused instead of failing later
- Model settings show each model's compaction threshold, including the default one
- With third-party providers, an image in a tool result reaches the model as `[Image]` instead of failing the turn
- Embedded file data that is neither text nor an image reaches the model as its link instead of being dropped
- Images in a tool result no longer send it to a file: the model gets them inline, and only long text is saved
- When `config.toml` does not parse, app-server clients such as the desktop app now get the parse error when they list agents, skills or settings, instead of an internal error
- Starting, resuming and switching sessions no longer waits on unreachable connectors or MCP servers.
- Image descriptions, worktree names and other requests Vibe makes on its own now turn thinking off when it is set to off; models that can't turn it off use their lowest level
- Bumped the Rust CLI's `rustls` dependency to address an upstream security advisory.
- Reasoning effort max now works on Mistral models that support it, such as Mistral Large 4
- Thinking levels are sent to the model as picked (`max` as `max`, `high` as `high`), never silently changed
- An unknown thinking or thinking_levels value no longer stops Vibe from starting: it is ignored with a warning, so you can pick a level with /thinking
- Streamed replies no longer fail when MISTRAL_SDK_TELEMETRY is set
- Subagents that were working when the app restarted can be messaged again after an update, instead of failing the turn with "Stored subagent binding no longer matches Host policy".
- When an edit fails, the model is pointed at the closest matching text anywhere in the file, without the multi-second wait on large files or long edits.
- The Lean agent's prompt no longer shows a raw `$current_date` placeholder.
- Images returned by tools now reach third-party models that support images.
- Shell timeouts set in `config.toml` now apply with the unified harness, and the model is told them.
- A shell timeout above 9007199254740991 seconds (2**53 - 1), the longest a unified harness session starts with, is now a config error naming the setting instead of a session that cannot start; a shell timeout up to that is passed on exactly.
- A quoted bash timeout in `config.toml`, such as `max_timeout_seconds = "1800"`, no longer crashes session start.
- A resumed session no longer runs a saved shell call whose timeout is above the current `max_timeout_seconds`, after you lowered it or switched to an agent with a lower one. That call fails as a new one would, and the session goes on. A saved shell call without a timeout runs with the current `default_timeout`, as a new one would, instead of 120 s.
- A config edit Vibe refuses, such as one whose shell timeouts clash with `lean`, now says why after "Invalid configuration edit" instead of stopping there.
- `/reload` of a `config.toml` that breaks a config rule, such as setting `default_timeout` without `max_timeout_seconds`, now reports the config error naming the setting, and the session keeps the config it has.
- Linux wheels tagged manylinux_2_28 load on hosts with glibc 2.28, instead of needing glibc 2.34.
- Automatic project context no longer runs repository-configured Git signature verification programs.
- Smart approve no longer asks before read-only calls to MCP servers and connectors you added, such as listing resources or reading a workflow run. When the classifier cannot answer, the session and log now record why.
- Creating a worktree no longer runs file filters defined by the repository's own Git configuration before the folder is trusted.
- Conditional Git includes are checked in the destination worktree, and untrusted snapshots cannot run repository LFS extensions through global filters.
- Worktree Git operations honor session trust and source repository trust; untrusted submodules are retained when their contents cannot be safely inspected or saved.

### Removed

- The footer no longer shows the process ID.
- **[Breaking — config]** Removed the `compaction_thinking` setting: compaction uses the compaction model's thinking level
- Removed the `compaction_max_output_tokens` and `output_token_reserve` settings
- `include_model_info` and `include_prompt_detail` no longer do anything; Vibe warns if your config still sets them

## [3.0.2] - 2026-10-22

### Added

- `enable_mouse_capture` setting (or `VIBE_ENABLE_MOUSE_CAPTURE=false`) to leave text selection and copy to your terminal; depending on the terminal, some other mouse interactions such as clicks are disabled too.
- Added `max_subagents` and `max_concurrent_subagents` settings to control how many subagents can be alive and running at once
- In VS Code, connectors that need no login, such as DeepWiki, show as `Not connected` and connect in one click, instead of asking an admin to set them up.

### Changed

- An image sent to a model that does not support image input no longer fails the turn. The model gets the text "[image]" in place of the image, and the session continues.
- Shortened the copy hint so it fits in narrow terminals.
- The model's reasoning now shows by default, as a collapsible "Thought" row.
- The starting mode your organization sets now applies even when Vibe would otherwise have started you in smart-approve.
- Using `--agent` to pick a mode your organization disabled now opens your default starting mode (your organization's, if it sets one) and shows a notice.
- Raised the default subagent limits to 32 alive and 32 running concurrently (previously 8 and 4)

### Fixed

- Copying on Linux now falls back to xclip or xsel when wl-copy fails, and suggests Shift+select or installing xclip when no clipboard tool works.
- Hooks from `hooks.toml` now run for tool calls made inside subagents, including `post_agent` hooks, as they do for the main agent.
- A custom subagent's `[tools.*]` `permission`, `allowlist` and `denylist` now apply to its tool calls, on top of the main agent's rules, instead of being ignored.
- A custom subagent's `enabled_skills` and `disabled_skills` now limit which skills it can load, instead of being ignored.
- Long context compactions no longer fail behind proxies or VPNs that close idle connections.
- Sessions that could not be resumed after a turn was stopped during a tool approval open again.
- Sessions saved during a tool call by Vibe 3.0.0 or earlier open again instead of failing with "Invalid Unified session store".
- ACP clients get a cancelled stop reason instead of an error when a turn is stopped during a pending approval or question.
- Sessions now start with your organization's enforced settings from the first message.
- When your organization's settings cannot be fetched, sessions now use the last fetched copy (up to 7 days old) instead of dropping them.
- `/reload` now stops enforcing settings your organization has removed.
- Moving a session into a worktree where its current mode is unavailable no longer fails: the session continues in another available mode and shows why.
- `@` file completion no longer misses files and folders in large workspaces
- The selected row of the completion popup no longer scrolls out of view when moving up
- Idle sessions in large folders no longer pin a CPU core while the file index watches for changes.
- Desktop's new-session picker now loads your organization's settings, experiment models and catalog models when nothing is cached yet, so the first session starts in your organization's default mode.
- The built-in vibe skill and the README now document the current hook payload: qualified tool names, success or failure status only, the bash result shape, background commands, and subagent spawning.
- Rapid clicks on a tool group or collapsible section now toggle it every time instead of selecting a word or line
- Installing from source on Linux without the ALSA development files no longer fails and builds the terminal UI without voice mode.
- Long tool-call headers keep their status tag, such as "(running)", after the ellipsis when collapsed and after the last word when expanded, instead of wrapping and breaking the border.
- Rust CLI: Mouse selections are copied to the clipboard even when the button is released outside the terminal window.
- Rust CLI: Tables inside list items render their cells instead of an empty grid with the text glued to the item.
- Vibe now warns that `[tools.grep]` settings and a `tools/prompts/task.md` description override have no effect, instead of ignoring them silently.
- Collapsed tool-call summaries count distinct files read, edited, or written instead of one per call
- The trusted folder prompt now ignores Enter for a moment after it appears, so keys typed during startup no longer trust a folder by accident
- Subagents whose last turn failed stay in the subagent list as failed instead of disappearing.
- Headless runs given a prompt with `-p` or `--prompt-file` no longer hang when stdin is left open.

## [3.0.1] - 2026-10-20

### Added

- New `enable_auto_approve` setting: when the admin-managed config sets it to `false`, the auto-approve (YOLO) mode is forbidden — the `auto-approve` agent (and any custom agent with `safety = "yolo"`) is hidden and `--auto-approve`/`--yolo` plus `bypass_tool_permissions` are ignored. Per-tool permissions still apply.
- `compaction_max_output_tokens` (80000), `compaction_thinking` (unset), `compaction_reasoning_limit_tokens` (32000), `output_limit_retries` (6) and `output_token_reserve` (4096) settings tune compaction requests and recovery from answers cut off at the output limit.
- The app server has experimental `session/subagents/wait`, `session/subagents/interrupt` and `session/subagents/read` methods: a client can wait for the subagents a turn left running, interrupt them, and read each one's status, store, model, usage, cost and steps
- `vibe -p` waits for the subagents its turn left running before it exits; `--time-limit` and other stops interrupt them, and the `--output-dir` export lists each subagent with its status, model, usage, cost and steps, and copies its journal
- Each subagent's cost is priced at its own model's rates; when its model is unknown, the root's rates price it and the row says so (`pricingModel`, `pricingFallback`)
- An `--agent-socket` server's `tools/call` names its caller, so the server can tell a subagent's call from the root's
- A custom tool that fails to load now shows a warning naming the file and the error, instead of disappearing silently.
- Experimental `vibe run-server` command: runs many `vibe -p --agent-socket` sessions from one process, on shared app-servers (`--runs-per-app-server`, default 16) that exit once idle, each run with its own config, credentials, limits and export
- Vibe Desktop sessions support scheduled loops: the assistant can schedule a recurring prompt, fired prompts show as loop cards in the conversation, and active loops are listed (and can be deleted) in the session info.

### Changed

- `/model` and the `/config` model list now group models by where they come from: your organization, experiments, the model catalog, then your own config.
- Resuming or continuing a session keeps the agent it last ran on, even if your default agent changes; switch agents in the session to change it.
- ACP usage updates now report the session's prompt-cache hits as cached read tokens.
- A tool output past about 16,000 characters is saved to a file, and the model sees its start and end instead of only its start.
- A bash command that times out returns what it printed, and the default timeout is now 120 seconds, up to 300 when asked.
- `tools.bash.default_timeout` and `max_timeout_seconds` are unset unless set in `config.toml`; the native shell tools still default to 300 seconds, at most 600 or the default when that is longer.
- A shell tool's `default_timeout` above its `max_timeout_seconds` is now a config error naming both, instead of being lowered to the maximum.
- `read_file` reports the file's line count and where to read on, and an offset past the end is an error.
- `read_file` on a directory lists its entries, up to 500 at a time, instead of failing.
- `read_file` and file mentions return up to 64,000 bytes a call instead of 51,200, the same as the Agents SDK.
- On Linux, a command that runs the machine out of memory is the first process the kernel stops, before Vibe itself.
- A shell's login profile runs before a session's first command and outside its timeout, and one that fails or takes over 10 seconds is skipped with a warning.
- Bash commands can call the functions and aliases the login profile defines, for bash and zsh, and a change to a profile file is picked up by the next command.
- Vibe now supports Python 3.12 and later instead of requiring Python 3.14.
- All Vibe skill descriptions now support up to 1,024 characters.

### Fixed

- Background process results from the app server keep their process ID and exit code.
- A model response kept open by keepalives without sending any data now times out after `api_timeout` instead of hanging the session.
- An unparseable `VIBE_*` environment variable such as `VIBE_MODELS` is now ignored and logged instead of stopping Vibe at startup.
- Sessions now record the agent they run on, so a session started with `--agent` reopens on that agent.
- Code the agent runs with `run_typescript` now sees an MCP or connector tool's own error text instead of a generic message.
- A failed /clear keeps the conversation on screen, and failed /clear and rewind requests show the server's reason.
- Picking a model your administrator enforces explains why the model does not change.
- Resuming a session from the picker restores its queued prompts.
- A malformed background-process call now fails that tool call instead of ending the session.
- When you have not chosen a model, a new session's first message now waits up to 5 seconds for the model assigned to your account.
- Editors that sign in on every connection over ACP, such as CodeCompanion.nvim, no longer open a browser sign-in page when Vibe already has an API key for that console.
- With `enable_system_trust_store = true` in `config.toml`, prompts now also use the operating system's certificates, so they work behind corporate proxies that only the OS trusts.
- Turns no longer fail when the model announces a tool call but sends none, or sends one without a name; Vibe retries once or ends the turn cleanly instead.
- The welcome banner text no longer shifts when you switch to or from a Mistral Large model.
- Connectors that need no login, such as DeepWiki, now show as `not connected` in `/mcp` instead of `error - try refreshing`, and pressing Enter connects them without visiting the dashboard.
- The CLI no longer hangs when it talks to an app-server that has already exited, such as after cancelling setup during a slow startup
- Hovering a subagent row with the ansi-dark theme no longer turns its text black on black
- Clicking a hovered subagent row no longer flashes the highlight back to the previous row
- Installs and launches through uv now force a GIL-enabled build of Python, fixing failures on machines with a free-threaded (no-GIL) Python 3.14 installed.
- Compaction no longer fails when a provider's cache repeats a malformed summary, or spends its whole output budget reasoning; Vibe falls back to a simpler request instead.
- An answer cut off at the output-token limit no longer ends the turn at once: it is discarded and asked for again with feedback, up to 6 times a turn.
- A tool call cut off at the output-token limit, such as a large file write, is asked for again in smaller pieces instead of failing with a JSON error.
- Tool argument errors now name the field at fault, the allowed fields and the one the model most likely meant.
- A failed edit now shows the closest matching text in the file, or the lines where a repeated match occurs.
- Requests to a model with a declared `max_context_length` no longer overflow its window: the output cap is clipped to the room the input leaves, less a 4096-token reserve.
- Bash commands no longer lose `PATH` entries that a login profile resets, and the profile runs once per session.
- Bash commands still run after a command deleted `/dev/null`.
- The git context names the repository's default branch instead of always `main`, and no longer hedges the instructions a session starts with.
- In a sandbox, the git context is read in one round trip, and no longer times out on a slow sandbox.
- Cached input tokens now reach the session's token usage and runtime stats, so `vibe -p` reports and prices them
- Plugins that set a `displayName` in their `ai.mistral.vibe` extension now load their knowledge, hooks, agents and tool namespace instead of reporting an extension error.
- `vibe -p` exits only once its app-server has, and on Linux a killed `vibe -p` or `vibe run-server` takes its app-servers down with it
- `vibe -p` whose stdout closes early, as when piped into `head`, now ends the run as `infrastructure_failure` instead of crashing in text output
- In Vibe Desktop, a session with no new turn no longer moves in the sidebar session list when you open it or restart the app.

## [3.0.0] - 2026-10-15

### Added

- The app-server reports each model's compaction threshold, so a client can show how full a session's context is before it compacts.
- Desktop can import projects and sessions from another coding agent during onboarding.
- Rust CLI: `/leanstall` and `/unleanstall` install and uninstall the Lean agent.
- With `experimental_enable_model_catalog` on, the model list includes Mistral's curated models, and your config can still override their settings.
- Rust CLI: Tool approval options, /thinking levels, /resume sessions and /log-level rows and badges can be clicked.
- Rust CLI: Option lists show a faint hover background under the mouse.
- With a "shared only" API key, `/mcp` blocks connectors that need your login and tells you to run `vibe --setup`.
- Rust CLI: `/branch` forks the current conversation into a new resumable session.
- The agent can now wait for your next message or for background work to finish, instead of repeatedly checking.
- Rust CLI: Debug console for live session logs, opened with /debug or Ctrl+\.
- Rust CLI: Report activity, approvals, questions, completion, and failure with session titles and error messages through the OSC 7501 Program Status Protocol.
- `/status` shows the credential source in use and the shadowed sources
- Admin-enforceable `enable_mcp` flag to block all user-facing MCP server operations (add, remove, toggle, login, logout, tool registration), including plugin-provided MCP servers, via managed config.
- With `experimental_enable_model_catalog` on and no model picked, Vibe runs the catalog's recommended model.

### Changed

- `read_file` shows a file's line endings as they are on disk, like shell commands do
- `write_file` writes new files with the line endings it is given, also on Windows
- The app server now shows up as `vibe-app-server` instead of `python3` in Activity Monitor, `ps`, and `top`.
- Rust CLI: dragging a scrollbar moves smoothly in fine steps on terminals that report the mouse in pixels, such as Ghostty, kitty and WezTerm.
- displayed_workdir, context_warnings and raise_on_compaction_failure are deprecated: they remain accepted in existing configs but have no effect on Unified execution.
- Rust CLI: The welcome banner starts at the top left, with the conversation and what's new flowing below it while queued messages stay at the bottom.
- Rust CLI: One click picks an option whose only action is choosing it (tool approvals, questions, /theme, /plugins, subagents, config choices, the remote project picker, MCP or connector sign-in); options with several actions (/model, /thinking, /resume, /mcp, /config) highlight on the first click and confirm on the second.
- Rust CLI: The highlighted free-text answer spans the full row, and clicking its number unticks it in multi-select questions.
- Rust CLI: Colored text on a highlighted row takes the row's text color.
- Rust CLI: headless mode (`-p`) now follows the Python CLI's run contract, with turn, token, price and time limits, graceful stops, and a JSON run export whose exit code reports the outcome.
- Pressing Esc twice to clear the input or open rewind now accepts a slower second press.
- Rust CLI: The welcome banner is more compact: the cat sits beside the version, model and plan, and the model, connector, MCP server, skill and hook counts are gone.
- The Vibe VS Code extension (ACP surface) now gets the same background session titles as CLI and Desktop; the sessions list shows the summarized title instead of the message preview
- The agent's subagent tools are renamed from `subagent.*` to `agents.*`, and sessions saved with the old names still resume.
- Plugins can no longer use the `agents`, `agent` or `collaboration` tool namespaces, which are reserved for built-in agent tools.
- A programmatic tool call now stops after 60 seconds in total, and a single sleep inside it is capped at 30 seconds.
- Faster session startup when no MCP server is used.
- Vibe now requires Python 3.14 or newer (previously 3.12)
- Outbound HTTPS connections now validate certificate chains with stricter RFC 5280 rules; a private CA missing SKID/AKID or KeyUsage extensions may be rejected — set `enable_system_trust_store` or use a compliant CA
- Vibe Code: the retry notice keeps counting the seconds past the planned retry instead of freezing until the provider answers, and screen readers get paced progress announcements
- `vibe -p` JSON and streaming output mark each completed assistant message and reasoning with an `outcome`: committed, or discarded with its cause.
- The Rust TUI detects terminal activity reporting support to avoid duplicate title indicators and notification bells.
- Faster session startup, most noticeably on Windows and in repositories with many branches or tags.
- On Windows, hooks run in the same shell as the `bash` tool (Git Bash, otherwise PowerShell) instead of cmd.exe
- The Upgrade to Vibe Pro offer opens the plans page instead of the API key page
- When your selected model is not available, the warning names the model Vibe runs instead and how to pick another.
- Changing a setting of a model that comes from the catalog or an experiment no longer copies the model's definition into your config file.

### Fixed

- Desktop local Code holds queued messages while editing without a timeout; Save and Cancel let the queue continue unless paused.
- Disconnecting during an unfinished queued edit keeps the original message and pauses the queue until Resume.
- In Vibe Desktop, the sidebar session list now only reorders when a new conversation turn starts, instead of jumping around on queued messages, steers, and permission answers.
- On Windows, the shell tools no longer auto-approve commands that use a mid-word `#`, an escaped quote, or PowerShell quoting to hide part of the command from the approval check.
- Multi-line edits to CRLF files no longer fail, and edited lines keep the file's line endings
- The Unified Harness no longer converts a CRLF file to LF when it overwrites it
- Sessions containing a large image no longer fail with a compaction error when the context is nowhere near full.
- Listing saved sessions (`/resume` and the Desktop session sidebar) is several times faster when you have thousands of sessions.
- Rust CLI: scrolling with the wheel or a scrollbar no longer stutters or trails the pointer when the view is slow to redraw.
- Rust CLI: the smart approve mode now shows its warning-colored input border and cycles with Shift+Tab, matching the Python CLI.
- Automatic context compaction now shows a progress row in the transcript that settles to done, failed, or interrupted.
- The current input line no longer blinks with the cursor in the textual-dark theme.
- A suspended Rust CLI now dies when its terminal closes or it is killed, instead of lingering forever.
- Resuming a suspended session with shell `bg` twice no longer exits the CLI with an interrupted-syscall error.
- Rust CLI: Fix shell MCP commands to support named URLs, static authentication, stdio servers, and timeout options.
- Rust CLI: `/mcp` add, login, logout, and status errors now show the server's reason.
- Session meta.json records the active model and provider model name for Unified Harness sessions.
- Subagents now see connector tools in sessions whose connector catalog finishes loading after the session starts, and connector changes applied mid-session reach subagents spawned afterwards.
- Starting, resuming, or continuing another session no longer resets the shared host's resolved connector catalog to its start-time placeholder, so a session promoted after that keeps its connector grants.
- Rust CLI: config validation warnings that appear mid-session now surface as a toast, not only at startup.
- Very large tool outputs are truncated in the transcript, so sessions containing them can be previewed and resumed again.
- Rust CLI: A session preview that fails to load no longer closes the resume picker or makes the CLI unusable.
- Rust CLI: The `/rename` usage tip and `/mcp add --help` show their `<...>` placeholders instead of dropping them.
- A locked or unapproved macOS Keychain no longer hangs `vibe -p` forever: the read gives up after 60s and the error says the Keychain could not be read instead of reporting a missing key.
- Rust CLI: `-p` runs announce on stderr when the API key comes from the keyring, fail if startup stalls, and print the server's error instead of a bare `session/start`.
- When a third-party model declines a request, Vibe now says so instead of recording an empty reply.
- Sessions where a third-party model returned an empty reply no longer fail every later message with a 400 error.
- Sessions on GLM and other reasoning models get automatic titles again
- Rust CLI: Characters typed or pasted with AltGr on Windows (such as Polish `ą`) are no longer dropped.
- Rust CLI: `vibe -p --resume SESSION_ID` continues that session instead of being rejected or starting a new one
- Windows (Git Bash): the agent now uses `/c/...` paths in shell commands instead of retrying several path spellings.
- Ctrl+Shift+C copies the selection on terminals that report the shifted letter in uppercase.
- Text pasted while a picker or rewind is open no longer lands in the hidden prompt.
- Confirming a /model or /thinking pick after a turn has started, such as a /loop prompt firing while the picker is open, now saves it for the next turn instead of failing.
- Deleting the last saved session from `/resume` now confirms which session was deleted.
- Restored the occasional feedback survey in Unified Harness sessions.
- `/config` now shows an error toast with the server's reason when saving or loading a setting fails, instead of silently doing nothing.
- In Vibe Desktop, archiving a session now reliably removes its worktree once every session that used it is archived or deleted, without slowing the archive down.
- Vibe Code renders agent file edits as an inline diff in the chat panel again.
- Vibe Code restores the aggregate review panel on the unified backend.
- Rust CLI on Windows: pasting multiline text inserts it whole instead of sending each line as a separate message.
- Rust CLI: highlighted list rows no longer randomly lose their bold text.
- Rust CLI: Text no longer blinks or garbles in terminals without truecolor support, such as macOS Terminal.
- Rust CLI: Keep terminal status accurate across queued turns, overlapping dialogs, and interruptions.
- Smart approve now asks before a shell command whose redirect target it can place outside your workspace and temporary directories, or cannot place at all, even when the command looks like it only reads.
- Answers stream live again when a `post_agent` hook is configured, instead of appearing all at once when the turn ends.
- The `title_prompt_id` setting now also applies to session titles in Vibe Desktop and in the CLI's default harness.
- Starting the interactive CLI or the `vibe update` prompt without a terminal (e.g. `nohup vibe > /dev/null 2>&1 &`) now exits with an error instead of running forever at full CPU.
- The review diff refreshes when a shell command changes a tracked file mid-turn
- Interrupts that arrive while a turn is starting are delivered instead of dropped
- Cancelling a prompt no longer hangs the agent shutdown
- A `grep` or `rg` shell command run by the agent shows its matches as a file-search result with clickable file chips
- Git timeouts while reading project context are now enforced on Windows.
- Recent commit messages in the project context are no longer truncated at their first parenthesis.
- On Windows, PowerShell commands can now run `npm` scripts, fail on prompts instead of hanging, and show non-ASCII output correctly
- On Windows, MCP stdio servers whose `command` string contains a backslash path now start
- Resuming a session already open in another Vibe process now shows a clear busy message, at startup and in the /resume picker
- The /resume picker marks those sessions with a lock and refuses to resume or delete them with a busy toast
- Failed resume and delete attempts report the server's own error, and their notices no longer leak into the resumed session's transcript
- Toasts float above open bottom apps instead of covering them, and --resume keeps the initializing indicator visible behind the picker
- Rewinding a compacted conversation no longer hides the next answer or overwrites an earlier one.
- The what's-new message shows your Vibe Pro upgrade or API key switch offer again
- Vibe no longer fails to start when your config overrides a model that does not exist; the override is ignored with a warning.

### Removed

- Removed harness selection flags and rollout settings. Vibe, ACP, app-server, Desktop, and IDE sessions now always use the Unified Harness.
- Removed the retired legacy execution runtime while preserving Unified execution and read-only imports of Vibe 2.0+ session folders (meta.json and messages.jsonl). Vibe 1.x single-JSON sessions are no longer supported.
- Removed the unused app-server RPCs tools/list, stats/read and diagnostics/list.
- The legacy Python TUI and the `VIBE_CLI` environment variable: `vibe` always starts the Rust TUI.
- Plan mode: the `plan` agent and the `exit_plan_mode` tool.

## [2.26.1] - 2026-10-09

### Added

- The app-server reports which process holds a stored session, and pushes a change when that process lets go of it, so a client can show a session open elsewhere as read-only
- Rust CLI: Configure proxy and SSL certificate settings with `/proxy-setup`.
- Rust CLI: The narrator reads each turn's summary aloud and shows a `speaking` status row that Esc or Ctrl+C stops.
- Rust CLI: `/plugins` browses the session's plugins, and `/reload-plugins` re-pins them and reports what changed.
- Rust CLI: Free-text answers to agent questions accept multiple lines, multi-line pastes, and click-to-place caret.
- Rust CLI: In the `/model` and `/thinking` pickers, `s` applies the selection for the current session only, while Enter still saves it to your config.
- Rust CLI: Picking a model immediately opens the thinking level picker for that model, and both are applied together (Esc cancels both); after a session-only model pick, the thinking level is session-only too.
- `nix run .#rustCli` to launch the Rust terminal instead of the Python one
- Rust CLI: `/whoami` shows the start of your API key, its scope, and its access scope.
- Space toggles the focused checkbox in multi-select questions.
- `enable_background_processes = false` stops the agent from starting background processes
- `enable_subagents = false` takes subagents away from the agent on the default runtime.
- Disable main input cursor blinking with `cursor_blink = false` or `/config`, keeping a steady caret in both Python and Rust terminals.
- Document Library connector: search, list, open, and fetch documents from your Mistral document libraries directly in Vibe.
- `export.json` records `steps`, the number of model calls the agent made
- `export.json` lists the session's config issues, such as a skill it could not load, under `warnings`
- `vibe -p` reads the prompt from `--prompt-file` or stdin, and `--output-dir` writes an `export.json` and the session journal on every exit.
- `vibe -p --time-limit SECONDS` stops the run at a deadline; SIGTERM and Ctrl-C stop it the same way, and the session can be resumed.
- Per-model `top_p` and `max_output_tokens` config settings.
- Experimental `experimental_enable_model_catalog` config flag (default off) — groundwork for the upcoming model catalog, no visible effect yet.
- New `api_stream_idle_timeout` setting (off by default) fails a model response that goes silent for that many seconds.
- `vibe -p --agent-socket` sessions run background processes in their POSIX sandbox, as `enable_background_processes` says, instead of always turning them off
- New `title_prompt_id` config setting to override the prompt used to generate session titles: built-in `session_title` or a custom `.md` file from `~/.vibe/prompts/` or `.vibe/prompts/`.

### Changed

- New sessions start their first turn faster, and long sessions open, load older messages and resume sooner.
- `/status` shows token counts in a compact form (e.g. `1.23M`) followed by the exact value, dimmed, with thousands separators.
- The context usage indicator and subagent token counts round to three significant digits (e.g. `12.5k` instead of `12k`).
- Rust CLI: Queue selection removes the highlighted prompt with Backspace or Ctrl+C instead of Backspace or Delete.
- Rust CLI: Tool group headers count each kind of call (e.g. "Read 10 files, ran 3 commands"), a single visible entry is no longer folded into a group, and result borders line up under their toggle arrows, wrapped headers included.
- The off thinking level now actually disables reasoning on models whose offered levels include it, instead of silently leaving the server's default in charge.
- The default model's thinking levels are now off and high; a stored low pick resets to off and a stored medium pick resets to high.
- The default model declares a 256k context window; auto-compaction now derives from it.
- A stale pin to the removed local model now warns and falls back to the hosted default.
- Rust CLI: In text inputs, Cmd+Left/Right, Home/End and Ctrl+A/E at a line edge move on to the previous line start or the next line end.
- Rust CLI: Shortcut hints use the same wording everywhere, and j/k navigate every list.
- Rust CLI: `/config`, `/mcp`, `/plugins` and the project picker search with `/`; Esc leaves the search, then clears it, then closes. `/plugins` now shows its search field under the title, like `/mcp` and `/config`.
- Rust CLI: Every list marks the focused row with the same highlight bar, and a green `›` marks the current value.
- Rust CLI: Lists wrap at both ends and scroll back to their very top, Esc always goes back one level, and numbered options take their digit.
- Your Mistral identity and plan now show in `/whoami` and the banner even when the active model isn't a Mistral model.
- Rust CLI: Typing `/`, `!` or `&` over a fully selected input switches to that mode, and so does pasting a `/command` or `!command` into an empty input.
- Rust CLI: the startup banner hint now reads "You are using the new Vibe TUI. To switch back to the classic TUI, set the `VIBE_CLI` environment variable to `python`."
- Stopping a background process now also stops what it started in the background, and returns only once all of it has exited
- A background process now keeps running until everything it started in the background has exited, not just its shell
- The Document Library connector is now gated behind the `experimental_enable_document_library_connector` config flag (off by default) while its tools stabilize.
- `vibe -p` exits 1 on usage or config errors, 2 on infrastructure failures and 3 when a limit or a model refusal stopped the agent
- `vibe -p --max-turns` now exits 3, not 1, when the agent reaches the turn limit; so do `--max-tokens` and `--max-price`, including when the budget ran out as the agent finished
- Model requests retry HTTP 520.
- Rust CLI: The welcome banner starts at the top left, with the conversation and what's new flowing below it while queued messages stay at the bottom.

### Fixed

- Browser sign-in now explains when your workspace can't be used and asks you to select another one, instead of showing a generic error.
- Rust CLI: `Ctrl+G` opens the current input in `$VISUAL` / `$EDITOR` and loads the saved text back.
- Rust CLI: A chat input selection no longer reappears after an approval, a question, or the subagent list takes focus.
- Rust CLI: Text stays selectable and copyable while an approval, question, picker, or other bottom panel is open, including the transcript, the loading row, and the panel itself.
- `/reload-plugins` now offers the skills of a plugin installed during the session, without a restart.
- Rust CLI: Copying a selection no longer adds line breaks or indentation where long text wraps on screen.
- Rust CLI: Copying wide characters such as CJK text no longer inserts a space after each one.
- Rust CLI: Selecting or copying a wrapped or multi-line transcript row no longer picks up its hang indent.
- Rust CLI: Long lines in an expanded thought now wrap inside its border and indent.
- Rust CLI: Queue selection and edit controls replace the loading hints for as long as the mode lasts, instead of a notice that timed out or lingered.
- Rust CLI: The loading hints no longer offer steering or queued-message cancellation when Enter or Ctrl+C would do something else.
- Rust CLI: Long free-text answers to agent questions wrap instead of overflowing the question box.
- Rust CLI: Answered questions show a check mark instead of an expand arrow that did nothing.
- A corrupted MCP OAuth token in the keychain no longer crashes Vibe; the server just asks you to log in again
- Tool calls with a very large result (e.g. reading a big file) keep their tool-specific header, marked as truncated, instead of showing as a generic tool call.
- File paths in read, write, edit, and search headers are shown relative to the working directory or workspace root that contains them.
- Rust CLI: Rewinding to a skill invocation reloads it in `/` mode with the caret at the end and that skill highlighted in the completion menu.
- CI: fix Nix build step
- Prompts sent by a scheduled loop now appear in the conversation, marked with the loop that fired them.
- Scratchpad notes now display like file contents instead of a raw tool result dump.
- Rust CLI: Copying a transcript selection keeps the blank lines and wrapped characters it shows, and drops the spacing between messages.
- Rewinding to an earlier message no longer fails after the session was titled or renamed.
- Rust CLI: `/clear` resets the context window display right away instead of keeping the previous conversation's usage until the next turn.
- Rust CLI: Dead-key and IME previews show at the input caret instead of in the loader.
- Rust CLI: Code blocks and edit diffs wrap long lines between words instead of splitting words, and continuation rows no longer start with a space.
- Rust CLI: On terminal (ANSI) themes, code blocks are separated from the text around them by a blank row.
- Rust CLI: Text with `/`, `!` or `&` added before an existing message, or after leading spaces, is sent as a message instead of running a command, and stays one when rewound or edited in the queue.
- Rust CLI: Backspace at the start of a `/`, `!` or `&` input leaves the mode and keeps the text.
- `vibe -p` no longer offers the `cron` tool, whose calls always failed in a headless session.
- A model request that times out now shows a readable error instead of a blank one, and is recorded in the log.
- A question or approval the agent asks while a steered message is waiting is no longer hidden, so the session no longer stalls on "Preparing a question".
- Rust CLI: A long working directory is shortened with an ellipsis so the token counter stays visible in the bottom bar.
- Closing a session no longer waits for its archived worktree to be deleted.
- Smart approve asks less often for routine work, such as edits in a worktree, CI file changes and local commits.
- Tool results with accents or non-Latin text now reach the model as written instead of as escape sequences.
- Fix turns crashing with "Completed public history entry is frozen" when a backend keeps streaming reasoning or text after a tool call

### Removed

- The bundled Devstral (local) model
- New `--experimental-harness` turns no longer re-state scratchpad notes into prompts, so they no longer add `<vibe-scratchpad>` blocks to the transcript.

## [2.26.0] - 2026-10-05

### Added

- The app-server can discover built-in plugins from roots an embedding application ships, alongside the ones inside the package.
- Vibe Code warns when the selected model cannot view attached images.
- Vibe Code sessions list their background processes in a side panel with live status indicators and a Stop action for running ones.
- The `~/.vibe/.env` fallback for the API key when the OS keyring is unavailable is now created owner-only (0600), so a saved key is no longer readable by other accounts on the machine.
- Rust CLI: first-run onboarding wizard with theme selection, API key entry stored in the OS keyring, and browser sign-in; it opens automatically when the API key is missing, and `--setup` runs it and exits.
- Rust CLI: `/teleport`, `&<prompt>` and `--teleport` send the session to Vibe Code Web, with push approval and Esc to cancel.
- Rust CLI: Configure voice mode and narration with `/voice`.
- Rust CLI: Schedule recurring prompts in natural language with `/loop` and model-managed cron tools.
- Rust CLI: Undo and redo composer edits with platform-aware keyboard shortcuts.
- Rust CLI: `vibe update` and `--check-upgrade` ask the install's own package manager (uv, Homebrew, or PyPI) what it can deliver and prompt to upgrade the CLI.
- Rust CLI: update checks honor `enable_system_trust_store` — bundled Mozilla roots by default, the OS trust store when enabled.
- Rust CLI: Clicking the scrollbar track scrolls one page; holding it keeps scrolling until the thumb reaches the pointer.
- Rust CLI: Client usage telemetry now reaches the analytics pipeline: startup timings, slash commands, @-mentions, copies, cancellations and voice transcription events, with the detected terminal reported at launch.
- Models accept a `thinking_levels` field to offer only the thinking levels they support.
- Rust CLI: `/mcp` shows connector display names, plugin owners, and a link to add connectors in Studio.
- `/mcp <name>` also accepts the display name shown in the browser, and unknown names list those display names.
- Per-model `max_context_length` setting, editable in `/config`.
- Rust CLI: Mention skills anywhere in a prompt with `/skill-name`, with the same caret-based completion popup as `@` file mentions.
- Rust CLI: Accepted `/skill` and `@file` completions and pasted images are highlighted in the prompt and edited as a single unit.
- Rust CLI: Long pastes show as a `[Pasted n characters]` placeholder, also once sent or rewound; paste the same text again right away to show it in full.
- Rust CLI: Scrolling to the top of a resumed session or a `/resume` preview loads its older messages automatically.
- Rust CLI: the startup banner hint now explains that unsetting `VIBE_CLI` (or setting it to `python`) switches to the legacy Python TUI.
- Documented the `VIBE_CLI` selector, including the Windows session-variable forms, for running the legacy Python TUI.
- Publish a source distribution on PyPI again, so Homebrew can build new releases.
- Rust CLI: Typing a command followed by a space shows its arguments inline (e.g. `/loop`, `/mcp`, `/rename`) until the first argument is typed.
- Fork an earlier completed response while a session continues generating.
- A plugin can bundle its own MCP server executable and launch it with a `./` command in its `mcp.json`.
- Project-links and teleport support in the VS Code extension: link a local workspace to a Vibe Code Web project and teleport the current conversation to continue it in the browser.
- While the model provider is unavailable, Vibe shows which retry it is on and counts down to the next attempt.
- `/status` shows the active model, provider, and API base.
- You can now choose the model behind session titles and smart approve with `[utility_models]` in your config; `active` pins a feature to the model your session runs.
- The worktree step of a new session shows what it is doing while it is created, including how many files have been checked out.
- Xcode setup instructions for using Mistral Vibe as an ACP agent.

### Changed

- `workspace/git/worktrees/remove` gained additive `inspect`, `force`, and `deleteBranch` params plus `branchCreated`/`holders` response fields, so a client can probe a removal before committing to it.
- A session that starts in a worktree now announces the prepared worktree over `session/updated` before the session moves, so clients that gate their UI on it can proceed as soon as it exists.
- Unified backend: a tool set to `permission = "never"` now denies a sensitive path instead of prompting for it.
- Packaged `vibe`, `vibe-acp`, and `vibe-app-server` executables now always ship the Unified Runtime; a build that cannot collect it fails instead of producing a legacy-only binary.
- Vibe now always runs on the Unified Harness by default and exits with an actionable error when the runtime is missing or broken, instead of silently falling back to the legacy engine.
- Rust CLI: Pasted images show as numbered `[Image #N]` placeholders instead of their file path.
- Rust CLI: Several images attached to one message are listed as a tree.
- Rust CLI: Web search queries and source titles are sanitized, and long source titles wrap aligned under their bullet.
- hooks.toml hooks on the unified harness receive session_id, transcript_path and parent_session_id on stdin again, matching the legacy runtime.
- Builtin tool_input reaches hooks with the CLI's author-facing argument names, and a pre_tool rewrite of those names takes effect.
- A hook's system_message shows as the hook's result line, and a hook that fails to run reports the real reason instead of a generic message.
- Rust CLI: The `/resume` picker takes at most 40% of the screen height.
- Previewing a saved session in the resume picker is much faster.
- Rust CLI: The command and skill completion menu closes as soon as anything is typed after the command.
- Rust CLI: Tab-completing a command or skill adds a trailing space, ready for its arguments.
- A compaction model on a different provider than the active model is now ignored with a warning instead of rejecting the configuration.
- CLI session titles now describe the whole task, stop changing after a single confirmation pass, and survive resume unchanged
- Session titles now draw on tool results (fetched PRs, changed files) so terse prompts still get a useful title
- Session titles are now generated by default for CLI (opt out with `session_logging.generate_titles = false`) and run on the session's own model and provider.
- Session titles and smart approve now check once whether your deployment serves a small fast model, instead of assuming it from the endpoint's address.
- Custom and self-hosted Mistral deployments that serve a small model now get fast session titles and a fast smart-approve classifier, rather than falling back to your coding model.
- Where your deployment serves no small model, session titles and smart approve run on your session's model, which costs more per call; name a cheaper one under `[utility_models]`.
- New session worktrees check their files out in parallel, roughly halving creation time in large repositories.

### Fixed

- Forked Unified Harness sessions now keep their original cache affinity to improve prompt cache reuse.
- Forked Unified Harness sessions running in managed worktrees now use independent managed worktrees.
- Forking a live Unified Harness session preserves its active configuration.
- Isolated forks no longer inherit or revoke the caller's --trust grant.
- Worktree sessions now use one configuration update for the displayed, executed, and model-visible working directory.
- Managed-worktree forks warn when uncommitted source changes remain outside the fork.
- Smart Approve no longer asks for approval on every command or edit that names a file in a managed worktree under `~/.vibe/worktrees`.
- Smart approve no longer sends every classification to a model name your deployment may not serve, which made it ask for approval on every call.
- Closing one session no longer stops other sessions sharing the same harness.
- Plugins cannot claim the reserved `subagent` or `skill` namespaces.
- Auto-update only reports success once the new version is installed, and offers a forced reinstall when a pinned uv install stays on the old version.
- Teleport no longer fails with "Failed to summarize context" on the experimental harness when the model uses thinking.
- Rust CLI: Show microphone-access guidance when voice recordings capture no audio.
- Rust CLI: Dictated text is inserted at the caret, and the caret follows it.
- Rust CLI: Markdown horizontal rules, strikethrough, task lists, images, and hard line breaks now render with Textual parity.
- Rust CLI: Enable clipboard copying over SSH on Windows.
- Rust CLI: Keep keyboard input working after an empty piped prompt.
- Rust CLI: Clean up Windows app-server child processes on exit.
- Rust CLI: Avoid unsupported suspension hints on Windows.
- Rust CLI: `/clear` shows the previous session id and how to resume it.
- Rust CLI: tool calls separated only by an answered approval or a background notice now stay in the same folded block instead of opening a new one.
- Rust CLI: Expanding a tool result or group scrolls it into view, and expanding or collapsing keeps the clicked header in place.
- Rust CLI: Ctrl+O keeps the view on the same content instead of jumping to earlier messages.
- Telemetry now labels background calls (session titles, worktree names, smart-approve checks) with their own call type, so they no longer count as regular model calls.
- Unified harness turns report legacy turn error codes again (rate-limited, incomplete-stream, refused-key), so auto-retry and the `/retry` hint work; request telemetry carries attachment counts again.
- A background start asks before running, honors the shell's allowlist and denylist, and remembers your approval for later starts; a start that sets its own environment or working directory always asks.
- Reading a background process's output or the process list no longer prompts, writing to one asks for that process only in the current session, and stopping one never prompts.
- Unified backend: a file tool set to `permission = "never"` with an `allowlist` now writes where the allowlist permits, instead of refusing everything
- Unified backend: the `plan` agent can write its plan file again
- Rust CLI: The interactive question free-text input now shares the composer keybindings (Ctrl+A, Ctrl+E, Ctrl+U, Ctrl+K, word navigation, Home/End, Delete).
- Rust CLI: Ctrl+D respects `ask_confirmation_on_exit`, and the quit hint names the pressed key and warns about queued messages.
- Rust CLI: Saving an edit to a queued prompt now leaves queue selection mode, so Enter steers the running turn instead of reopening the editor.
- Rust CLI: Inline code inside a Markdown link label now opens the link when clicked.
- Rust CLI: Hovering a wrapped link highlights every row of it.
- Restored the subagents list and transcripts after resuming a session.
- Rust CLI: Pasted tabs and zero-width characters no longer leave undeletable ghost characters in the chat input.
- Rust CLI: Tabs in submitted prompts now show in the transcript instead of disappearing.
- Rust CLI: Scripts like Khmer no longer shift the rest of the row or break the scrollbar.
- Rust CLI: Wrapped lines of a user message now align with the start of its text instead of the prompt marker.
- Rewind in the Rust CLI now offers to restore files changed since the chosen message, and restores them.
- Rust CLI: Refreshing `/mcp` also reloads workspace connectors and no longer piles up requests or floods the transcript with errors.
- Refreshing `/mcp` still re-discovers MCP servers when workspace connectors fail to load.
- Rust CLI: Rejected `/mcp` toggles roll back only their own row with a warning, enabling no longer shows a status early, and plugin servers cannot be toggled.
- Rust CLI: `/mcp <name>` on a server that needs auth opens its login instead of an empty panel.
- Rust CLI: A viewed `/mcp` source that starts needing auth opens its login instead of an empty panel.
- Rust CLI: After an MCP login, the login panel shows `Connecting...` until `/mcp` reopens instead of going blank.
- `/mcp` no longer offers `Connect` on a source whose bootstrap failed.
- `/mcp` reports when connectors fail to load instead of saying nothing is configured.
- Rust CLI: Multi-line `/mcp` errors keep their line breaks instead of running together.
- Refreshing a connector after signing in no longer resets token stats and skill completions.
- Toggling a connector in `/mcp` no longer fails once the connector cache is over ten minutes old.
- `/mcp` shows tools disabled by the global `disabled_tools`/`enabled_tools` patterns as disabled.
- Plugin MCP servers show their session connection status and prompt for login when needed.
- Rust CLI: Starting a background process no longer flashes the full command in the loading spinner.
- Rust CLI: Pasting an image path into a `!` shell command keeps the raw path.
- Rust CLI: Resumed sessions show each attached image under the name its prompt gave it, and clicking it opens the image.
- Rust CLI: Scrolling no longer lags when an expanded tool group holds large tool outputs.
- Manual `!` shell commands stay in the transcript after an app-server restart or session resume on the experimental harness.
- Resuming a session imported from an older Vibe version no longer fails when its transcript carries embedded resource blocks.
- Rust CLI: Esc closes the open todo panel instead of rejecting a pending tool approval or question.
- Rust CLI: Web search and URL fetch results from the Unified harness render as readable sources and page text instead of raw JSON.
- Rust CLI: Web fetch and web search results trim blank edges and only make http(s) sources clickable, matching the Python CLI.
- Resumed Unified Harness sessions report older history, so clients can page past the latest 200 messages.
- Rust CLI: A malformed older-history reply warns about the failed load instead of silently ending paging.
- Update checks for uv tool installs now respect uv settings such as `exclude-newer`.
- Building Vibe from source without Rust now fails early with install instructions
- Wheel builds missing the bundled Harness Python runtime or Rust CLI now fail loudly instead of shipping a broken package.
- Rust CLI: Ctrl+C interrupts a running turn or teleport whenever the loading hint offers it.
- Rust CLI: The loading hint offers Ctrl+C to cancel a queued message whenever that is what Ctrl+C does.
- Rust CLI: Interrupting a prompt before the server starts its turn now interrupts that turn once it starts.
- Rust CLI: Ctrl+C rejects a pending tool approval or cancels an open question, as Esc does.
- Rust CLI: Ctrl+C exits on the first press after the app server crashes, as its notice says.
- Rust CLI: Pasting or dropping several files from Finder inserts one image placeholder or `@` mention per file.
- Rust CLI: Ctrl+V and `/paste-image` insert the images copied in Finder instead of their icon.
- Rust CLI: Image pastes are accepted when the backend can describe images for a text-only model.
- Rust CLI: A message holding the same image file twice is sent instead of failing to enqueue.
- Rust CLI: Pasted clipboard images are saved as `vibe-pasted-images/clipboard-<timestamp>.png`, like the Python CLI.
- Rust CLI: A rejected prompt shows the server's reason, not only the failing request.
- Failed connector tool calls now show the underlying cause (e.g. gateway HTTP 404, SSL error) instead of an opaque TaskGroup error.
- Rust CLI: Clicking a tool call group header no longer flashes a text selection before toggling.
- Opening a session over ACP now reports the app-server's field-level error detail (e.g. which transcript field failed validation) instead of the bare 'Invalid request parameters' protocol code name.
- Resuming a session no longer fails when its model is on a different provider than the configured compaction model.
- A session created by a newer Vibe resumes on an older one instead of failing to validate, and keeps the settings that older build cannot read.
- Overwriting a file shows what changed, instead of reading as a newly created file.
- Resuming a session whose transcript holds an @-mention no longer fails on embedded resources stored without a kind tag.
- Preserve pending permission prompts and running status when reconnecting to a chat.
- Teleport now resolves git at the session's workspace instead of the agent process's cwd, fixing 'requires a git repository' errors on eligible projects.
- Rust CLI: Edit and write tool results start collapsed and expand or collapse on click.
- Rust CLI: Expanded edit results show their diff again.
- Turns no longer crash with "Completed public history entry is frozen" when a backend reuses tool call ids.
- A new worktree session accepts its first message right away instead of after the worktree is created.

## [2.25.8] - 2026-09-23

### Added

- Rust CLI: support for configuring Vibe Code remote projects
- Clean up managed worktrees after archiving local sessions
- Archive local sessions so they can be hidden from active session lists
- Vibe Desktop now shows unseen indicators for local Code sessions that need attention or finish a turn
- Rust CLI: the live todo plan pins above the input, and Cmd+\ opens the full plan in a right sidebar.

### Fixed

- MCP servers declared by a plugin now start, so the tools they carry are callable in the session
- Rust CLI: Support sessionless MCP server add and remove commands from the shell.
- Rust CLI: File completions respect the caret, preserve surrounding text, and allow directory descent.
- Rust CLI: Filter MCP servers and connectors with / in the MCP browser.
- Text selection, copying, and scrolling in trusted-folder prompts.
- Rust CLI no longer renders raw ANSI escape codes from tool output as garbled text.
- Rust CLI: Pasting into an interactive question now lands in the free-text answer box instead of the composer.
- Rust CLI: Selecting transcript text while an interactive question is open now highlights and copies it.
- Rust CLI: The question text, its options and the waiting row are now selectable with the mouse while a question is open; the option prefix (cursor, numbering, checkbox) is never selected or copied.
- Rust CLI: Releasing a selection while a question is open now flashes the `Copied` inline notice, and only when autocopy is enabled.
- Rust CLI: Selecting text while a question without the free-text row (`hideOther`) is open now anchors from every box row instead of none.
- Rust CLI config editor now clearly identifies each setting's source and save layer
- Rust CLI config editor keeps the caret visible at exact-width line endings
- `/leanstall` and `/unleanstall` now work on the unified backend instead of failing
- `/leanstall` and `/unleanstall` no longer crash the TUI on the unified backend
- Uninstalling the agent the session is running switches it back to the default agent on the unified backend
- Rust CLI exits cleanly when its terminal disconnects.
- Rust CLI: toast text can be selected and copied without dismissing the toast
- Rust CLI: preserves transcript ordering when session snapshots arrive
- Rust CLI: the what's-new banner is dismissed by the first prompt instead of staying pinned at the bottom
- Org-enforced configuration now applies when a Unified Harness session opens
- Enforced allowed-model policies now match canonical model names
- Show model-policy warnings when enforced configuration arrives at startup
- Reject enforced model policies that match no configured models
- Unified Harness: subagents defined in `~/.vibe/agents` or `.vibe/agents` can be spawned again
- Unified Harness: an agent that names its own `system_prompt_id` runs on that prompt instead of the default
- An agent file the harness cannot honor is reported instead of disappearing silently
- Switching to an agent before the first message now applies its prompt, not just its tools
- Relative path allowlists no longer authorize files just because the path ends with the same suffix.
- Shell command wildcards no longer skip outside-workdir path checks.
- Legacy parent-folder grants no longer cover nested descendants, so some outside-workdir accesses may ask for approval again.
- On macOS 26 and later, the native harness no longer fails to load with a 'mis-aligned LINKEDIT string pool' error.
- MCP OAuth login no longer fails after the browser callback on servers that issue a client secret (e.g. Supabase)
- Abandoned MCP OAuth logins now time out and release the loopback callback port instead of blocking later logins until exit
- Outside-workdir approvals now apply to the referenced file or, for a folder, its full tree.
- Scrolling the Rust CLI transcript no longer stutters on long sessions with large edit diffs or file bodies.
- The todo list now updates while the agent is running a `run_typescript` program, instead of staying frozen until the program finishes.
- Unified Harness: restore lazy injection of subdirectory AGENTS.md docs on read_file, matching the legacy harness

## [2.25.7] - 2026-09-22

### Fixed

- Allow /teleport with Vibe and workspace API keys, including free accounts, without an internal feature gate.
- Explain which API keys to use when teleport rejects a Codestral key.
- Warn when managed configuration contains removed Vibe Code settings.
- On Windows, opening a session that is already open in another process reports 'Session is already open' instead of a raw permission error.
- On Windows, idle-session cleanup no longer mistakes a session held by another process for an idle one.
- Automatic project context no longer runs repository-configured Git clean or process filters.

## [2.25.6] - 2026-09-21

### Added

- Attach images while running a model that cannot see them: under `--experimental-harness`, any vision-capable model on the active model's own provider describes them for the agent. Set `vision_model` in `config.toml` to override that choice or to use another provider.

### Changed

- Vibe packages now bundle the Unified Harness Runtime
- Described UI and design screenshots now include a layout contract — regions, colors, typography hierarchy, and recurring components — so the agent can rebuild them.
- VS Code narration now plays through the ACP subprocess (PortAudio) instead of the webview AudioContext, following the system default output device mid-playback

### Fixed

- Invalid MCP server tables now show actionable configuration guidance instead of a traceback
- Concurrent Vibe sessions now merge their prompt history instead of overwriting each other.
- Submitting a prompt no longer pauses the UI on history file I/O.
- The session no longer freezes for good when a burst of subagents finishes at the same time
- Path completion no longer inserts outdated suggestions while searching.
- ACP integrations now preserve Windows MCP executable paths containing spaces and backslashes
- Picking a model and a thinking level together no longer leaves that model's configuration unwritable when the model came from a rollout.
- A session reopens on the thinking level it ran with, instead of the level another session left in the configuration.
- Secure Git fetches no longer trust inherited Git configuration path overrides.
- Repository worktree configuration can no longer rewrite validated Git fetch URLs.
- Untrusted checkouts can no longer choose the SSH client or Git hooks used for approval-free fetches.
- Secure fetches reject encoded network file paths, checkout-controlled credential helpers, and repository HTTP configuration.
- Risky options, output operands, repository hooks, and shell redirections on otherwise read-only commands now require approval.
- Git-reader approvals are scoped to one repository and cover repeated commands and remerge diffs.
- Interactive pager input now requires approval on PowerShell and when session metadata cannot be verified.
- `/mcp login` fails loudly when a server never issues an OAuth challenge, instead of reporting a false success with no token
- Opening a session is faster on machines with many git worktrees: listing them no longer re-inspects each one, and the composer's model and approval-policy pickers no longer wait for the session to resume.

## [2.25.5] - 2026-09-18

### Added

- Subagent conversation history is readable through the owning parent session
- Configurable live subagent status and read-only transcript switching from the interactive prompt
- `--experimental-harness` sessions can track todos, shown as a pinned line under the input and in full on `/todo`, and keep a per-session scratchpad whose notes are re-stated to the agent after the conversation is summarised.
- Turn an installed skill on or off from the `/skills` browser without removing it.
- Skill authors can mark skills as explicit-only, keeping slash invocation available while preventing model-initiated loading.
- `vibe mcp add --allow-insecure-http` and `/mcp add --allow-insecure-http` opt into plaintext http:// MCP servers on non-localhost hosts, such as a server on the LAN.
- Tool telemetry events now carry approval_source (config/smart/user/bypass/never) to distinguish how a tool call was authorized.
- Press `r` in the MCP servers & connectors panel to refresh the list on demand.
- Connectors view now links to Studio to add more connectors, pre-scoped to your org and workspace.
- Local app-server sessions now persist and expose their latest accepted user interaction timestamp for downstream session resources.
- Unified Harness app-server sessions can now be pinned, and remember it across restarts.
- Scheduled loops (/loop) are now available in the Vibe VS Code extension with a panel UI for creating, listing, editing, and canceling recurring prompts.
- Vulnerability disclosure guidance and private reporting instructions in SECURITY.md.
- /teleport now works under --experimental-harness

### Changed

- The Unified Harness is no longer labeled "experimental"; `--legacy-harness` is the documented escape hatch back to the legacy Python harness.
- Sessions with OAuth MCP servers configured start faster: fewer and overlapping keychain reads.
- Approving a shell command with a variable expansion now covers the next call that differs only in the expansion.
- Switched the audio engine to miniaudio to improve stability and performance of voice recording and playback
- Connectors are listed and titled by their display name, falling back to the connector name.
- Removed the local Cargo build job cap that limited editable builds to 2 jobs, restoring full parallelism for local harness builds.
- Admin-managed config now enforces the individual keys it sets inside `session_logging`, `project_context` and `experiments`, rather than the whole group. Keys an admin does not set are taken from the user's own config instead of being reset to defaults.
- A model change requested while a turn is running is now accepted and applied at the next turn boundary, instead of being rejected.
- The Vibe CLI now sends a dedicated `MistralAI-VibeCLI/<version>` User-Agent header on MCP HTTP requests, letting the connectors gateway distinguish Vibe CLI tool calls from other MCP clients.

### Fixed

- Images attached to text-only models now fall back to file links instead of failing the turn.
- Worktree sessions now tell the agent about the worktree working directory instead of the original checkout.
- Subagents no longer prompt for tool permission when the parent session is in auto-approve mode under the Unified Harness
- Workspace trust decisions over ACP now require a session and can only target its working directory.
- The experimental unified harness can now record the IDE's workspace trust decision.
- Keep skills with invalid invocation policy metadata explicit-only instead of exposing them to the model.
- Creating or cleaning up a worktree no longer runs the repository's own git hooks (such as post-checkout) or its fsmonitor command.
- Show retrying status during transient provider failures.
- Cancelling a turn no longer hangs when the interrupt wedges server-side, and an interrupt that is taking unusually long now warns with the force-quit hint instead of leaving you staring at a silent "Interrupting" spinner.
- Message sending after resuming pre-existing sessions that use connectors
- Attaching an image from outside the workspace (e.g. ~/Downloads) in a fresh session no longer fails with 'Image file is outside the workspace or session attachments'.
- Existing session logs are restricted to owner-only permissions when Vibe starts.
- Vibe's home directory and the logs inside it are now accessible only to the current user.
- Tool telemetry events now carry the actual approval decision (execute/skip) and approval type (always/never/ask) instead of always None.
- MCP and connector tool calls now respect the permission system: they honor each tool's configured permission, ask before running by default, and remember your approval for later calls.
- The enabled_tools and disabled_tools config globs now apply to MCP tools, not just connector tools.
- `session_logging.enabled = false` is honoured again on the Unified Harness: the conversation and its attachments no longer land in the session save directory, the session log summary reports that logging is off, and `--continue`/`--resume` are refused with the same message the legacy backend gives.
- Hooks now run inside subagents on the experimental harness, instead of being silently skipped.
- `pre_tool` and `post_tool` hooks now run for the `skill` tool, which previously took no hooks at all.
- Hook commands using pipes, `&&`, redirects, globs or `$VAR` now run through the shell.
- A hook's `match` now matches the tool the model actually calls, including `edit` and MCP tools.
- Unified Harness now injects the current git branch, status, and recent commits into the system instructions, matching the legacy backend
- Shell approvals no longer widen to cover a different program, subcommand, custom shell, or environment.
- Shell approvals no longer cover side-effecting options that the command's guardrails gate.
- Approving a guardrailed command whose argument the shell could not read no longer approves the same command with a different one.
- A shell call that can only be approved as written -- a redirect, a heredoc, a command the shell could not read -- is no longer covered by a wider approval for the same program.
- A permanent approval a tool's allowlist cannot express is kept to the session instead of written there, and now says which scopes it kept.
- Saving a setting while another part of Vibe reads the same config file no longer fails the request
- Starting a turn after an enqueued first message no longer fails while a worktree is being prepared.
- Agent and experiment updates no longer conflict with a worktree setup turn the UI already shows as running.
- Stopping a worktree setup turn now runs the next queued message.
- A dropped first-turn response no longer blocks later turns while a worktree is being prepared.
- A dropped stop response no longer leaves a worktree setup turn stuck.
- Creating a loop via /loop no longer fails with an opaque "Internal error"; app-server errors are now surfaced with their actual message.
- `/mcp login` now recovers when a stored OAuth token refresh fails transiently (e.g. the server returns 5xx); it discards the stuck credentials and retries a fresh authorization instead of failing every retry.
- Shell commands using line continuations now require approval.
- `sort --files0-from` now requires approval before reading listed files.
- Teleport no longer runs repository-configured external diff or text conversion helpers when preparing diffs.
- Teleport no longer runs repository-configured file-monitor hooks when preparing diffs.
- WebFetch now requires separate approval before following redirects to another origin.
- Vibe no longer runs a project-local Git executable during automatic repository inspection.
- Config layers now merge key by key, so setting one nested value through an environment variable or a project file no longer discards the rest of that group.
- Reopening a session now restores the model that was picked last, not the one the last turn started with.
- Changing the model in the CLI no longer stops the session's live display.
- Smart approve now asks you to confirm a risky action you requested, instead of blocking it repeatedly and giving up.
- Commands that discard output, such as `ls 2>&1` or `make >/dev/null`, no longer ask for approval. Redirections that write to a file still do.
- Smart approve no longer asks you to confirm deleting a file the agent created earlier in the same session.
- Smart approve no longer prompts when a tool only reads `.vibe/` or `.git/` configuration; it still asks before writing one.
- Smart approve no longer overrides your permission rules: a command your rules had already gated is no longer auto-approved.
- Smart approve now reclassifies each risky call instead of reusing an earlier decision, so revising your instructions mid-session takes effect immediately.
- Keep a subagent's initial instruction visible after long transcripts
- Crash when the subagent list updates while a row is highlighted
- Escape now returns from a subagent transcript to the main conversation
- Quit confirmation no longer leaks after leaving a subagent transcript
- Clearing or resuming no longer races subagent transcript refreshes
- Resumed sessions and tool approvals no longer stall when notifications arrive
- Providers configured without an API key environment variable — local or self-hosted model servers — run again on the Unified Harness instead of failing every turn with a missing MISTRAL_API_KEY error.
- A provider error on the Unified Harness shows the provider's own explanation again, such as "model is overloaded" or "context length exceeded", instead of only the HTTP status line and the request URL.
- Queueing a message on a Unified session no longer risks killing the app server when the queue change arrives on a session state update.
- Opening a session and loading the session list are much faster on machines with many linked checkouts: reads no longer resolve plugins, MCP servers and connectors they never use, and Desktop asks for a project's sessions in one request instead of one per checkout.

## [2.25.4] - 2026-09-12

### Fixed

- Connector discovery excludes raw HTTP connectors that do not support MCP tools.
- A single invalid connector no longer prevents the rest of your connectors from loading; an individual tool with an oversized schema is dropped on its own, and accounts over the connector cap keep a bounded catalog instead of loading none.
- Automatic session titles use the active model on custom Mistral endpoints.
- Smart-approve now appears in the Vibe Desktop mode picker when enabled via its rollout, and a background refresh no longer drops it.
- ACP clients (Zed/JetBrains) always list the active mode, so a session can never get stuck on a mode missing from its own list.
- Smart-approve now escalates to a confirmation prompt when a risky action is requested again, instead of only blocking it, and shows the reason it is asking.
- Auto-approved calls no longer read as warnings: the reason smart-approve let a call run is shown as a note rather than a warning.
- `@` file mentions now resolve against every workspace root, including `--add-dir` ones.
- A `@` mention outside the workspace no longer rejects the whole message; it stays plain text and the read tool can still ask for it.
- `--add-dir` no longer drops the working directory from the file tools' workspace roots.
- Shell permission checks now require approval for risky syntax and command options that could bypass workspace and denylist controls (CVE-2026-87984, CVE-2026-87985, CVE-2026-87986, CVE-2026-87987, and residual CVE-2026-87988 variants).

## [2.25.3] - 2026-09-11

### Added

- New `/branch` command forks the current conversation into a new resumable session, leaving the current session unchanged. Resume the copy in another terminal with `vibe --resume <id>`.

### Changed

- Bump the local harness runtime to v0.4.5.
- Make @ file mentions use Git-aware discovery and accept standalone pasted files and folders.

### Fixed

- Retained chats remain readable and restore their worktrees when work resumes.
- New session logs are no longer readable by other users on POSIX systems.
- AGENTS.md instructions now load into the system prompt under the experimental unified harness.

## [2.25.2] - 2026-09-10

### Added

- VS Code extension: debug submenu with log level picker, open log file, and a togglable session status panel showing agent statistics (steps, tokens, tokens/sec, context, cost)

### Changed

- Open the session picker faster by building the merged session listing once per cursor walk instead of on every page.
- Renamed `SessionBackendKind` literals from `"python"`/`"rust"` to `"legacy"`/`"unified"` to match backend identity naming.

### Fixed

- An "always" permission grant that fails to reach `~/.vibe` now warns instead of passing silently: `ConfigOrchestrator.set_field` returns its errors rather than raising, so an ignored failure looked exactly like a successful write and the next session asked again with nothing to explain why.
- Steered prompts now preserve their host-provided display content in app-server session history.
- Preserve the selected permission mode when a session starts in a worktree.
- Managed worktree creation, attachment, and retention cleanup are serialized across processes, and stale reservations are recovered safely.
- Stop dropping a session from the picker when it is touched while paging through the list.

## [2.25.1] - 2026-09-09

### Added

- Desktop keeps 15 recent managed Code worktrees by default, configurable in Local Coding settings; cleanup skips active, dirty, untracked, or unpushed worktrees.
- Background process tools (process.start, process.stop, process.output, process.list, process.write) now show the command or process ID in the call header and a typed result widget instead of raw JSON.
- Tool call groups now fold into a single compact summary line by default. Click to expand the full list. Ctrl+O toggles all groups and result bodies. The summary shows present-tense labels while running (e.g. "Running commands") and past-tense when done (e.g. "Ran commands"). File edits and writes are included in the fold.
- Show a loading spinner in the conversation while `/reload` is in progress
- A risky call is returned to the model to self-correct rather than interrupting the human, escalating to an approval prompt only after a streak; no failure path auto-approves
- Experimental `experimental_enable_tab_status` config option: shows `>>` (running) and `?` (waiting) indicators in the terminal tab title.
- New built-in `worktree` plugin with a skill for creating, reusing, and cleaning up git worktrees under $VIBE_HOME/worktrees.

### Changed

- The invalid API key error now names where the key came from (`env var MISTRAL_API_KEY`, `the keyring`), so a shell-exported key shadowing the one saved at setup is visible.
- Optimized resource usage when running the full test suite.
- The `vibe` and `skill-creator` skills now reach a session as skills of the shipped `vibe` plugin, so they are offered once, as `/vibe:vibe` and `/vibe:skill-creator`.
- Bump harness to v0.4.3
- Vibe Desktop can create local projects from any existing folder.
- Background LLM session titles are now off by default. Set `session_logging.generate_titles = true` to re-enable them.
- Vibe CLI shows the output of a `!` command directly in the timeline: it is neither folded behind its own toggle nor gathered into the summary line that folds the agent's tool calls. Shell calls the model makes still fold, as every other tool result does.
- The `/plugins` detail view now leads with Author and Version, then the description, then Location (renamed from "Installed from"), Scope, Format, and Pinned.
- The `/resume` session picker now shows an animated loading indicator while saved sessions are discovered and waits briefly before loading a highlighted session preview, keeping rapid keyboard navigation responsive.
- A session that asks for a worktree now starts in the repository and moves into the worktree once `git worktree add` lands, so the session exists from the moment the prompt is sent instead of after the checkout. Only its first turn waits.

### Fixed

- Worktree sessions retain access to attached images and files.
- Pinning or removing a shared skill now republishes this repository's claims, so another repository's cleanup no longer deletes a skill you just added.
- Removed unauthenticated debugpy listener on localhost:5678 that was activated by `DEBUG_MODE=true` under `vibe-acp`
- A rejected API key no longer offers `/retry`, which could only fail again with the same key.
- Path autocomplete now prioritizes matches beneath an explicitly typed directory prefix in large repositories
- GrowthBook rollouts set only via a feature's default value now take effect (previously ignored)
- GrowthBook boolean feature flags now take effect, not just string on/off values
- Cached experiment variants are no longer dropped to defaults on cold start or resume
- Stop the CLI from dumping a traceback on exit when the app-server connection drops during shutdown (a failed reconnect/resume no longer crashes the event listener).
- Built-in plugins are no longer listed under "Not loaded" in `/plugins` with "Plugin namespace 'vibe' is reserved". Only a built-in may claim the reserved `vibe` namespace, but the re-resolve a session's plugin bind performs was re-reading every checkout at project scope, so the shipped `vibe` plugin was dropped from every session.
- Tool call group icon now reflects the status of the last call in the group instead of the worst (any failure no longer overrides a later success)
- Individual failed tool call indicators stay grey (muted) when a later call in the same group succeeds, instead of escalating to red
- Tool group and individual tool call indicators now show a blinking square while running, then a colored dropdown triangle when settled
- App-server validation errors now name the offending field and reason instead of only "Invalid request parameters".
- The auto-generated session title now waits for the first turn to complete and ignores the assistant's process preamble, so it names the actual task (e.g. the real subject of a linked issue) rather than an opening line like "I'll explore the codebase"
- Session titles now generate and refresh while a turn is still running — including long, tool-heavy turns that emit few assistant messages — instead of only when the turn ends or is interrupted
- A `!` command that exits non-zero (or is interrupted) now shows what it printed. Only the exit status was reported before, which hid the stderr explaining it.
- User-scope plugins (`~/.vibe/plugins/`) were shown as `project` scope in `/plugins` because the bind-time resolve collapsed all staged checkouts to project scope. Scope is now preserved from the original discovery.
- Smart approve now runs its classifier on the fast Mistral model regardless of the session's active model, including when you switch into the mode mid-turn; a session on another model (e.g. a non-Mistral provider) sent the classify call to the wrong endpoint, so every gated tool call came back unverifiable and prompted instead of auto-approving
- The smart-approve pre-check no longer fast-approves content-dumping git commands (`git diff`/`show`/`blame`, `git log -p`, `git status -v`); they defer to the classifier so a secret shown in a diff is not auto-read
- The smart-approve pre-check no longer fast-approves a secret path hidden behind a `cd` prefix (e.g. `cd ~/.ssh && ls`); the secret scan now reads the whole command, not the part after the `cd`
- The classifier now runs the fast model with deterministic decoding (temperature 0, thinking off) regardless of the session, so a thinking session no longer sends a thinking request to the small model and escalates every gated call
- A subagent's classification event under smart approve is now forwarded to telemetry like a top-level one, instead of being applied as a subagent state update — which had dropped the subagent's events from the main-agent stream
- Smart approve no longer classifies `ui.ask_user_question`; asking the user a clarifying question is the escalation channel itself, so it always runs instead of paying a classifier round-trip, being deny-and-continued, or escalating to an approval dialog to ask
- Starting with `--smart-approve` now keeps the mode in the Shift+Tab cycle for the whole session; it was selected at launch but dropped out of the cycle after switching to another mode, so you could not switch back to it
- Switching agent mode mid-turn now re-gates MCP/connector tools too: leaving smart approve stopped asking for built-in tools but kept classifying every connector call because the mid-turn config graft dropped `provided_tool_mode`
- "Approve for session" on an MCP/connector tool under smart approve now covers the whole tool instead of the exact arguments, so calling the same tool with different arguments no longer re-prompts (built-in tools keep their per-call resolver scope)
- Resuming a session created by a newer version of Vibe now shows a clear message to restart with `--check-upgrade` and update, instead of an internal store-format validation error.
- Hook commands run without a shell to prevent injection via hooks.toml

## [2.25.0] - 2026-09-03

### Added

- `/skills` browser for session skills, with search and filter; shared skills sync on session start. Experimental, off by default.
- Browser SSO completes behind split-horizon reverse proxies; opt-in `browser_auth_allow_origin_rewrite` rewrites sign-in/poll URLs onto configured origins
- Discovery of Mistral's built-in web-search connector
- Plugin-declared MCP servers in `/mcp`, tagged with their plugin and authenticatable via `/mcp login`; a pending login is announced at session start
- Connectors (Notion, Linear, Slack, GitHub, Gmail, Google Calendar, Drive) in ACP
- ACP elicitation-form clients can answer `ask_user_question` and `exit_plan_mode`
- Session-scoped model pinning for resumed conversations
- `vibe update` to check for and install a newer release

### Changed

- Connector discovery skips unsupported protocols
- `agents/list` no longer requires a session id
- Prompt queueing runs through the app server with select, edit, remove, pause, and resume controls
- `/skills` browser groups by scope, fits rows to width, and pages long lists
- `vibe --yolo` selects the `auto-approve` profile (cyclable with Shift+Tab; blockable via `disabled_agents`)
- A plugin MCP server whose name collides with an `[[mcp_servers]]` entry is dropped with a warning instead of inheriting the configured credential
- `/config` saves to user config by default; Tab cycles user / session / (trusted) project target
- Vibe CLI sends queued prompts as a single turn; Desktop keeps turn-by-turn
- `/mcp` title marks an in-flight background refresh

### Fixed

- Pruning cached skills preserves versions pinned by other repos
- Approved file operations act on the cleared path, preventing symlink redirection outside the project; approved writes outside the project execute
- Onboarding crash on a malformed `browser_auth_api_base_url` port
- Split-horizon account and re-signin reach the connector origin and adopt tenant domains from `/whoami`
- Multi-line tool descriptions (remote MCP, connector, plugin) no longer break `/mcp` layout; rows render the first line only, `[source]` prefix stripped
- Mode indicator reflects the effective tool-approval bypass (`--yolo`, `--auto-approve`, `bypass_tool_permissions`)
- Builtin `vibe` skill no longer recommends the removed `/terminal-setup` and now documents `/copy`, `/paste-image`, `/remote-project`
- Context gauge drops the discarded conversation immediately after `/clear` and `/compact`
- `/config` shows and edits the active model's effective auto-compaction threshold, preserving org-enforced global locks
- Session event stream no longer crashes on a JSON-Patch `move` from a field relocation
- `/mcp login` no longer probes with a bare GET (405 before credentials); for a plugin server it sends the plugin's declared headers and uses its own URL, not a same-named `[[mcp_servers]]` entry from another session
- Toggling an MCP row the app server refuses to change shows a notice instead of ending the session
- `/mcp add` under a plugin-owned name takes the name immediately for the configured entry
- `/mcp` refresh reconnects plugin servers, not just configured ones
- Same-named plugin MCP servers each get their own `/mcp` row with their own status and tools
- Adding then removing an `[[mcp_servers]]` entry under a plugin-owned name no longer strands the plugin's server
- A second session no longer drops the first's plugin servers or `[[mcp_servers]]` entries; each session's configured servers are its own
- A server whose name another session shares no longer gets that session's credential deleted on identity mismatch
- Context-window indicator updates on model switch without a restart
- Failed queue merge no longer leaves a ghost prompt; rewind targets the merged turn's real history entry and survives removing the first queued prompt
- Connectors/MCP panel auto-sizes to content instead of a fixed 50vh
- `/mcp` no longer paints a failing-discovery source or unlinked connector as enabled before it comes up
- Crash on closing the app while a turn is streaming
- Loading spinner keeps its "Interrupting" label in the pre-surface gap
- Closing the resume picker mid-load no longer crashes with `NoMatches`
- Invalid active model falls back to the current default; the banner model refreshes after clearing a session
- Account refresh no longer overwrites third-party provider settings on a concurrent model change
- Rewind into a new session and rewind-in-place while resyncing no longer redraw stale turns
- `/mcp` opens from cache and waits 60s before refreshing; HTTP setup runs outside the UI loop
- System trust store respected during browser sign-in
- A message sent while idle or right after interrupting no longer flashes as queued and shows the loading indicator immediately
- Escape-to-interrupt updates the status immediately; Escape+Enter to restart a queued turn no longer drops the Enter; Escape just as a turn finishes no longer stalls the next message

### Removed

- Devstral Small (`devstral-small-latest`) from the default models list; stale sparse config overrides migrated automatically

## [2.24.5] - 2026-08-27

### Added

- Fuzzy search in the MCP servers and connectors browser

### Changed

- Faster startup through additional lazy imports and deferred schema builds

### Fixed

- Trust prompt is skipped when `--worktree` or `--trust` already grants access
- Links are normalized before opening to prevent broken clicks
- Themes apply correctly at startup
- Retried Mistral responses are released back into the connection pool


## [2.24.4] - 2026-08-26

### Added

- LLM-generated session titles and terminal title
- Queue selection and edit mode for queued messages
- Git info is shown in the session header

### Changed

- Model connections are reused across tool turns for faster responses

### Fixed

- `/mcp login <connector>` routes to the connector auth flow
- Rate-limited calls retry with adaptive backoff and pacing
- Model retry state stays authoritative across clients
- Loading nix-managed skills through a symlinked `SKILL.md` no longer freezes
- Chat-completion connections are closed to avoid pool timeouts


## [2.24.3] - 2026-08-20

### Added

- Slash commands and setting pickers can be used while the agent or a command is running
- The process is named "Vibe CLI" and the bottom bar shows its PID

### Changed

- Models are shown by display name instead of the raw config alias
- Python dependencies updated to clear known security advisories

### Fixed

- Connector bootstrap failures are surfaced instead of reporting no connectors


## [2.24.2] - 2026-08-18

### Added

- In-app session picker with live preview
- `/log-level` command for runtime log-level control
- `/retry` is exposed to ACP clients
- Created worktrees are shown in the transcript
- Worktrees are cleaned up when their local session is deleted

### Changed

- Faster startup: the TUI renders before session initialization and imports are deferred
- Faster session resume
- Edit and read tool headers show paths relative to the current directory
- Admin config fetch retries with exponential backoff
- Custom tools are flagged as deprecated

### Fixed

- New worktrees branch from the remote default instead of local HEAD
- Configured temperature is respected for reasoning models
- Thinking setting updates correctly for routed models
- Path picker stays open on `/` and supports `../` traversal
- Escape sequences in command output no longer flood the input box
- Live tool-permission bypass propagates to child agent loops
- Managed shell output is no longer sent to the LLM twice
- Adding a tool to the allowlist keeps the default allowlist
- OpenTelemetry traces are sent to the correct endpoint


## [2.24.1] - 2026-08-11

### Added

- Inline ghost-text completion for mid-prompt skills
- `/clear` and `/new` accept an optional first prompt and show the resume id
- Compacted conversation history is preserved
- OpenTelemetry tracing configuration is now available

### Changed

- Default agent renamed to `ask` and defaults to accept-edits
- Auto worktrees are named with a model
- Faster resume by deferring sub-agent instantiation

### Fixed

- Surface MCP server startup failures to the user
- Text selection is now visible in the chat input
- Provider reasoning is replayed verbatim
- Detect and retry incomplete LLM streams
- Surface voice transcription errors instead of swallowing them
- Proactively refresh expired MCP OAuth tokens
- Theme switching is now responsive
- Crash on undo of a large multiline insert in the chat input
- Config modal headers stay visible on wrap, with a tighter layout
- Trusting the cwd no longer untrusts `<cwd>/.vibe`
- Home directory is no longer treated as a project root
- Explain the fallback when the configured default model is invalid
- Scope sensitive-file read grants and stop chat bypass
- Git Bash paths no longer create bogus `C:\c\...` directories on Windows
- Use POSIX separators when shortening home paths in display
- `/clear` resume hint gated on session persistability


## [2.24.0] - 2026-08-05

### Added

- Admin config layer for shared/enforced config that applies over user config
- "Default" (unpinned) model option in `/model` and `/config` to track the recommended model without pinning a specific alias
- Server-side default model routing via experiment, never overriding explicit pins
- LLM retries surfaced in ACP/VS Code conversations via `_session/retrying` notification
- Explore subagent can load skills
- Local sessions start in the selected worktree
- User and project config layers compose; trusted project config overlays user config instead of replacing it
- Startup duration telemetry (`vibe.startup`)

### Changed

- Experiment variants routed through the config schema; TOML/env/overrides now take precedence over GrowthBook assignments
- Autocopy: keyboard copy shortcuts give feedback, double/triple-click drag improved, and `autocopy_to_clipboard` documented

### Fixed

- Drag-and-drop of files into the terminal when unfocused (iTerm2, Ghostty)
- Subagent session handoff after compaction
- Stale `devstral-small` thinking setting migrated to off
- Noisy non-Vibe events dropped from Sentry
- ACP returns `max_turn_requests` stop reason instead of erroring on turn limit
- `/resume` listing speed no longer scales with total session count (persistent index)


## [2.23.3] - 2026-08-03

### Added

- `/retry` command to retry an interrupted response
- `/rewind` now lets you choose between forking and rewinding in place
- LLM retries surfaced in the UI and logs
- Read the config catalogue without an attached session

### Changed

- `/status` shows provider prompt-cache usage and discounts cached tokens from the session cost
- Native copy hint on the clipboard notice

### Fixed

- Refused config change no longer wipes the picker
- Git fsmonitor hook disabled in project context
- Signed reasoning blocks preserved
- Tab hint colored in config edit modal
- UPX disabled in the PyInstaller specs
- List formatting preserved when copying a selection from the TUI
- Duplicate approval widget prevented when callbacks overlap
- ACP usage update sent on session resume, fork, and new
- Context token display updated on session resume
- More frequent context window updates in ACP

### Removed

- Unreachable chat mode

## [2.23.2] - 2026-07-30

 ### Added

- Skill-creator built-in skill: a guided flow to author, update, and delete your own skills
- Browser sign-in can target a custom login domain for self-hosted or private-gateway deployments
- Session stats now track provider cache-hit (cached) tokens

### Changed

- Redesigned `/config` as a searchable, full-screen settings browser with typed edit modals and per-layer origin display
- App-server protocol extended and packaged as a standalone `vibe-app-server` binary for desktop integration

### Fixed

- Cached-token counts now reported in session stats instead of always zero
- Zed ACP packaging preserves symlinks by shipping `.tar.gz` archives
- `grep` result chips open the correct file and no longer leak absolute host paths into context (ACP)
- ACP `/rewind` truncates in place instead of forking
- Extra fields in the whoami response no longer rejected
- ACP session history sorted by recency
- Blank permission prompt and duplicated user message in the ACP/VS Code webview
- WhoAmI result again tolerates extra fields


## [2.23.1] - 2026-07-28

### Fixed

- Crash when `@`-mentioning a file, which aborted the turn


## [2.23.0] - 2026-07-28

### Added

- [A/B testing] OS-native managed shell tools
- `vibe mcp add` and `vibe mcp remove` commands to add and remove remote MCP servers without editing TOML
- Auto theme that follows terminal/OS appearance
- ACP project links surface for desktop integration
- Dense, grouped tool-call rendering in the TUI

### Changed

- Trust dialog now defaults to "Trust folder" and is simplified
- Tool descriptions compressed to reduce context bloat
- Smoother, faster scrolling in long conversations
- Fixed unnecessary textual relayout computation on constant-size animation frames, removing lag spikes
- Major internal refactor introducing a JSON-RPC 2.0 app server as the single runtime owner between delivery surfaces (TUI, `-p`, ACP) and the core engine, replacing direct `AgentLoop`/callback coupling with a typed, projected protocol

### Fixed

- Option+Left/Right word navigation in the chat input
- Unsigned thinking blocks dropped on backend replay
- SGR mouse protocol renegotiated when the emulator sends x10 bytes
- Crash on `/resume` delete confirmation
- Empty mapping treated as absent in CONCAT/UNION config merge
- `LC_CTYPE` used instead of `LC_ALL` in the bash tool environment
- Chunk text emitted before its tool call in the streaming loop
- Text selection guarded against detached widgets
- `OSError` on over-long `@`-mention autocompletion candidates
- MCP registry created when the first server is added via `/mcp add`
- CLI conversation ID preserved after teleport
- Data-retention link accessible to non-admins


## [2.22.0] - 2026-07-21

### Added

- `/new` command as an alias for `/clear`
- ACP review support: approve or revert agent changes from ACP clients, with live refresh

### Changed

- Full migration to ConfigOrchestrator for configuration handling
- Defaults now filled at merge time via `DefaultConfigLayer`; `config.toml` stores only user-set values

### Fixed

- `read_file` no longer prompts for approval on plan files in plan mode
- Benign Sentry noise suppressed (EIO, clean exits, broken pipe, transcription 401)
- Exception on unsafe configuration read

### Removed

- Teleport context summary flag


## [2.21.0] - 2026-07-17

### Added

- Registry skills content store and manifest for skill discovery
- Config schema exposed through ACP
- Checkpointer engine state model, owner union, and pending hunks

### Changed

- **[Breaking — hooks]** Hooks graduated from experimental; `hooks.toml` is now stable. Every hook `type` is renamed: `post_agent_turn` → `post_agent`, `before_tool` → `pre_tool`, `after_tool` → `post_tool` (the `hook_event_name` payload field is renamed to match). Update existing `hooks.toml` files accordingly.
- `@file` mentions now inject as `read_file` tool calls
- Telemetry routed through client-side redaction
- Models field migration from list to dict
- VibeConfig cutover prep with persisted-config read and orchestrator SSL parity
- Reduced feedback survey frequency for users who already responded

### Fixed

- Duplicate model aliases deduplicated instead of failing config load
- UTF-8 BOM stripped in `decode_safe`
- UTF-8 BOM stripped from `SKILL.md` before parsing frontmatter
- MCP server connection errors now surface in the TUI
- MCP discovery failures now surface in ACP sessions
- stdin content no longer discarded when `/dev/tty` is unavailable
- GitPython import deferred off the ACP startup path
- `@file` mention suggestions stretched to full width
- Blank line removed between approval options
- Connector tool permission content scrolls instead of cropping
- ConfigOrchestrator gained an explicit `copy()` for forking

### Removed

- `enable_experimental_hooks` config flag (and `VIBE_ENABLE_EXPERIMENTAL_HOOKS` env var); hooks now load unconditionally when declared


## [2.20.0] - 2026-07-13

### Added

- Warning when the Narrator is enabled without working audio output

### Changed

- Windows command prompt is now shell-aware
- Hardened bash tool permissions and cross-platform shell handling
- Rewind now triggers on a double `Esc` when the input is empty, with improved keybindings
- Teleports now include summarized context
- Renamed user plan labels (Teams → Team, Education → Student)
- `ask_user_question` selection now works via mouse and supports free-text entry

### Fixed

- More robust SSE streaming in the generic backend
- NoneType crash when stopping voice recording during a drain-timeout race
- Windows ProactorEventLoop teardown tracebacks on `/exit`
- MCP OAuth tokens are no longer dropped on transient refresh errors


## [2.19.1] - 2026-07-08

### Added

- Experimental managed bash tool for running and tracking shell sessions
- `--disabled-tools` CLI flag to turn off specific tools for a run
- Per-tool description overrides via `<tools-dir>/prompts/<name>.md`
- Setting to clear context when a plan is accepted
- Discovered `AGENTS.md` files are now surfaced during `read_file` tool calls

### Changed

- Reactive compaction with a dedicated summary fallback and stricter summaries
- User-invoked skills now load as a synthetic tool call
- Tool config now merges via deep merge
- MCP panel now refreshes silently in the background
- Debounced the agent-switch spinner
- Neutral color for keyboard shortcut hints
- Falls back to the first available model when the active model is unknown
- HTTP requests now honor CIDR notation in `NO_PROXY`
- History now loads lazily on resume, and session writes are off the event loop
- Faster startup by deferring heavy imports
- PII and identifying paths are now scrubbed from Sentry reports

### Fixed

- Rewind now happens in place instead of forking the session
- No longer includes pydantic URLs in error messages
- Text can now be scrolled while selecting at the chat bottom
- Click text selection is now scoped to word and paragraph
- DuplicateIds crash when the recording UI starts twice
- Git subprocess output is now decoded as UTF-8
- Corrected the truncated indicator position and removed a duplicate fetch link


## [2.19.0] - 2026-07-03

### Added

- `--worktree NAME` option to create or reuse a git worktree and run inside it
- Rewind support over ACP for both the agent and the host

### Changed

- Teleport URL in the CLI is now clickable
- Raised the Leanstral context limit
- Sentry auto integrations are now disabled

### Fixed

- Path prompt work is now offloaded from the UI thread
- StopIteration crash in `QuestionApp` when submitting an empty multi-select
- User message index now accounts for the deferred system prompt
- No longer reports benign Sentry noise (KeyboardInterrupt and destroyed pending tasks)


## [2.18.4] - 2026-07-01

### Changed

- Whole-line content now shown in the edit diff
- Declined or skipped tool calls now render as a muted square
- Auto-approve now works in lean mode

### Fixed

- Session resume with `--continue` now matches the resolved working directory
- Long tool call titles now wrap instead of being cropped
- Duplicate `mcp_servers` names in config are now rejected
- MarkupError crash when a tool error contained square brackets
- Teleport now uses the matched GitHub remote
- Raw compaction user messages are now preserved
- ACP now honors `default_agent` on new and resumed sessions
- Ambiguous teleport session creates are now retried


## [2.18.3] - 2026-06-30

### Added

- `j`/`k` navigation in selectable lists across the TUI (questions, theme picker, rewind, voice, MCP panels)
- `ask_confirmation_on_exit` config option to prompt before quitting
- Project-level `.vibe/config.toml` now persists config option changes

### Changed

- Consistent styling and casing for keyboard shortcut hints across the TUI
- `ask_user_question` now supports more than 4 options and questions

### Fixed

- No longer prompts to log in for disabled MCP servers
- Teleport diff no longer mutates the real git index


## [2.18.2] - 2026-06-29

### Added

- Sentry crash reporting for unhandled exceptions in the TUI (gated by `enable_telemetry`; off when telemetry is disabled)

### Changed

- Recoverable tool-call errors are now muted in the UI; only terminal errors render as a hard failure

### Fixed

- MarkupError crash when tool output contained square brackets
- OpenTelemetry chat/LLM spans missing after Mistral Python SDK 2.4.10+ telemetry opt-in gate


## [2.18.1] - 2026-06-26

### Added

- `/mcp add` slash command for adding OAuth MCP servers
- Petit chat animation idle pauses

### Changed

- Bare exit synonyms (exit, quit, :q, :quit) now treated as slash commands instead of prompts

### Fixed

- MCP OAuth login crash when keyring backend is un-loadable


## [2.18.0] - 2026-06-25

### Added

- Clickable URLs in web fetch and web search tool output
- Context window usage display in tokens at the bottom of the TUI
- Clipboard image paste support in the TUI (macOS)
- Max generated tokens set_config_option in ACP

### Changed

- MCP OAuth authentication UX improvements in `/mcp` panel
- Diff gutter and body split into separate widgets
- Faster UI startup with lazy heavy imports
- Improved connector performance with bootstrap caching

### Fixed

- macOS keychain access for Vibe credentials
- Standalone denylist incorrectly blocking commands with heredocs
- Copy selected text from prompt input and text areas
- Repeated keyring requests in Vibe Code
- Brew upgrade now always runs even when uv upgrade succeeds
- Terminal kill/release bounding for ACP to prevent hangs


## [2.17.1] - 2026-06-19

### Changed

- Commands in `/help` are now listed alphabetically in both the CLI and ACP
- `/teleport` is now always available and shows an explicit error when its prerequisites aren't met, instead of being hidden


## [2.17.0] - 2026-06-19

### Added

- `/mcp login`, `/mcp logout`, and `/mcp status` commands to authenticate OAuth-backed MCP servers from the TUI
- `vibe --check-upgrade` to force an immediate update check and exit
- `--yolo` as an alias for `--auto-approve`
- ACP now accepts inline image content blocks

### Changed

- API keys are now stored in the OS keyring instead of plain text
- Edit diff view now shows all replaced occurrences instead of just the first
- Completion popup now uses a two-column layout
- Chat messages now have right padding so text no longer collapses into the scrollbar
- Faster CLI shutdown by deferring resource cleanup on exit

### Fixed

- Skill autocomplete popup now dismisses after Tab completion
- Stdio MCP connections now persist across tool calls
- Retryable 5xx responses from the Mistral backend are now retried instead of failing


## [2.16.1] - 2026-06-16

### Added

- ACP workspace trust gated behind the `workspace-trust` client capability

### Changed

- `/resume` now opens much faster
- Startup update-failure message is now gentler and no longer alarms when an update can't be applied


## [2.16.0] - 2026-06-15

### Added

- Fuzzy search in slash command autocomplete
- Syntax-highlighted, line-numbered, theme-aware diffs for file edits

### Changed

- `/resume` now scopes the session picker to the current folder
- Clipboard copy confirmations now appear inline instead of stacking toast notifications
- ACP teleports now use the client title as the Vibe Code project name when no explicit project name is configured

### Fixed

- ACP max-output-token responses now stop gracefully with `max_tokens` instead of surfacing internal errors
- Context-too-long responses wrapped as HTTP 422 are now classified correctly
- SSE streams are parsed on CR/LF boundaries only, avoiding crashes on valid Unicode line separators in JSON strings
- CLI banner now shows the Free plan correctly
- Mistral backend no longer sends reasoning content when model thinking is off


## [2.15.0] - 2026-06-12

### Added

- **[Experimental]** `before_tool` and `after_tool` hooks: shell scripts declared in `hooks.toml` that fire around every tool call; hooks can deny the call, rewrite tool inputs, or append context to the output — enable with `enable_experimental_hooks = true`
- Message queue: messages typed while the agent or a `!bash` command is running are queued and shown above the input; Esc pauses the queue, Ctrl+C drops the last queued message (LIFO), Enter flushes the queue when paused
- Tool result output is now collapsed by default to keep responses scannable
- Common read-only shell commands (`ls`, `cat`, `pwd`, etc.) are allowed without approval by default
- Session deletion available directly from the resume picker
- `[mcp_servers.auth]` block in config for per-server MCP authentication
- Collapsed web tool output now shows the URL and search query at a glance
- `max_turns` support exposed over ACP via `set_config_option`

### Changed

- Compaction now re-injects prior user messages so the agent retains the original task goals across context resets
- **[Breaking — experimental hooks]** `post_agent_turn` retries no longer use exit code `2`; hooks must now exit `0` and return `{"decision": "deny", "reason": "..."}` on stdout to trigger a retry — exit code `2` is treated as a failure
- Model refusal stop reason is now surfaced to the user instead of stopping silently

### Fixed

- CLI UI no longer goes blank during app switches
- User messages are preserved correctly across repeated compactions
- Non-UTF-8 input is handled gracefully across all CLI surfaces
- `--resume` now shows history when launched from a dangerous directory
- Startup no longer crashes in unowned folders or when a git ancestor is unreadable
- Plain-string answers from `web_search` are handled without crashing
- NaN SGR mouse reports no longer leak into the chat input


## [2.14.1] - 2026-06-08

### Added

- `/teleport` slash command exposed over ACP, mirroring the TUI command for IDE integrations
- Startup prompt to install a pending Vibe update before continuing the session

### Fixed

- JetBrains IDEs no longer trigger a preemptive auth prompt over ACP and no longer drop terminal arguments
- Initial ACP slash-command advertisement is delayed so Zed registers commands like `/help` instead of rejecting them
- Built-in tool prompts no longer reference the removed `search_replace` name and now point to `edit`


## [2.14.0] - 2026-06-04

### Added

- Image attachments via `@`-mentions in the TUI for vision-capable models
- Session deletion, exposed over ACP as the `session/delete` extension method
- Browser sign-in now shows a copyable fallback URL when the browser does not open, so SSH and remote sessions can complete onboarding
- Toast notification when a `SKILL.md` file fails to parse instead of silently dropping the skill
- Trust prompt now proposes the git repository ancestor as a trust target
- `EnvironmentLayer` in the layered configuration, populated from `VIBE_`-prefixed environment variables

### Changed

- New tool-call format for `read` and the file `edit` tool
- `write_file` is now create-only and refuses to overwrite existing files
- Bumped `agent-client-protocol` to 0.10.1

### Fixed

- LLM calls now retry on network errors and timeouts (connection, read, write, remote protocol, timeout)
- Approval modal now sizes itself so the bottom of long tool-call payloads stays visible above the options block
- Banner connector count and `/mcp` panel ordering now reflect which connectors are actually usable and the user's enable/disable choices
- `disabled_tools` from runtime is merged with the TOML configuration instead of replacing it, and is enforced inside `ToolManager.get()`
- `shift+backspace` and `shift+delete` now work in the chat input
- Crash in the ACP `todo` plan-update handler when the model's tool call failed validation

### Removed

- Recursive search for nested harness files


## [2.13.0] - 2026-05-29

### Added

- `enable_system_trust_store` config flag to switch the shared SSL context to the OS trust store for corporate TLS / private CA setups

### Changed

- MCP HTTP transport now uses Vibe's shared SSL context so it honors `SSL_CERT_FILE` / `SSL_CERT_DIR` and the system trust store opt-in
- API key onboarding and plan-upgrade CTAs now link to the new Mistral Vibe Code extensions page
- Compaction summaries are now injected into the conversation instead of replacing it

### Fixed

- Crash during initialization
- VS Code extension promo banner now sits at the top of the conversation instead of being pinned above the input

## [2.12.1] - 2026-05-27

### Fixed

- VS Code extension promo link in the CLI banner now points to the renamed `mistralai.mistral-vibe-code` extension


## [2.12.0] - 2026-05-27

### Changed

- `/teleport` now uses the new Vibe Code Web sessions

## [2.11.1] - 2026-05-27

### Added

- Custom compaction prompts via the `compaction_prompt_id` config setting, resolved from `~/.vibe/prompts/` or `.vibe/prompts/`
- `--max-tokens` flag for programmatic mode (`-p`)
- ACP `_auth/status` and `_auth/signOut` extension methods so IDE extensions can show auth state and sign the user out
- Auth source assessment in `vibe.setup.auth` to classify the active credential source
- VS Code extension promo line in the CLI banner when launched from a VS Code, Cursor, or VS Code Insiders terminal
- `OverridesLayer` and `ProjectConfigLayer` for the layered configuration system

### Changed

- Programmatic mode (`-p`) no longer auto-approves tool calls by default
- Browser sign-in is enabled by default for Mistral providers; the `enable_experimental_browser_sign_in` flag is no longer required (stale entries are silently ignored)
- Compaction quality improved
- Refreshed user message styling and slash/teleport variants
- `/teleport` to Vibe Code Web now carries the working diff and last commit, matching the legacy teleport
- Reworded `/teleport` help and completion copy to say "Vibe Code Web"

### Removed

- Zed extension publishing job from the release workflow


## [2.11.0] - 2026-05-25

### Added

- Load skills from `~/.agents/skills` so they can be shared across agents
- Restore the textual theme selection system with an onboarding theme picker
- Surface unauthenticated connectors in `/mcp` with `needs auth` / `needs setup` labels and start the OAuth flow from inside the CLI
- Current date injected into the system prompt
- `minimal` system prompt variant for eval and training

### Changed

- Refreshed manual API key onboarding screen to match the new onboarding panel layout
- Newly discovered connectors are now disabled by default; existing user choices are preserved

### Fixed

- Preserve original line endings in ACP `search_replace`
- Show MCP/connectors count as `enabled/total` in the banner
- ACP grep tool displays the search path as a chip and no longer drops the filename


## [2.10.1] - 2026-05-20

### Added

- Pretty session titles that format `@mention` syntax for human-readable display
- Auto-emit `SessionInfoUpdate` on the first prompt so IDE session pickers reflect the title immediately
- End-to-end layered config read path with `TomlFileLayer`, `ConfigBuilder`, and `ConfigOrchestrator`

### Fixed

- MCP menu no longer shows `D`/`E` shortcuts in the detail view when there are no tools to enable or disable
- Parallel `bash` tool calls in ACP each render their own live terminal instead of racing on shared state


## [2.10.0] - 2026-05-19

### Added

- GrowthBook A/B testing layer with first system prompt experiment
- `--add-dir` flag to pull additional repository roots into a session
- `--no-autofill` flag for bump_version.py script
- TTY-keyed `--continue` scoping to current terminal
- Improved plan mode readability with live-editable plan display (Ctrl+G to edit)
- ACP dispatch user rating telemetry
- `enable_connectors` config flag to control connector availability
- Connectors migrated to public GA endpoints

### Changed

- Combine git subprocess calls in SessionLogger for improved performance by [@MichisGitIsKing](https://github.com/MichisGitIsKing)
- Indent assistant message content to align with other messages
- Deprecate retrying workflow status and expose retry source
- Drop consecutive user-message merging in LLM backends

### Fixed

- Share session permissions with subagents
- Bump pydantic-settings to >=2.13.0
- Avoid closing in-use backend on agent reload
- Slash commands broken when automatic IDE context is enabled
- Debounce tool approvals to avoid interrupting user typing
- Preserve newline style in search_replace
- Reset cursor position on up-arrow
- Remove hardcoded API key env var in websearch
- Fix whoami hardcoded url
- Pin dependencies in published wheel


## [2.9.6] - 2026-05-11

### Added

- Syntax-highlighted file diffs for `write_file` and `search_replace` in the IDE agent webview
- Spinner and loader for `!` (bang) command output
- `prepare release` script can resume after resolving merge conflicts

### Fixed

- Strip wildcard suffix when persisting bash allowlist patterns
- Build a combined SSL context for all outbound HTTPS requests
- Hide non-interactive tools from the LLM in ACP and programmatic mode


## [2.9.5] - 2026-05-06

### Added

- `/loop` command to run a prompt or slash command on a recurring interval
- `default_agent` config setting
- Telemetry instrumentation for the `teleport` command
- Logging environment variables documented in `--help`

### Changed

- `enable_telemetry` now takes precedence over `enable_otel`

### Fixed

- Non-retryable errors raised by sub-activities now correctly stop the retry when the agent loop runs inside a Temporal activity (deepens the 2.9.4 fix to walk the exception cause chain)
- Compacted session IDs displayed correctly
- Reload the history file before writing so parallel instances don't clobber each other
- `read_file` flagged as truncated when the limit is reached
- CLI loader left-alignment
- Default scroll sensitivity in the TUI restored
- Loosened the "no git commit" constraint
- Ensure `enable_telemetry` takes precedence over `enable_otel`


## [2.9.4] - 2026-05-05

### Added

- `/rename` command to rename the current session
- `feat: vibe.at_mention_inserted` telemetry event
- "Always allow" tool permissions persist across sessions
- Eager agent-loop warmup so `vibe.ready` telemetry fires sooner

### Changed

- `bash` (`!command`) bang commands run via async subprocess for better latency
- Bumped `mistral` SDK to 2.4.4
- Bumped `cryptography` to address upstream CVEs

### Fixed

- Preserve `non_retryable` flag on exceptions raised through `_chat` / `_chat_streaming`, so callers driving the agent loop from a Temporal activity can signal "do not retry"
- `/clear` no longer chains `parent_session_id` to the previous session
- `vibe.new_session` telemetry no longer fires when resuming a session

### Removed

- Windows ARM build artifacts (no longer published; required to bump `cryptography`)


## [2.9.3] - 2026-04-30

### Added

### Changed

### Fixed

- Fix textual version

### Removed


## [2.9.2] - 2026-04-29

### Fixed

- Teleport surfaces the latest GitHub connection status while polling


## [2.9.1] - 2026-04-29

### Added

- Connector OAuth authentication flow in `/mcp` menu
- `ConfigPatch` operation types for Vibe Code
- `extra_headers` field to `ProviderConfig`
- Structured metadata on ACP tool results
- `vibe.user_cancelled_action` ACP telemetry coverage
- `vibe.new_session` telemetry event emitted whenever the session is reset

### Changed

- Migrated default model to `mistral-medium-3.5`


## [2.9.0] - 2026-04-28

### Added

- Scratchpad directory for temporary working files shared with subagents
- `/copy` slash command
- Experimental hooks system with post-agent-turn lifecycle
- OpenAI Responses API adapter
- ACP session fork and session close support
- Thinking level picker in ACP CLI
- `--trust` session-only flag and fail-fast behavior in `-p` mode
- Opus 4.7 model support
- `ConfigLayer` for layered configuration resolution
- `~/.vibe/prompts` overrides for builtin prompts
- Enable/disable MCP servers and individual tools from `/mcp` menu
- Custom compaction instructions via `/compact`
- `vibe.ready` telemetry event
- Usage updates sent after every LLM turn for ACP
- Headless section in system prompt to prevent bad model behavior

### Changed

- Renamed `auto_approve` config to `bypass_tool_permissions`
- Increased feedback bar frequency with cooldown and TOML cache
- Feedback bar only shown when active model is Mistral
- Centralized telemetry metadata construction and wired through entrypoints
- Preserved stable session identity across compact/fork/rewind
- Filtered remote sessions by current user and deduped continue-as-new
- `--continue` now only looks for sessions of the current working directory
- Batched widget mounts and narrowed CSS selectors for UI performance

### Fixed

- Autocomplete popup height calculation for wrapped lines
- Autocomplete popup dismissed on tab completion and escape
- Double Ctrl+C/Ctrl+D required to quit instead of killing session immediately
- Context window overrun now shows a friendly error message
- `MallocStackLogging` error messages suppressed in CLI input
- `index.lock` leftover on interrupted deferred init
- Safe `find` commands allowed by default
- Session ID preserved when resuming sessions through ACP
- Usage updates sent after tool results instead of tool streams in ACP
- KV cache warming via x-affinity in count tokens


## [2.8.1] - 2026-04-21

### Fixed

- Fixed changelog and whats_new


## [2.8.0] - 2026-04-21

### Added

- Builtin skills system with self-awareness skill
- `cwd` configuration parameter for MCP stdio servers
- `/connectors` as alias for `/mcp` and `R` refresh shortcut in MCP browser
- `MergeFieldMetadata` and annotated merge strategy helpers for config schemas
- `vibe.request_sent` telemetry event fired before each LLM API call
- Model alias to `tool_call_finished` telemetry event

### Changed

- Deferred heavy init in subagents and ACP sessions to background thread
- Renamed `request_sent` telemetry fields and added `nb_prompt_chars`
- Sorted connectors in `/mcp` menu by connection state then alphabetically

### Fixed

- `/debug` command no longer throws
- Race condition in banner initialization dropping initial state

### Removed

- `/terminal-setup` command

## [2.7.6] - 2026-04-16

### Added

- `MergeStrategy` enum and merge logic for configuration
- `call_source=vibe_code` field in LLM request metadata
- "Other" task type for non-code requests in CLI prompt

### Changed

- Parallelized git subprocess calls during startup
- Extracted command registry and refactored skill resolution
- 1M context window and thinking budget max for opus
- Updated default telemetry URL to `api.mistral.ai`

### Fixed

- Markdown fence context loss causing streaming rendering problems
- Proxy chain URLs in `api_base` parsing

### Removed

- Alt+Left / Alt+Right key bindings from chat input

## [2.7.5] - 2026-04-14

### Changed

- Display detected files and LLM risks in trust folder dialog
- Text-to-speech via the Mistral SDK with telemetry tracking
- Deferred MCP and git I/O to background thread for faster CLI startup
- Made telemetry URL configurable
- Bumped Textual to 8.2.1

### Fixed

- Encoding detection fallback in `read_safe` for non-UTF-8 files
- Config saving logic cleanup

## [2.7.4] - 2026-04-09

### Added

- Console View for enhanced debugging and monitoring
- `/mcp` command to display MCP servers and their status
- Manual command output forwarding to agent context

### Changed

- Improved web_fetch content truncation for better readability
- Lazily load heavy dependencies to improve startup time
- Optimized folder parsing at startup using scandir
- Include file name in search_replace result display

### Fixed

- Stale configurations from subagent switch
- ValueError on OTEL context detach in agent_span
- Clipboard toast preview replaced with fixed text
- Only agents with type "agent" are loadable with --agent flag
- Made chat_url nullable in ChatAssistantPublicData
- Normalized OTEL span exporter endpoint
- Removed redundant permission prompts for parallel tool calls needing the same permission
- Removed bottom margin issue in UI
- Never crash before ACP server starts
- Use skill in recent commands via the up-arrow navigation
- Fixed loading order issues in vibe initialization

## [2.7.3] - 2026-04-03

### Added

- `/data-retention` slash command to view Mistral AI's data retention notice and privacy settings

## [2.7.2] - 2026-04-01

### Added

- Alt+Left / Alt+Right keyboard shortcuts for word-wise cursor movement in chat input

### Changed

- Refactored narrator into a dedicated narrator manager

### Fixed

- Broken build on Linux
- Errored MCP servers are now excluded from the banner count
- Improved bash denylist matching and error messages
- Command messages are now skipped during rewind navigation

## [2.7.1] - 2026-03-31

### Added

- ACP message-id support for reliable message boundary identification
- Reasoning effort parameter for supported models

### Changed

- Updated MistralAI SDK
- Updated ACP SDK dependency
- Refined system prompt wording and structure
- Reduced scroll sensitivity to 1 line per tick for smoother scrolling

### Fixed

- Non-standard HTTP 529 status codes now handled gracefully in error formatting and retried
- Text selection errors when copying from unmounting components
- Excluded "injected" field from user messages in generic backend

## [2.7.0] - 2026-03-24

### Added

- Rewind mode to navigate and fork conversation history

### Fixed

- Preserve message_id when aggregating streaming LLM chunks
- Improved error handling for SDK response errors

## [2.6.2] - 2026-03-23

### Changed

- Pinned agent-client-protocol dependency back to 0.8.1

### Removed

- Context usage updates via ACP

## [2.6.1] - 2026-03-23

### Changed

- Loosened agent-client-protocol version constraint from pinned to minimum bound

## [2.6.0] - 2026-03-23

### Added

- OTEL tracing support for observability
- Skill tool for managing task lists and workflows
- Text-to-speech (TTS) functionality
- Standalone --resume command for session picker
- BFS for vibe folders to improve startup performance
- List-based model picker for /model command
- is_user_prompt flag to Mistral metadata header
- Correlation ID in user feedback calls
- Current date added to system prompt in vibe-work
- TypeScript type inference for large tool outputs in vibe-work-harness

### Changed

- Updated agent-client-protocol to 0.9.0a1
- Changed inline code color from yellow to green
- Removed "You have no internet access" from CLI prompt
- Fine-grained permission system improvements
- Inject system certs into vibe-acp frozen binary via truststore

### Fixed

- Streaming for currently streamed message when switching agents
- Proper UI updates when tools switch current agents
- Space key functionality when holding shift
- Empty TextChunk not appended when reasoning has no text content
- Messages removed from user feedback event
- Bash allowlist/denylist activation on Windows
- Improved scrolling performance
- ACP error handling in webview
- Context usage updates sent via ACP
- Include `exit_plan_mode` tool only in plan mode

## [2.5.0] - 2026-03-16

### Added

- Dedicated theorem proving agent powered by leanstral, setup with /leanstall
- More advanced AGENTS.md support:
  - AGENTS.md in ~/.vibe/ folder for user-level agent instructions
  - AGENTS.md for subfolders and in parent folders
- Mistral Code API key info displayed in CLI banner
- Voice mode with real-time transcription support
- Parallel tool execution for improved performance
- Structured ACP error classes for better error handling

### Changed

- Bash allowlist/denylist now active on Windows
- Auto-completion relevance improved with better filename and path matching
- History navigation no longer filters by prefix
- Updated to Mistral SDK v2 import structure
- Removed `find` from bash default allowlist to prevent -exec abuse

### Fixed

- Improved scrolling performance
- Web search tool now infers server URL from provider config

## [2.4.2] - 2026-03-12

### Added

- Session ID included in telemetry events for better tracing

### Changed

- Skills now extract arguments when invoked, improving parameter handling
- Auto-compact threshold falls back to global setting when not defined at model level
- Update notification toast no longer times out, ensuring the user sees the restart prompt
- Removed `file_content_before` from Vibe Code, reducing payload size

## [2.4.1] - 2026-03-10

### Added

- `HarnessFilesManager` for selective loading of harness files, enabling SDK usage without accessing the file system.

### Changed

- Web search tool infers server URL from provider config instead of hardcoded production API
- `ask_user_questions` tool disabled in prompt mode

### Fixed

- Space key fix extended to all `Input` widgets (question prompts, proxy setup) in VS Code terminal
- Ruff isort/formatter config conflict resolved (`split-on-trailing-comma` set to `false`)

## [2.4.0] - 2026-03-09

### Added

- User plan displayed in the CLI banner
- Reasoning effort configuration and thinking blocks adapter

### Changed

- Auto-compact threshold is now per-model
- Removed expensive file scan from system prompt; cached git operations for faster agent switching
- Improved plan mode
- Updated `whoami` response handling with new plan type and name fields

### Fixed

- Space key works again in VSCode 1.110+
- Arrow-key history navigation at wrapped-line boundaries in chat input
- UTF-8 encoding enforced when reading metadata files
- Update notifier no longer crashes on unexpected response fields

## [2.3.0] - 2026-02-27

### Added

- /resume command to choose which session to resume
- Web search and web fetch tools for retrieving and searching web content
- MCP sampling support: MCP servers can request LLM completions via the sampling protocol
- MCP server discovery cache (`MCPRegistry`): survives agent switches without re-discovering unchanged servers
- Chat mode for ACP (`session/set_config_options` with `mode=chat`)
- ACP `session/set_config_options` support for switching mode and model
- Tool call streaming: tool call arguments are now streamed incrementally in the UI
- Notification indicator in CLI: terminal bell and window title change on action required or completion
- Subagent traces saved in `agents/` subfolder of parent session directory
- IDE detection in `new_session` telemetry
- Discover agents, tools, and skills in subfolders of trusted directories (monorepo support)
- E2E test infrastructure for CLI TUI

### Changed

- System prompts rewritten for improved model behavior (3-phase Orient/Plan/Execute workflow, brevity rules)
- Tool call display refactored with `ToolCallDisplay`/`ToolResultDisplay` models and per-tool UI customization
- Middleware pipeline replaces observer pattern for system message injections
- Improved permission handling for `write_file`, `read_file`, `search_replace` (allowlist/denylist globs, out-of-cwd detection)
- Proxy setup UI updated with guided bottom-panel wizard
- Smoother color transitions in CLI loader animation
- Dead tool state classes removed (`Grep`, `ReadFile`, `WriteFile` state)

### Fixed

- Agent switch (Shift+Tab) no longer freezes the UI (moved to thread worker)
- Empty assistant messages are no longer displayed
- Tool results returned to LLM in correct order matching tool calls
- Auto-scroll suspended when user has scrolled up; resumes at bottom
- Retry and timeout handling in Mistral backend (backoff strategy, configurable timeout)

### Removed

## [2.2.1] - 2026-02-18

### Added

- Multiple clipboard copy strategies: OSC52 first, then pyperclip fallback when system clipboard is available (e.g. local GUI, SSH without OSC52)
- Ctrl+Z to put Vibe in background

### Changed

- Improve performance around streaming and scrolling
- File watcher is now opt-out by default; opt-in via config
- Bump Textual version in dependencies
- Inline code styling: yellow bold with transparent background for better readability

### Fixed

- Banner: sync skills count after initial app mount (fixes wrong count in some cases)
- Collapsed tool results: strip newlines in truncation to remove extra blank line
- Context token widget: preserve stats listeners across `/clear` so token percentage updates correctly
- Vertex AI: cache credentials to avoid blocking the event loop on every LLM request
- Bash tool: remove `NO_COLOR` from subprocess env to fix snapshot tests and colored output

## [2.2.0] - 2026-02-17

### Added

- Google Vertex AI support
- Telemetry: user interaction and tool usage events sent to datalake (configurable via `enable_telemetry`)
- Skill discovery from `.agents/skills/` (Agent Skills standard) in addition to `.vibe/skills/`
- ACP: `session/load` and `session/list` for loading and listing sessions
- New model behavior prompts (CLI and explore)
- Proxy Wizard (PoC) for CLI and for ACP
- Proxy setup documentation
- Documentation for JetBrains ACP registry

### Changed

- Trusted folders: presence of `.agents` is now considered trustable content
- Logging handling updated
- Pin `cryptography` to >=44.0.0,<=46.0.3; uv sync for cryptography

### Fixed

- Auto scroll when switching to input
- MCP stdio: redirect stderr to logger to avoid unwanted console output
- Align `pyproject.toml` minimum versions with `uv.lock` for pip installs
- Middleware injection: use standalone user messages instead of mutating flushed messages
- Revert cryptography 46.0.5 bump for compatibility
- Pin banner version in UI snapshot tests for stability

## [2.1.0] - 2026-02-11

### Added

- Incremental load of long sessions: windowing (20 messages), "Load more" to fetch older messages, scroll to bottom when resuming
- ACP support for thinking (agent-client-protocol 0.8.0)
- Support for FIFO path for env file

### Changed

- **UI redesign**: new look and layout for the CLI
- Textual UI optimizations: ChatScroll to reduce style recalculations, VerticalGroup for messages, stream layout for streaming blocks, cached DOM queries
- Bumped agent-client-protocol to 0.8.0
- Use UTC date for timestamps
- Clipboard behavior improvements
- Docs updated for GitHub discussions
- Made the Upgrade to Pro banner less prominent

### Fixed

- Fixed inaccurate token count in UI in some cases
- Fixed agent prompt overrides being ignored
- Terminal setup: avoid overwriting Wezterm config

### Removed

- Legacy terminal theme module and agent indicator widget
- Standalone onboarding theme selection screen (replaced by redesign)

## [2.0.2] - 2026-01-30

### Added

- Allow environment variables to be overridden by dotenv files
- Display custom rate limit messages depending on plan type

### Changed

- Made plan offer message more discreet in UI
- Speed up latest session scan and harden validation
- Updated pytest-xdist configuration to schedule single test chunks

### Fixed

- Prevent duplicate messages in persisted sessions
- Fix ACP bash tool to pass full command string for chained commands
- Fix global agent prompt not being loaded correctly
- Do not propose to "resume" when there is nothing to resume

## [2.0.1] - 2026-01-28

### Fixed

- Fix encoding issues in Windows

## [2.0.0] - 2026-01-27

### Added

- Subagent support
- AskUserQuestion tool for interactive user input
- User-defined slash commands through skills
- What's new message display on version update
- Auto-update feature
- Environment variables and timeout support for MCP servers
- Editor shortcut support
- Shift+enter support for VS Code Insiders
- Message ID property for messages
- Client notification of compaction events
- debugpy support for macOS debugging

### Changed

- Mode system refactored to Agents
- Standardized managers
- Improved system prompt
- Updated session storage to separate metadata from messages
- Use shell environment to determine shell in bash tool
- Expanded user input handling
- Bumped agent-client-protocol to 0.7.1
- Refactored UI to require AgentLoop at VibeApp construction
- Updated README with new MCP server config
- Improved readability of the AskUserQuestion tool output

### Fixed

- Use ensure_ascii=False for all JSON dumps
- Delete long-living temporary session files
- Ignore system prompt when saving/loading session messages
- Bash tool timeout handling
- Clipboard: no markup parsing of selected texts
- Canonical imports
- Remove last user message from compaction
- Pause tool timer while awaiting user action

### Removed

- instructions.md support
- workdir setting in config file

## [1.3.5] - 2026-01-12

### Fixed

- bash tool not discovered by vibe-acp

## [1.3.4] - 2026-01-07

### Fixed

- markup in blinking messages
- safety around Bash and AGENTS.md
- explicit permissions to GitHub Actions workflows
- improve render performance in long sessions

## [1.3.3] - 2025-12-26

### Fixed

- Fix config desyncing issues

## [1.3.2] - 2025-12-24

### Added

- User definable reasoning field

### Fixed

- Fix rendering issue with spinner

## [1.3.1] - 2025-12-24

### Fixed

- Fix crash when continuing conversation
- Fix Nix flake to not export python

## [1.3.0] - 2025-12-23

### Added

- agentskills.io support
- Reasoning support
- Native terminal theme support
- Issue templates for bug reports and feature requests
- Auto update zed extension on release creation

### Changed

- Improve ToolUI system with better rendering and organization
- Use pinned actions in CI workflows
- Remove 100k -> 200k tokens config migration

### Fixed

- Fix `-p` mode to auto-approve tool calls
- Fix crash when switching mode
- Fix some cases where clipboard copy didn't work

## [1.2.2] - 2025-12-22

### Fixed

- Remove dead code
- Fix artefacts automatically attached to the release
- Refactor agent post streaming

## [1.2.1] - 2025-12-18

### Fixed

- Improve error message when running in home dir
- Do not show trusted folder workflow in home dir

## [1.2.0] - 2025-12-18

### Added

- Modular mode system
- Trusted folder mechanism for local .vibe directories
- Document public setup for vibe-acp in zed, jetbrains and neovim
- `--version` flag

### Changed

- Improve UI based on feedback
- Remove unnecessary logging and flushing for better performance
- Update textual
- Update nix flake
- Automate binary attachment to GitHub releases

### Fixed

- Prevent segmentation fault on exit by shutting down thread pools
- Fix extra spacing with assistant message

## [1.1.3] - 2025-12-12

### Added

- Add more copy_to_clipboard methods to support all cases
- Add bindings to scroll chat history

### Changed

- Relax config to accept extra inputs
- Remove useless stats from assistant events
- Improve scroll actions while streaming
- Do not check for updates more than once a day
- Use PyPI in update notifier

### Fixed

- Fix tool permission handling for "allow always" option in ACP
- Fix security issue: prevent command injection in GitHub Action prompt handling
- Fix issues with vLLM

## [1.1.2] - 2025-12-11

### Changed

- add `terminal-auth` auth method to ACP agent only if the client supports it
- fix `user-agent` header when using Mistral backend, using SDK hook

## [1.1.1] - 2025-12-10

### Changed

- added `include_commit_signature` in `config.toml` to disable signing commits

## [1.1.0] - 2025-12-10

### Fixed

- fixed crash in some rare instances when copy-pasting

### Changed

- improved context length from 100k to 200k

## [1.0.6] - 2025-12-10

### Fixed

- add missing steps in bump_version script
- move `pytest-xdist` to dev dependencies
- take into account config for bash timeout

### Changed

- improve textual performance
- improve README:
  - improve windows installation instructions
  - update default system prompt reference
  - document MCP tool permission configuration

## [1.0.5] - 2025-12-10

### Fixed

- Fix streaming with OpenAI adapter

## [1.0.4] - 2025-12-09

### Changed

- Rename agent in distribution/zed/extension.toml to mistral-vibe

### Fixed

- Fix icon and description in distribution/zed/extension.toml

### Removed

- Remove .envrc file

## [1.0.3] - 2025-12-09

### Added

- Add LICENCE symlink in distribution/zed for compatibility with zed extension release process

## [1.0.2] - 2025-12-09

### Fixed

- Fix setup flow for vibe-acp builds

## [1.0.1] - 2025-12-09

### Fixed

- Fix update notification

## [1.0.0] - 2025-12-09

### Added

- Initial release
