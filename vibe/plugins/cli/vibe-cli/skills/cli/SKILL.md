---
name: "cli"
description: "Reference for the Vibe CLI, the terminal app you (the model) are running in: its flags and subcommands, every slash command, keybindings, `@` file and plugin mentions, the footer, the input queue, terminal UI settings, exit, update, version and resume.\n\nLOAD when, in the Vibe CLI, the user:\n- asks what a flag, subcommand, slash command or key does, or how to do something in the terminal UI;\n- asks how to quit, update, resume, interrupt, copy, or queue prompts;\n- is unsure whether a command or flag exists \u2014 this skill lists every one.\n\nFacts every Vibe app shares (config, sessions, models, agents, skills, hooks, MCP, plugins, env vars) are in `vibe:vibe`."
user-invocable: false
---

# Vibe CLI

You are running in the **Vibe CLI**, Mistral Vibe's terminal app. This skill covers
what the CLI adds on top of the shared Vibe facts in `vibe:vibe`: its command line,
its slash commands and its terminal UI.

## Lifecycle: Exit, Update, Version, Resume

### Exit

Chat input (case-insensitive): `/exit`, `exit`, `quit`, `:q`, `:quit`.
Keyboard: `Ctrl+C` / `Ctrl+D` — press twice within ~1s to quit. For `Ctrl+C`,
the first press instead interrupts the running job or clears the input if either
is present. Set `ask_confirmation_on_exit = false` to make `Ctrl+D` quit on the
first press (also toggleable in `/config`); `Ctrl+C` always requires a second
press. `Ctrl+Z` suspends on POSIX (resume with `fg`).

### Interrupting a Turn

`Esc` or `Ctrl+C` interrupts the running turn. If the model has not answered yet
(no reply text and no tool call, thinking aside), the prompt is taken back: the
turn is rewound in the current session, without restoring files, and the prompt
returns to the input to edit and resend. This needs an empty input and no other
queued prompt; otherwise, or once an answer has started, the turn stays in the
conversation with an `Interrupted` row and `/retry` can re-run it.

### Prompt History

`Up`/`Down` recall previous prompts (stored in `~/.vibe/vibehistory`, newest 100
kept). `Ctrl+R` opens a `reverse-i-search:` field in the bottom bar: the input
previews the newest prompt containing the query (case-insensitive), `Up`/`Ctrl+R`
move to older matches and `Down`/`Ctrl+S` to newer ones, `Enter` keeps the match
in the input without sending it (`Ctrl+Z` undoes), `Esc`/`Ctrl+C` restore the draft.

`Ctrl+S` stashes the draft (with its undo history) and empties the input; the
bottom border shows `Ctrl+S restore stash` while one is held. The next message
you send brings the stash back, and `Ctrl+S` swaps the input with the stash
at any time. The stash lives in memory only and holds one draft.

### Prompt Input Keybindings

The prompt input follows emacs/readline conventions. With `vim_keybindings`,
these keys work in Insert mode, and the `Ctrl` ones in Normal mode too, except
`Ctrl+R` (redo) and `Ctrl+H` (left) there. `Ctrl+P` / `Ctrl+N` act as `Up` /
`Down` wherever the prompt owns the keys: they also step through the completion
popup, reverse-search matches and the queued prompts.

| Keys | Action |
| --- | --- |
| `Ctrl+B` / `Left`, `Ctrl+F` / `Right` | Caret one character left / right |
| `Alt+B`, `Ctrl+Left`, `Alt+Left` / `Alt+F`, `Ctrl+Right`, `Alt+Right` | Caret one word left / right |
| `Ctrl+A` / `Home` / `Cmd+Left`, `Ctrl+E` / `End` / `Cmd+Right` | Caret to line start / end |
| `Ctrl+P` / `Up`, `Ctrl+N` / `Down` | Previous / next line; on the first or last line, recall prompt history (see Prompt History) |
| `PgUp` / `PgDn` | Caret one page up / down; when it cannot move further (an empty or one-line prompt included), page the conversation |
| `Backspace`, `Ctrl+H` / `Delete`, `Ctrl+D` | Delete one character left / right (`Ctrl+D` on an empty prompt quits) |
| `Ctrl+W`, `Ctrl+Backspace`, `Alt+Backspace`, `Ctrl+Alt+H` | Delete the word left |
| `Alt+D`, `Ctrl+Delete`, `Alt+Delete` | Delete the word right |
| `Ctrl+U` / `Ctrl+K` | Delete to line start / end |
| `Ctrl+Shift+K` | Delete the whole line |
| `Ctrl+Y` | Copy the selection, else yank the last deleted text (macOS and Linux) |
| `Shift+Left/Right`, with `Ctrl`/`Alt` | Extend the selection by character, or by word |
| `Shift+Home/End`, `Cmd+Shift+Left/Right` | Extend the selection to line start / end |
| `F7` / `F6` | Select all / select the line |
| `Ctrl+Shift+C`, `Cmd+C`, `Ctrl+C` | Copy the selection (`Ctrl+C` without a selection interrupts or quits) |
| `Cmd+Z` / `Cmd+Y` | Undo / redo (`Ctrl+Z` / `Ctrl+Y` on Windows) |
| `Enter` | Send |
| `Ctrl+J`, `Shift+Enter`, `Alt+Enter`, `Ctrl+M` | Insert a newline (`Shift+Enter` and `Ctrl+M` only where the terminal reports them; inside tmux, `Shift+Enter` needs `set -s extended-keys on` in `~/.tmux.conf`, plus `set -as terminal-features '*:extkeys'` when the outer terminal lacks `extkeys`) |
| `Tab` | Complete `/` commands and `@` file and plugin mentions |
| `Ctrl+R` / `Ctrl+S` | Search prompt history / stash the draft |
| `Ctrl+G` | Edit the draft in `$VISUAL`, `$EDITOR` or `nano` |
| `Ctrl+V`, `Alt+V`, `Ctrl+Alt+V` | Paste a clipboard image (on Windows and a local Linux desktop, `Ctrl+V` pastes the clipboard text when it holds text or no image; `Shift+Insert` too on Windows) |

Typing `/` or `!` on an empty prompt or over a fully selected one opens command or shell mode; at the very first character of a written prompt it opens the mode and keeps the text, with the command popup filtered on the kept word as if typed in order, and anywhere else, after a whitespace included, it inserts the character literally. `Backspace` at the very start of a command or shell prompt leaves the mode, keeping the text.

A paste longer than 1,000 characters or 10 lines collapses into a `[Pasted N characters]` placeholder; pasting the same text again before any other edit shows it in full. The model always receives the full text. A sent prompt keeps the placeholder in the conversation: clicking it shows that paste in full, leaving the prompt's other pastes collapsed, and clicking anywhere in the shown block collapses it back; hovering a placeholder or a shown block tints it. In navigation mode, `Space`/`Enter` on the prompt collapse all its pastes when one shows, else show them all. `Ctrl+O` leaves pastes as they are.

Other keys in the main view:

| Keys | Action |
| --- | --- |
| `Esc` | Interrupt the turn; twice on an empty prompt opens rewind, twice on a draft clears it |
| `Ctrl+C` / `Ctrl+D` / `Ctrl+Z` | Interrupt or quit / quit on an empty prompt / suspend (see Exit) |
| `Shift+Tab` | Cycle the approval policy; clicking the mode on the input box, or `Enter` on it in navigation mode, opens the mode picker: `Enter` switches the session and saves it as `default_approval_policy`, `s` switches this session only. While the agent asks several questions at once, `Tab`/`Shift+Tab` (or `←→`, or a click on a tab) switch between them instead |
| `Shift+Up/Down` | Scroll the transcript |
| `p` in a shell approval | Show or hide grouped paths outside the workspace. Use `PgUp` and `PgDn` to review long lists. |
| `Shift+PgUp/PgDn` | Page the transcript: a whole screen from the bottom, then less the rows the pinned prompt covers |
| `Home` / `End` on an empty prompt, `Ctrl+Home` / `Ctrl+End` | Jump to the top / bottom of the transcript (in a resumed session, the view stays on the top while older history loads, up to the transcript's 60,000-row limit; `End` or scrolling down stops it) |
| `Ctrl+O` | Expand or collapse every tool group and result |
| `Ctrl+X` | Navigation mode. It starts on the newest item on screen without scrolling (when none shows, the nearest one scrolls in), its whole block tinted (inside an open group, from the item's own column): `↑↓` (or `jk`) walk messages, tool calls, groups and `Worked for` groups, `→`/`l` unfolds an item then steps into an open group, `←`/`h` folds it then steps back to its group, `Space`/`Enter` folds or unfolds (a running `bash` command unfolds to show its output as it prints, and stays unfolded when it ends; on a subagent call, `Enter` opens its view and `Space` folds it; on an interrupt marker offering `/retry`, `Enter` retries; on a prompt holding long pastes, they collapse them all when one shows in full, else show them all), `c` copies the item as shown, `m` copies an answer's Markdown, `r` rewinds to a prompt; in a resumed session, `↑` on the oldest loaded item pages older history in, as scrolling to the top does. `↓` past the newest item reaches the status rail chips (their jump letters work throughout), then the input box's model, thinking level and mode, then the footer's working directory, usage gauge and context gauge, where `Enter` opens the chip, `/model`, `/thinking`, the mode picker, `/usage` or `/context`, or copies the working directory. Throughout the mode a letter leads each of these targets, shifting them by two cells: `e` model, `i` thinking level, `a` mode, `w` copies the working directory, `u` usage, `x` context; like the chips' letters they work from anywhere in the mode, the conversation included, and closing what a letter opened (or a copy) puts the cursor back where it was, on the message, chip or target. `Esc` leaves. Without mouse capture, the empty input box shows `Ctrl+X navigate` |
| `Ctrl+T` | Start or stop voice recording (with voice mode on) |
| `Cmd+\`, `Alt+\` | Dock the todo list on the right |
| `Ctrl+\` | Toggle the debug console |

### Update

Vibe never updates silently. With `enable_update_checks = true` (default), it
checks for a newer `mistral-vibe` daily and prompts on the next launch when
one exists. uv tool installs ask `uv tool list --outdated`, so uv settings such
as `exclude-newer` apply; other installs, and uv older than 0.10.10, poll PyPI. A uv
registry install on uv 0.10.10+ pre-runs the upgrade on a throwaway copy in the background
(unless pinned or dismissed), leaving the installed tool untouched, so the real upgrade hits uv's cache. Accepting runs
`uv tool upgrade mistral-vibe`, then `brew upgrade mistral-vibe` as a fallback,
while the dialog shows the package manager's last few output lines (uv reports only its downloads
before it finishes). On
Windows, accepting prints the upgrade command to run after closing every Vibe
session instead, since a running Vibe locks its own files. With
`enable_system_trust_store = true`, the check and the upgrade run uv with
`UV_SYSTEM_CERTS=true` (uv 0.11+), and printed uv commands carry
`--system-certs`, unless `UV_SYSTEM_CERTS` or `UV_NATIVE_TLS` is already set;
the install script defaults to it. Disable via `enable_update_checks
= false`. Run `vibe update` (equivalent to `vibe --check-upgrade`) to check
immediately, prompt to install a newer version if one exists, and exit. Initial
install: `uv tool install --python 3.14 mistral-vibe` (`--python 3.14` keeps uv off
Python versions the dependencies ship no wheels for yet, such as 3.15).

### Version

`vibe --version` (or `-v`) prints it and exits. Not shown anywhere in-session.

### Resume

- `vibe -c` / `--continue`: the last session used in this terminal in the
  current folder (it moves on a new session's first message, or when a saved
  session is reopened); otherwise the folder's most recent session. Works with
  `-p` too. The terminal is the tty device on macOS/Linux, the console window
  or `WT_SESSION` on Windows; `VIBE_TERMINAL_KEY` overrides it, and an empty
  value means "no terminal" (folder rule only).
- `vibe --resume [SESSION_ID]`: specific session; without an id, opens the
  Sessions page once the session is ready.
- `vibe --session-id UUID`: starts the new session under that ID (a hyphenated
  UUID, any case), so a launcher can reopen it later with `vibe --resume UUID`.
  Works with `-p` too (a saved ID exits 1, an ID open elsewhere exits 2); not
  with `-c`/`--resume`.
  Startup fails when a saved session already has the ID, or a session open
  elsewhere holds it. Nothing is saved before the first message, so a session
  closed before one cannot be resumed: start it again with the same
  `--session-id`.
- In-session: `←` on an empty prompt, `/sessions`, or `/resume` (alias
  `/continue`) open the Sessions page. Whenever `←` opens the page, a
  `← sessions` hint leads the working directory in the footer (dropped first on
  narrow terminals).
- Terminal program resume (OSC 7577): when the terminal sets `OSC7577_TOKEN`
  (scrubbed from the environment at startup so child processes never inherit
  it), Vibe reports the command needed to reopen the active session
  (`vibe … --resume <id>` once persisted, `vibe … --session-id <id>` before
  for a session started with that flag) and updates it on session, flag,
  or working-directory changes. User-initiated exits (`/exit`, `Ctrl+C`,
  `Ctrl+D`, `SIGINT`) emit `clear=1` to clear the terminal's record;
  `SIGTERM`, `SIGHUP`, and losing the terminal keep the record so the
  terminal can restore the session.
- Terminal working directory (OSC 7): when stdout is a terminal, Vibe reports
  the session folder at startup and on every move (`/cd`, adopting a session
  from another folder, a worktree), so new tabs or splits open there; on exit
  it reports the folder Vibe was launched from again. Inside tmux the report
  goes through passthrough (`set -g allow-passthrough on`).

### Mistral Account Sign-In Migration Prompt

Behind the `vibe_cli_oidc_migration_mode` (`"off" | "soft" | "forced"`, locally
overridable with `VIBE_CLI_OIDC_MIGRATION_MODE`) and legacy
`vibe_cli_oidc_migration` GrowthBook rollout flags (locally overridable with
`VIBE_CLI_OIDC_MIGRATION_ENABLED=1` or `0`), interactive CLI users running a session with a
configured public Mistral SaaS provider holding a Vibe chat-plan API key
(stored in the OS keyring or `~/.vibe/.env`, or exported in the shell as
`MISTRAL_API_KEY` — not CI, not `vibe -p`, not `VIBE_AUTH_MECHANISM=api_key`,
and not a private-org or custom-console key) are prompted to switch to Mistral
account sign-in (OIDC). Pay-as-you-go API-plan keys (`AccountPlanKind.API`) are
excluded by default unless the separate `vibe_cli_oidc_migration_include_payg`
flag (overridable with `VIBE_CLI_OIDC_MIGRATION_INCLUDE_PAYG=1` or `0`) is also
enabled, in which case the prompt uses non-deprecation copy and never forces
migration. Forced mode (`"forced"`) activates strictly for keys with explicit
`is_vibe_api_key == true` (or legacy `api_key_scope == "vibe"` when
`is_vibe_api_key` is absent; never `is_vibe_api_key == false`, never
`workspace` PAYG keys, never older/MAIS backends omitting both
`is_vibe_api_key` and `api_key_scope`, and never `codestral`, `admin`, or
unknown scopes), and only when GrowthBook `vibe_cli_oidc_migration_mode == "forced"`
comes from a live eval (disk-cached `"forced"` downgrades to `"soft"` so a
kill-switch rollback never lags behind the 7-day eval cache; explicit
`VIBE_CLI_OIDC_MIGRATION_MODE=forced` still forces locally for QA). To roll
back forced mode in GrowthBook, set `vibe_cli_oidc_migration_mode` to `"soft"`
(not `"off"`, which falls through to the legacy `vibe_cli_oidc_migration`
boolean). New sessions pick up the rollback immediately, while an already-open
forced prompt persists until the CLI is restarted. In forced mode the prompt cannot be snoozed with `Esc` or dismissed by
typing or pasting, ignores prior 7-day cooldowns, uses a 1200 ms input guard
when opened mid-session after a deferred turn, returns to the prompt with a
retry message if sign-in fails or is cancelled, and lets `Ctrl+C` quit cleanly.
If sign-in fails twice in a row with non-user-fault unavailability errors
(network, provider, timeout, callback bind, storage, or RPC failures — not
`cancelled` or `access_denied`), or if sign-in rolls back twice in a row
because the signed-in Mistral account resolves a different organization than
the Vibe API key, the forced prompt lets the current session continue on the
existing API key with a warning and no 7-day cooldown so an OIDC outage or
account mismatch does not permanently trap users. If organization selection
fails twice in a row after OIDC sign-in has already succeeded, the forced
prompt closes with no 7-day cooldown, reconciles the completed sign-in on the
server via `setup/oidc-cancel`, and reports the reconciled outcome once settled
(finished on the default organization and migrated to OIDC when ownership
matches or cannot be verified, rolled back to the API key on account mismatch,
or neutral unconfirmed status if reconciliation failed or timed out). Exiting
with `Ctrl+C` while the tenant picker is open also sends a bounded
`setup/oidc-cancel` for that attempt before shutdown so the server runs the
deferred ownership check and either cleans up the legacy key or rolls back to
the API key on mismatch. Per-client
emergency opt-out env vars:
`VIBE_CLI_OIDC_MIGRATION_MODE=off`, `VIBE_CLI_OIDC_MIGRATION_ENABLED=0`, or
`VIBE_AUTH_MECHANISM=api_key`.
This also applies when `active_model` is currently set to another provider
(such as a gateway or third-party provider); pure third-party users without a
Mistral key and setups where another non-Mistral provider or a corporate/custom
Mistral proxy reuses `MISTRAL_API_KEY` are not prompted (equivalent public
Mistral SaaS bases such as `https://api.mistral.ai` and
`https://api.mistral.ai/v1` remain eligible), and migration never touches
third-party provider keys.

The compact single-option prompt (`Switch now`) only opens on an empty composer
and guards `Enter` and `Esc` for 400 ms after opening. Typing any printable
character or pasting text (even during the 400 ms guard) immediately closes the
prompt for the current session without setting a 7-day cooldown and forwards
the input straight to the composer:

- **`Enter` (`Switch now`)** — starts browser or device-code OIDC sign-in in
  place of the composer (`Enter` reopens the browser link, `c` copies the URL,
  `d` cancels an in-flight browser attempt and switches to device-code sign-in
  in place, `Esc` cancels the sign-in; if it had already
  completed, the switch still applies). Explicit OIDC sign-in persists
  `ignore_shell_api_key: true` in `$VIBE_HOME/auth_mechanism.json` so
  interactive Vibe stays on OIDC while leaving any exported shell
  `MISTRAL_API_KEY` untouched for other tools (and never deletes an unrelated
  local stored key). After OIDC sign-in succeeds, Vibe compares the signed-in
  account's `customer_id` against the API key's account: if they match, a
  matching local `MISTRAL_API_KEY` is removed from the OS keyring and
  `~/.vibe/.env` (the key is never revoked remotely, and an explicit shell
  environment variable is never removed). If the signed-in account belongs to a
  different customer or ownership cannot be verified, OIDC still becomes active
  and the local API key is kept intact.
- **`Esc` (Later)** — suppresses the prompt for 7 days (`cooldown_until` under
  `[oidc_migration]` in `$VIBE_HOME/cache.toml`, default `~/.vibe/cache.toml`).
  Cancelling or failing an in-flight sign-in also sets the 7-day cooldown.

To bring the prompt back before the 7-day cooldown expires, remove the
`[oidc_migration]` section (or its `cooldown_until` key) from
`$VIBE_HOME/cache.toml`, or run `vibe --setup` at any time to switch manually.

### Mistral Account Sign-In 401 Recovery Prompt

Behind the `vibe_cli_oidc_recovery` GrowthBook rollout flag (default off,
failing closed when unread; locally overridable with
`VIBE_CLI_OIDC_RECOVERY_ENABLED=1` or `0`), interactive CLI sessions on public
Mistral SaaS offer an inline recovery prompt when authentication fails with
HTTP 401:

- **Expired or revoked Mistral sign-in (`expired_sign_in`)**: when an active
  `cli_oidc` session hits HTTP 401 on a turn or startup `account/read`.
  Regardless of whether the recovery prompt rollout flag is enabled, `cli_oidc`
  401 turn failures report error code `sign_in_expired` (instead of
  `invalid_api_key`) with wording explaining the sign-in expired or was revoked
  while preserving the original upstream error detail.
- **Rejected or revoked legacy Vibe API key (`stored_api_key`)**: when a key
  stored in the OS keyring or `~/.vibe/.env` hits HTTP 401 and cached `/whoami`
  metadata — or the remembered principal-keyed key-scope classification for
  keys previously seen on this machine (`$VIBE_HOME/api_key_scope.json`, which
  outlives the 6-hour `/whoami` cache TTL and survives startup 401 clears of
  `whoami_cache.json`, and is cleared on sign-out or when switching keys) —
  confirms it is a legacy public SaaS Vibe-scoped key (`is_vibe_api_key == true`,
  or legacy `api_key_scope == "vibe"` / `CHAT` plan fallback when
  `is_vibe_api_key` is absent). Returning users past
  the 6-hour `/whoami` cache TTL or across relaunches after a 401 still get
  recovery, while brand-new unseen keys fail closed to the standard API-key
  prompt. PAYG/`workspace`, `codestral`, `admin`, private-org
  (`organization_kind == "P"`), custom-tenant, unknown, and unseen keys,
  exported shell `MISTRAL_API_KEY` (`process_env`), CI, non-CLI clients
  (Desktop, `vibe-acp`, `vibe -p`), `VIBE_AUTH_MECHANISM=api_key`,
  custom/self-hosted consoles, and non-Mistral providers are excluded and keep
  the standard API-key error flow.

The recovery prompt only opens on an empty composer and guards `Enter`, `Esc`,
arrow keys, and clicks for 400 ms after opening. Typing any printable character
or pasting text (even during the 400 ms guard) immediately dismisses the prompt
and forwards the input straight to the composer:

- **`Sign in with Mistral`** (`Enter` on Option 0) — starts inline browser or
  device-code OIDC sign-in without deleting local API keys; on completion, the
  live session immediately rebinds to OIDC (`Enter` reopens the browser link,
  `c` copies the URL, `d` cancels an in-flight browser attempt and switches to
  device-code sign-in in place, `Esc` cancels without touching local
  credentials).
- **`Enter a new API key`** (`↑`/`↓` then `Enter` on Option 1, shown for
  `stored_api_key` recovery) — closes the recovery prompt and opens the inline
  masked API-key prompt so users who rotated or must stay on an API key can
  save a replacement key without leaving the session.
- **`Esc`** — dismisses the prompt without touching local credentials.

## Terminal UI Settings

These `config.toml` keys (listed under Key Settings in `vibe:vibe`) only change the terminal UI.

`cursor_blink` controls the main input cursor. Change it through `/config`, or
edit `config.toml` and run `/reload`; no restart is needed.

`enable_sticky_prompt` pins the prompt of the conversation section at the top of
the transcript once it scrolls off, only while you are scrolled up from the
bottom; the next section's prompt pushes it out. It
shows one row, cut with `…`, and turns off below 15
transcript rows. A prompt a scheduled loop sent pins as its folded title
(`⏵ title`), without its instructions or `loop` line. Clicking it
scrolls the transcript back to that prompt. Set it to `false` through `/config`,
or edit `config.toml` and run `/reload`; no restart is needed.

`enable_user_hints` (default `true`) shows occasional tips about Vibe
CLI shortcuts and commands, led by a `?` marker: under the reply, one blank row
below its last line and scrolling with the transcript, on a random subset of
turns that last at least 30 seconds. Tips appear only while the agent is
working and disappear when the turn ends or you start typing. Across all CLI
sessions using the same `VIBE_HOME`, tips appear at least one hour apart and
at most three times in any 24-hour period. The CLI prefers less-seen tips and
stops showing each tip after three views, tracked locally in `cache.toml`.
Tips are muted, selectable, and filtered to active features and commands not
used in your last 100 prompts. Tips wrap to fit narrow terminals. They show
only if the full tip fits in the space below the transcript. Set
`enable_user_hints = false` through `/config` or `config.toml` + `/reload` to
turn them off live without restarting.

`collapse_turn_details = true` collapses a turn once its final answer arrives:
the intermediate assistant messages, reasoning and tool calls move into one
group above the answer, headed `⏵ Worked for 1m 12s · 2 messages · 3 tool calls`.
The duration leaves out the wait for your answer to a question and the time the
session was stopped before a restart. While the turn runs, its steps show as
usual. A click on the header, or `Ctrl+O` with the tool groups, expands the
group: the steps show indented by two columns behind a rail like a tool group's
border, the header and rail turn to the primary color, and a blank row sets the
steps apart from the answer. The user's own messages, such as a message steered
into the running turn, stay outside the group. A turn collapses only when an
assistant message ends it after at least one step, and the turn was not
interrupted. A subagent's view keeps every step shown. Changing the setting
regroups every turn of the session. Change it through `/config`, or edit
`config.toml` and run `/reload`; no restart is needed.

`vim_keybindings` adds a subset of vim to the prompt input. It starts in Insert
mode, labelled `INSERT` on its bottom border with a bar caret; `Esc` enters Normal
mode, unlabelled with a block caret.
In Normal mode `Esc` interrupts a running turn and `Esc Esc` on an empty prompt
opens rewind; it never clears the draft. Normal mode supports
`h l w b e ge W B E gE 0 ^ $ g_ gg G j k` (`W B E gE` move by WORDs: runs of non-blanks, a mention included), `f F t T` to a character on the line and `;`/`,` to
repeat that search, `i a I A o O`, `x X r s S D C dd cc yy Y`, `d`/`c`/`y` with
`h l w e b ge W B E gE 0 ^ $ g_ f F t T ; ,`, with `j k G gg` (whole lines) or a text object
(any unbound key cancels a pending `d`/`c`/`y`/`g`/`r`/`f`), `cw`/`cW` on a word changing to its end like `ce`/`cE`, `y` copying to the
kill buffer and clipboard, `p`/`P` to put the kill buffer after/before the caret
(as whole lines after `dd`, `cc`, `yy`, `S`, an operator with `j k G gg`, a
Visual Line command or Visual `Y D X C S R`), `v`/`V` (Visual / Visual Line mode), `u` and
`Ctrl+R` (redo, not history search), and `.` to repeat the last Normal-mode
change, inserted and pasted text and Insert-mode deletions included; as in Vim,
after an arrow key or a click in Insert mode `.` types only the text typed after
it, and any other key that is not typing (a selection, undo, `Ctrl+Y`, accepting
a completion) ends what it types and drops an Insert count. A count before a command or
its motion repeats it (`3w`, `2dd`, `d3w`, `3x`, `5rx`, `3p`, `2u`, `3ia`); a
count on `.` replaces the change's own, and a count too large to apply (over
1 MiB of text, or over 1,000 replayed keys) does nothing. Text objects
are words (`iw aw iW aW`), bracket blocks (`i( a(`, also `ib`/`ab` and `)`;
`i[ a[`; `i{ a{`, also `iB`/`aB`; `i< a<`), quoted strings on the caret's line
(`i"`, `a"`, `i'`, `a'`, ``i` ``, ``a` ``) and paragraphs (`ip ap`, as whole lines); a count reaches
an outer block (`2di(`). `/` or `!` on an empty prompt opens that mode, and `←` opens the
Sessions page (unless a count or a `d`/`c`/`y`/`g`/`r`/`f` command is pending). Visual mode (`VISUAL` / `VISUAL LINE` on
the bottom border) supports the same motions and counts (`l` and `$` reach the line break)
plus `o`/`O` to swap ends, text objects to select a word, block, string or
paragraph or grow the selection to the next one, `d`/`x`/`Delete` to delete, `c`/`s` to change, `r<char>` to replace every
selected character, `y` to yank to the kill buffer and clipboard,
`D`/`X`, `C`/`S`/`R` and `Y` to delete, change or yank the selected lines, `p`/`P` to
replace the selection with the kill buffer (`p` keeps the replaced text, `P`
keeps the kill buffer), and `Esc` / `v` / `V` to return to Normal mode.
In Insert mode `Esc` enters Normal mode, so `Ctrl+C` interrupts a running turn.
Other shortcuts (`Ctrl+A`, `Ctrl+G`, ...) work in both Normal and Insert modes.
There are no register names, marks, macros or `:` command, and `.` does not
repeat Visual-mode changes.

### Math in Answers

TeX math in answers (`$…$`, `\(…\)`, `$$…$$`, `\[…\]`) shows as Unicode text:
`α² + β₁₀`, `ℝⁿ`, and in display math stacked fractions, sums with limits and
matrices. Unsupported TeX, a layout too wide for the terminal, code, links,
prices like `$5` and shell variables like `$HOME` stay as written. It is always
on; `/raw` shows the TeX source.

### Copy and Text Selection

- **Copy shortcuts**: `Ctrl+Y` and `Ctrl+Shift+C` both copy the current selection to the clipboard. On macOS and Linux, with nothing selected, `Ctrl+Y` yanks (pastes back) the text the last `Ctrl+K`, `Ctrl+Shift+K`, `Ctrl+U`, `Ctrl+W`, `Alt+D` or word delete removed from the input box. Each kill replaces the previous one. When autocopy is enabled (default), releasing the mouse over a selection also copies automatically, as does a drag that ends without a release (the terminal losing focus, or a key other than `Esc`, which aborts the drag without copying). Each successful copy flashes a brief inline "Copied to clipboard" notice, on the blank row above the status row.
- **Multi-click selection**: Double-click selects a word, triple-click selects the current paragraph, or, on a code row, the whole code block with its indentation; dragging extends the selection at the same granularity. Clicking a collapsible transcript entry (tool group, tool call, reasoning) toggles it on every click; drag to select its text. Any text on screen can be selected with a drag, links and buttons included (the input box's model and mode, the footer's working directory, rail chips), without clicking them: a button acts on release, only when nothing was selected. While a selection covers a link, a fold or a button, the pointer is the default arrow and the next click on it only clears the selection. The left outline of an expanded tool group or `Worked for` group folds that group, not the entry beside it, and the pointer turns into a hand over it.
- **Table cells**: In a markdown table, a drag inside one cell selects text in that cell, and double- and triple-click select a word or the whole cell. Dragging into another cell selects the rectangle of whole cells between the two; its copy is tab-separated values, one line per row, ready to paste into a spreadsheet. The selection holds while the table scrolls out of view during the drag.
- **Code link preview**: Resting the pointer on a transcript link to a local file (a path, `file://` or editor link such as `vscode://file/...:12`) for 300 ms opens a popup with the file's code around the linked lines, as it is on disk. The wheel and scrollbar scroll it, its code can be selected and copied without line numbers, and moving off the link, `Esc`, any other key or a click outside it closes it.
- **Terminal-native selection**: `enable_mouse_capture = false` (or `VIBE_ENABLE_MOUSE_CAPTURE=false`) turns mouse capture off, so the terminal's own selection and copy work instead of in-app selection; depending on the terminal, some other mouse interactions such as clicks are disabled too. It applies live from `/config` or `/reload`. Inside a tmux session whose `mouse` option is off (the default before tmux 3.8), Vibe behaves as if this setting were `false`, re-reading the option at startup and when resuming from suspend or an external editor. At startup it also shows a warning explaining that the wheel then scrolls the terminal instead of the conversation (fix with `set -g mouse on` in `~/.tmux.conf`, or scroll with `Shift+Up/Down`); `Ctrl+X` then `h` removes it, with the Shift+Enter warning when both show, and stores the dismissal in `cache.toml` (`[tmux_mouse_hint]`), so it never shows again. The warning also goes away when tmux's `mouse` is found on after a suspend or the external editor, or when `enable_mouse_capture` is turned off. Native selection only covers the visible screen; `Shift+Up/Down` always scrolls the transcript. In some terminals the mouse wheel then sends Up/Down keys, which recall prompt history in the input box.
- **Warnings**: Config issues, config validation warnings, and the warnings the
  app server reports before the first turn (an MCP server or connector that
  failed to load, a model whose context window is unknown) are listed together in one
  `Warnings` box at the top of a new conversation (below the history of a
  resumed one). Once a turn has started, each new warning appears as its own
  `⚠` line in the conversation. Errors always appear as their own `✗` line.
- **Clipboard tools**: Copies use `pbcopy` on macOS and `clip` on Windows; on Linux they try `wl-copy`, then `xclip`, then `xsel`. Vibe always also sends the text through OSC 52, and over SSH it relies on OSC 52 alone. Inside tmux, it instead runs `tmux load-buffer -w` to fill a tmux paste buffer and forward the text to the attached terminal's clipboard. If tmux's `set-clipboard` is `off`, or the terminal lacks the `Ms` capability, it falls back to OSC 52 passthrough. When no native copy succeeds, the notice reads `Copied · <hint>` instead (auth URL copies read `Auth URL copied · <hint>`). On local Linux the hint is `if paste fails, Shift+select or install xclip`; elsewhere, including over SSH, it is `if paste fails, Shift+select (Option in iTerm2, Fn in Terminal.app)`. Shift+select uses the terminal's native selection.
- **Opening links**: Clicked web links open with `open` on macOS, `rundll32` on Windows and `xdg-open` on Linux and BSD. On Linux and BSD, a set `BROWSER` environment variable takes precedence: `:`-separated commands tried in order, `%s` replaced by the URL (appended when absent), `%c` by `:` and `%%` by `%`; each runs detached from the terminal. Over SSH, point `BROWSER` at a command that forwards the URL to your local machine. Editor and `file://` links always use the platform opener.
### tmux

Vibe's tmux integration needs tmux 3.2 or later, which sets `TERM_PROGRAM=tmux` in its panes; a terminal started from a pane, such as VS Code's, keeps `TMUX` but names itself, so Vibe treats it as that terminal. Recommended `~/.tmux.conf` for Vibe; restart tmux after changing it, since `terminal-features` and `focus-events` apply only when a client attaches:

```tmux
set -s extended-keys on
set -as terminal-features '*:extkeys'
set -g focus-events on
set -g mouse on
set -as terminal-features '*:hyperlinks'
set -g set-titles on
set -g set-titles-string '#T'
```

- **Shift+Enter**: tmux swallows the kitty keyboard request, so Vibe asks for modifyOtherKeys when tmux's `extended-keys` is on or always; then `Shift+Enter` inserts a newline in either `extended-keys-format` (`CSI 13;2u` or xterm's `CSI 27;2;13~`, which Vibe's vendored crossterm decodes). With `extended-keys off`, the default, tmux sends a plain Enter; `Ctrl+J` always inserts a newline. When a setting or the outer terminal's `extkeys` feature is missing, a startup warning lists the lines to add; `Ctrl+X` then `h` hides it for good, along with the `mouse off` warning when both show (`[tmux_keys_hint]` and `[tmux_mouse_hint]` in `cache.toml`), and it goes away once tmux reports the settings after a suspend or the external editor.
- **Notifications**: with `focus-events on`, tmux forwards the terminal's focus changes. With it off (the default), Vibe polls tmux every second and treats its pane as focused when it is the active pane of the active window of an attached session, so the bell and the `Action Required`/`Task Complete` title fire when another tmux window, pane or session is shown, but not when another application has focus.
- **Theme**: `theme = "auto"` reads the attached terminal's background, which tmux answers for it.
- **Terminal detection**: tmux sets `TERM_PROGRAM=tmux`, so Vibe names the outer terminal (iTerm2, Ghostty, kitty, WezTerm, Alacritty, VS Code or Cursor) from tmux's `client_termtype`.
- **Mouse**: `mouse on` lets the wheel scroll the conversation (see Terminal-native selection); tmux drops pointer-shape changes, so the pointer keeps its shape.
- **Links and titles**: `terminal-features '*:hyperlinks'` keeps links clickable: without it, tmux 3.4 and later drop link URLs, so only the label reaches the terminal (`/raw` still shows the URLs). When the terminal handles clicks (mouse capture off, or over SSH), Vibe shows a startup warning with that line once (`[tmux_links_hint]` in `cache.toml`); `Ctrl+X` then `h` hides it with the other tmux warnings. With mouse capture on, Vibe opens links on click itself, so no warning shows. `set-titles on` shows Vibe's title in the outer terminal's window.

## CLI Parameters

```
vibe [PROMPT]                       # Start interactive session with optional prompt
vibe -p TEXT / --prompt TEXT         # Programmatic mode using `default_agent` and `default_approval_policy`, one-shot, exit. Calls needing approval are denied, so an agent's `[tools.bash] allowlist` limits the shell to those commands
vibe -p TEXT --auto-approve          # Programmatic mode with all tool calls approved, except those handing sudo a password
vibe --agent NAME                   # Select the agent (falls back to `default_agent` config). A policy name still selects that approval policy
vibe --approval-policy NAME         # Select the approval policy: ask, accept-edits, smart-approve, auto-approve (falls back to `default_approval_policy`, whatever the agent)
vibe --smart-approve                # Same as --approval-policy smart-approve
vibe --auto-approve / --yolo         # Approve all tool calls, except those handing sudo a password: a new or resumed session runs in the auto-approve policy, whatever its agent; a resumed session saves it in place of its previous policy
vibe --workdir DIR                  # Change working directory
vibe --worktree NAME                # Create/reuse a git worktree under $VIBE_HOME/worktrees on branch NAME and run inside it. Auto-cleanup only for worktrees Vibe created this run and only after a session started; reused worktrees and attached (pre-existing) branches are kept unless confirmed. -p sessions keep worktrees. Ignored with --setup/--check-upgrade.
vibe --worktree                     # Same, but Vibe picks an unused name from the prompt (a random slug when there is no prompt) on a vibe/<name> branch, and never reuses an existing worktree. The prompt must precede the flag or follow a `--`, since --worktree otherwise reads it as NAME.
vibe --add-dir DIR                  # Extra working dir loaded for context (repeatable). Implicitly trusted.
vibe --trust                        # Trust cwd for this invocation only (not persisted). Skips the trust prompt.
vibe -c / --continue                # Continue this terminal's last session in cwd, else the latest in cwd
vibe --resume [SESSION_ID]          # Resume a specific session
vibe --session-id UUID              # Start the new session under this ID, to resume it later with --resume
vibe -v / --version                 # Show version
vibe --setup                        # Run onboarding/setup
vibe logout                         # Sign out of Mistral Vibe and clear stored credentials
vibe update / vibe --check-upgrade  # Check for a Vibe update now, prompt to install it, and exit
vibe --max-turns N                  # Max assistant turns (programmatic mode)
vibe --max-price DOLLARS            # Max cumulative run cost, root + subagents; models priced 0 are free (programmatic mode)
vibe --max-tokens N                 # Max cumulative run tokens, root + subagents (programmatic mode)
vibe --system-prompt-file PATH      # Replace Vibe's own system prompt instructions with PATH's text (programmatic mode)
vibe --model ALIAS                  # Model alias for this new session, not saved
vibe --thinking LEVEL               # Thinking level of the session's model, not saved
vibe --enabled-tools TOOL           # Enable specific tools (repeatable)
vibe --disabled-tools TOOL          # Disable specific tools (repeatable)
vibe --output text|json|streaming   # Output format (programmatic mode)
```

Programmatic mode never prompts for approval: a tool call that needs it is
denied unless the run approves calls without a prompt. `--auto-approve` (or
`--approval-policy auto-approve`) approves them, and `--smart-approve` lets a classifier
approve the ones it judges safe. Each denied call is printed on stderr as
`Tool call denied: <tool> (<reason>)` and listed in the export's `warnings`.
A text run whose agent finishes without an answer says so on stderr.

## Built-in Slash Commands

- `/help` - Show help message
- `/config` - Full-screen settings page. A sidebar groups the settings by theme: Common (the most used ones, also listed in their own group), then Models, Permissions, Interface, Agents, Tools & MCP, Voice, Git & PRs, Network, Privacy & logs, Advanced and Experimental. `Tab`/`←→` switch between the sidebar and the settings, `Enter` on a group opens it, and a click on a group opens it too; a narrow terminal shows one pane at a time and `Esc` goes back from the settings to the groups. Each setting shows its readable name and value (`● On`/`○ Off` for booleans), with a badge (user / project / session / env / admin / managed) when a layer above the defaults sets it; a details pane beside or under the list shows where its value comes from, its default and its description (`Shift+↑↓` or the wheel scrolls a long one). `/` searches every setting by name, key or description, arrows move, Enter edits. Editing happens in the details pane (the whole settings pane on narrower terminals, the list stays in view beside it when wide): On/Off and closed-set fields (theme, models) pick from a list with `↑↓` and save with Enter, scalars edit in a box that works like the composer (same editing keys, selection with Shift or the mouse, double/triple click for a word/line, the copy keys, `Ctrl+X`, and `Cmd+Z`/`Cmd+Y` undo/redo; a long value scrolls with the wheel or the scrollbar on the box's border) with Enter to save, lists and complex fields edit as one item per line or JSON with `Ctrl+S` to save, and Esc cancels; the sidebar and the settings list stay clickable, and a click on another group or setting leaves the editor when nothing changed; with unsaved changes the editor stays open and says how to save or discard them. The pane shows the setting's description in sections whose titles carry their keys (`↑↓/jk choose` beside Value, `Tab change` beside Save to); Save to lists the writable layers as rows (user config, project config, this session) that `Tab` or a click chooses, a warning when a higher layer such as the project config still sets the value so saving to the chosen target would not change it, and every layer that sets it, the one in effect first; a field the organization's admin config or the MDM managed config (`managed_config.toml`) sets opens read-only (`↑↓` scrolls a long value) and says the administrator sets it. Edits persist to the layer the value comes from (the user config `~/.vibe/config.toml` for default-sourced values), `Tab` cycles the save target through the project config (`.vibe/config.toml`, when the project layer is active) and the ephemeral session override (until restart), and `Ctrl+R` clears the field one writable layer at a time toward the default. The `tools` field opens a grouped tool list with a per-tool config editor (permission, allow/deny lists, `Ctrl+E` for raw JSON). Enabling/disabling whole MCP servers or connectors stays in `/mcp`.
- `/sandbox` - Opens `/config` → Permissions at the Sandbox setting when `experimental_enable_sandbox` is on.
- `/model` - Select active model. The picker's `/` focuses a fuzzy search that filters the list live; arrows move, Enter saves to config, `s` keeps the pick for this session only, Esc leaves search, clears the filter, then closes. When your plan locks a model, opening the picker checks for models a plan upgrade unlocked ("· Checking for new models…" next to the title) and adds them to the open list. While your account offers Vibe Pro, locked models are listed dimmed after the others under "Upgrade to use": Enter on one opens the plans page in the browser and `c` copies its link, without changing the model; when you have Vibe Pro on another API key, the line says to run `vibe --setup` instead. A locked model you pinned is listed there even without the offer. Models whose provider key is missing are listed last under "Add an API key to use"; picking one asks for the key in a masked field and stores it (system keyring, or `~/.vibe/.env` when there is none) before switching. The footer shows the active model and its thinking level (`Name[level]`) before the context gauge; clicking it opens `/model` and keeps the prompt being typed (also while a turn runs, like the typed command).
- `/thinking`, `/effort` - Select thinking level; `/thinking <level>` (e.g. `/thinking high`) saves a level the model offers without opening the picker. A custom agent that sets `thinking` in its file owns its model's level while it is active: a pick there is accepted and has no effect
- `/theme` - Select UI theme; `auto` follows terminal/OS appearance, `mistral-dark` and `mistral-light` use the Mistral brand palette (persisted in config)
- `/reload` - Reload configuration, agent instructions, agent and subagent profiles, and skills from disk (skills added or edited on disk are also picked up on their own while `file_watcher_for_autocomplete` is on, except in sandboxed sessions)
- `/clear`, `/new` - Start a new conversation. Optionally pass a prompt to seed it
- `/cd [path]` - Move the current session to another folder, keeping the conversation. The path works like a shell `cd`: relative to the session folder, `~` for home, no path for home, `-` for the folder the last `/cd` left. Tab completes folder names. An untrusted folder asks for trust first (Esc cancels and saves nothing). Only while idle. Leaving a Vibe-managed worktree releases it; it is cleaned up if it has no changes.
- `/log` - Show path to current interaction log file
- `/log-level` - Show or set the log level. `/log-level` prints the full chain
  (session, env, config, effective); `/log-level set <LEVEL>` sets a
  process-lifetime override; `/log-level set-global <LEVEL>` also persists to
  config.toml; `/log-level unset` clears the session override. LEVEL is one of
  DEBUG, INFO, WARNING, ERROR, CRITICAL. The picker labels the scopes: the
  `session` badge applies to this terminal only, the `config` badge is saved
  to config.toml for terminals that start later. The app server logs at the
  level of the terminal that started it.
- `/debug` - Toggle debug console
- `/compact` - Compact model context by summarizing. The session ID and visible
  conversation stay intact; the auto title is refreshed to reflect the
  compacted conversation (unless renamed manually).
- `/rename <title>` - Set a manual session title. Persists to `meta.json`
  (`title_source=manual`), updates the terminal tab title, and is never
  overwritten by automatic title generation.
- `/retry [additional instructions]` - Run again a model response that failed
  with a backend error or was interrupted with Esc. The new reply replaces the
  unfinished one and its error or interrupt row. Optional instructions are
  passed to the model for the retry. Relevant error messages also hint at this
  command; with nothing to retry, it says so.
- `/pr` - List the session's pull requests and merge requests (needs
  `enable_pr_monitoring`, on by default) in the rail's PR window, like
  `Ctrl+X` then `p`. Opening it refreshes their status.
  Enter opens the highlighted one, `c` its first failing CI check, `f` drafts a
  prompt asking the agent to fix what blocks it (shown only when it needs action).
- `/status` - Display agent statistics
- `/btw [question]` - Ask a side question about the conversation in a thread of its own. It
  runs while the agent works, without interrupting it: the session's model
  answers with no tools, from the transcript so far (the turn in progress
  included, tool output shortened, older messages left out in long sessions).
  The thread unfolds inline in the live conversation, below a `⏷ btw` divider,
  its questions and answers marked by a bar; the agent's work keeps streaming
  below it. The thread has its own input box under its last answer, which takes
  the keyboard when the thread opens; what is typed there is a follow-up that
  sees the thread's earlier questions and answers (no slash commands or images
  there); each thread keeps its own unsent draft. A click on the main input box
  gives it the keyboard back, for prompts to the agent, and folds the thread
  into its row; a click on the thread's box, or Enter on it in navigation mode
  (Ctrl+X), takes it again. A bare `/btw` opens an empty thread to type in. The
  thread never joins the conversation, so the agent never sees it. `Esc`, or a
  click on the divider, goes back to the conversation (it never interrupts the turn) and
  leaves the thread's row there (`⏵ btw · <first question> · N questions`); a
  click on a row reopens that thread in the row's place. Each `/btw` starts
  another thread with its own row, up to 32 per session and 50 questions per
  thread. An answer that lands while its thread is folded comes with a notice.
  Compaction keeps the threads; switching sessions or a rewind forgets them.
- `/context` - Show what fills the context window: a full-width gauge of the
  window split by category (system prompt, tool definitions including MCP and
  connector tools, skills, conversation), then free space and the
  auto-compaction buffer (marked where compaction triggers), with a legend of
  each category's share and estimated tokens.
  The total comes from the model API's last call; the repartition is estimated
  from each category's share of the characters that call actually sent. The
  footer's token counter opens the same view when clicked (also while a turn
  runs); a subagent shows its own window. Estimates appear only once the
  conversation has started (at least one model call), and again after the
  first model call that follows a compaction (until then the view says usage
  appears after the next response); a resumed session shows its total alone
  until its next model call.
- `/scratchpad` - Open a panel listing the notes the agent saved in its
  scratchpad (its per-session working files, which outlive summarization), each
  with its line count. It reads them without a model call and adds nothing to
  the conversation the model sees; it also works while a turn runs. `↑↓`/`jk`
  (or the mouse) move through the list, `Enter` shows the highlighted note in
  place (`↑↓`/`jk` scroll it, `PgUp`/`PgDn` page, `Home`/`End` jump, `Esc`
  goes back to the list), `o` opens a read-only copy of the note in `$VISUAL`
  or `$EDITOR` (kept until Vibe exits or the session changes, so an editor
  that returns at once still reads it; nothing saved there reaches the
  scratchpad), `r` reads the notes again, also from a note (the panel does not
  follow new notes on its own) and `Esc` closes. Past 100,000 characters, the rest is left out:
  a cut note is marked `partial` and the panel says how many notes it left
  out. It shows the main session's notes, not a subagent's.
- `/whoami` - Display the Mistral signed-in user, workspace, and plan
- `/org`, `/workspace` - Switch the active Mistral organization and workspace in-session (when signed in with a Mistral account via OIDC). Opens a searchable split-pane picker; type to filter, arrows move, Right/Tab switches to workspaces, Enter switches and reloads session configuration, Esc goes back or cancels.
- `/usage` - Open the usage view in place of the input box. Its Vibe plan part
  shows the plan, a gauge of the monthly allowance used, the reset date and
  whether pay-as-you-go is on; on a plan with a weekly limit, a gauge and
  note for the week (its reset in UTC, or that it starts with the next
  included usage), and once, on the month's note, when Vibe Code runs again
  after a spent week. It is re-read from the account when the view opens
  (the footer's usage gauge refreshes with it, and the view follows the
  gauge's re-reads after turns; a failed re-read keeps the last reading). For API and Codestral keys, non-Mistral
  models, signed-out users, or members who cannot see the organization's
  usage, it says why there is nothing to show instead. Below, the same agent
  statistics as `/status` (steps, session and last-turn tokens with their
  cached share, cost), live. Clicking the footer's usage gauge opens or closes
  it, and so does `u` in navigation mode; `Esc` or `q` closes it. Works while
  a turn runs.
- `/login` - Sign in (or re-authenticate / switch account) with your Mistral account via in-app OIDC (browser or device code) without leaving Vibe; automatically reloads session connectors upon completion
- `/logout` - Sign out of Mistral Vibe and clear stored credentials (OIDC tokens, stored Mistral API key, auth mechanism, and cached account info)
- `/copy` - Copy the last agent message to the clipboard
- `/export [path]` - Save the whole conversation as a Markdown file: `## User`
  and `## Assistant` sections, tool calls as `### Tool: <name>` with their
  arguments and result in code blocks (no reasoning, images, or the reply still
  streaming). By default it goes to `vibe-session-<short id>.md` in the session
  folder (`-2`, `-3`… when that file exists); a path is relative to the session
  folder, `~` for home, and a folder gets the default name. It never overwrites
  a file. Also works while a turn runs, and over SSH, where `/copy` may not
  reach your clipboard.
- `/find [query]` - Search messages, tool calls and outputs in the current
  conversation (incremental background indexing and exact normalized substring
  matching starting at 2 characters: case-, accent-, combining-mark-, ligature-,
  and typographic-punctuation-insensitive). Opens the Search rail window (also
  reached via `Ctrl+/`, clicking `⌕ search` on the status rail, or pressing
  `Ctrl+X` then `/`) with the search field pinned at the bottom and focused
  (reopening without a query keeps the previous query fully selected so typing
  replaces it immediately); passing a query pre-fills it and previews the latest
  match. Results list
  oldest-to-newest above the input with source tags (`you`, `assistant`,
  `tool`, `thinking`, `notice`) and default to the latest match; stepping
  through matches with `↑↓` or `Ctrl+P`/`Ctrl+N` highlights every match in the
  transcript, scrolls to the highlighted hit, and temporarily unfolds only the
  collapsed turn, tool group or tool body containing it. `Ctrl+F` expands or
  collapses the search window even while typing; `Enter` (or clicking the
  highlighted row) accepts the match, keeping its scroll position and unfolded
  context, and closes search; `Esc` cancels and restores the pre-search scroll
  position and folds. Also works while a turn runs.
- `/raw [on|off]` - Show agent messages as their raw Markdown source, without
  padding, bullets, boxed code blocks or tables, so a selection copies the
  source text (wrapped lines rejoin). Without an argument it toggles. Lasts
  for the current session only; also works while a turn runs. TeX math shows
  as its source.
- `/paste-image` - Paste an image from the OS clipboard into the prompt.
  **macOS only** — the command is not registered on Linux or Windows.
- `/voice` - Configure voice settings. With voice mode on, `Ctrl+T` starts or stops recording
- `/mcp` (or `/connectors`) - Display MCP servers and connector status. The
  browser opens on the first item; press Up or Left to move into the fuzzy-search
  bar, and Up again to wrap to the last item. Pass a server or connector name to
  list its tools or open its auth panel when authentication is required
- `/mcp add <url>` - Add a hosted OAuth MCP server. Supports `--name <alias>`,
  repeatable `--scope <scope>`, `--transport <http|streamable-http>`,
  `--no-login`, and `--allow-insecure-http` (permit a plaintext `http://` URL on
  a non-localhost host such as a LAN server). Starts OAuth login by default.
  OAuth-only; use `vibe mcp add <name> --url <url> --api-key-env <var>` for
  API-key/static auth.
- `vibe mcp remove <name>` - Remove an MCP server from the user configuration
  and delete its stored OAuth credentials when available.
- `/mcp status` - Display MCP auth state (`ok`, `needs_auth`, `static`, `stdio`)
- `/mcp login <alias>` - Start OAuth login for an MCP server
- `/mcp logout <alias>` - Log out from an MCP server and delete stored OAuth
  secrets
- `/sessions` - Open the Sessions page (also `←` on an empty prompt, or
  `/resume`): every saved session in three columns. Left, the folders: `All`
  with the total, then one row per project (the Desktop project when there is
  one, else the git repository, worktrees together), the current project first,
  each with the most urgent marker of its sessions and its count. Middle, the
  sessions of the selected folder (all of them under `All`), latest activity
  first; each row shows a state marker (open in another Vibe process, working,
  waiting for you, failed, unread), the title, the branch and the last activity,
  and sessions an agent started sit under their starter (`Space` folds them).
  Right, the highlighted session's title, state and the end of its
  conversation, drawn like the conversation view, with its folder and token
  usage at the bottom. Below 110 columns the folders column goes (the list then
  groups by project and `c` keeps the current folder), below 80 the preview
  goes too. Sessions whose folder is gone from disk are hidden, from search
  too, until `g` shows them (marked `(deleted)`). Keys: `↑↓/jk` move, `←`/`h`
  go to the folders (there `↑↓/jk` pick a folder and `→`/`l`/`Enter` come
  back), `→`/`Enter` open (Vibe moves to the session's folder, asking for trust
  first when it is new), `n` new session in the highlighted folder, `f` fork,
  `r` rename, `a` archive (or restore; `.` then shows archived sessions), `u`
  mark unread or read again (not the current session, one open in another Vibe,
  or one an older Vibe saved), `/` search, `c` this folder only, `s` sort by
  activity or creation date, `.` archived sessions, `g` gone folders, `?` all keys, `Esc` back to the current
  session. A click picks a folder or a session; a click on the highlighted
  session opens it. The page reopens where it was left (folder, highlight,
  search, sort and toggles), on the session just opened after `→`, and shows
  its last listing at once while it refreshes; the first listing is read as soon
  as Vibe starts. The preview keeps the last 20 conversations it read and reads
  the rows around the highlight ahead, so moving back and forth is instant and
  an opened session shows its conversation while it loads. Deleting a session
  is in `/storage`. It opens while a turn runs too; then it refuses to switch
  sessions until the turn ends.
- `/resume` (or `/continue`) - Open the Sessions page, like `/sessions`, but
  only while idle.
- `/storage` - (Behind the `experimental_enable_storage_usage` setting, off by
  default; Mistral turns it on remotely.) Show how much disk Vibe uses: the total, active and archived
  sessions, leftover worktrees, other Vibe data, and free disk space, then every
  session by size. `Enter` shows a session's history and worktree; `a` archives
  (or unarchives) and `d` deletes it after `y` (not while a process has it open).
  `Enter` on "Archive N sessions inactive for 30+ days" opens a review: `Space`
  toggles, `a` selects all or none, `s` sorts by size or date, `Enter` archives.
  `r` re-measures everything. A startup warning appears once when the disk is
  almost full (below the lower of 10% and 20 GB free).
- `/rewind` - Rewind to a previous message, or to before a goal you set that
  has run (its `Goal set` line), which reloads its `/goal` command. Also
  triggered by pressing `Esc` twice on an empty input; if the input has
  content, the first double-`Esc` clears it instead. In the rewind panel:
  `↑/↓` pick option, `Shift+↑/↓` scroll, `←`/`Esc` edit previous message, `→`
  edit next message, `Enter` accept, `q` quit. In a resumed session, walking
  back past the loaded history (or a double-`Esc` before any prompt is loaded)
  pages older history in and moves on to the previous prompt once it lands.
  "Summarize from here" keeps the conversation before the selected message and
  replaces that message and everything after it with a summary written by the
  compaction model; "Summarize up to here" (offered when conversation precedes
  the selected message) replaces everything before it instead and keeps the
  message and what follows. Both stay in the same session and restore no
  files. While a summarize option is highlighted, typed text goes into its
  "add context (optional)" field, which guides the summary. The transcript
  shows a `Conversation summarized` row that `Ctrl+O` or a click unfolds to
  show the summary. While background processes run, a rewind or a summary
  lists them and offers "Stop them and rewind" or "Stop them and summarize"
  (keeping the typed context); `Esc` goes back to the previous choice.
- `/branch` (alias `/fork`) - Fork the current conversation into a new resumable
  session, leaving this session unchanged. A panel in place of the input shows
  the `vibe --resume <id>` command that resumes the copy; `Esc` or `Enter`
  closes it. While the agent is working, the copy stops before the running
  turn, so during the first turn it is empty. After an automatic compaction
  during the turn, `/branch` is refused until the turn ends.
- `/loop [schedule] [prompt]` - With the Unified Harness, ask the model to
  schedule a recurring prompt, e.g. `/loop every two minutes check the build`
  or `/loop weekdays at 9am review CI`.
  - With arguments, the full message is sent unchanged to the model, which uses
    the `cron` tool to schedule, list, update by ID, cancel, or clear prompts. Busy
    submissions queue.
  - Natural-language requests use the same `cron` tool:
    "show ongoing loops" uses `action: "list"`; "change its schedule" uses
    `action: "update"` with `id` and `schedule`, leaving `prompt` omitted.
    Updates accept a prompt, a schedule, or both; omitted fields stay unchanged.
    The schedule has `interval_seconds` and `cron`, exactly one non-null.
    Prompt-only and unchanged-schedule edits keep the next run; changing the
    schedule calculates the next run from now.
  - Bare `/loop` opens the loop manager in place of the input, even while the
    agent works: one row per loop (its title, recurrence such as `every 20m` or
    `weekdays 09:00`, and next run), soonest first. The highlighted loop's full
    instructions show in a pane under the rows, or beside them on a terminal at
    least 140 columns wide; `PageUp`/`PageDown` or the wheel scroll it. The rows
    keep their order while the manager is open (new loops join at the bottom)
    and are sorted again when it reopens. `r` runs the highlighted loop now
    (it fires as soon as the session is idle, then keeps its schedule), `p`
    pauses it (its row reads `paused`, it never fires and `r` is off, also
    after a restart) and `p` again resumes it with the same prompt and
    schedule, its next run counted from now, `d`
    deletes the highlighted loop at once, `n` opens a form (title, schedule as an interval like `10m` or a
    five-field cron, and multi-line instructions where `Ctrl+J` or
    `Shift+Enter` breaks the line; `Tab`/`Shift+Tab`, `↑↓` or a click move
    between fields, a click on a field's text also places the caret, `Enter`
    creates, `Esc` goes back), `Enter`, `e` or a click on the
    highlighted row opens the same form filled from that loop, where `Enter`
    saves it in place (same loop, same next run unless the schedule changed),
    `Esc` closes.
  - The status rail above the input shows a loops chip while the session has
    loops: `◷ loop in 5m`, the soonest loop's next run, rounded to the minute
    under an hour, then to the hour or day, or `◷ loop paused` when every loop is paused. Clicking it, or `Ctrl+X` then `o`,
    opens the manager like bare `/loop`; the loop list is a rail window, so
    `←→` (or `Tab`/`Shift+Tab`) move to the next item's window. The chip is the
    rail's leftmost: on a narrow terminal it is the first to shrink (`◷ 5m`)
    and the first to drop.
  - Fixed intervals run from every 30 seconds to once a year (365 days);
    calendar schedules use five-field cron in the machine's local timezone. Maximum 50 schedules per session.
  - Prompts run only while the session is live and idle, without catch-up bursts.
    Schedules persist in `scheduled-loops.json` beside the Unified session and
    are restored on resume. They do not run while Vibe is closed. `/clear`
    starts a conversation with no schedules; the cleared session keeps its own
    and runs them again when resumed. `/branch` copies them.
  - Each agent has its own schedules: a subagent calling `cron` schedules,
    lists, updates, cancels, and clears only its own prompts, never its parent's or a
    sibling's. A subagent's prompt fires as a message to that subagent once it
    is idle, and its result reaches the parent like any other subagent result,
    without starting a parent turn. Its schedules persist beside the subagent's
    session and stop with it. `/loop` and the `loops/*` client methods still
    show and manage only the main session's schedules.
- `/goal [<objective>|edit|pause|resume|clear]` - Give the session a durable
  goal that Vibe keeps working on, turn after turn, until it is done, e.g.
  `/goal make every test in tests/api pass`. Unified Harness only; not
  available in programmatic mode (`vibe -p`) or `vibe-acp`.
  - `/goal <objective>` sets the goal (4,000 characters at most; point to a
    file for a longer specification). Bare `/goal` opens a detail panel.
    `/goal edit` edits the objective, the token budget (e.g. `200k`) and the
    cost budget in USD (e.g. `$5`, `0.50`; it needs a model with prices: on
    a model without them the field is disabled and says so, unless the goal
    already has a cost budget to clear); empty means no budget. `/goal pause`, `/goal resume` and `/goal clear` do
    what they say. Replacing or clearing an unfinished goal asks for
    confirmation. All of them work while a turn runs.
  - The loading line (`Generating…`, the timer and the interrupt hint) stays
    on its row above the prompt box, also while the transcript is scrolled up.
  - The status rail on the loading line shows one chip per item, each a count
    then a muted noun, separated by `·`: `◷ loop in 5m · ◐ 1 agent · ▪ 2 tasks
    · ● 2 PRs · ▶ goal 4m · ≡ 2/5`. The goal chip shows the time spent while it runs,
    `✓ goal` once complete, else its status (tokens used against the budget
    are in its window); the todo chip shows done over total. On a narrow
    terminal the leftmost chips shrink first (`◐ 1`, `▪ 2`, `▶ 4m`), and only
    then drop; the rail never squeezes the loading line's own text. A dimmed
    `Ctrl+X to navigate` leads the rail until it takes focus, and is the first
    thing to go on a narrow row. Once you use the rail (`Ctrl+X` or a chip
    click), the hint stays hidden for 7 days, across sessions
    (`~/.vibe/cache.toml`).
    `Ctrl+X` focuses the rail and letters its items (`o` loops, `s` subagents, `b`
    background tasks, `p` PRs/MRs, `g` goal, `t` todo, `/` search): a letter opens that item's window
    in place of the input box, `←→` (or `Tab`/`Shift+Tab`) and `Enter` do the same step by step, `Esc` goes
    back. The letters show throughout navigation mode. Over an open window they
    show only until the next key: any key, even an arrow or `Ctrl+X` again,
    hides them; `Ctrl+X` once they are gone shows them again. With a window open its button stays lit, `←→` (or `Tab`/`Shift+Tab`) move to
    the previous or next item's window, and `Ctrl+X` with a letter jumps to one.
    Clicking an item opens its window; clicking it again closes it. A click,
    like `Ctrl+X`, works even while a picker such as `/model` or `/context`
    fills the box, which it closes first; a form or flow in progress (a goal
    edit, a sign-in) keeps the box. Over a question or a tool approval, the
    rail and the windows it opens take the box's place until you leave them:
    `Esc` or `Ctrl+C` comes back to the box. A key navigation mode does not use
    answers a question; over an approval such a key only leaves the rail.
    The windows list the scheduled loops (the `/loop` manager), the subagents (`Enter` views one, `s` stops the highlighted one, `a`
    stops all running or waiting ones, even when only one runs; in a subagent's view, `Ctrl+C` interrupts that subagent as it
    does the main turn (an approval or question over the view goes first, and once the stop is sent it arms the quit), `s` stops
    the highlighted one, `a` stops all of them and `Esc` returns to the main conversation without stopping anything), the running
    background commands (`s` stops one; `Enter`, or a click on the highlighted one, shows its live
    output with a draggable scrollbar, where `/` jumps to a search's latest match (`n`/`N` move between matches), `s` stops it
    and `Esc` goes back to the list; stdout and stderr arrive merged, as the task runs in a terminal),
    the PRs/MRs (as in `/pr`), the goal (`p` pause/resume, `e`
    edit, `c` clear) and the todo list; `↑↓`/`jk` or the wheel scroll the goal,
    todo and output windows, which grow up to a third of the screen, and `Esc` closes them. `Ctrl+F` in any of these windows, or in the loop
    manager, grows it to the terminal's height and back; it stays that way for the other windows. `Cmd/Alt+\` in the prompt docks
    the whole todo list on the right instead. The
    transcript marks each step: the goal set or changed, each goal turn, and
    why it stopped.
  - When a model the goal used has prices in its config (`input_price`,
    `output_price`, `cached_input_price`), the goal shows an estimated cost
    next to its tokens: in its row, its window, the detail panel and the
    transcript line that says how it ended, e.g. `12.5K tokens · $1.42 · 4m`
    (a complete goal shows what it spent, without its budgets). A goal a
    budget stopped names it: `Goal stopped: cost budget reached`. Costs use
    the same rates as `/status`. `~$1.42` is partial: a model without prices
    is left out; the detail panel names it, model by model. A goal that only used unpriced
    models shows no cost, unless it has a cost budget (`~$0.00`). With a cost budget the cost reads against it,
    e.g. `$0.42 / $1.00`; the budget does not count unpriced models either,
    which the detail panel warns about. Models from the Mistral model catalog (Mistral
    Large 4, Mistral Medium 3.5, GLM 5.3...) come without prices: to see
    their cost, give them prices with a partial `[[models]]` entry naming
    their alias in `config.toml` (see the `vibe` skill).
  - While the goal is active and the session is idle, Vibe starts the next
    goal turn by itself, after any queued prompts and due `/loop` prompts.
    These turns show no user message.
  - The model creates a goal only when the user asks for one. It can mark the
    goal complete (after checking each requirement), blocked, or paused (only
    when the user asked); everything else is the user's.
  - The goal stops when it is complete, and is then cleared: only the
    transcript keeps its summary. It also stops when it is blocked (the model says so,
    3 goal turns in a row end with no answer text and no tool call, 3 in a row
    have only failed tool calls, or a goal turn fails); when its token or cost budget is reached (soft: the
    running turn is asked to wrap up with a summary and finishes, and no new goal turn starts); when the account runs out of
    credit (HTTP 402); or when the user presses `Esc`, which pauses it.
    `/goal resume` restarts a paused, blocked or credit-limited goal; raise or
    remove the reached budget with `/goal edit` to restart a budget-limited one.
  - Tokens count the session's billable tokens (input minus cached, plus
    output), subagents included; time excludes waiting on approvals and
    questions.
  - The goal persists in `goal.json` beside the Unified session. Reopening the
    session brings an active goal back paused, and Vibe offers to resume it.
    `/clear` and `/branch` start without a goal; `/rewind` keeps a goal set
    before the message it goes back to, and removes one set after it.
  - `max_goal_token_budget` in `config.toml` caps the budget a goal may set,
    and a goal set without a budget gets that one.
- `/proxy-setup` - Configure proxy and SSL certificate settings
- `/agent` - List the agents; `/agent <name>` switches the session to one
- `/plugins` - Display the plugins this session is running (Unified Harness only). Shows each plugin's name, scope, source format, content digest, and
  components (skills, MCP servers, agents, hooks, knowledge, connectors, tools).
  `Enter` opens a plugin's page: its description, then Author, Version, Scope,
  Location, Format and Pinned in a label column, then its components by kind.
  Installed plugins that are off are listed under `Off`. `e` turns the
  highlighted one on and `d` turns a running one off: both write
  `enabled_plugins` or `disabled_plugins` in the user's `config.toml`, then
  reload the session's plugins. A plugin fixed by another config layer, one
  Vibe requires, or one from the user's library (switched from Vibe Desktop)
  offers neither key. A click highlights a plugin; a
  click on the highlighted one opens its page. Press `r` inside the view to
  reload.
- `/reload-plugins` - Re-pin this session's plugins and report what changed
  (Unified Harness only). Re-discovers plugins from disk, re-pins the
  snapshot, and prints a diff of added, removed, and updated plugins.
- `/trusted-folders` - Browse the folders stored in `trusted_folders.toml`, in
  a Trusted and an Untrusted section. `/` searches paths, `Enter` moves the
  highlighted folder to the other section, and `f` forgets its decision, so it
  follows the closest parent folder's decision, or Vibe asks again when it
  opens there. `a` trusts a new folder: the path field opens on the current
  folder, relative paths and `~` are accepted, the folders completing the
  typed path are listed (`↑↓` to pick, `Tab` to complete), and
  the view says why a path cannot be trusted (missing, a file, the home folder
  or a filesystem root). Trusting a folder trusts every folder inside it,
  except those explicitly untrusted, which the view lists. Changes apply to
  the next trust check of every running session; a session keeps the project
  config it already loaded.
- `/hooks` - Browse, add, edit and delete the hooks a session in this folder
  runs, grouped by the file that declares them, in the order they run:
  each heading says where the file sits (Managed, Project, User, Project
  plugin, User plugin) and its path. The highlighted hook's details (event, command,
  match, timeout, strict, description, file) show above the list; when they do
  not fit, the wheel and the scrollbar scroll them. `n` adds a
  hook (a form with `Save in`, `Name`, `Event`, `Match`, `Command`,
  `Timeout`, `Strict` and `Description`; `←→` change a choice, `Ctrl+J` or
  `Shift+Enter` add a line to the command or the description, and an empty
  timeout keeps the 60 s default), `Enter`/`e`
  edits the highlighted one, `x` deletes it after a confirmation, `o` opens its
  file in `$VISUAL`/`$EDITOR`, and `/` searches names, events, commands and
  matches. Only the project's and the user's `hooks.toml` can be edited;
  managed (MDM) and plugin hooks are read-only. An edit rewrites only the lines of the keys it
  changes and keeps the rest of the file, comments and unknown keys included; a file that cannot be split
  by entry (inline tables) is listed but edited only in an editor, and an
  entry that does not load is named with the reason under its file; `Enter`
  or `o` on that line opens the file. A project
  file in a folder that is not trusted is named but not loaded. Changes apply to
  new sessions (`/clear` starts one): hooks bind when a session starts.
- `/skills` - Browse and manage skills. My Skills shows one row per installed
  skill, sorted by name, the one its name resolves to: enabled (`●`) or disabled (`○`), Scope,
  Source (Local, Shared or Plugin) and, for shared skills, the pinned version,
  with `● New vN` when a number-pinned shared skill has a newer version. A
  locked skill (from a plugin, or fixed by `enabled_skills` or a
  `disabled_skills` pattern) shows its marker in the warning color and cannot be
  toggled. Narrow terminals drop the Version, Source and Scope columns, in that
  order. Skills that failed to load (a bad frontmatter, a description over 1024
  characters, an unreadable `skills.toml`) are listed under a `Failed to load`
  heading with their file and the reason. `/` searches names and descriptions;
  the highlighted skill's description shows above the rows, cut to two lines.
  `Enter` opens the skill's page: its description, then Status, Source, Scope
  and File in a label column, then its `SKILL.md` rendered as markdown under a
  rule. The arrows scroll that body on a page with no row to move to, and
  PageUp/PageDown scroll it on every page; `Shift+↑↓` keeps scrolling the
  conversation. The same keys act on the
  highlighted row and on the page, and the footer lists them in this order:
  `Space` turns the skill on or off for every scope (written to
  `disabled_skills`) when its name loads that skill; on a local skill `e` opens
  its `SKILL.md` in `$VISUAL`/`$EDITOR` (the session picks up the saved file)
  and `x` deletes its folder after a confirmation that names the folder, with
  Cancel focused first (a linked folder loses only its link); a sandboxed
  session offers neither `e` nor `x`. `n` closes the browser and puts the
  `vibe:skill-creator` skill, with "Create a new skill: ", in the input; with a
  draft already in the input it keeps the draft and asks you to send or clear it. `/skills` also opens while
  a turn runs: a change made then is saved at once and applies when the turn
  ends (`Saved; it applies when the current turn ends.`); the running turn keeps
  the skills it started with. With `experimental_enable_registry_skills`, My
  Skills and Shared are tabs, each labelled with its count and switched with
  `Tab`, `Shift+Tab`, `←` or `→`. Shared lists the shared skills you can still
  add, without the Sharing column when they all share the same way: `a` adds the
  highlighted one, tracking latest, and `Enter` opens its page to choose where
  and at which version first. `r` removes a shared skill from every scope at
  once, with no confirmation since adding it back from Shared restores it. A
  shared skill's page has a row per scope (Global, and Project inside a
  project): `vN pinned`, `alias → vN tracking`, or `not pinned`, marked
  `(shadowed)` when the name loads another pin. Enter on a scope opens its
  picker of aliases and versions on the choice in effect, else on the other
  scope's, previewing the highlighted version's body: picking one pins that
  scope at once, and `Unpin from <scope>` drops just that pin (not the last one,
  which is what `r` is for). A shared skill not added yet starts out tracking
  latest in Global, or in Project when another shared skill of its name holds Global,
  since a scope pins one skill per name and pinning over another is refused;
  each scope takes its own choice, `Don't pin here` drops one, and nothing is
  written until Add to My Skills. Each new version of a pinned skill is
  announced once, when a session starts. A session fetches the pinned skill
  bodies missing from this machine and moves alias pins to their current version
  when it starts, and again when its project changes. A sandboxed session copies
  the versions it loads into its sandbox, and keeps its older copy of a skill
  that tracks an alias when it cannot copy the new one. When the session's fetch
  succeeds, at most once a day per machine, it deletes stored versions no
  session has used for 30 days, if the registry still serves them, so a later
  sync can fetch them again. It keeps each skill's newest stored version, every
  version pinned globally, in this project or in another project a session read,
  the version each alias pin last resolved to, and every version a running
  session loads. The 30 days count from when a session last stored or used the
  version, or else from the first cleanup that saw it. Vibe releases from before
  this cleanup do not record what they load, so a version only they load through
  a project pin on its number can still be deleted. The command shadows a user
  skill named `skills`.
- `/data-retention` - Show data retention information
- `/release-notes` (alias `/whatsnew`) - Browse the release notes of every Vibe
  version, newest first, in a full-screen, searchable pager. When a new
  session starts after an upgrade (not on resume), Vibe shows the notes of
  every release since the last one seen
  (the newest five, then a pointer to `/release-notes`); the last seen version is
  `seen_whats_new_version` in `~/.vibe/cache.toml`.
- `/exit` - Exit the application

## Plugin Mentions (`@`)

Typing `@` also lists the plugins the current session runs, above the file
rows, each tagged `plugin` with its display name and description; typing
filters them by name or display name. Only plugins a mention reaches are
listed: one `/plugins` shows that is off, clashes with another plugin or was
uninstalled since the session pinned it is left out. The list is read on the first `@` of each session, and again after
`/reload-plugins`. Only a bare word after whitespace names a plugin (`@dev`,
not `mail@dev` or `@dev/`), and never in a `!` shell command. Plugins are offered even when
`enable_file_autocomplete` is off.

Tab or Enter inserts `@<plugin-name>` as one colored chip: the caret jumps
over it and one Backspace removes it whole; typing right against it turns it
back into plain text. On send, the CLI marks the plugin of each chip still in
the message (the text itself is sent as typed), and the agent is pointed at
that plugin's skills and tools for that request (a plugin with a single skill
the user may invoke gets that skill loaded, as invoking it does). Only chips
are marked: `@<plugin-name>` typed by hand is plain text.

The chip stays colored in the transcript and after a resume, and comes back
as a chip when its prompt is rewound or edited in the queue, including a
queued prompt restored after a resume, a reconnect or from another client. A prompt recalled
from history (Up, Ctrl+R, also after a restart) or returned by the external
editor comes back as plain text: pick the plugin from `@` again to mention it.
`vibe -p` sends no plugin mention.

## File Mentions (`@`)

Type `@` in the chat input to autocomplete files and folders. A bare `@`
lists non-hidden immediate children directly from the filesystem for fast
browsing. Once you type a path character, Git workspaces use tracked and
non-ignored untracked paths, including nested `.gitignore` rules; outside Git
the picker falls back to the project tree. A path starting with `/`, `~/`,
`./` or `../` lists that one directory instead, like a shell's Tab
completion: typing filters its entries, hidden ones only after a `.`.
Vibe builds no file index in the home folder, its `Desktop`, `Documents`,
`Downloads`, `Library`, `Movies`, `Music` and `Pictures` folders, `/` or a
Windows drive root such as `C:\`, `/Applications/`, `/Library/`, `/System/`,
`/usr/` and `/private/`: there, `@` only lists a typed path starting with `./`,
`../`, `~/` or `/`.
Enter inserts the chosen path and closes the picker; Tab on a folder inserts
it and keeps the picker open on its entries. A query ending in a folder's `/`
lists that folder itself first, preselected, so Enter keeps it; typing a name
drops that row. Paths with spaces are inserted
quoted (`@'~/My Folder/'`). In a `!` shell command the picker lists files only:
Tab inserts the path without `@` (`cat src/main.rs`), quoted when it holds
a space or shell character for the shell that runs it: single quotes for sh,
bash, zsh and Git Bash (`~/'My Docs/a.md'`), double quotes, backslashes and the
home folder for `~` for cmd.exe on Windows without Git Bash (a quoted path does
not run there yet). A name starting
with `-` gets `./` so it never reads as a flag. Enter runs the
command as typed, taking the path only when the typed one already names it
(`@src/` after Tab into a folder) or the arrows picked an entry. Your message text is sent as-is (the `@path` stays in the prompt);
behavior then depends on the mention kind:

- **Text files** trigger a synthetic `read_file` tool call injected right
  after your message, so the file content arrives as a fresh tool result
  every turn (no caching/dedup). The same limits as the `read_file` tool
  apply (~2000 lines / 64 KB per call; larger files are truncated or
  reported as an error result). Re-mentioning a file always re-reads it.
- **Folders** are not read automatically — the path stays in your message
  text and the agent can `read_file`/`grep` it on demand.
- **Image files** (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`) become image
  attachments — sent alongside the prompt as native multimodal content for
  vision-capable models.

Image attachments:

- Require `supports_images = true` on the active model in `config.toml`.
  The legacy loop rejects an image its model cannot read; under
  the Unified Harness the agent is shown a description of the image
  instead, and with no describer reachable the CLI refuses a pasted image.
- The describer is picked automatically: any `supports_images` model on
  the active model's **own** provider, no config needed. Same provider
  means same key and same endpoint, so no image goes anywhere the session
  was not already talking. A `vision_model` in `config.toml` overrides
  that choice and is the only way to reach another provider.
- Each image is then described once as the turn's input is prepared, and
  the agent receives the text inside an `<image alias="...">` block in
  place of the pixels. The user's prompt steers what the describer looks
  for, and the description is reused for the rest of the session. The
  describer never reasons, whatever its `thinking` says: the trace is
  charged against the description budget and buys nothing on a
  transcription. Claude models that can't turn thinking off (Opus 5.5,
  Sonnet 5.5, Fable 5) reason at their lowest level instead.
- A describe that fails does not fail the turn. The agent gets a
  placeholder saying the image could not be read, and a warning names the
  image and the provider's reason.
- With no describer reachable the image is left alone, and a model that
  cannot read images gets `[Image]` and, for an image from a file, a
  `file://` link to it.
- Snapshotted into `<session_dir>/attachments/<sha1>.<ext>` so that
  resumed sessions stay reproducible even if the source file is moved.
- Capped at 7.5 MiB per image (10 MiB once base64-encoded, the provider limit) and 8 images per message.
- Out-of-project paths work via `@/abs/path/to.png` or `@~/path/to.png`;
  the picker completes them one directory at a time.
  Drag-and-drop from Finder into Terminal, iTerm2, or Ghostty is
  intercepted at paste time: if the pasted content is a standalone existing
  absolute or home-relative file or folder (or a newline-delimited list of
  them), the input automatically prepends `@` and quotes paths containing
  spaces. This applies to text files and folders (images become
  `[Image #N]` placeholders, see below); pasted prose, relative paths, and
  missing paths are left unchanged. Pasting the same text again before any
  other edit undoes the conversion and keeps the paths as plain text. Only
  a paste or drop converts paths: typed text, text pasted around a path,
  and prompts recalled from history or the queue are never rewritten.
- **Image copy/paste from the clipboard** (macOS, Linux, Windows, WSL):
  writes the image to a persistent temporary PNG, inserts a numbered
  `[Image #N]` placeholder at the cursor, then snapshots it under the
  session attachments on submit. Image files copied in the file manager
  become placeholders too, and so does a pasted standalone image path or
  `file://` URL (under WSL, also a Windows path such as `C:\Pics\a.png`).
  In a `!` shell command a clipboard image's raw path is inserted instead,
  and a pasted path or URL stays as pasted. Two entry points:
  1. `Ctrl+V`, `Alt+V` or `Ctrl+Alt+V` inside the prompt (`Alt+V` where the
     terminal keeps `Ctrl+V` for its own paste, such as Windows Terminal).
  2. `/paste-image` slash command.

  How the clipboard is read: `osascript` (TIFF→PNG via `sips`) on macOS;
  `wl-paste` (Wayland) or `xclip` (X11) on Linux, which must be installed;
  PowerShell on Windows, and from WSL through `powershell.exe`. Over SSH the
  clipboard read is the remote machine's, so a local image cannot be pasted.
- Rendered in the chat bubble as one dim `attached image:` footer line
  per image, linking each attachment to its snapshot. Clicking opens the
  file with the OS default image viewer.

## Footer

The bottom row of the CLI reads, left to right:

- The working directory, elided from the start (`…/vibe/cli-rust`) so the project name stays visible. Clicking it copies the whole path, even shortened; dragging over it selects the dragged part.
- On the right, with a Vibe key (chat plan) and a Mistral model, the monthly Vibe Code usage gauge `usage ██▍    40%`, which opens `/usage` when clicked: the organization's spend against its allowance, re-read after each turn (at most once a minute), right after a rate limit and when the model changes. Without pay-as-you-go its fill turns yellow from 75% and red from 90% (Vibe Code stops at 100%); with pay-as-you-go it keeps its color and reads `· PAYG`, since usage past the allowance is billed. It is absent for API and Codestral keys, non-Mistral models, members without permission to see the organization's usage, and platforms without the billing API.
- Then the context gauge `ctx ▍      23k/600k`.

The session's PRs/MRs live on the status rail above the input box, with `enable_pr_monitoring` (on by default): `● PR #123`. The dot's color gives its state like GitHub (green open, red closed, purple merged, yellow in the merge queue, grey draft), and a red `✗` marks a PR that needs action. The `/pr` list uses the same colors and shows an open PR's status after its state (`open · ✗ CI failing`). Several PRs/MRs show their count, `● 2 PRs`, whatever their state, like the list it opens. A bold label means a new PR/MR or a status change not seen yet. Clicking it, or `Ctrl+X` then `p`, opens the `/pr` list and refreshes the statuses, which name the cause when known (`CI failing`, `changes requested`, `conflicts`). A session lists the PRs/MRs it or its subagents create (`gh pr create`/`glab mr create`) or check out (`gh pr checkout`/`glab mr checkout`), background commands included (there, a checkout only by URL), and, when it starts in, or moves with `/cd` to, a linked git worktree on a branch, that branch's open or draft PR/MR. Asked to follow or stop following a GitHub PR, the agent adds or removes it itself (`attach_pull_request`, `detach_pull_request`; not in `-p` mode), and a removed one leaves the rail at once; removing one changes nothing on GitHub, so its auto-merge stays as it is. Statuses refresh about every minute.

On narrow terminals the footer first turns the context then usage gauges into one-cell levels (`ctx ▁ 4%`), then shortens the working directory to its last folder (`…/cli-rust`), then drops the gauges' numbers. The working directory and the gauges stay.

The input box's top border names the active model with its thinking level (`mistral-medium-3.5[medium]`, the level muted) before the mode label, which is colored by the agent's safety; the borders themselves are neutral. Clicking the model opens `/model`, also while a turn runs. On narrow terminals the border drops the thinking level, then elides and hides the model; the mode stays whole.

## Input Queue

Prompts submitted while the agent is running are accepted by the app server
and sent one at a time: each queued prompt becomes its own turn once the
previous one finishes, like in Vibe Desktop. Each queued prompt stays
individually editable and removable. This includes plain prompts, `/skill ...`
prompts, and prompts with `@` mentions. Non-side-channel slash
commands require an idle session and are rejected while busy
with a notice above the input that stays until the next key. **Ctrl+C** removes the newest queued prompt (LIFO); **Esc**
interrupts the active turn and pauses the remaining queue; pressing Enter
(empty or not) on a paused queue resumes it. The queue's keys (`Enter steer`,
`Ctrl+C cancel last queued message`) show on its `» Queued` header, which
leaves the loading line to the interrupt hint and the status rail. An empty
Enter (or Ctrl+Enter) steers the oldest queued prompt into the running turn;
the others stay queued.

`!` commands are never queued: they run at once, beside a running turn and
beside each other. A paused queue or a history operation in flight (`/compact`,
`/clear`, `/retry`) refuses one; while the session starts, it waits. A command
that ends while no turn runs adds its output to the model's context; one that
ends during a turn does not, and a notice says so. Prompts submitted while a `!`
command runs are queued: their turn starts once the command ends, so the agent
sees the command's output, also when the command exits non-zero or times out.
**Esc** (or **Ctrl+C** once the queue is empty) interrupts every running `!`
command and pauses the queue, as for a turn; during a turn it interrupts the
turn first. A non-side-channel slash command waits for the commands too.

Allowlisted slash commands (`side_channel=True`) run immediately via a
side channel while the agent or bash is busy, or while prompts are queued.
Only one side-channel command runs at a time. Besides read-only commands
(`/help`, `/status`, `/copy`, ...), this includes settings a running turn
never reads (`/theme`, `/log-level`, `/voice`, `/proxy-setup`,
`/trusted-folders`), whose changes
are saved at once, `/branch`, which forks the conversation as it was before
the running turn, and `/sessions`, whose page lists and edits other sessions
but refuses to switch sessions until the turn ends. These still wait for a compaction or agent install to finish.
`/goal` and its subcommands also work while a turn runs: the app server tells
the model about the change before its next turn. `/model` and `/thinking` open
while a turn runs too: a pick is saved at once and applies when the current
turn ends, which keeps its model. The pickers offer the pick at once (the input
border can name it before the turn ends), and `Saved; it applies when the
current turn ends.` stays on the loading row until the turn ends.

`/compact` typed while a turn runs is queued instead: it shows under
`» Queued`, runs once the turn and the prompts queued before it end, and
prompts typed after it wait for the compaction. Once it heads the queue (the
prompts queued before it were steered or sent), **Enter** on an empty composer
(`Enter to compact now` on the `» Queued` header) interrupts the turn and
compacts as soon as it stops. **Tab** running a slash command that waits
behind it (`Tab to run it now`) interrupts the turn too but keeps the
`/compact` queued behind the held prompts. After either, only **Ctrl+C**
cancels it. Otherwise **Ctrl+C** cancels it like a queued prompt; **Esc**, a
failed or interrupted turn or a goal that started meanwhile drops it and
queues those prompts as usual, with a warning unless Esc did it. It is
refused while the queue is paused or a goal is running. The queued `/compact`
and the prompts held behind it live only in this terminal: quitting loses
them, and other clients of the session never see them.

Commands that change what a turn reads (e.g. `/config`, `/clear`, `/rewind`, `/resume`,
`/reload`, `/retry`, `/mcp`,
`/connectors`, `/plugins`, `/reload-plugins`, `/skills`) are rejected while
busy and can be retried when the session is idle. A paused queue does not count
as busy: these commands run, and `/retry` re-runs the interrupted or failed
turn first; the queued prompts are sent once the retry completes, and stay
held if it fails or is interrupted. Only `/clear`, `/compact`, `/rewind`
(also reached with Esc twice) and `/resume`, which would drop the queue, wait
until it is resumed or emptied.

While the queue is non-empty and the agent is busy, pressing **Up**
enters queue selection mode: the last queued item is highlighted and
the input is locked (no cursor, no typing). **Up/Down** navigate
between queued prompts, **Enter** loads the selected prompt into the input
for editing (press Enter again to update it in-place), **Backspace** (or
**Ctrl+C**) removes the selected item and moves selection to the next, and
**Esc** exits selection mode and
restores the original input text.
