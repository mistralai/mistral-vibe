//! Occasional CLI tips while the agent is working.

pub mod catalog;
mod exposure;

use std::sync::OnceLock;
use std::time::Duration;

use crate::app::App;
use crate::clock::UiInstant;
use crate::ui::rng::Rng;
use catalog::TipContext;

/// Wait this long into a running turn before considering a tip.
pub const WORKING_DELAY: Duration = Duration::from_secs(30);

const WORKING_CHANCE_DENOMINATOR: u64 = 5;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Mode {
    #[default]
    Off,
    Random,
    Forced(&'static str),
}

static MODE: OnceLock<Mode> = OnceLock::new();

/// Initialize hint selection once at startup; replay can opt in or isolate rendering.
pub fn init() {
    let mode = match crate::utils::is_replaying() {
        false => Mode::Random,
        true => match std::env::var("VIBE_REPLAY_USER_HINT").ok().as_deref() {
            Some("random") => Mode::Random,
            Some(text) => catalog::known(text).map_or(Mode::Off, Mode::Forced),
            None => Mode::Off,
        },
    };
    let _ = MODE.set(mode);
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ActiveTip {
    pub text: &'static str,
    pub rendered: bool,
    id: Option<&'static str>,
}

pub struct UserHints {
    enabled: bool,
    mode: Mode,
    rng: Rng,
    active_turn_id: Option<String>,
    working_due_at: Option<UiInstant>,
    active: Option<ActiveTip>,
}

impl Default for UserHints {
    fn default() -> Self {
        Self::with_mode(MODE.get().copied().unwrap_or_default())
    }
}

impl UserHints {
    pub fn with_mode(mode: Mode) -> Self {
        Self {
            enabled: true,
            mode,
            rng: Rng::default(),
            active_turn_id: None,
            working_due_at: None,
            active: None,
        }
    }

    pub fn active(&self) -> Option<ActiveTip> {
        self.active
    }

    pub fn working_deadline(&self) -> Option<UiInstant> {
        self.working_due_at
    }

    pub fn set_enabled(&mut self, enabled: bool) {
        self.enabled = enabled;
        if !enabled {
            self.clear_working();
        }
    }

    pub fn on_turn_started(&mut self, turn_id: Option<&str>, now: UiInstant) {
        if turn_id.is_some() && self.active_turn_id.as_deref() == turn_id {
            return;
        }
        self.active_turn_id = turn_id.map(str::to_owned);
        self.active = None;
        self.working_due_at =
            (self.enabled && self.mode != Mode::Off).then_some(now + WORKING_DELAY);
    }

    /// Make one decision per turn, not one per redraw while the agent is busy.
    pub fn on_working_due(&mut self, now: UiInstant, ctx: TipContext, can_show: bool) {
        if !self.working_due_at.is_some_and(|due| now >= due) {
            return;
        }
        self.working_due_at = None;
        if !can_show {
            return;
        }
        let text = match self.mode {
            Mode::Off => None,
            Mode::Forced(text) => {
                self.active = Some(ActiveTip {
                    text,
                    rendered: false,
                    id: None,
                });
                return;
            }
            Mode::Random
                if self
                    .rng
                    .next_u64()
                    .is_multiple_of(WORKING_CHANCE_DENOMINATOR) =>
            {
                exposure::pick(&mut self.rng, ctx)
            }
            Mode::Random => None,
        };
        self.active = text.map(|(id, text)| ActiveTip {
            id: Some(id),
            text,
            rendered: false,
        });
    }

    /// Claim the exposure only once the renderer has room to draw the tip.
    pub fn mark_rendered(&mut self) -> bool {
        let Some(tip) = &mut self.active else {
            return false;
        };
        if !tip.rendered && tip.id.is_some_and(|id| !exposure::claim(id)) {
            self.active = None;
            return false;
        }
        tip.rendered = true;
        true
    }

    pub fn dismiss_active(&mut self) {
        self.active = None;
    }

    pub fn clear_working(&mut self) {
        self.active = None;
        self.working_due_at = None;
        self.active_turn_id = None;
    }
}

/// Build the runtime tip filter context from `app`.
pub fn context(app: &App) -> TipContext {
    TipContext {
        file_autocomplete: app.session.startup_config.enable_file_autocomplete,
        images_supported: app.session.startup_config.images_supported,
        pr_monitoring: app.artifacts_modal.enabled,
        sandbox_available: app.config_screen.sandbox_available,
        voice_enabled: app.voice.mode_enabled,
        collapse_turn_details: app.view.collapse_turn_details,
        vim_keybindings: app.vim.enabled,
        recent_commands: catalog::recently_ran(
            app.chat_input.history.entries().iter().map(String::as_str),
        ),
    }
}
