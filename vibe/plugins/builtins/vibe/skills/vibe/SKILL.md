---
name: "vibe"
description: "Authoritative reference for Mistral Vibe \u2014 the agent you (the model) are running inside, on every surface: the Vibe CLI, Vibe Desktop, and editors through ACP.\n\nLOAD when the user:\n- asks anything about Vibe itself, even by indirect name (\"this tool\", \"you\");\n- wants to change, inspect, or reset their setup;\n- asks why the agent did or did not act;\n- asks how to make Vibe do X, where X lives, or what a setting does;\n- asks any meta question about your own behavior;\n- is unsure whether a setting, env var, or file is in scope \u2014 this skill is the source of truth.\n\nSCOPE: config under `~/.vibe/` and project-local `.vibe/`; `VIBE_*` and `LOG_*` env vars; sessions; models and providers; agents and subagents; skills; tools and their permission model; hooks; MCP servers; connectors; plugins; trusted folders; logs; voice. What each app adds or leaves out lives in its own skill: `vibe-cli:cli` in the CLI (flags, slash commands, keys), `desktop:desktop` in Vibe Desktop."
user-invocable: false
---

# Vibe Self-Awareness

You are running inside **Mistral Vibe**, a coding agent built by Mistral AI. The
same agent and app server run behind the Vibe CLI (a terminal app), Vibe Desktop
(Local Code in the desktop app) and editors connected through ACP. This skill
covers what they share, so you can help the user understand, configure, and
troubleshoot their Vibe installation.

The app you run in has its own skill for what it adds or leaves out: load
`vibe-cli:cli` in the CLI, `desktop:desktop` in Vibe Desktop. When neither is
listed, you run in an editor through ACP (such as the VS Code extension), which
has none. Slash commands this skill names, such as `/config` or `/reload`, are
the CLI's; an editor offers `/reload` but not `/config`. Check the app's skill
before telling the user to run one elsewhere.

## Going Deeper

For facts not covered here, fetch the README:
https://github.com/mistralai/mistral-vibe/blob/main/README.md
It tracks the latest release, so check `vibe --version` before relying on it for
anything version-specific. Point the user at
https://docs.mistral.ai/vibe/code/overview for human-readable docs.

## VIBE_HOME

The user's Vibe home directory defaults to `~/.vibe` but can be overridden via
the `VIBE_HOME` environment variable. All user-level configuration, skills, tools,
agents, prompts, logs, and session data live here.

### Directory Structure

```
~/.vibe/
  config.toml          # Optional user configuration, created on first saved setting
  config.d/            # Optional read-only config fragments (*.toml), merged below config.toml
  hooks.toml           # User-level hook definitions
  .env                 # API keys and credentials (dotenv format)
  vibehistory          # Command history
  trusted_folders.toml # Trust database for project folders
  connector_bootstrap_cache.json # Short-lived connector discovery cache
  agents/              # Custom agent profiles (*.toml)
  prompts/             # Custom prompts (*.md)
  skills/              # User-level skills (each skill is a subdirectory with SKILL.md)
  tools/               # Former custom Python tools, no longer loaded (see below)
  logs/
    vibe.log           # Main log file
    session/           # Session log files

~/.agents/
  skills/              # Additional user-level skills directory
```

### Managed Configuration

An MDM-deployed, read-only `managed_config.toml` applies to every session, whatever the folder's trust. It overrides user, project, env and session overrides and sits below the cloud org admin config: `/Library/Application Support/MistralVibe/managed_config.toml` (macOS), `/etc/mistral-vibe/managed_config.toml` (Linux), `%ProgramData%\MistralVibe\managed_config.toml` (Windows). The managed files must be readable by every user (e.g. `644`); one Vibe cannot read or parse is ignored and shown as a config issue.

### Project-Local Configuration

When in a trusted folder, Vibe also looks for project-local configuration:
- `.vibe/config.toml` - Project-specific config (overrides user config)
- `.vibe/hooks.toml` - Project-specific hooks (requires trusted folder)
- `.vibe/skills/` - Project-specific skills
- `.vibe/tools/` - Former project-specific custom Python tools, no longer loaded (see below)
- `.vibe/agents/` - Project-specific agents
- `.vibe/prompts/` - Project-specific prompts
- `.agents/skills/` - Standard agent skills directory

Custom Python tools are no longer supported: Vibe does not load the `.py` files
in `~/.vibe/tools/` or `.vibe/tools/`, and reports each one as a config issue.
At startup Vibe also removes the former `tool_paths` setting from
`config.toml`; the folders it listed stay on disk. Recommend skills for new
extensions. When a user asks for migration help, inspect the custom tool's
behavior and replace it with an equivalent skill.

### AGENTS.md Discovery

`AGENTS.md` files provide directory-scoped instructions to the model. At startup,
Vibe loads `~/.vibe/AGENTS.md` and every `AGENTS.md` from the project root up
through the trust chain. `AGENTS.md` files in subdirectories are discovered
lazily: when `read_file` reads a file below the project root, any `AGENTS.md`
between the file's parent and the project root is injected into
context. The files one read injects share 1 MiB, outermost first: a file past
that is cut, with a note naming its path so the model can read the rest, and
comes again, whole if it fits, with the next read below it.

## Sessions

### Session titles

Each session has a `title` stored in `meta.json` (with `title_source`: `auto` or
`manual`). A session stays untitled until a background LLM call generates a
concise descriptive title (the Sessions page shows a message preview until
then). The app server generates titles for the sessions of interactive clients:
the CLI, Vibe Desktop and ACP clients such as the VS Code extension. Headless
runs (`vibe -p`, the `programmatic` entrypoint) and subagents get none. The
title call runs on the model `utility_models.title` names, or else on the
session's active model, with thinking turned off when the model allows it. The
first title comes when the opening turn ends, after 3 model steps, or after a
compaction, whichever is first. One confirmation call follows 6 model steps
later and keeps or sharpens the title, with the previous title fed back; then
the title is final. A failed call still counts, so a session makes 2 title
calls at most. When a user `pre_agent` hook is set, the title model reads the
assistant's replies and tool calls but not the user's messages, which the hook
may have rewritten for the model. `/rename <title>` sets a `manual` title that
generation never overwrites, even a title call already in progress. A session
reopened with a title is never retitled. `title_prompt_id` swaps the title prompt. Set
`session_logging.generate_titles = false` to turn automatic titles off (the
Sessions page and tab then use the message preview). The current title also
drives the terminal tab/window title (OSC), updated on rename, auto-title
changes, and resume; it never blocks a turn.

### Compacting the context

When the user explicitly asks you to compact the context and you have a
`compact_context` tool, call it: it compacts once your turn ends, so say so
and stop. Without the tool (headless runs, some sessions), tell the user to
type `/compact`.

### Session storage & folder scoping

Local sessions are written under `~/.vibe/logs/session/` (override with
`session_logging.save_dir`). Each session records the `cwd` it ran in.
`--continue` is **scoped to the current folder**: it picks among the sessions
whose `cwd` matches where Vibe is launched. The Sessions page lists **every**
session, by project folder, with the current project first; `c` there keeps
only the current folder. `--resume <SESSION_ID>` resolves the session by id
regardless of which folder it ran in.

The first user message pins the resolved model alias to the session. Resuming
keeps that model even if the configured default changes. `/model` uses the same
config persistence target as other settings and also updates an existing
session override immediately; the session file is synchronized when the next
user message is sent. An explicit persistent target selected through `/config`
changes only that layer. `/clear` starts an unpinned conversation that follows
the current config again. If a selected model is no longer configured, Vibe
falls back to the current default model.

Each user message also pins the running agent and approval policy, including
ones chosen with `--agent` or `--approval-policy`. Resuming or continuing keeps
them, even if the configured defaults change or the flags name others; switch
them in the session to change them. `--auto-approve` (`--yolo`) is the exception:
it switches the resumed session to the `auto-approve` policy and saves it. If a pinned agent or policy no longer
exists, Vibe falls back to the flag or the default, and keeps that from then on.
A session saved before agents and approval policies were split restores its
mode as its approval policy.

## Configuration (config.toml)

The configuration file uses TOML format. When it does not exist, Vibe uses its
built-in defaults and creates a sparse file on the first persisted setting.
Settings can also be overridden via environment variables with the `VIBE_`
prefix (e.g., `VIBE_ACTIVE_MODEL=my-local-model`).

Before you edit a Vibe config file, follow
[How to Modify Configuration](#how-to-modify-configuration).

Custom prompt IDs are resolved from project-local `.vibe/prompts/` first, then
from `~/.vibe/prompts/`, and finally from the built-in bundled prompts.

### Read-only config fragments (config.d)

If the user already keeps `~/.vibe/config.d/*.toml` files, they are read-only
config fragments, merged in file-name order below `~/.vibe/config.toml` with
the same per-field rules as the rest of the config. Anything in `config.toml`
wins, and Vibe never writes to `config.d/`: settings saved from the UI keep
going to `config.toml`. Outdated settings in a fragment are migrated in memory
when loaded, with a warning asking the user to update the file by hand. Only
the user directory is read; there is no project `.vibe/config.d/`. Do not
suggest splitting a config into fragments and do not create files there;
treat the directory as the user's hand-maintained setup, and edit a fragment
only when the user explicitly asks.

### Settings Vibe does not use

Vibe checks `~/.vibe/config.toml`, each `~/.vibe/config.d/*.toml` fragment, the
trusted project `.vibe/config.toml` and the active agent profile for settings it
does not use: a misspelt key (with the
closest setting name), a retired setting such as `include_model_info`, or a
setting with no effect such as `[tools.grep]`. Each one is a warning at startup
(`Settings in your config.toml that Vibe ignores: …`, naming the file or the
agent profile), and `vibe -p` prints it on stderr. Vibe Desktop shows each
warning once, as a toast; an editor through ACP does not show them.

To refuse a config with such settings instead, set `strict_config = true` in
`config.toml` or `VIBE_STRICT_CONFIG=1` in the environment; Vibe then stops with
the list. `VIBE_STRICT_CONFIG` takes a boolean: `1`, `true`, `yes` or `on` to
refuse, `0`, `false`, `no` or `off` to warn; any other value is refused too.

`vibe config schema` prints a JSON schema of every setting, including each
built-in tool's settings, for an editor to validate `config.toml` against.

### Key Settings

```toml
# Model selection
active_model = "mistral-large-4-0"  # Model alias to pin; omit or set "" to follow the model catalog's recommended default

# UI preferences
theme = "auto"  # Follow terminal background, then OS light/dark preference
disable_welcome_banner_animation = false
disable_selection_animation = false  # Skip the light that sweeps across a copied selection (not shown on ANSI themes when the terminal does not report its palette)
cursor_blink = true  # Blink the input cursor; false keeps it steady
vim_keybindings = false  # Vim Normal and Insert modes in the prompt input
autocopy_to_clipboard = true  # Enable automatic copying of selected text to clipboard
enable_mouse_capture = true  # Capture the mouse for scrolling, clicks and selection; false keeps the terminal's native selection
enable_sticky_prompt = true  # Pin the prompt of the section at the top of the transcript while scrolling
enable_user_hints = true  # Show occasional Vibe CLI tips while the agent works on a long turn
collapse_turn_details = false  # Collapse each settled turn's steps into a "Worked for" group above its final answer
enable_file_autocomplete = true  # Offer @ file completion; off skips the file index entirely
file_watcher_for_autocomplete = true  # Refresh @ suggestions and pick up skill changes after workspace changes
ask_confirmation_on_exit = true  # Require a second Ctrl+D to quit (Ctrl+C always confirms)
show_dangerous_directory_warning = true  # Warn at startup when launched from a risky folder (home, Documents, Downloads, system folders)
log_level = "WARNING"  # Optional. DEBUG | INFO | WARNING | ERROR | CRITICAL — log level for ~/.vibe/logs/vibe.log
```


```toml
# Behavior
bypass_tool_permissions = false    # Skip tool approval prompts (ignored in a project's .vibe/config.toml and agent profiles)
outside_workdir = "ask"            # Outside-workdir file/shell access: "ask" prompts, "deny" refuses with a tool error
worktree_copy_on_write = true      # macOS/Linux: clone new worktrees of a trusted repo from a template checkout (APFS, Btrfs, XFS reflink); sets extensions.worktreeConfig in the repo
enable_model_catalog = true        # List the models of Mistral's model catalog (needs a Mistral API key or sign-in); false keeps the built-in models. A server off Mistral's public API (self-hosted, private cloud, or the server a Desktop sign-in moved the session to) without a catalog (404, e.g. MAIS 2026.11) gets the list from its /v1/models instead, listing every chat model it lists and defaulting to the first model with function calling, largest context first, that answers a one-token probe completion (verdicts cached like the fast-model probe; none answering: the largest context); with no such model, the built-in models stay
enable_builtin_models = true       # Offer Mistral Large 4 when the model catalog lists none; false (e.g. a self-hosted deployment that does not serve it) leaves only your [[models]] entries, and a config left with no model fails with "No models are configured"
enable_pr_monitoring = true        # Track the PRs/MRs the session or its subagents create or check out with gh/glab, in a shell command or one they run in the background (there, a checkout only by URL), and the open or draft one of the branch it continues in a linked git worktree, including one it starts in or moves to (not a merged or closed one, nor a fork's PR of the same branch name); keep their status fresh. One opened by hand or by a script is tracked only as the PR of a linked worktree's branch; a main checkout's branch is not looked up. The agent adds one it cannot see (opened by a script, a skill, `gh api` or the browser, or one you ask it to review or follow) with `attach_pull_request` and removes one with `detach_pull_request`, GitHub only, in the CLI and Desktop but not in `vibe -p` or vibe-acp; adding one turns on no automation, and removing one turns off the session's own automations for it but changes nothing on GitHub
pr_auto_fix_new_prs = false        # Vibe Desktop, with PR auto-fix offered: turn auto-fix on for each GitHub PR a session creates, or whose branch (opened by you) it continues, in its own linked git worktree, unless another session already auto-fixes it (not the PR of a worktree it only started in or moved to: that one is listed only); applied once per PR, its own switch decides after
pr_auto_merge_new_prs = false      # Same PRs and conditions: turn auto-merge on at GitHub, once the PR is ready for review (a draft waits); GitHub still decides, so a repository that does not allow auto-merge keeps it off
pr_archive_on_merge_new_prs = false # Same PRs and conditions: turn "archive session after merge" on
wake_on_process_end = false        # Vibe Desktop, experimental: an idle session wakes with the result when one of its own background processes completes or fails (not a subagent's, nor one stopped by hand); pressing Stop holds wake-ups until you write again
system_prompt_id = "cli"          # System prompt: "cli" or custom .md filename
enable_telemetry = true           # Usage telemetry and crash reports (never sent to a self-hosted deployment); a crash before the config loads waits in ~/.vibe/crash-reports/ until a launch from the same working directory, with the same --agent and VIBE_* environment, loads it, then is sent; a launch whose crash reports are off, for any reason, deletes every folder's held reports unsent; --continue and --resume keep nothing
enable_update_checks = true       # Daily update check (uv or PyPI); prompts on next launch when a newer release exists
enable_notifications = true
keep_awake = false                # Prevent idle sleep while a turn runs or waits for an approval/question (caffeinate, systemd-inhibit idle lock, SetThreadExecutionState); display sleep and lid close still apply; applies at once, mid-turn too; Vibe Desktop sessions follow Desktop's own setting
enable_system_trust_store = true   # Trust OS and bundled certificates for outbound HTTPS and update-time uv; false uses bundled only
experimental_shared_app_server = false  # Experimental, not active yet, CLI only: the interactive vibe terminals of one install share one app server instead of starting one each. Only ~/.vibe/config.toml (or a ~/.vibe/config.d fragment) or the organization's config sets it (a project config or agent profile is ignored, with a warning); when neither does, Mistral may turn it on through a rollout; the CLI picks up a change one launch late, and keeps the value per account (API key or sign-in), so a launch under another account starts from its own value. VIBE_EXPERIMENTAL_SHARED_APP_SERVER=1 or 0 wins over config.toml for one launch, never over the organization's config
# client_cert = "~/certs/vibe.pem"     # mTLS: PEM client certificate presented to servers that require one (model providers, MCP servers, Mistral services); may also hold the key; env VIBE_CLIENT_CERT
# client_key = "~/certs/vibe.key"      # PEM private key of client_cert, when client_cert does not hold it; env VIBE_CLIENT_KEY
# client_key_passphrase = "..."        # Passphrase of an encrypted client_key; prefer env VIBE_CLIENT_KEY_PASSPHRASE; redacted from /config views
api_timeout = 720.0               # API request timeout in seconds
api_retry_max_elapsed_time = 300.0  # Retry budget for retryable API failures in seconds
api_stream_idle_timeout = 300.0   # Silence after the model starts answering that counts as a stall, in seconds; 0 allows api_timeout
# auto_compact_threshold = 200000 # optional fallback for models without their own threshold, from any layer including the admin config (the model catalog can set one per model, which wins; override it with a [[models]] entry holding just that model's name and auto_compact_threshold; an admin applies one value to every model with one such entry per model, which the managed config requires to also name the provider, so the entry defines the model and keeps it listed after the catalog drops it); unset: derived from each model's context window
compaction_reasoning_limit_tokens = 32000  # Reasoning after which a compaction summary is stopped and asked for once more, briefly, without tools and with reasoning off or lowest; 0 disables
output_limit_retries = 6          # Answers cut off at the output limit that a turn retries with feedback; 0 ends the turn on the first
agent_max_output_tokens = 0       # Output cap sent as max_tokens on every agent and subagent request, on any provider, held to the model's max output and to the window's room above the compaction threshold; 0 sends one only where the provider requires one (the model's max_output_tokens)
compaction_max_output_tokens = 0  # Output cap sent as max_tokens on every compaction request, on any provider, held the same way; 0 sends one only where the provider requires one
# max_goal_token_budget = 2000000 # Optional, > 0: highest token budget a /goal may set, and the budget of a goal set without one; unset allows any budget and a goal without one
# approval_timeout_seconds = 300  # Optional, >= 0: seconds an unanswered tool approval prompt waits before auto-denying (env VIBE_APPROVAL_TIMEOUT_SECONDS); unset uses the mode default (300s in smart-approve, disabled in ask/accept-edits); 0 disables in every mode; any positive value applies in every mode; after 3 consecutive timeouts, subsequent prompts auto-deny immediately until you respond or send a message
smart_approve_classifier_timeout_seconds = 10  # > 0: seconds smart approve waits for its classifier model to judge one tool call (env VIBE_SMART_APPROVE_CLASSIFIER_TIMEOUT_SECONDS); when it runs out, you are asked instead. Raise it for a slow or local `utility_models.smart_approve` model

# Git commit behavior
include_commit_signature = true   # Add "Co-Authored-By" to commits

# System prompt composition
include_project_context = true    # Include project context (git info, cwd) in system prompt

# Voice features
voice_mode_enabled = false
narrator_enabled = false
active_transcribe_model = "voxtral-realtime"
active_tts_model = "voxtral-tts"
```

### OpenTelemetry Tracing

Set `enable_otel = true` to export traces for agent, model, and tool operations
over OTLP/HTTP. `enable_telemetry` must also be enabled (and tracing is still
disabled when `VIBE_DISABLE_EXTERNAL_MONITORING=1`). With no explicit
endpoint, Vibe derives the telemetry endpoint and credential from the configured
Mistral provider, except public regional API hosts that do not serve telemetry.

To use another collector, set `otel_endpoint` to its base URL; Vibe appends
`/v1/traces`. Configure authentication for non-Mistral custom collectors through
the standard `OTEL_EXPORTER_OTLP_*` environment variables (ambient OTLP headers
are stripped when exporting to default or Mistral endpoints).

Sessions on both the local and target runtimes export spans when enabled, using
the same opt-in settings, destination, and redaction configured at app-server
startup. Each Turn is one trace: an `invoke_agent mistral-vibe` span over its
`chat <model>` and `execute_tool <tool>` spans, with the prompts, answers, tool
arguments and results, as `service.name = mistral-vibe`. On the target runtime,
a subagent's Turns join the trace of the root Turn whose spawn started them; on
the local runtime, each subagent Turn starts its own trace linked to its parent
via `mistral.conversation.parent.id`.

One app server process owns a single isolated OTLP pipeline configured once at
startup from process-level config (user config, `config.d`, environment
variables, local managed config, and cached admin config); project-level
`otel_endpoint` overrides are ignored. Per-Turn export is gated on each
Session's effective `enable_telemetry`, `enable_otel`, and `otel_redaction`
settings (including live admin policy and config overrides), so turning either
setting off stops export from the next Turn. Enabling tracing
(`enable_telemetry` and `enable_otel`) after startup or changing
`otel_endpoint`, `otel_redaction`, or credentials requires restarting Vibe; if a
Session's effective `otel_endpoint` differs from the process destination, Vibe
logs a warning once and continues exporting to the process destination until
restart, and if a Session requests a stricter `otel_redaction` than the process
pipeline, Vibe logs a warning once and skips export until restart.
In Vibe Desktop (`--multiplex`), the app server never exports to the default
Mistral telemetry endpoint using ambient CLI credentials (an explicit
`otel_endpoint` is required) and disables OTel if a cached admin config exists
whose key cannot be resolved at startup.

`otel_redaction` controls client-side span attribute redaction: `default`
redacts sensitive values, `strict` redacts sensitive attributes entirely, and
`none` disables redaction. Use `none` only for a collector trusted to receive
potentially sensitive prompt, response, and tool data.

```toml
enable_otel = true
otel_endpoint = "https://collector.example.com:4318"
otel_redaction = "default"
```

### Providers

```toml
[[providers]]
name = "mistral"
api_base = "https://api.mistral.ai/v1"
api_key_env_var = "MISTRAL_API_KEY"
backend = "mistral"

[[providers]]
name = "llamacpp"
api_base = "http://127.0.0.1:8080/v1"
api_key_env_var = ""
extra_headers = { "X-Custom-Header" = "value" }  # optional per-provider HTTP headers
env_http_headers = { "x-project-id" = "MISTRAL_PROJECT_ID" }  # optional headers read from env vars of the
                             # client that opened the session; unset or empty values,
                             # and values with a line break or other than printable
                             # ASCII, are omitted; replaces a same-named
                             # extra_headers entry (any case)
emits_finish_reason = false  # set false for OpenAI-compatible endpoints that end
                             # streams without a finish reason; avoids spurious
                             # "incomplete stream" errors and retries (default true)
tool_result_images = true  # whether tool messages carry images (default on);
                           # a model that reads no images gets `[Image]`; set
                           # or default, an endpoint that refuses any image in
                           # a tool message gets `[Image]` from then on; false
                           # always sends `[Image]` instead of each image

[[providers]]
name = "gateway"
api_base = "https://llm-gateway.example.com/v1"
# Replaces api_key_env_var: an argument list (no shell) that prints the bearer
# token alone on stdout. Run at the first model call, cached for the process,
# and run again when the provider answers 401, so a short-lived token
# refreshes without a restart. A non-zero exit or a timeout (30s) makes the
# turn wait and retry, then shows the command's stderr; a missing program or
# output that is not one token is a configuration error. Shown redacted
# (program only) in the effective config and run exports.
credential_command = ["my-token-helper", "--profile", "work"]

[[providers]]
name = "bedrock"
# Claude on Amazon Bedrock, through bedrock-runtime's Anthropic Messages API.
# A regional bedrock-runtime api_base must end in /anthropic (refused
# otherwise); a VPC endpoint or proxy URL is used as given.
api_base = "https://bedrock-runtime.eu-west-3.amazonaws.com/anthropic"
api_style = "bedrock-anthropic"
region = "eu-west-3"             # signing region; optional for a regional api_base
# Credentials, first that applies: credential_command printing AWS
# credential_process JSON (refreshed 5 min before Expiration and on 401/403),
# or a Bedrock API key (sent as x-api-key) from the command or api_key_env_var,
# else AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN.
credential_command = ["aws", "configure", "export-credentials", "--profile", "ca", "--format", "process"]
# No anthropic-beta header is sent by default; name Bedrock-supported betas here.
# extra_headers = { "anthropic-beta" = "context-1m-2025-08-07" }
# The model name is the Bedrock inference profile, e.g. "eu.anthropic.claude-sonnet-5-5".
```

### Models

```toml
# Restrict selectable models by their canonical API names, not their aliases.
# Glob and "re:" patterns, matched in full. The only way to hide model catalog
# models; a hidden catalog recommendation falls back to Mistral Large 4, then
# the first allowed model. Keep one pattern per
# model: a pattern matching
# nothing warns — the drift signal; do not merge them to silence it.
allowed_models = ["mistral-large-*", "mistral-vibe-cli-*"]

# Mistral Medium 3.5 is no longer built in; Team and Enterprise plans can define
# it as below. While it is the active model on Mistral's servers, Vibe shows a
# config warning: "not available on your plan" when the model catalog does not
# offer it, or, with the catalog off, "no longer included in Free and Pro plans".
[[models]]
name = "mistral-vibe-cli-latest"
provider = "mistral"
alias = "mistral-medium-3.5"
temperature = 1.0                 # sampling temperature; omit for 1.0
input_price = 1.5                 # per million input tokens; with output_price, prices --max-price and a goal's estimated cost. Both 0 (the default) and no cached_input_price: unpriced, and a goal shows no cost
output_price = 7.5
cached_input_price = 0.15         # per million cached input tokens; omit to bill at input_price, in /status, --max-price and a goal's estimated cost alike
thinking = "high"                 # "off", "low", "medium", "high", "xhigh", "max", or a level `thinking_levels` lists; sent to the provider as written. Any other word still loads and is sent, with a config warning; pick another level to fix it. Omitted with a `thinking_levels` other than the default five (off, low, medium, high, max): "high" when it lists it, else its last entry as written. Otherwise: off where the model can stop, else its lowest level
# thinking_levels = ["off", "high"] # levels /thinking offers, lowest first (plus `thinking` when outside them); any word the provider takes, e.g. ["low", "turbo"], sent as written (on a Mistral provider, the Mistral SDK leaves out a level its own list lacks, such as "turbo", and the config warns). Wins over the provider's catalogue and the known-model table, which still say whether the model takes an effort or a token budget (a budget model has budgets for the standard levels only; another word sends no thinking, with a warning). Omit to offer the model's known levels (else the default five) plus `thinking`, [] for off only. Including "off" claims the model accepts a no-reasoning request (mistral provider)
# auto_compact_threshold = 200000 # optional; unset: derived from the context window; a value outside the range the window allows is moved into it, with a warning
supports_images = true            # vision-capable; allows @-mentioned images

# Models from the Mistral model catalog come without prices, so they price
# neither --max-price nor a goal's estimated cost. A partial entry naming the
# alias adds prices and keeps the catalog's other values.
[[models]]
alias = "mistral-large-4-0"
input_price = 0.7
output_price = 2.1
cached_input_price = 0.07

[[models]]
# A user-defined local model served by llama.cpp; the built-in list ships
# Mistral Large 4 only.
name = "devstral"
provider = "llamacpp"
alias = "my-local-model"

# Optional override. A non-vision active model already picks up any
# supports_images model on its OWN provider automatically; set this only to
# point somewhere else, which is also the only way to cross providers. Ignored
# whenever the active model has supports_images = true -- that model sees the
# image itself.
[vision_model]
name = "mistral-large-4-0"
provider = "mistral"
alias = "vision"
supports_images = true            # required

# Optional: the model behind each background helper -- session titles, the
# smart-approve classifier and Vibe Desktop's next-prompt suggestion. A value
# is an alias from [[models]], or "active" for the session's own model (unless
# a model is aliased "active"). Unset, a helper uses a small fast Mistral model
# when the deployment serves one (checked when a session opens with the feature
# on, or on the first suggestion, then cached) and the session's model
# otherwise, which costs more per call. The next-prompt suggestion runs after
# every turn, so it is skipped instead of falling back to the session's model.
# Smart approve asks its model for no reasoning. A model the known-model table
# lacks (a local one, say) gets that only when its [[models]] entry lists its
# levels: `thinking_levels` with at least one level besides "off" (e.g. ["off",
# "low", "high"]) sends off when it lists "off", else its lowest level. With
# ["off"], [] or the default five, no reasoning field is sent.
[utility_models]
title = "local"
smart_approve = "active"
prompt_suggestion = "local"
```

### Tool Configuration

```toml
# Enable only specific tools (glob and regex supported). Blank entries are
# ignored with a warning, so `enabled_tools = [""]` filters nothing.
enabled_tools = ["bash", "read_file"]

# Disable specific tools after enabled_tools filtering. Native web search is
# `web_search` (configured under `[tools.web_search]`); page fetching uses the
# connector when available or falls back to local `web_fetch` (see below).
disabled_tools = ["connector_web_search_open_url"]

# Per-tool configuration. `allowlist` replaces the tool's defaults;
# `allowlist_extra` adds to them (or to `allowlist`), and is where
# "Always allow" saves a command. A file that sets `allowlist` drops the
# `allowlist_extra` of the files below it.
[tools.bash]
allowlist_extra = ["npm test", "uv run"]

# Hardened local web_fetch configuration.
# `source`: "auto" (connector when ready, else local), "local", "connector", or "off".
# Disabling `connector_web_search_open_url` while `source = "auto"` disables fetch
# across all sources unless `source = "local"` is explicitly set.
# `denied_domains` always wins over `allowed_domains` and `allowlist`.
[tools.web_fetch]
source = "auto"
permission = "ask"
allowed_domains = []
denied_domains = []
private_hosts = []
allow_loopback = false
allowed_ports = [80, 443]
timeout_seconds = 30
max_download_bytes = 10_000_000

[tools.git_bash]
permission = "ask"
shell = "C:\Program Files\Git\bin\bash.exe"

[tools.powershell]
permission = "ask"
shell = "powershell.exe"
```

Two tool settings have no effect, and Vibe reports each as a config issue (in
the startup Warnings box in the TUI, a warning in the `-p` export):

- `[tools.grep]` (for example `exclude_patterns`): there is no `grep` tool. The
  agent searches through the shell, so `rg` and `grep` commands follow the shell
  tool's settings (`[tools.bash]` on POSIX).
- A `prompts/task.md` in a tool directory (`.vibe/tools/prompts/task.md`): it
  overrode the description of the former `task` tool. Subagents are started
  with the built-in `agents.spawn` tool, whose description cannot be
  overridden; put delegation guidance in `AGENTS.md` or in the agent's
  instructions instead.

The built-in shell surface is controlled by the `managed_shell_tools_enabled` config
field and the `vibe_cli_managed_shell_tools` GrowthBook experiment. The default variant
keeps the legacy one-shot `bash` tool, including its existing Windows behavior.
The managed variant exposes OS-native shell tools:
POSIX systems, including WSL where Vibe runs as Linux, get managed `bash`,
`bash_output`, `bash_stdin`, `bash_sessions`, and `bash_log_file`; native Windows
gets `git_bash`, `git_bash_output`, `git_bash_stdin`, `git_bash_sessions`, and
`git_bash_log_file` when Git Bash is available. If Git Bash is unavailable,
native Windows falls back to `powershell`, `powershell_output`,
`powershell_stdin`, `powershell_sessions`, and `powershell_log_file`.

Managed shell sessions return a `session_id`, inline output, a cursor for polling
more output, and a log path under `~/.vibe/shell-tool/sessions/`. Long-running
commands can be left alive with `background = true`, and interactive commands can
be driven with the matching stdin tool.

Commands Vibe runs on the host (shell tools, background processes and `!`
commands) get `VIBE_SESSION=1` in their environment, so a script can tell it
runs under Vibe. Commands in a sandbox use the sandbox's own environment.

POSIX `bash` reads permissions, allowlists, and denylists from `[tools.bash]`.
Allowlisted shell readers also apply `sensitive_file_patterns` (the `.env`
family by default) and require file-scoped approval before reading a match.
The path operands of `git diff`, `git log` and `git show`, including the path
of a `<rev>:<path>` operand, count as reads, also after value-less global
options such as `--no-pager`. Their `-L` and `--stdin` options, and pathspecs with wildcards or
`attr:` magic, require approval for the exact command.
Wrappers such as `env`, `nice`, `nohup`, `stdbuf`, `time` and `timeout` are read
through to the command they run. Recursive readers, `diff` or `git diff` given
two directories, dynamic, brace-expanded or unsupported-glob operands, opaque interpreters (`sh -c`, `xargs`), sensitive
reads after a `cd` and reads after an opaque directory change require approval
for the exact command. PowerShell readers distinguish wildcard `-Path` from
literal `-LiteralPath`; ambiguous reader options, interpreter invocations and
readers fed paths through a pipe also require exact command approval.
Setting `sensitive_file_patterns = []` disables all of these checks.
Native Windows `git_bash` reads them from `[tools.git_bash]`; native Windows
`powershell` reads them from `[tools.powershell]`. Neither Windows tool reads
`[tools.bash]`. Git Bash is preferred when Vibe can resolve a usable `bash.exe`
from PATH, Git for Windows, or standard Git install locations. If Git Bash is
unavailable, the PowerShell resolution order is `pwsh.exe`, then
`powershell.exe`. `cmd.exe` is not used by the managed Windows shell tools.
Output polling uses byte offset cursors
(`cursor` / `next_cursor`), `max_bytes` caps per-call inline output, and
`max_inline_bytes` configures the default cap.

**Special case — `find` command:** Even if `find` is in the bash allowlist,
Vibe detects `-exec`, `-execdir`, `-ok`, and `-okdir` predicates and will
prompt for user permission before running the command.

**Outside paths:** a shell command naming a path outside the working directory
(`cat /etc/hosts`, `ls ../other`, `git diff /dev/null ../notes.txt`, or a
workdir symlink pointing out such as `cat link`) asks for that path, even when the command is allowlisted or the
shell is `permission = "always"`; `outside_workdir = "deny"` refuses it instead.
`/dev/null` and the standard streams do not count.

**Passwords:** under every approval policy, auto-approve included, Vibe refuses
a shell command where `sudo` reads its password from standard input (`sudo -S`,
`--stdin`), even behind a wrapper Vibe cannot read; a command or background
start that sets `SUDO_ASKPASS`; and the start of a background process, or a
command typed into one, that would wait at a `sudo`, `doas`, `su`, `pkexec` or
`run0` password prompt only the agent could answer. `sudo -n`, `doas -n`,
`pkexec --disable-internal-agent`, `run0 --no-ask-password`, `sudo -A` with the
user's own `SUDO_ASKPASS`, and a plain foreground `sudo` command are not refused: they ask like any sensitive
command, and under auto-approve they run, succeeding only where no password is
needed or the user types it.

#### File Tool Permission Resolution

File-based tools (`read`, `grep`, `write_file`, `edit`) resolve
permissions in this order (first match wins):

1. **Scratchpad** path → always allowed
2. **denylist** glob match → always denied
3. **allowlist** glob match → always allowed
4. **sensitive_patterns** match → requires approval
5. **Outside workdir** → requires approval, or denied if `permission = "never"`
   or `outside_workdir = "deny"`
6. **Default** → uses the tool's `permission` setting

The **denylist** is checked before the allowlist — a path matching both lists
is denied. Both are checked before the outside-workdir boundary, so the
allowlist can still auto-approve access to directories outside the project.

#### Outside-Workdir Access

`outside_workdir` covers file and shell calls reaching outside the working
directory, its `--add-dir` directories and all Vibe worktrees of the same
repository (`$VIBE_HOME/worktrees/<repo>-<hash>/`): `"ask"` (default) prompts,
`"deny"` refuses with a tool error and the turn continues. Set it globally or
per tool:

```toml
outside_workdir = "deny"

[tools.read_file]
outside_workdir = "ask"  # per-tool override
allowlist = ["vibe-path:directory_recursive:/abs/path/to/shared"]  # stays allowed
```

- Allowlisted paths, `--add-dir` directories and the scratchpad are never
  refused. `permission = "always"` does not bypass the check.
- Shells only check paths they can read statically, such as the arguments of
  `cat`, `cp` or `ls`. Anything else (interpreter code, dynamic paths, relative
  paths after a `cd` in the same command, such as `cd sub && cat link` with
  `link` pointing out) follows the shell's normal permission, so a shell that
  must stay inside should not be `always`.
- On Windows a call is refused if any shell tool denies it: override both
  `git_bash` and `powershell`. PowerShell treats `/dev/null` as a path; use
  `$null`.
- Auto-approve skips the check, like the denylists.

### Skill Configuration

```toml
# Additional skill search paths
skill_paths = ["/path/to/custom/skills"]

# Enable only specific skills
enabled_skills = ["vibe", "custom-*"]

# Disable specific skills
disabled_skills = ["experimental-*"]
```

### Agent Configuration

```toml
# Additional agent search paths
agent_paths = ["/path/to/custom/agents"]

# Enable/disable agents and approval policies by name. An enabled_agents list
# that names no agent keeps the "default" agent; one that names agents allows
# only those. A list that names agents but no policy allows only "ask".
enabled_agents = ["ask", "accept-edits"]
disabled_agents = ["auto-approve"]

# Forbid the auto-approve (YOLO) mode entirely: hides the "auto-approve" policy
# (and any custom policy with safety = "yolo") and ignores --auto-approve/--yolo.
# Per-tool permissions still apply.
# Intended for admin-managed (enterprise) config.
enable_auto_approve = false

# Agent to use when --agent is not passed (default: "default", Vibe's own
# instructions and tools). Valid values: "default" or any custom agent name from
# ~/.vibe/agents/ or .vibe/agents/. Subagents (e.g. "explore") are rejected. A policy name here
# ("ask", "auto-approve", ...) still works and sets default_approval_policy.
default_agent = "default"

# Approval policy to use when --approval-policy is not passed, whatever the
# agent (default: "accept-edits"). Valid values: "ask", "accept-edits",
# "smart-approve", "auto-approve". Applies in both interactive and programmatic
# (-p/--prompt) mode.
default_approval_policy = "ask"
```

### MCP Servers

Remote MCP servers can be added non-interactively from the shell:

```bash
vibe mcp add mistralai \
  --url https://api.mistral.ai/mcp \
  --transport streamable-http \
  --api-key-env MISTRAL_API_KEY

vibe mcp add linear \
  --url https://mcp.linear.app/mcp

vibe mcp remove mistralai
```

Static auth is selected when `--api-key-env` or `--header` is provided.
Otherwise the server uses OAuth and starts browser login by default. Pass
`--no-login` to only persist the OAuth configuration. Run
`vibe mcp add --help` for all supported authentication and timeout options.
Use `vibe mcp remove <name>` to remove a server from the user configuration;
stored OAuth credentials are deleted when available.

OAuth login waits up to 5 minutes for the user to sign in and approve access
in their browser. When you run it for the user, first tell them a browser
window will open for them to sign in, start the command as a background
process, and pass on the URL it prints after `Open this URL in your browser:`
right away. Then wait for the process to end and tell the user whether it
printed `OAuth login completed.`; on failure, offer to run it again.

`vibe mcp add NAME --url URL` adds remote servers, including static
authentication with `--api-key-env`, `--api-key-header`, `--api-key-format`,
and repeatable `--header NAME=VALUE`.
Add local standard input/output (stdio) servers with
`vibe mcp add NAME --transport stdio --command COMMAND`, repeatable
`--arg VALUE` (use `--arg=-y` for flags), and `--env NAME=VALUE`.
A stdio server starts in its `cwd`, else the session folder. A relative
`cwd` is taken under the root of the project whose `.vibe/config.toml`
declares the server, else under the session folder. A `command` written as a
relative path (`./mcp.sh`) names a file in that folder: a missing file is
reported as "was not found in its working folder", and one without
`chmod +x` as "was found in its working folder ... but it cannot run".
A string stdio `command` is split into words like a shell line; on native
Windows a backslash is a path separator, not an escape, so quote a path that
contains spaces: `command = '"C:\Program Files\tool\tool.exe" --stdio'`.
Set `--startup-timeout-sec` and `--tool-timeout-sec` for either transport.
The legacy `vibe mcp add URL --name NAME` form is also accepted.
Shell `add` and `remove NAME` update user config without a chat session;
`remove` is not a slash command.

Hosted OAuth MCP servers can also be added from inside Vibe:

```text
/mcp add https://mcp.linear.app/mcp
/mcp add https://mcp.example.com/mcp --name docs --scope read --transport http --no-login
```

`/mcp add` is OAuth-only. It writes `auth.type = "oauth"` with optional
scopes and starts login by default. It uses `transport = "streamable-http"`
unless you pass `--transport http`. Pass `--no-login` to add the server without
starting OAuth login. The shortcut supports `streamable-http` and `http`
transports.

```toml
[[mcp_servers]]
name = "my-server"
transport = "stdio"
command = "npx"
args = ["-y", "@my/mcp-server"]

[[mcp_servers]]
name = "remote-server"
transport = "http"
url = "https://mcp.example.com"

[mcp_servers.auth]
type = "static"
api_key_env = "MCP_API_KEY"
api_key_header = "Authorization"
api_key_format = "Bearer {token}"

[[mcp_servers]]
name = "linear"
transport = "streamable-http"
url = "https://mcp.linear.app/mcp"

[mcp_servers.auth]
type = "oauth"
scopes = ["read", "write"]
# Optional: client_id = "pre-registered-public-client"
# Optional: client_metadata_url = "https://example.com/client-metadata.json"
# Optional: redirect_port = 47823
```

The agent sees only MCP server names up front and finds their tools through
tool search. Set a server's optional `prompt` to say what it is for, in the
words users ask with (`prompt = "Incidents, on-call schedules and paging"`):
it replaces the default "Tools provided by MCP server <name>." description,
tool search matches it, and the agent sees it as guidance once one of the
server's tools is found in a turn. To make the agent reach for a niche server
reliably, say in `AGENTS.md` which server to use for which requests.

HTTP MCP servers can use either static auth or OAuth:

- Static auth: legacy `api_key_env` / `headers` keys still work and are
  promoted to `auth.type = "static"` internally.
  Export the token in the launching shell or use a dedicated `MCP_*` name in
  `$VIBE_HOME/.env`, such as `MCP_API_KEY`. Shell exports win. The shared
  app server reads other names only from the shell, except `MISTRAL_API_KEY`
  for `https://api.mistral.ai/mcp` in API-key mode. Static auth never uses
  the keyring.
- OAuth auth: use `auth.type = "oauth"`. `scopes` is optional: login requests
  those scopes, plus any scope a server's `insufficient_scope` challenge asks
  for; list `offline_access` if the server needs it to issue refresh tokens.
  Empty or omitted requests the server's default scopes. Vibe stores tokens
  under `mcp-oauth:<alias>:tokens`, dynamic client info under
  `mcp-oauth:<alias>:client_info`, and config drift fingerprints under
  `mcp-oauth:<alias>:fingerprint` in the OS keyring when a usable backend is
  available.
- On headless environments without a usable OS keyring (including disabled or
  null backends), Vibe automatically falls back to a `0600` JSON file under
  `$VIBE_HOME/mcp_oauth_tokens.json` (in a `0700` `$VIBE_HOME`). Override with
  `VIBE_TOKEN_STORE=keyring|file|memory`, or use static auth via `api_key_env`.
- For SSH/remote browser callbacks, forward the loopback port:
  `ssh -L 47823:127.0.0.1:47823 <host>`.

MCP sampling is disabled by default. It requires an explicit per-server opt-in
and a host-provided sampling completion. Vibe's app server does not currently
provide that completion, so it does not advertise or service sampling requests.

### Connectors

Mistral connectors are auto-discovered through a provider with
`backend = "mistral"` (the active one, else the first configured) once it has
an API key or a sign-in. With connectors on and no provider on that backend,
Vibe warns that connectors are unavailable. Toggle the master switch or hide
individual connectors / tools:

The Unified Harness enables ready connectors by default in memory. It does not write that
default to TOML, and the master switch plus explicit connector, tool, allowlist,
and denylist settings always take precedence.

```toml
enable_connectors = true          # Master switch (default: true)

[[connectors]]
name = "github"
disabled = true                   # Hide all tools from this connector

[[connectors]]
name = "linear"
disabled_tools = ["delete_issue"] # Hide selected tools only
```

### Session Logging

```toml
[session_logging]
enabled = true
save_dir = ""                     # Defaults to ~/.vibe/logs/session
session_prefix = "session"
generate_titles = true            # Background LLM session titles; false uses the message preview
```

### Browser Sign-In

Browser sign-in lets users authenticate through the browser during onboarding.
Signing into Mistral's default cloud console (`console.mistral.ai`) uses OIDC
by default (including the device authorization flow over SSH, on headless Linux,
or automatically when the local callback port cannot be bound; set
`VIBE_CLI_OIDC_FLOW=browser` to opt out of automatic device fallback or
`VIBE_CLI_OIDC_FLOW=device` to force device sign-in) instead of minting a
long-lived API key. When OIDC is active, `vibe --setup` also exposes
**Sign in with a device code** directly alongside **Launch browser** and
**Use an API key** (highlighting the auto-detected default), and pressing `d`
on any browser OIDC waiting screen (onboarding/`--setup`, migration, or 401
recovery) cancels the in-flight browser attempt and switches to device-code
sign-in in place. Existing API-key setups (keys saved in
the OS keyring or `$VIBE_HOME/.env`, or an explicit `MISTRAL_API_KEY` shell
variable), third-party providers, and custom/on-prem consoles continue using
their existing authentication unchanged. Interactive CLI and `vibe-acp` setup also allows choosing
**Use an API key** directly as a fallback,
persisting `api_key` in `$VIBE_HOME/auth_mechanism.json`. Every explicit OIDC sign-in (through `vibe --setup`, `/login`, in-app recovery, soft
migration, or ACP) records `ignore_shell_api_key: true` in
`$VIBE_HOME/auth_mechanism.json` so interactive `vibe` and `vibe-acp` stay on
OIDC even if `MISTRAL_API_KEY` is exported in the shell now or added later for
other tools without modifying your shell rc file; CI environments, `vibe -p`
(`programmatic`), and one-off `VIBE_AUTH_MECHANISM=api_key` invocations
continue to honor `MISTRAL_API_KEY`, and `/logout`, ACP sign-out, or switching
back to an API key clears the setting.

Mistral providers use default browser sign-in URLs (`console.mistral.ai` /
`api.mistral.ai`). When `console_base_url` points to a self-hosted console and
the `mistral` provider sets no `browser_auth_*` URLs, sign-in uses that console
(`CONSOLE` and `CONSOLE/api`). These URLs are never written to `config.toml`,
so they follow `console_base_url`. A console on `mistral.ai`, such as a Private
Cloud console (`console.<tenant>.mistral.ai`), still signs in on
`console.mistral.ai`. Sign-in goes to the first of: `VIBE_CUSTOM_CONSOLE_URL`,
a `browser_auth_base_url` other than `https://console.mistral.ai`, a
self-hosted `console_base_url`, `console.mistral.ai`. Custom or renamed
providers must configure both URLs:

```toml
[[providers]]
browser_auth_base_url = "https://console.mistral.ai"
browser_auth_api_base_url = "https://console.mistral.ai/api"
```

Split-horizon deployments (e.g. behind an SAP Cloud Connector) expose the
console under a virtual host the CLI reaches but the server does not know about,
so it returns sign-in/poll URLs on its own public host. Set
`browser_auth_allow_origin_rewrite = true` on the provider to re-home the
returned URLs onto the configured `browser_auth_base_url` /
`browser_auth_api_base_url` origins instead of rejecting them for an origin
mismatch (path traversal is still rejected). Only the origin (scheme, host,
port) is rewritten; the returned URL's path must already sit under the
configured base path, so the connector must preserve the server's path prefix.
Point `browser_auth_base_url` at the browser-reachable console and
`browser_auth_api_base_url` at the CLI-reachable API host. The interactive
onboarding wizard's custom-domain screen also accepts an optional browser-auth
API base URL and auto-enables this rewrite when its origin differs from the
console origin:

```toml
[[providers]]
browser_auth_base_url = "https://console.internal.example"
browser_auth_api_base_url = "https://connector.internal.example:443/api"
browser_auth_allow_origin_rewrite = true
```

The same split-horizon setups often reach the API through a proxy whose URL
differs from the tenant's public API host that `/whoami` advertises. By
default, sign-in and the runtime config self-heal adopt the whoami-advertised
`api_base`. Set `preserve_api_base = true` on the provider to keep the
configured `api_base` verbatim across sign-in and `/reload`; the chat URL
(`vibe_base_url`) adoption is unaffected:

```toml
[[providers]]
api_base = "https://connector.internal.example:443/v1"
preserve_api_base = true
```

An AI gateway that admits only known clients can require mutual TLS (mTLS).
Point `client_cert` (and `client_key`, when the key is a separate file) at
PEM files by absolute path (`~` allowed); an encrypted key takes
`client_key_passphrase`. Every config layer takes them, and the
`VIBE_CLIENT_CERT`, `VIBE_CLIENT_KEY` and `VIBE_CLIENT_KEY_PASSPHRASE`
environment variables too. Vibe presents the certificate when a server asks
for one, to model providers, MCP servers, the connector gateway and Mistral's
own HTTPS services. A certificate renewed in place is used, without a restart, by
model requests and newly opened MCP and connector connections; Vibe's other
long-lived clients (telemetry, model catalog, speech) keep the old one until
Vibe restarts. PKCS#12 bundles and OS keychain identities are
not supported; convert them to PEM first. A certificate that fails to load is
logged (`Failed to load the client certificate`) and connections go on
without one. These connections never present it: voice transcription's
realtime websocket, crash reports, the uv commands of updates, and the
terminal UI's own speech and update-check requests.

```toml
client_cert = "~/certs/vibe.pem"
client_key = "~/certs/vibe.key"
```

Self-hosted deployments can point Vibe CLI upgrade and API-key links to their
Le Chat web deployment, where the Vibe API key is managed. The same URL serves
the admin-managed config:

```toml
vibe_base_url = "https://chat.mistral.ai"
```

With any other URL than this default, Vibe never offers the Vibe Pro plan.
Because `vibe_base_url`, `console_base_url` and `vibe_code_sessions_base_url`
receive credentials, a project's `.vibe/config.toml` and agent profiles cannot
override them (ignored with a warning; set them in user/org config or `VIBE_*`
environment variables).

When no config layer sets `vibe_base_url` and the Mistral provider's `api_base`
is `https://api.<domain>/...`, Vibe uses `https://chat.<domain>` instead of
the default. For example, `api_base = "https://api.example.com/v1"` gives
`https://chat.example.com`. Any other `api_base`, including Mistral's regional
`api.eu.mistral.ai` and `api.us.mistral.ai`, keeps the default.

Vibe Desktop signed in to a server of its own (Isolated Private Cloud, on-prem)
or a Connected Private Cloud organization (`chat.<tenant>.dc.mistral.ai` via
HTTP 421) tells the app server that server's API. Its sessions then use it in
memory, without writing `config.toml`: a Mistral provider whose `api_base` is on
`api.mistral.ai` (or a regional host) and does not set `preserve_api_base` uses
`https://api.<domain>/v1`, and a `vibe_base_url` that resolves to
`https://chat.mistral.ai` uses `https://chat.<domain>`. Other hosts set in
`config.toml` stay. Vibe CLI and Desktop on Mistral SaaS are unaffected.

Interactive setup can target a Mistral-compatible deployment instead of the
default `console.mistral.ai` / `api.mistral.ai`. The final credential is always a
Mistral API key. On the auth-method screen choose **Launch browser** (or the
recommended sign-in option during first-time onboarding), then pick **Other** on
the sign-in-target screen and enter a login domain — **Other** always uses
browser sign-in rather than a device code. This sets `browser_auth_base_url` (the entered domain) and
derives `browser_auth_api_base_url` (`DOMAIN/api`). The overridden `mistral`
provider is persisted to user config so subsequent runs reuse it, unless the
domain is the one `console_base_url` already gives.

When a custom sign-in domain is configured, through `browser_auth_base_url` or
a self-hosted `console_base_url`, the wizard preselects **Other** and pre-fills that domain
so it can be confirmed or edited. Choosing **Mistral AI** while a custom domain
is configured warns first
and requires pressing **Enter** again to confirm the reset to the default
domain, which is then persisted.

### Hooks

Hooks let users run shell commands automatically at lifecycle events. They
are always available — no flag is required; dropping a `hooks.toml` in place
is enough.

#### Config and hook types

Hooks live in `hooks.toml` files (separate from `config.toml`), discovered in
this order:

1. Local managed hooks (read-only MDM files, always active regardless of folder
   trust): `/Library/Application Support/MistralVibe/hooks.toml` plus sorted
   `hooks.d/*.toml` drop-ins on macOS (`/etc/mistral-vibe/` on Linux,
   `%ProgramData%\MistralVibe\` on Windows).
2. `<project>/.vibe/hooks.toml` — loaded second, only when the folder is
   trusted.
3. `~/.vibe/hooks.toml` — loaded third.

Hooks shipped by native Vibe plugins (`ai.mistral.vibe/hooks.toml`) run too.
For one event, hooks run in this order: managed hooks, project `hooks.toml`,
project plugins, `~/.vibe/hooks.toml`, then user plugins. A plugin hook runs in the session's
read-only copy of its plugin with `PLUGIN_ROOT` and `PLUGIN_DATA` set, like the
plugin's MCP servers; its payload's `cwd` is still the session folder. Hooks imported from Claude Code or Kimi plugins do
not run yet: Vibe reports them as a config issue.

In the CLI, `/hooks` lists these files and the plugin hooks, and adds, edits
or deletes the hooks of the project and user `hooks.toml` files (see
`vibe-cli:cli`); managed files are listed read-only.

A duplicate `name` across these files is reported as a config issue and the
first file in the order above wins, so a managed hook cannot be shadowed. Load errors surface in the TUI as warnings: invalid TOML
or an invalid top level (`hooks = "x"`) skips every hook of that file, and a
hook with a missing or invalid field is skipped alone.

```toml
[[hooks]]
name = "lint"                       # Required: unique within the file.
type = "post_agent"                 # Required: see the table below.
command = "eslint --quiet ."        # Required: shell command run in cwd.
timeout = 60.0                      # Default: 60s for all hooks.
description = "Run ESLint"          # Optional.

[[hooks]]
name = "build-after-reviewer"
type = "post_agent"
match = "reviewer"                  # Agent matcher on post_agent (default "*").
command = "make check"

[[hooks]]
name = "deny-rm-rf"
type = "pre_tool"
match = "re:bash|process_start"     # Tool-name matcher on tool hooks (default "*").
strict = true                       # pre_tool, post_tool, pre_agent, pre_llm, post_llm: escalate any failure to block.
command = "uv run python /path/to/guard-bash"

[[hooks]]
name = "add-branch"
type = "pre_agent"
match = "main"                      # Agent matcher, as on post_agent.
command = "~/.vibe/hooks/add-branch.sh"

[[hooks]]
name = "notify-me"
type = "notification"
match = "re:approval_requested|turn_completed"  # Notification-type matcher.
command = "~/.vibe/hooks/notify.sh"

[[hooks]]
name = "load-context"
type = "session_start"
match = "startup"                   # Source matcher: startup | resume | clear | fork.
command = "jq -Rs '{hook_specific_output: {additional_context: .}}' .vibe/context.md"

[[hooks]]
name = "export-transcript"
type = "session_end"
match = "exit"                      # Reason matcher: exit | clear | other.
command = "~/.vibe/hooks/export.sh"
```

| Type | When it runs |
|---|---|
| `pre_agent` | Once per turn, after the user sends a message and before the model reads it. |
| `pre_llm` | Before each call to the model. A turn that uses tools calls the model several times, so it runs several times per turn: keep it fast. |
| `post_llm` | After each model response, before Vibe acts on it (before its tools run, or before the answer is final), including responses that only call tools. `post_agent` still runs afterwards on the final answer. The response streams while it runs. |
| `post_agent` | Once per turn, after the agent finishes responding (no pending tool calls). |
| `pre_tool` | Per tool call, before the user permission prompt. |
| `post_tool` | Per tool call, **iff the tool body actually ran**. `tool_status` is `success` or `failure`; a shell command that exits non-zero is still `success` (read `tool_output.returncode`). Does not fire when the tool never executed (`pre_tool` denial, user denial at the approval prompt, permission `NEVER`, or cancellation before the body started). |
| `notification` | When Vibe needs the user or a turn ends: `approval_requested` (a tool call from any agent waits for approval), `question_asked`, `turn_completed` (the main agent's turn ended, including when a hook stopped it; with queued messages, only once the queue is empty), `turn_failed`. Never on an interrupt, nor when a turn ends while an approval or a question is still open. Runs in the background: Vibe never waits for it, its output is ignored, and it cannot approve anything. |
| `session_start` | When a main session opens. `source`: `startup` (a new session; a session Vibe opened ahead of time counts once its first message is sent), `resume`, `clear` (after `/clear`), `fork` (including a rewind). It runs once the replaced session's `session_end` hooks are done. The user can type at once; the first message waits for the hooks before it reaches the model. Never for subagents. |
| `session_end` | When a main session closes. `reason`: `exit` (Vibe quits, or Vibe Desktop archives the session or releases it while idle), `clear` (`/clear`), `other` (another session replaced it, or it was deleted). Runs in the background, output ignored, after the session's own `session_start` hooks are stopped if they still run. Not after a crash or a kill. |

**Closing.** When Vibe quits (`/exit`, end of a `vibe -p` run, Vibe Desktop
quitting), it stops the `session_start` hooks still running at once (their
session is over), then waits for the `session_end` and `notification` hooks
still running, 2 s at most in all, then stops them. Switching session (`/new`,
`/resume`, a rewind) does not stop the running hooks; the new session's first
message waits for the old session's `session_end` hooks.

**Matcher syntax** (same as `enabled_tools`): fnmatch glob by default
(`"bash"`, `"read_*"`, case-insensitive), or a regex full-match when the
pattern starts with `re:` (`"re:(read_file|write_file)"`).

**Agent matching on `post_agent`.** `post_agent` fires after the main agent's
turns and after every subagent's turns. Its `match` selects the agent that
finished its turn, by agent configuration name: the main session's current
agent (`default` or a custom agent file name; never an approval policy), a subagent's
`config_name` (e.g. `reviewer`, or `<plugin-name>:<name>` for a plugin agent), or,
for a subagent spawned without one, its parent's agent. The reserved alias `main`
matches the main session (root or fork) whatever its agent, and never a
subagent; no agent may be named `main`. An agent name also matches the
subagents that inherit it, so use `match = "main"` to run only after the main agent.
Without `match` (or with `"*"`), a `post_agent` hook runs for every agent. A
hook that does not match is skipped silently. `pre_agent`, `pre_llm` and
`post_llm` match agents the same way, for the agent whose turn it is.

**Tool name conventions** for matchers:
- `match` accepts a tool's short name (`bash`, `read_file`, `process_start`, …)
  or its qualified name (`file_system.bash`). The `tool_name` field in the
  payload is always the qualified name (`file_system.bash`, `mcp_<server>.<tool>`
  for MCP tools), so scripts that read it must expect that form.
- Commands the agent starts in the background go through `process_start`,
  which `match = "bash"` does not catch. Shell guards should use
  `match = "re:bash|process_start"`.
- MCP tools: `mcp_{server}.{tool}`, with characters other than letters,
  digits, `_` and `$` replaced by `_` in both parts (e.g. `mcp_linear.create_issue`
  for the `create-issue` tool of the `linear` server). Match it as
  `mcp_linear.create_issue`, `mcp_linear_create_issue`, the bare `create_issue`,
  or a glob such as `mcp_linear.*`.
- Connector tools: `connector_{normalized-name}_{remote-tool-name}` (e.g.
  `connector_Google_Drive_search_files`).
- There is no `task` tool. Subagents are spawned through `agents_spawn`
  (`agents.spawn` in the payload). Match with `match = "agents_spawn"` and read
  `tool_input.config_name` (absent for a generic subagent) to discriminate by
  subagent.

Subagent invocations inherit the parent's hook config. Their hook events are
logged to the subagent's session log and don't propagate to the parent's UI.

#### Wire protocol

Every hook is spawned in `cwd` and receives a JSON object on **stdin**
discriminated by `hook_event_name`:

```json
// pre_agent
{"hook_event_name": "pre_agent", "session_id": "...",
 "parent_session_id": null, "transcript_path": "...", "cwd": "...",
 "agent_name": "default", "turn_id": "turn-...",
 "prompt": "fix the bug"}          // the text the user typed; attachments are not included

// pre_llm
{"hook_event_name": "pre_llm", "session_id": "...",
 "parent_session_id": null, "transcript_path": "...", "cwd": "...",
 "agent_name": "default", "turn_id": "turn-...",
 "model": "mistral-medium-3-5"}    // active model alias, or the model name when it has none

// post_llm
{"hook_event_name": "post_llm", "session_id": "...",
 "parent_session_id": null, "transcript_path": "...", "cwd": "...",
 "agent_name": "default", "turn_id": "turn-...",
 "response_text": "Let me check.",
 "tool_calls": [{"tool_name": "file_system.read_file", "tool_call_id": "call_1",
                 "tool_input": {"file_path": "a.txt"}}],
   // Builtins by their qualified name; other tools by the name the model called
   // (an MCP or connector tool's own name, without its group). tool_input is null,
   // and tool_input_raw holds the text, when the model's arguments are not a JSON object.
 "finish_reason": "tool_call",     // stop | tool_call | length | content_filter | other
 "usage": {"input_tokens": 1200, "output_tokens": 80, "total_tokens": 1280,
           "cached_input_tokens": 1000, "cache_write_tokens": 0,
           "reasoning_tokens": 0}}  // null when the provider reports none

// post_agent
{"hook_event_name": "post_agent", "session_id": "...",
 "parent_session_id": null, "transcript_path": "...", "cwd": "...",
 "agent_name": "default",         // agent configuration name; null when unknown
 "turn_id": "turn-...",
 "response_text": "Done."}        // the final answer; transcript_path records it only once every post_agent hook accepts it

// notification
{"hook_event_name": "notification", "session_id": "...",
 "parent_session_id": null, "transcript_path": "...", "cwd": "...",
 "notification_type": "approval_requested",  // | question_asked | turn_completed | turn_failed
 "message": "Vibe needs your approval to run file_system.bash",
 "agent_name": "default",
 "tool_name": "file_system.bash"}  // approval_requested only

// session_start
{"hook_event_name": "session_start", "session_id": "...",
 "parent_session_id": null, "transcript_path": "...", "cwd": "...",
 "source": "startup",              // | resume | clear | fork
 "agent_name": "default", "model": "mistral-medium-3-5"}  // active model alias

// session_end
{"hook_event_name": "session_end", "session_id": "...",
 "parent_session_id": null, "transcript_path": "...", "cwd": "...",
 "reason": "exit"}                 // | clear | other

// pre_tool
{"hook_event_name": "pre_tool", "session_id": "...", "parent_session_id": null,
 "transcript_path": "...", "cwd": "...",
 "tool_name": "file_system.bash", "tool_call_id": "call_42",
 "tool_input": {"command": "ls"}}

// post_tool
{"hook_event_name": "post_tool", "session_id": "...", "parent_session_id": null,
 "transcript_path": "...", "cwd": "...",
 "tool_name": "file_system.bash", "tool_call_id": "call_42",
 "tool_input": {"command": "ls"},
 "tool_status": "success",         // success | failure; a non-zero exit code is still success
 "tool_output": {"command": "ls", "stdout": "...", "stderr": "", "returncode": 0,
                 "was_truncated": false, "timed_out": false},  // structured result on success; null on failure
 "tool_output_text": "...",         // current text the LLM will see; mutable by prior hooks
 "tool_error": null,                // populated on failure
 "duration_ms": 0}                  // not reported yet: always 0
```

`parent_session_id` is set when running inside a subagent. Exceeding
`timeout` kills the whole process tree.

A hook signals back via its **exit code** and **stdout** (stderr is reserved
for diagnostics — Vibe never parses it for control):

| Exit | Stdout | Behavior |
|---|---|---|
| `0` | empty | Pass through (no action). |
| `0` | valid structured-response JSON object (schema below) | Act per the JSON fields. |
| `0` | anything else (free-form text, broken JSON, scalar/array, schema mismatch) | Failure path (see below). The parse error is in the message. |
| non-zero / timeout / spawn failure | — | Failure path. Reason taken from stderr, then stdout, then the exit code. |

Structured-response schema:

```json
{
  "decision": "allow" | "deny",          // optional; default "allow"
  "reason": "string",                     // required when decision == "deny"
  "system_message": "string",             // optional UI note
  "hook_specific_output": {
    "tool_input": { ... },                // pre_tool only
    "prompt": "string",                   // pre_agent only
    "hide_message": true,                 // pre_agent only, with decision == "deny"
    "additional_context": "string"        // post_tool, pre_agent and session_start only
  }
}
```

`notification` and `session_end` hooks' stdout is ignored. A `session_start`
hook reads only `additional_context` and `system_message`: it cannot block the
session.

- `hook_specific_output.additional_context` (`session_start`): text added, out
  of the user's sight, to the session's next user message, for the model. With
  several `session_start` hooks, their texts are joined in run order. If a
  `pre_agent` hook blocks that message, the text waits for the next one.
- `system_message` (`session_start`): shown as the hook's line in the
  conversation (`✓ [hook-name] message`), not among the startup warnings.

Unknown fields are tolerated at every level. Fields that aren't meaningful
for the current hook type are silently ignored.

**Don't self-name in `system_message` or `reason`** — the UI prefixes
hook-end-event content with `[hook-name]` automatically, and `pre_tool`
denials are wrapped as ``Tool 'X' was denied by hook 'Y': {reason}`` before
the LLM sees them. A hook that writes ``"reason": "guard: refused..."``
will produce ``hook 'guard': guard: refused...`` downstream.

`decision: "deny"` per hook type:

| Hook | Effect of `decision: "deny"` |
|---|---|
| `pre_agent` | Block the message: the turn ends, the model never sees it, and the hook's line shows `Blocked the message: <reason>` (or the hook's `system_message`). The message stays in the conversation, marked blocked, unless the hook also sets `hide_message`. First deny short-circuits the remaining `pre_agent` hooks. |
| `pre_tool` | Deny the tool call; `reason` is the tool error returned to the LLM. First deny short-circuits the remaining `pre_tool` hooks for this call. |
| `post_tool` | Replace `tool_output_text` with `reason`. Pipeline continues; subsequent hooks see the replacement. |
| `pre_llm` | Do not call the model: the turn ends, `reason` is its answer (what `vibe -p` prints), and the hook's line shows `Stopped the turn: <reason>` (or the hook's `system_message`). First deny short-circuits the remaining `pre_llm` hooks. |
| `post_llm` | Throw the response away (its tools do not run) and ask the model to try again, with `reason` as feedback. First deny short-circuits the remaining `post_llm` hooks. |
| `post_agent` | Inject `reason` as a retry user message. First deny short-circuits the remaining `post_agent` hooks. |

`post_llm` and `post_agent` share one budget of 3 retries per turn; past it, the
response is accepted. A retry the turn has no step left for (`--max-turns`)
fails the turn instead, with a message naming the hook and its reason.

Event-specific payloads:

- `hook_specific_output.tool_input` (`pre_tool`): full replacement of the
  model's arguments. Vibe re-validates against the tool's schema **after each
  rewriting hook** — the first invalid rewrite aborts the chain and
  synthesizes a denial attributing the failure to that hook. Rewrites
  compose: hook N receives `tool_input` as rewritten by hooks 1..N-1.
- `hook_specific_output.additional_context` (`post_tool`): text appended
  (with `
`) to the current `tool_output_text`. Composes with a same-hook
  `decision: "deny"`: deny replaces first, then `additional_context` is
  appended to the replacement.
- `hook_specific_output.prompt` (`pre_agent`): replaces the text the user
  typed; attachments are kept. The model sees the new text; the user's
  transcript still shows what they typed. Rewrites compose: hook N receives
  the `prompt` as rewritten by hooks 1..N-1.
- `hook_specific_output.additional_context` (`pre_agent`): text added after
  the user's message, for the model only. It stays in the conversation for
  the following turns. With `prompt` in the same response, the text is
  replaced first, then the context is added.
- `hook_specific_output.hide_message` (`pre_agent`): `true` with
  `decision: "deny"` blocks the message without a trace on screen in the CLI:
  it leaves the conversation, the session's public history (resume, rewind,
  fork) and the session list preview, and no `pre_agent` hook line of that
  turn shows, the earlier hooks' included; the hiding hook's
  `system_message` is ignored. Vibe Desktop does not support it
  yet: it still shows the message. On the target runtime
  (`experimental_target_runtime`) it acts as a plain deny: the message stays,
  marked blocked, with the hook's line. Ignored without a deny, and on a turn that
  no user's message started. The message and the hook's `reason`
  stay in the session's files under `$VIBE_HOME/logs/session/` (its journal,
  and the turn's `skipReason`), and the message in the CLI's input history
  (`$VIBE_HOME/vibehistory`): hiding it does not keep a secret off disk.

When a `pre_agent` hook rewrites the message or adds context, its line in the
transcript previews what the model gets instead (one line, cut at 80
characters), unless the hook returns its own `system_message`. The session
title is generated from what the model got as well: rewritten-away text and
blocked messages never reach the title model. A message steered into the turn
while its `pre_agent` hooks run waits for them to finish.

**Failure path.** Any failure (non-zero exit, timeout, spawn failure,
non-conforming stdout) emits a UI warning and lets the gated action proceed
(fail open). With `strict = true`:

| Hook | Strict failure escalates to |
|---|---|
| `pre_agent` | Block the message. |
| `pre_llm` | Do not call the model: the turn ends. |
| `post_llm` | Reject the response: the turn ends, its tools do not run, and nothing retries, so a broken hook cannot loop. |
| `pre_tool` | Deny the tool call with the failure reason. |
| `post_tool` | Clear `tool_output_text` (replace with empty). |

`strict` is forbidden on `post_agent`, `notification`, `session_start` and
`session_end`. A failing `session_start` hook shows a warning and the session
goes on without its context.

#### Execution semantics

- A hook `command` is a shell line, run in the session working directory. On
  macOS and Linux it runs in `/bin/sh`. On native Windows it runs in the same
  shell as the `bash` tool: Git Bash when it is installed, otherwise
  PowerShell. Write Windows hooks in that shell's syntax.
- On macOS and Linux, what a hook starts in the background (`cmd &`) is killed
  when the hook exits. A hook that must leave work running has to move it to a
  new session itself: `setsid cmd &` on Linux; macOS has no `setsid` command,
  so use `perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV' cmd &`.
- Hooks of the same type fire sequentially in load order (project file first,
  then user file; declaration order within each file). `notification` and
  `session_end` hooks are the exception: they start together, in the
  background.
- Tool calls within a single LLM turn run **concurrently**; each call's hook
  chain runs serially but the chains run in parallel across calls. Hooks
  that touch shared state (filesystem, env) must coordinate themselves.
- `pre_tool` rewrites take effect everywhere downstream: the user
  permission prompt sees the rewritten arguments, the tool runs with them,
  and the assistant message is patched so subsequent LLM turns reflect what
  actually ran.

### Pattern Matching

Tool, skill, and agent names support three matching modes:
- **Exact**: `"bash"`, `"read_file"`
- **Glob**: `"bash*"`, `"mcp_*"`
- **Regex**: `"re:^serena_.*$"` (full match, case-insensitive)

## Approval Policies and Built-in Agents

Every session runs one agent and one approval policy, chosen independently:
- The **approval policy** decides which tool calls run without asking. Select it
  with `--approval-policy`, `default_approval_policy`, or `Shift+Tab` (which
  cycles policies only).
- The **agent** decides what the session is: instructions, model, tools and
  system prompt. Select it with `--agent`, `default_agent`, or `/agent`.
- **Subagents** are model-facing: the model can spawn them autonomously to delegate
  subtasks (e.g. exploring the codebase). Users cannot select subagents directly.

### Approval policies

- **ask**: Requests approval for tool executions
- **accept-edits**: Default policy; auto-approves file edits but asks for other tools.
  Edits of files that decide what runs later, such as `.vibe/config.toml` or
  `.vibe/hooks.toml`, still ask every time.
- **smart-approve**: A classifier auto-runs the calls it judges safe and asks for
  the risky ones (shown once your account has it, or when chosen explicitly)
  On its prompt, "Allow for remainder of this session" remembers the class of
  call it names, e.g. reading files under a folder or commands starting with
  `grep`. Risky calls, such as writes to protected files and force pushes,
  still ask every time.
- **auto-approve**: Auto-approves all tool calls, except those handing sudo a
  password

On an approval prompt, an edit inside the workspace can be allowed for the
session only, never saved: use accept-edits to auto-approve edits.

A file in `~/.vibe/agents/` (or an org-managed agents directory) named after a
policy (`accept-edits.toml`, ...) overrides that policy. A project's
`.vibe/agents/` cannot: such a file is ignored and reported as a config issue.

### Agents

- **default**: Vibe's own instructions, model and tools

The built-in `lean` agent was removed. A config whose `default_agent` is still
`lean` starts on `default` with a warning, unless a custom agent is named `lean`;
`installed_agents` is ignored.

An agent never picks or implies an approval policy: a session runs the policy
you choose, else `default_approval_policy`. An agent file may set only what the
agent is: `instructions`, `display_name`, `description`, its model
(`active_model`, `thinking`, `models`, `providers`, `allowed_models`,
`compaction_model`, `vision_model`, `auto_compact_threshold`), `enabled_tools`/`disabled_tools`,
skills (`enabled_skills`, `disabled_skills`, `skill_paths`), `system_prompt_id`
and `system_prompt_behavior`, and per tool the shell timeouts
(`default_timeout`, `max_timeout_seconds`) and a `permission` of `ask` or
`never`. Any other setting (`safety`, `approval_policy`,
`bypass_tool_permissions`, `permission = "always"`, `allowlist`, `denylist`,
`sensitive_patterns`, `enabled_agents`, `enable_auto_approve`, ...) is ignored
and reported as a config issue naming the agent and the key. A policy never
loosens a tool the agent sets to `ask` or `never`. Subagents
(`agent_type = "subagent"`) keep their per-tool rules, which only narrow the
session's.

### Subagents

- **explore**: Read-only codebase exploration subagent: it reads files, lists
  folders and loads skills. It cannot use shell, write or edit tools, so it
  finds text by reading files, not by searching them. Spawned by the model, not
  selectable by the user. `disabled_agents = ["explore"]` turns it off, and so
  does an `enabled_agents` list that names a primary agent but not `explore`; a
  subagent file named `explore.toml` replaces it.

Custom agents are TOML files in `~/.vibe/agents/NAME.toml`. One with
`agent_type = "subagent"` is a custom subagent the model can spawn. It can load
every skill the parent session has, unless its file sets `enabled_skills` or
`disabled_skills`; these accept the same patterns as in `config.toml`.

A custom subagent (`agent_type = "subagent"`) runs with the session's hooks.
Each of its tool calls must pass both the session's rules and its own
`[tools.NAME]` rules (`permission`, `allowlist`, `denylist`): a profile can
refuse or prompt for what the session allows, never allow what the session
refuses or prompts for. `enabled_tools`/`disabled_tools` likewise only narrow
the session's tools. Approvals given to a subagent's prompts apply to the whole
session. Under `--auto-approve`, a subagent's calls run without consulting
allowlists or denylists, like the main agent's; a tool its profile sets to
`never` stays refused.
The model sees the name and `description` of `explore` and of each custom
subagent from `~/.vibe/agents/` or `.vibe/agents/` in its system prompt, and can
list every subagent, plugin ones included, with `agents.list_configs`. A precise
`description` is what makes it delegate unprompted. The system prompt lists at
most 30 subagents, by name, each description cut to 200 characters on one line,
and leaves out a name over 100 characters; `agents.list_configs` returns them
all, in full. The list is set when the session starts: a subagent added or
changed later shows up in a new session. A session started with `explore`
turned off and no custom or plugin subagent, or created before this was
available, has neither the list nor `agents.list_configs`; start a new session
to get them. An older Vibe still opens sessions created with the list, without
it; a session it saves stays without it.
To use a custom subagent, the model must spawn it by its agent type
(`config_name`); a subagent spawned with only a name inherits the main agent's
configuration.

A subagent's instructions (`instructions`, or the prompt `system_prompt_id`
names) are limited to 65,536 characters; the primary agent's prompt has no such
limit. An agent file that cannot be used (invalid TOML, an unknown `safety` or
`agent_type`, an invalid setting, a missing prompt, instructions over the limit,
no `description`) is not offered to the model. Vibe reports it as a config issue
naming the file and the failing field: in the startup Warnings box in the TUI,
a stderr line and an export warning with `-p`. Spawning that type fails with
`subagent_type_rejected` and the same reason.

A custom subagent runs on the session's model unless its file sets
`active_model` to an alias from `[[models]]`; its children then run on that
model (name, temperature, thinking, provider, and the model's context window,
compaction threshold and image support). The provider's endpoint and
credentials always come from the session's `[[providers]]`: a provider the
agent file redefines is ignored for routing. An alias that is unknown, excluded
by `allowed_models`, or served by a provider the session does not define
rejects the agent file like the cases above; Vibe never falls back to the
session's model.

`thinking` sets the level the agent's model runs at, and requires
`active_model` alongside it: a level pins the model it names, so setting
`thinking` alone is reported as `agent.thinking_requires_model` and the level
is ignored rather than pinning whatever model the session runs. The level
must be one the model offers. On a model with a curated `thinking_levels`,
any other level is reported as `agent.thinking_unavailable` and ignored, so
the model's own level applies. The default five levels say nothing about the
model, so there any standard level (`off`, `low`, `medium`, `high`, `xhigh`,
`max`) is accepted, and a word that is none of them, a typo for instance, is
reported the same way. A non-string or empty value is reported as
`agent.thinking_invalid`. A plugin's subagent file gets the same checks,
reported as `plugin.agent.thinking_requires_model`,
`plugin.agent.thinking_unavailable` and `plugin.agent.thinking_invalid`.

While the agent is active, its `thinking` wins over your `config.toml`, the
project config and the session's thinking picker, and the model runs at that
level whatever the config set for it. A level picked with `/thinking` or from
the composer's model menu is accepted and silently has no effect on that
model; both keep showing the level the agent set. Only managed and admin
config outrank the agent.

## Plugins

Plugins are bundled extension packages that can contribute skills, MCP servers,
hooks, agents, knowledge, connectors, and tool libraries to a session. They are
discovered from two locations:

- `~/.vibe/plugins/` — user scope (global, available in every project)
- `.vibe/plugins/` — project scope (requires trusted folder; overrides
  user scope on name collisions)

Each subdirectory inside a plugins directory is a single plugin root.

To turn a plugin off without uninstalling it, list its manifest `name` in
`disabled_plugins` in `config.toml` (e.g. `disabled_plugins = ["my-plugin"]`).
A plugin whose `ai.mistral.vibe` extension sets `"defaultEnabled": false` is
off until its name is in `enabled_plugins`. The highest config layer that
lists a plugin in either list decides it (admin, then `VIBE_*` environment,
then the project's `.vibe/config.toml`, then the user's), and within one layer
`disabled_plugins` wins: a project can turn on a plugin its user turned off.
A plugin no layer lists keeps its default. An off plugin contributes nothing
to sessions.
Vibe's own plugins stay on whatever these lists say: `vibe`, and the app's
own `vibe-cli` (in the CLI) or `desktop` (in Vibe Desktop).

### Plugin Manifest (`plugin.json`)

Every plugin has a `plugin.json` manifest following the **Agent Plugins 1.0**
schema (`https://agent-plugins.org/schemas/1.0.0/plugin.schema.json`):

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "my-plugin",
  "version": "1.0.0",
  "description": "Optional description",
  "author": { "name": "Author", "email": "a@b.com", "url": "https://..." },
  "homepage": "https://...",
  "repository": "https://...",
  "license": "MIT",
  "keywords": ["tag1"],
  "extensions": {
    "ai.mistral.vibe": {
      "schemaVersion": 1,
      "displayName": "My Plugin",
      "toolNamespace": "myNs",
      "toolOverrides": {
        "tool-name": { "name": "renamedTool", "exposure": "programmatic" }
      }
    }
  }
}
```

The `ai.mistral.vibe` extension is optional but gates all Vibe-specific
components (hooks, knowledge, agents). `toolNamespace` is a
TypeScript-identifier-safe string used to prefix all component names
(e.g. `myNs:my-skill`). If omitted, it is derived from the plugin name.
`displayName` is an optional title of 1 to 100 characters; the plugin `name`
stays its identity.

An unknown top-level `plugin.json` field, or an unknown key in the extension, is
ignored with a warning and the rest loads. An invalid value for a known
extension key drops the whole extension.

Reserved namespaces (rejected): `file_system`, `self`, `process`, `skill`,
`subagent`, `vibe`.

### Plugin Contents

A plugin tree may contain any combination of:

| Component | Location | Notes |
|---|---|---|
| Skills | `skills/<name>/SKILL.md` | Standard skill format |
| MCP servers | `mcp.json` | `$schema` + `mcpServers` dict; stdio, streamable-http, sse |
| Hooks | `ai.mistral.vibe/hooks.toml` | Max 128 hooks, 64 KiB |
| Knowledge | `ai.mistral.vibe/knowledge/<name>/KNOWLEDGE.md` | Max 100 entries |
| Agents | `ai.mistral.vibe/agents/*.toml` | One TOML per subagent |
| Libraries | `libraries.json` | Node and Python library path aliases |
| Connectors | `connectors.json` | Connector tool mappings |

Environment variables `PLUGIN_ROOT` and `PLUGIN_DATA` are injected
automatically into MCP server and hook processes and are reserved. Plugin
hooks run in the plugin directory. `PLUGIN_DATA` is the plugin's own data
folder under `~/.vibe/plugin-data`: one per install path for a local plugin
(another project's plugin of the same name has its own, and a plugin moved
elsewhere starts afresh), one per account for a library plugin. It is kept
between sessions, restarts and updates, and when the plugin is turned off or
removed or the user signs out. Sessions running at the same time share it.

### Foreign Plugin Formats

Vibe also adapts non-native plugin formats:

| Format | Detection marker |
|---|---|
| Claude Code | `.claude-plugin/plugin.json` |
| Codex | `.codex-plugin/plugin.json` |
| Kimi Code | `kimi.plugin.json` or `.kimi-plugin/plugin.json` |
| OpenCode | `.opencode/plugins/`, `.opencode/skills/*/SKILL.md`, `opencode.json` |

A plugin folder with markers for several of these formats (Superpowers ships
Claude Code, Codex, Kimi and OpenCode ones) loads as the first one in the table
order; only that format's manifest is read. `/plugins` lists it as loaded and
shows the format used in its detail (`Format: claude_code`).

Adapted plugins can only contribute **skills** and **MCP servers** — hooks,
knowledge, agents, libraries, and connectors are native-only. Executable code
in foreign plugins (`.js`, `.ts`) is refused and reported as unsupported.

### Plugin Pinning and Reload

On session start, discovered plugins are resolved into a `ResolvedPluginSnapshot`
— a portable, host-path-free, secret-free representation pinned to the session.
This ensures resume/rewind reproducibility even if files change on disk.

`/reload-plugins` re-discovers plugins from disk, builds a fresh snapshot, and
prints a diff (`+` added, `-` removed, `~` updated). Tools that are no longer
present after a reload are retained as unavailable routes so conversation
history stays valid. Drift detection flags tools whose schema fingerprint changed
between pin and live source.

### Example Plugin Tree

```
my-plugin/
├── plugin.json
├── mcp.json
├── skills/
│   └── my-skill/
│       └── SKILL.md
└── ai.mistral.vibe/
    ├── hooks.toml
    ├── knowledge/
    │   └── my-knowledge/
    │       └── KNOWLEDGE.md
    └── agents/
        └── my-agent.toml
```

## Skills System

Skills are specialized instruction sets the model can load on demand.
Each skill is a directory containing a `SKILL.md` file with YAML frontmatter.

### Skill File Format

```markdown
---
name: my-skill
description: What this skill does and when to use it.
user-invocable: true
allowed-tools: bash read
---

# Skill Instructions

Detailed instructions for the model...
```

### Skill Search Order (first match wins)

1. `skill_paths` from config.toml
2. `.vibe/skills/` in trusted project directory
3. `.agents/skills/` in trusted project directory
4. `~/.vibe/skills/` (user global)
5. `~/.agents/skills/` (user global, Agent Skills standard)

With `experimental_enable_registry_skills`, the nearest scope wins instead, and
within a scope a skill file wins over a registry pin: the project's skill files,
then the skills pinned in its `.vibe/skills.toml`, then the global skill files
(`skill_paths`, `~/.vibe/skills/`, `~/.agents/skills/`), then the skills pinned in
`~/.vibe/skills.toml`. A registry pin goes by the name its manifest entry gives
it; when two pins load the same stored version under different names, the one
ranked first loads it. A skill that loses its name is logged as shadowed: once
per process as a warning under this rule, and at debug level otherwise.

### Invoking Skills

Two entry points:
- The model loads a skill on demand via the `skill` tool.
- The user invokes a `user-invocable` skill by typing `/skill-name` (optionally
  followed by extra instructions). The user turn stays the literal `/skill-name`
  text; the skill is loaded programmatically and appears to the model as a
  synthetic `skill` tool call and result immediately after that turn — the model
  does not call the tool itself.

Skills with `user-invocable: false` are model-only: they are hidden from the
slash menu and `/skill-name` will not resolve them (it is treated as a plain
prompt). The model can still load them via the `skill` tool.

Skills with `disable-model-invocation: true` stay in the slash menu but are
hidden from the model and cannot be loaded through the `skill` tool. Skills
using OpenAI's `agents/openai.yaml` convention can set
`policy.allow_implicit_invocation: false` for the same provider-independent behavior.

A `/` at the very start of the input opens the slash menu (commands and skills).
A skill row's description starts with its scope in the theme's primary color,
whether it is a local, plugin or registry skill: `project · …` (this project
only), `user · …` (the user's, in every project), `vibe · …` (shipped with
Vibe), or `skill · …` when an older server does not say; a plugin skill also
shows its plugin in its `plugin:name`. Rows without one are built-in commands.
A built-in command wins over a skill with the same name, so such a skill is
left out of the slash menu; it can still be mentioned mid-prompt.
A `/word` typed mid-prompt (not the first word) instead opens a completion popup
of matching user-invocable skills, with the same scope prefix.

## Environment Variables

- `VIBE_HOME` - Override the Vibe home directory (default: `~/.vibe`)
- `VIBE_MUSL_THREAD_STACK_SIZE` - On musl Python interpreters, set the stack
  size for future Python worker threads at app-server/ACP startup, before
  workers start. Unset defaults to `1048576` bytes (1 MiB), preserving an
  existing larger stack-size policy. Explicit values are ASCII decimal byte
  counts: positive values of at least `32768` are honored; `0` is a no-op and
  does not reset the existing policy. Invalid values and values Python rejects
  when setting the policy fail startup with a stderr diagnostic. Rejection of
  the default also fails startup; set `VIBE_MUSL_THREAD_STACK_SIZE=0` to leave
  the existing policy unchanged. An accepted policy does not guarantee later
  thread allocation: very large sizes or resource limits can still prevent
  workers from starting. Non-musl interpreters ignore the variable, including
  invalid values. Set it in the launching environment: values loaded later from
  `$VIBE_HOME/.env` do not control this policy. No `config.toml` setting or CLI flag.
- `VIBE_AUTH_MECHANISM` - Set to `api_key` for a one-off API-key override on
  that invocation without changing `$VIBE_HOME/auth_mechanism.json` (useful
  when explicit OIDC sign-in ignores an exported shell `MISTRAL_API_KEY`).
- `VIBE_TOKEN_STORE` - Select where OIDC and MCP OAuth tokens are stored:
  `keyring` (OS keyring only), `file` (`0600` JSON files under `$VIBE_HOME`),
  or `memory` (kept in the app server's memory, shared app server included, and
  discarded when it exits). When unset (default), Vibe
  uses the OS keyring when a usable backend is available and falls back to the
  `file` store on headless hosts, on Linux when Secret Service fails at runtime
  during OIDC writes or when the Linux keyring is locked in a headless or SSH
  session (local GUI desktop Linux sessions with a locked keyring stay
  fail-closed until unlocked or overridden with `VIBE_TOKEN_STORE=file` /
  `memory`), and on macOS over SSH when the macOS Keychain is locked or
  unavailable for OIDC writes (local GUI macOS sessions and explicit
  `VIBE_TOKEN_STORE=keyring` stay fail-closed). On
  Windows, the keyring holds only a key for OIDC tokens; the tokens themselves
  are encrypted in `$VIBE_HOME/oidc_tokens.sealed.json`, so each `VIBE_HOME`
  has its own sign-in.
- `VIBE_SKIP_KEYRING_SIGN_OUT` - Set to `1` (or `true`, `yes`, `on`) as a
  one-off command-line environment variable during sign-out to downgrade failed
  OS keyring read/delete steps to warnings so local file/memory OIDC tokens,
  `$VIBE_HOME/.env` API keys, and persisted auth state can still be cleared
  when the OS keyring stays inaccessible. A working OS keyring is still read,
  revoked, and cleared normally. When a keyring step is skipped on failure, any
  credentials still stored in the OS keyring are **not** removed or revoked and
  will sign you back in once the keyring works again; delete them manually once
  the keyring is accessible:
  - **macOS**: delete `ai.mistral.vibe.oidc` (OIDC tokens) and `ai.mistral.vibe`
    / legacy `vibe` (API keys) in **Keychain Access**.
  - **Windows**: delete `ai.mistral.vibe.oidc` and `ai.mistral.vibe` / legacy
    `vibe` in **Credential Manager**.
  - **Linux**: delete those entries in **Seahorse**, or run
    `secret-tool clear service ai.mistral.vibe.oidc` (and
    `secret-tool clear service ai.mistral.vibe` /
    `secret-tool clear service vibe` for API keys).
  Do **not** persist `VIBE_SKIP_KEYRING_SIGN_OUT` in `$VIBE_HOME/.env`.
- `MISTRAL_API_KEY` - API key for Mistral provider
- `VIBE_ACTIVE_MODEL` - Override active model
- `VIBE_*` - Any config field can be overridden with the `VIBE_` prefix
- `LOG_LEVEL` - Overrides `log_level` config for `$VIBE_HOME/logs/vibe.log`.
  One of `DEBUG`, `INFO`, `WARNING` (default), `ERROR`, `CRITICAL`. Invalid values
  fall back to `WARNING`. Use `/log-level` to change at runtime.
- `LOG_MAX_BYTES` - Max size in bytes of `vibe.log` before rotation
  (default: `10485760`, i.e. 10 MiB).
- `DEBUG_MODE` - When `true`, forces `DEBUG`-level logging.
- `VIBE_TYPING_GRACE_PERIOD_MS` - Milliseconds the agent waits for a typing
  pause before showing tool-approval / ask-user-question dialogs (default:
  `1000`). Set to `0` to disable. Negative or non-numeric values fall back
  to the default.
- `VIBE_DISABLE_CLIENT_HOOKS` - When set to `1`, `true`, or `yes`
  (case-insensitive) in the app-server process environment, rejects
  `capabilities.clientHookDefinitions` during `initialize` and disables
  client-callback lifecycle hooks (`hooks/invoke`) for that server process.
  Per-process switch controlled by whoever launches the app server, not a
  fleet-wide or managed admin kill switch.
- `VIBE_CLI_OIDC_WEB_ORIGINS` - Comma-separated list of bare HTTPS web origins
  that also accept the CLI's OIDC ID token (for example Le Chat or Console on
  a self-hosted deployment). Applies only to custom issuers with no built-in
  registration, requires a bare HTTPS `VIBE_CLI_OIDC_AUDIENCE`, and cannot name
  any built-in Mistral origin. Defaults to empty for custom issuers (tokens
  reach only `VIBE_CLI_OIDC_AUDIENCE`).
- `VIBE_CLI_OIDC_REGIONAL_API_ORIGINS` - Comma-separated list of bare HTTPS
  regional API origins that also accept the CLI's OIDC ID token, under the same
  custom-issuer and validation rules as `VIBE_CLI_OIDC_WEB_ORIGINS`.

## API Keys (.env file)

The `.env` file in VIBE_HOME stores API keys in dotenv format:

```
MISTRAL_API_KEY=your-key-here
```

This file is loaded on startup and its values are injected into the environment.
API keys are also read from it as it is at each model call, so a key setup
writes or removes there applies at once, in every running session. A key the
shell exported wins over it; the OS keyring comes after it.

## Trusted Folders

Vibe uses a trust system to prevent executing project-local config from untrusted
directories. The trust database is stored in `~/.vibe/trusted_folders.toml`.
A running app server reads it again whenever the file changes, so a folder
trusted or revoked elsewhere (another terminal, Vibe Desktop, an edit by hand)
applies to its sessions without a restart.
Project-local config (`.vibe/` directory) is only loaded when the current
directory is explicitly trusted.

Interactive mode prompts to trust unknown folders. The prompt targets the
closest ancestor of the cwd (the cwd itself included) containing a `.git`
entry; the search excludes the user's home directory and the filesystem
root, and falls back to the cwd if no qualifying ancestor is found.
Programmatic mode (`-p`/`--prompt`) never prompts: the folder is untrusted.
Use `--trust` to trust cwd for the current invocation only (not persisted).
`--trust` and `--worktree` both skip the prompt: they grant the workspace trust
for the session, so there is no decision left to ask about. Without this a
`--worktree` run would prompt on every launch, since each worktree is a
directory the trust database has never seen.

`/trusted-folders` lists the stored decisions, moves or forgets them, and
trusts new folders; a change applies to the next trust check of every running
session, which keeps the project config it already loaded.

## Sensitive Files — DO NOT READ OR EDIT

NEVER read, display, or edit any of these files:
- `~/.vibe/.env` (or `$VIBE_HOME/.env`) — contains API keys and secrets
- Any `.env`, `.env.*` file in the project or VIBE_HOME

If the user asks to set or change an API key, instruct them to edit the `.env`
file themselves. Do not offer to read it, write it, or display its contents.
Do not use tools (read, write_file, bash cat/echo, etc.) to access these files.

## How to Modify Configuration

These steps apply to every Vibe config file you edit: `config.toml`,
`hooks.toml`, agent TOML files, `trusted_folders.toml`, in `VIBE_HOME`
(`~/.vibe` by default) or in a project's `.vibe/`. A project's files apply only
when the folder that holds its `.vibe/`, or one of that folder's parents, is
trusted: trusting a subfolder such as `web/` is not enough. What Vibe does
with a file it cannot use:

| File | Effect |
|---|---|
| `config.toml`, yours or a trusted project's | New and resumed sessions fail with `Cannot load the Vibe config. …` until the user repairs the file by hand. An unknown `default_agent` or `default_approval_policy` stops new sessions the same way, and so does any setting Vibe does not use when `strict_config` is on. |
| Agent file | Reported as a config issue. Choosing it, or starting a session when it is the `default_agent`, fails. A broken override of a built-in agent (`default.toml`) or approval policy (`accept-edits.toml`) is ignored, and the built-in applies. |
| `hooks.toml` | Hooks are dropped, the whole file or one hook (see Hooks). |
| `trusted_folders.toml` | Ignored: every folder is untrusted, and new trust decisions are not saved. |

The session you edit from rereads only the `[tools.*]` permission settings,
at its next tool call, and never shows you the errors above: step 4 is how you
find them.

1. **Read the file**, for example `$VIBE_HOME/config.toml`; when it is
   missing, Vibe runs on built-in defaults. For a project setting, Vibe reads
   the nearest `.vibe/config.toml` from the session folder up through its
   parents: edit that one, since a new file closer to the session folder
   replaces it whole. When there is none, only the user's config applies;
   create one in the project's root folder (the git root). Put only the
   settings the user asked for in a new file.
2. **Back up once, before any edit**: copy an existing file next to itself as
   `<name>.bak` (`config.toml.bak`), or `<name>.bak.2`, `<name>.bak.3` … when
   that name is taken, before your first change to it in the conversation.
   Make the copy in a step of its own and edit only once it has finished: tool
   calls sent together run at the same time, and a copy made after the edit
   holds your change, not the user's file. Keep that copy through your later
   edits. Unless the session auto-approves tools, writes to these files ask
   for the user's approval, the copy included. When the user declines only
   the copy, ask whether to edit without one: step 5's undo then has nothing
   to compare with. When the edit is declined, refused
   (`outside_workdir = "deny"`) or cannot be asked (`vibe -p`), give the user
   the exact lines to change instead.
3. **Edit only the lines of the setting**, with the edit tool, so the user's
   comments, order and other settings stay as they are. Place each key by
   TOML's table rule:
   - A key belongs to the closest `[table]` or `[[table]]` header above it. Put
     a top-level setting such as `active_model` above the first header: a key
     appended at the end of the file lands in the last table
     (`tools.bash.active_model`), and Vibe ignores it, or refuses the file
     when `strict_config` is on.
   - Add keys to an existing table under its header. A header or a key written
     twice makes the file unreadable.
   - Write each entry of a list of tables as its own block under the list's
     `[[...]]` header (`[[models]]`, `[[providers]]`, `[[mcp_servers]]`,
     `[[hooks]]`). When the file already holds that list as an inline array
     (`models = [...]`), add the entry to the array instead: both forms for
     one list make the file unreadable.
   - A value that names something must name one that exists: an agent, an
     approval policy, a model alias from `[[models]]`, a provider. Take the
     name from this skill or from the user's config.
   - In an agent file, set only the keys listed under Agents.
   - In `trusted_folders.toml`, write each folder as its absolute path with
     symlinks resolved, without `~` or a trailing `/` (on macOS and Linux, the
     output of `pwd -P` in that folder): Vibe matches entries as written, so
     any other form trusts nothing. On Windows, the form is `C:\Users\me\proj`.
     In the CLI, `/trusted-folders` does this for you.
   - Write a Windows path between single quotes (`'C:\Users\me\proj'`): between
     double quotes, a backslash starts an escape and `"C:\Users"` makes the
     file unreadable. When the path holds a `'`, use double quotes and double
     each backslash (`"C:\\Users\\O'Brien"`).
   - Explain the change in your reply, not in a TOML comment: Vibe drops
     the comments of `config.toml` when it saves a setting itself (`/model`,
     `/config`, "Always allow").
4. **Check the file**: read it back whole against the rules of step 3. When
   the shell is bash or zsh and `python3` is 3.11 or later, also parse each
   file you edited, replacing `~/.vibe/config.toml` with each file's path:
   `python3 -c 'import sys, tomllib; tomllib.load(open(sys.argv[1], "rb"))' ~/.vibe/config.toml`.
   Only a `TOMLDecodeError` means the file is broken; when the command fails
   otherwise (`No module named 'tomllib'`, `command not found`), skip it. Fix
   what you find before telling the user the change is done.
5. **Say how the change applies**:
   - `config.toml` and agent files: `/reload` in the CLI or in an editor
     through ACP (such as VS Code), a new session in Vibe Desktop. When
     `/reload` answers `Failed to reload config: …`, the session keeps its
     old settings: fix the file.
   - `hooks.toml`: a new session (`/clear` in the CLI, a new conversation in
     Vibe Desktop or an editor).
   - `trusted_folders.toml`: once Vibe restarts.
   - In Vibe Desktop, the model picked in the composer and Desktop's Settings
     (`keep_awake`) take precedence over `config.toml`.
   - An editor through ACP does not show the warning for ignored settings
     (see Settings Vibe does not use): check each key's name against this
     skill.
   - Give the path of the backup, and offer to delete it once the user
     confirms the change works; a project's backup sits in the repository.
   - When the user reports `Cannot load the Vibe config.`, compare the file
     with the backup (`diff`) and undo your lines. Copy the backup back whole
     only when the diff holds nothing but your changes: the user or Vibe may
     have saved other settings since.

Do not split a user config into `~/.vibe/config.d/` fragments on your own
initiative, and do not edit files there unless the user explicitly asks for
a change in a specific fragment; apply config edits to `config.toml`.
