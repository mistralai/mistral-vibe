//! Curated Vibe CLI user hints, filtered by active features and runtime config.

use std::collections::HashSet;

use crate::ui::rng::Rng;

/// Runtime flags that gate which tips apply to the current session.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct TipContext {
    pub file_autocomplete: bool,
    pub images_supported: bool,
    pub pr_monitoring: bool,
    pub voice_enabled: bool,
    pub collapse_turn_details: bool,
    pub vim_keybindings: bool,
    /// Bit `i` set: the user recently ran the command catalog tip `i` teaches (see [`recently_ran`]).
    pub recent_commands: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Gate {
    Always,
    FileAutocomplete,
    Images,
    PrMonitoring,
    VoiceOff,
    CollapseTurnDetailsOff,
    VimOff,
}

impl Gate {
    fn allows(self, ctx: TipContext) -> bool {
        match self {
            Self::Always => true,
            Self::FileAutocomplete => ctx.file_autocomplete,
            Self::Images => ctx.images_supported,
            Self::PrMonitoring => ctx.pr_monitoring,
            Self::VoiceOff => !ctx.voice_enabled,
            Self::CollapseTurnDetailsOff => !ctx.collapse_turn_details,
            Self::VimOff => !ctx.vim_keybindings,
        }
    }
}

struct Entry {
    gate: Gate,
    text: &'static str,
    commands: &'static [&'static str],
}

impl Entry {
    /// Hide the tip while one of `commands` is in recent prompt history.
    const fn unless_ran(self, commands: &'static [&'static str]) -> Self {
        Self { commands, ..self }
    }
}

const fn tip(gate: Gate, text: &'static str) -> Entry {
    Entry {
        gate,
        text,
        commands: &[],
    }
}

/// Any prompt starting with this runs as a shell command.
const SHELL: &str = "!";

/// The canonical slash command `prompt` runs, or `SHELL` for a shell command.
fn command_of(prompt: &str) -> Option<&'static str> {
    crate::commands::parse(prompt).or_else(|| prompt.starts_with(SHELL).then_some(SHELL))
}

/// Platform-specific clipboard image paste shortcut (`Alt+V` on Windows, `Ctrl+V` elsewhere).
#[cfg(target_os = "windows")]
pub const PASTE_IMAGE_TIP: &str =
    "Press `Alt+V` to paste an image from your clipboard into your prompt.";
#[cfg(not(target_os = "windows"))]
pub const PASTE_IMAGE_TIP: &str =
    "Press `Ctrl+V` to paste an image from your clipboard into your prompt.";

/// Curated Vibe CLI tips; backtick spans render in the secondary highlight color.
const CATALOG: &[Entry] = &[
    tip(Gate::Always, "Press `←` on an empty prompt or run `/sessions` to browse and resume saved sessions.").unless_ran(&["/sessions", "/resume"]),
    tip(Gate::Always, "Run `/branch` to fork this conversation into a new session without changing this one.").unless_ran(&["/branch"]),
    tip(Gate::Always, "Use `/rewind` or press `Esc` twice on an empty prompt to rewind to an earlier message.").unless_ran(&["/rewind"]),
    tip(Gate::Always, "Use `/cd <path>` to move this session to another folder while keeping the conversation.").unless_ran(&["/cd"]),
    tip(Gate::Always, "Run `vibe --worktree` to start a session in an isolated Git worktree."),
    tip(Gate::Always, "Run `vibe -c` from your shell to pick up this terminal's last session."),
    tip(Gate::Always, "Start a message with `!` to run a shell command directly (e.g. `!git status`).").unless_ran(&[SHELL]),
    tip(Gate::FileAutocomplete, "Type `@` to attach files, folders, or mention active plugins inline."),
    tip(Gate::Always, "Press `Ctrl+R` to search prompt history, or `Ctrl+S` to stash and restore a draft."),
    tip(Gate::Always, "Press `Ctrl+G` to edit your current draft in your external editor (`$EDITOR`)."),
    tip(Gate::Always, "Press `Shift+Tab` to cycle approval policies, or click the mode label to pick one."),
    tip(Gate::Always, "Press `Ctrl+X` to navigate transcript items, status chips, model, and footer by keyboard."),
    tip(Gate::Always, "Press `Ctrl+O` to expand or collapse all tool calls and groups at once."),
    tip(Gate::Always, "Click a sent `[Pasted N characters]` placeholder to show the paste in full or collapse it."),
    tip(Gate::Always, "Send a message while Vibe works to queue it; press `↑` while busy to edit queued prompts."),
    tip(Gate::Images, PASTE_IMAGE_TIP),
    tip(Gate::Always, "Run `/context` (or click the `ctx` gauge) to inspect what fills your context window.").unless_ran(&["/context"]),
    tip(Gate::Always, "Run `/goal <objective>` to let Vibe keep working autonomously until the task is done.").unless_ran(&["/goal"]),
    tip(Gate::Always, "Run `/loop` to schedule recurring prompts or manage active loops.").unless_ran(&["/loop"]),
    tip(Gate::Always, "Run `/skills` to browse, enable, disable, or create reusable agent skills.").unless_ran(&["/skills"]),
    tip(Gate::Always, "Run `/mcp` to inspect connected MCP servers and connectors or log in with OAuth.").unless_ran(&["/mcp"]),
    tip(Gate::Always, "Run `/hooks` to view, add, or edit lifecycle hooks for this project or globally.").unless_ran(&["/hooks"]),
    tip(Gate::PrMonitoring, "Run `/pr` to monitor this session's pull requests and ask Vibe to fix failing checks.").unless_ran(&["/pr"]),
    tip(Gate::Always, "Run `/copy` to copy the last reply, or `/raw` to view raw Markdown for easier selection.").unless_ran(&["/copy", "/raw"]),
    tip(Gate::VoiceOff, "Run `/voice` to enable voice dictation, then press `Ctrl+T` to record.").unless_ran(&["/voice"]),
    tip(Gate::CollapseTurnDetailsOff, "Enable `collapse_turn_details` in `/config` to fold finished turns into a compact summary."),
    tip(Gate::VimOff, "Enable `vim_keybindings` in `/config` to edit prompts with Vim Normal and Insert modes."),
    tip(Gate::Always, "Disable these tips anytime by setting `enable_user_hints = false` in `/config`."),
];

/// Number of tips in the built-in catalog, bounding session history.
pub const CATALOG_LEN: usize = CATALOG.len();
const _: () = assert!(
    CATALOG_LEN <= u64::BITS as usize,
    "recent_commands is a u64 bitmask"
);

/// Bitmask of catalog tips whose command appears in `prompts` (recent prompt history).
pub fn recently_ran<'a>(prompts: impl IntoIterator<Item = &'a str>) -> u64 {
    debug_assert!(
        CATALOG
            .iter()
            .flat_map(|entry| entry.commands)
            .all(|command| command_of(command).is_some()),
        "unless_ran names an unknown command"
    );
    let ran: HashSet<&str> = prompts.into_iter().filter_map(command_of).collect();
    CATALOG
        .iter()
        .enumerate()
        .filter(|(_, entry)| {
            entry
                .commands
                .iter()
                .filter_map(|command| command_of(command))
                .any(|command| ran.contains(&command))
        })
        .fold(0, |mask, (i, _)| mask | 1 << i)
}

/// Every tip text in catalog order.
pub fn all_tips() -> impl Iterator<Item = &'static str> {
    CATALOG.iter().map(|entry| entry.text)
}

/// Match an exact catalog tip for replay scenarios.
pub fn known(text: &str) -> Option<&'static str> {
    all_tips().find(|tip| *tip == text)
}

/// Eligible tips for `ctx`, in catalog order.
pub fn eligible(ctx: TipContext) -> Vec<&'static str> {
    CATALOG
        .iter()
        .enumerate()
        .filter(|(i, entry)| entry.gate.allows(ctx) && ctx.recent_commands & (1 << i) == 0)
        .map(|(_, entry)| entry.text)
        .collect()
}

/// Pick the next unseen tip for `ctx` in deterministic catalog order, wrapping once exhausted.
pub fn pick_sequence(ctx: TipContext, seen: &[&'static str]) -> Option<&'static str> {
    let pool = eligible(ctx);
    pool.iter()
        .copied()
        .find(|tip| !seen.contains(tip))
        .or_else(|| pool.first().copied())
}

/// Pick a random unseen tip for `ctx`, wrapping once every eligible tip was shown.
pub fn pick_random(rng: &mut Rng, ctx: TipContext, seen: &[&'static str]) -> Option<&'static str> {
    let pool = eligible(ctx);
    if pool.is_empty() {
        return None;
    }
    let unseen: Vec<&'static str> = pool
        .iter()
        .copied()
        .filter(|tip| !seen.contains(tip))
        .collect();
    let candidates = if unseen.is_empty() { &pool } else { &unseen };
    let index = (rng.next_u64() % candidates.len() as u64) as usize;
    Some(candidates[index])
}
