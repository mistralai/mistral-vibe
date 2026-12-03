//! Curated Vibe CLI user hints, filtered by active features and runtime config.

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
}

const fn tip(gate: Gate, text: &'static str) -> Entry {
    Entry { gate, text }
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
    tip(Gate::Always, "Press `←` on an empty prompt or run `/sessions` to browse and resume saved sessions."),
    tip(Gate::Always, "Run `/branch` to fork this conversation into a new session without changing this one."),
    tip(Gate::Always, "Use `/rewind` or press `Esc` twice on an empty prompt to rewind to an earlier message."),
    tip(Gate::Always, "Use `/cd <path>` to move this session to another folder while keeping the conversation."),
    tip(Gate::Always, "Run `vibe --worktree` to start a session in an isolated Git worktree."),
    tip(Gate::Always, "Run `vibe -c` from your shell to pick up this terminal's last session."),
    tip(Gate::Always, "Start a message with `!` to run a shell command directly (e.g. `!git status`)."),
    tip(Gate::FileAutocomplete, "Type `@` to attach files, folders, or mention active plugins inline."),
    tip(Gate::Always, "Press `Ctrl+R` to search prompt history, or `Ctrl+S` to stash and restore a draft."),
    tip(Gate::Always, "Press `Ctrl+G` to edit your current draft in your external editor (`$EDITOR`)."),
    tip(Gate::Always, "Press `Shift+Tab` to cycle approval policies, or click the mode label to pick one."),
    tip(Gate::Always, "Press `Ctrl+X` to navigate transcript items, status chips, model, and footer by keyboard."),
    tip(Gate::Always, "Press `Ctrl+O` to expand or collapse all tool calls and groups at once."),
    tip(Gate::Always, "Send a message while Vibe is working to queue it; press `↑` while busy to edit queued prompts."),
    tip(Gate::Images, PASTE_IMAGE_TIP),
    tip(Gate::Always, "Run `/context` (or click the `ctx` gauge) to inspect what fills your context window."),
    tip(Gate::Always, "Run `/goal <objective>` to let Vibe keep working autonomously until the task is done."),
    tip(Gate::Always, "Run `/loop` to schedule recurring prompts or manage active loops."),
    tip(Gate::Always, "Run `/skills` to browse, enable, disable, or create reusable agent skills."),
    tip(Gate::Always, "Run `/mcp` to inspect connected MCP servers and connectors or log in with OAuth."),
    tip(Gate::Always, "Run `/hooks` to view, add, or edit lifecycle hooks for this project or globally."),
    tip(Gate::PrMonitoring, "Run `/pr` to monitor this session's pull requests and ask Vibe to fix failing checks."),
    tip(Gate::Always, "Run `/copy` to copy the last reply, or `/raw` to view raw Markdown for easier selection."),
    tip(Gate::VoiceOff, "Run `/voice` to enable voice dictation, then press `Ctrl+T` to record."),
    tip(Gate::CollapseTurnDetailsOff, "Enable `collapse_turn_details` in `/config` to fold finished turns into a compact summary."),
    tip(Gate::VimOff, "Enable `vim_keybindings` in `/config` to edit prompts with Vim Normal and Insert modes."),
    tip(Gate::Always, "Disable these tips anytime by setting `enable_user_hints = false` in `/config`."),
];

/// Number of tips in the built-in catalog, bounding session history.
pub const CATALOG_LEN: usize = CATALOG.len();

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
        .filter(|entry| entry.gate.allows(ctx))
        .map(|entry| entry.text)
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
