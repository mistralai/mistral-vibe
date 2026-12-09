//! User hints lifecycle: delayed working tips and spaced completion tips.

pub mod catalog;

use std::sync::OnceLock;
use std::time::Duration;

use crate::app::App;
use crate::clock::UiInstant;
use crate::ui::rng::Rng;
use catalog::{TipContext, CATALOG_LEN};

/// Wait this long into a running turn before surfacing a working tip.
pub const WORKING_DELAY: Duration = Duration::from_secs(30);
/// Completion tips start from this turn number onward.
pub const COMPLETION_MIN_TURN: u32 = 3;
/// Minimum turn starts between two rendered completion tips.
pub const COMPLETION_TURN_SPACING: u32 = 3;
/// Maximum rendered completion tips per app session.
pub const MAX_COMPLETION_TIPS: u32 = 2;

/// Replay scenarios set this to `sequence` or a catalog tip text to exercise hints deterministically.
const REPLAY_HINT_ENV: &str = "VIBE_REPLAY_USER_HINT";

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Mode {
    /// Disabled under replay unless scripted via `VIBE_REPLAY_USER_HINT`.
    #[default]
    Off,
    Random,
    Sequence,
    Forced(&'static str),
}

static MODE: OnceLock<Mode> = OnceLock::new();

/// Initialize the process-wide hint selection mode once at startup.
pub fn init() {
    let mode = match crate::utils::is_replaying() {
        false => Mode::Random,
        true => match std::env::var(REPLAY_HINT_ENV).ok().as_deref() {
            Some("sequence") => Mode::Sequence,
            Some(name) => catalog::known(name).map_or(Mode::Off, Mode::Forced),
            None => Mode::Off,
        },
    };
    let _ = MODE.set(mode);
}

fn process_mode() -> Mode {
    MODE.get().copied().unwrap_or_default()
}

/// Whether the active tip appeared while waiting or after a completed turn.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Working,
    Completion,
}

/// The currently active tip and whether it has already been painted on screen.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ActiveTip {
    pub kind: Kind,
    pub text: &'static str,
    pub rendered: bool,
}

/// Per-app-session tip state; bounded by `CATALOG_LEN` seen entries.
pub struct UserHints {
    enabled: bool,
    mode: Mode,
    rng: Rng,
    turn_count: u32,
    active_turn_id: Option<String>,
    last_completed_turn_id: Option<String>,
    working_due_at: Option<UiInstant>,
    working_tip_shown_this_turn: bool,
    completion_tips_shown: u32,
    last_completion_tip_turn: Option<u32>,
    active: Option<ActiveTip>,
    seen: Vec<&'static str>,
}

impl Default for UserHints {
    fn default() -> Self {
        Self::with_mode(process_mode())
    }
}

impl UserHints {
    /// Construct a hint controller with an explicit selection mode (used by tests).
    pub fn with_mode(mode: Mode) -> Self {
        Self {
            enabled: true,
            mode,
            rng: Rng::default(),
            turn_count: 0,
            active_turn_id: None,
            last_completed_turn_id: None,
            working_due_at: None,
            working_tip_shown_this_turn: false,
            completion_tips_shown: 0,
            last_completion_tip_turn: None,
            active: None,
            seen: Vec::with_capacity(CATALOG_LEN),
        }
    }

    pub fn enabled(&self) -> bool {
        self.enabled
    }

    pub fn active(&self) -> Option<ActiveTip> {
        self.active
    }

    pub fn working_deadline(&self) -> Option<UiInstant> {
        (self.enabled && self.mode != Mode::Off)
            .then_some(self.working_due_at)
            .flatten()
    }

    /// Update the `enable_user_hints` setting live; turning it off clears any shown tip.
    pub fn set_enabled(&mut self, enabled: bool) {
        self.enabled = enabled;
        if !enabled {
            self.active = None;
            self.working_due_at = None;
        }
    }

    /// Record a new turn start, dismissing any completion tip and arming the working timer.
    pub fn on_turn_started(&mut self, turn_id: Option<&str>, now: UiInstant) {
        if let Some(id) = turn_id {
            if self.active_turn_id.as_deref() == Some(id) {
                return;
            }
        }
        self.active_turn_id = turn_id.map(str::to_owned);
        self.last_completed_turn_id = None;
        self.active = None;
        self.turn_count = self.turn_count.saturating_add(1);
        self.working_tip_shown_this_turn = false;
        self.working_due_at =
            (self.enabled && self.mode != Mode::Off).then_some(now + WORKING_DELAY);
    }

    /// Fire when the working delay elapses; picks a working tip only while the UI is calm.
    pub fn on_working_due(&mut self, now: UiInstant, ctx: TipContext, can_show_initial: bool) {
        let Some(due) = self.working_due_at else {
            return;
        };
        if now < due {
            return;
        }
        self.working_due_at = None;
        if !self.enabled || self.mode == Mode::Off || !can_show_initial {
            return;
        }
        if let Some(text) = self.pick(ctx) {
            self.active = Some(ActiveTip {
                kind: Kind::Working,
                text,
                rendered: false,
            });
        }
    }

    /// End the running turn and optionally pick a completion tip if cadence and limits allow.
    pub fn on_turn_completed(
        &mut self,
        turn_id: Option<&str>,
        eligible: bool,
        ctx: TipContext,
        can_show_completion: bool,
    ) {
        self.working_due_at = None;
        if let Some(id) = turn_id {
            if self.last_completed_turn_id.as_deref() == Some(id) {
                return;
            }
            self.last_completed_turn_id = Some(id.to_owned());
        }
        self.active_turn_id = None;
        self.clear_working();
        if !self.enabled
            || self.mode == Mode::Off
            || !eligible
            || !can_show_completion
            || self.working_tip_shown_this_turn
            || self.turn_count < COMPLETION_MIN_TURN
            || self.completion_tips_shown >= MAX_COMPLETION_TIPS
            || self
                .last_completion_tip_turn
                .is_some_and(|last| self.turn_count.saturating_sub(last) < COMPLETION_TURN_SPACING)
        {
            return;
        }
        if let Some(text) = self.pick(ctx) {
            self.active = Some(ActiveTip {
                kind: Kind::Completion,
                text,
                rendered: false,
            });
        }
    }

    /// Count tip exposure only once the tip actually painted on screen.
    pub fn mark_rendered(&mut self) {
        let Some(tip) = &mut self.active else {
            return;
        };
        if tip.rendered {
            return;
        }
        tip.rendered = true;
        if !self.seen.contains(&tip.text) {
            if self.seen.len() >= CATALOG_LEN {
                self.seen.clear();
            }
            self.seen.push(tip.text);
        }
        match tip.kind {
            Kind::Working => self.working_tip_shown_this_turn = true,
            Kind::Completion => {
                self.completion_tips_shown = self.completion_tips_shown.saturating_add(1);
                self.last_completion_tip_turn = Some(self.turn_count);
            }
        }
    }

    /// Dismiss any active tip (working or completion), keeping per-turn exposure state.
    pub fn dismiss_active(&mut self) {
        self.active = None;
    }

    /// Clear the pending working timer and an unpainted working tip; a painted one stays until typing or the next turn.
    pub fn clear_working(&mut self) {
        self.working_due_at = None;
        if self
            .active
            .is_some_and(|tip| tip.kind == Kind::Working && !tip.rendered)
        {
            self.active = None;
        }
    }

    /// Dismiss any idle completion tip (e.g. when the user starts interacting).
    pub fn dismiss_completion(&mut self) {
        if self.active.is_some_and(|tip| tip.kind == Kind::Completion) {
            self.active = None;
        }
    }

    /// Clear active turn state on `/clear`, `/rewind`, or session switch; keeps app-session budget.
    pub fn on_session_reset(&mut self) {
        self.active = None;
        self.working_due_at = None;
        self.active_turn_id = None;
        self.last_completed_turn_id = None;
        self.working_tip_shown_this_turn = false;
    }

    fn pick(&mut self, ctx: TipContext) -> Option<&'static str> {
        let picked = match self.mode {
            Mode::Off => None,
            Mode::Forced(tip) => Some(tip),
            Mode::Sequence => catalog::pick_sequence(ctx, &self.seen),
            Mode::Random => catalog::pick_random(&mut self.rng, ctx, &self.seen),
        };
        if let Some(text) = picked {
            if self.seen.contains(&text) {
                self.seen.clear();
            }
        }
        picked
    }
}

/// Build the runtime tip filter context from `app`.
pub fn context(app: &App) -> TipContext {
    TipContext {
        file_autocomplete: app.session.startup_config.enable_file_autocomplete,
        images_supported: app.session.startup_config.images_supported,
        pr_monitoring: app.artifacts_modal.enabled,
        voice_enabled: app.voice.mode_enabled,
        collapse_turn_details: app.view.collapse_turn_details,
        vim_keybindings: app.vim.enabled,
        recent_commands: catalog::recently_ran(
            app.chat_input.history.entries().iter().map(String::as_str),
        ),
    }
}
