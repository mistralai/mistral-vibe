//! The onboarding panel's hint row: the screen's keys, wrapped to the panel instead of cut.

use ratatui::layout::Rect;
use ratatui::Frame;

use crate::hints::{self, action, key};
use crate::setup::wizard::{BrowserSignInState, SignInVariant};
use crate::ui::hint_line;

/// The hint line's copy, one flavor per screen family.
pub(in crate::setup::wizard::paint) enum Hint {
    /// Shortcut hints, left-aligned.
    Keys(&'static [hints::Hint]),
    /// Shortcut hints, centered (empty reserves one blank row).
    CenteredKeys(&'static [hints::Hint]),
}

impl Hint {
    /// Centered sign-in hint matching the active phase: quit while finalizing, keys otherwise.
    pub fn for_sign_in(state: &BrowserSignInState, can_switch_to_device: bool) -> Self {
        const DEVICE_CODE: hints::Hint = ("d", action::USE_DEVICE_CODE);
        const API_KEY: hints::Hint = ("m", action::API_KEY);
        const FINISHING: &[hints::Hint] = &[(key::CTRL_C, action::QUIT)];
        const PENDING: &[hints::Hint] = &[API_KEY, hints::BACK];
        const PENDING_OIDC: &[hints::Hint] = &[DEVICE_CODE, API_KEY, hints::BACK];
        const ERROR: &[hints::Hint] = &[("r", action::RETRY), API_KEY, hints::BACK];
        const ERROR_OIDC: &[hints::Hint] =
            &[("r", action::RETRY), DEVICE_CODE, API_KEY, hints::BACK];
        if state.is_finishing() {
            Self::CenteredKeys(FINISHING)
        } else if state.variant == SignInVariant::Error {
            Self::CenteredKeys(if can_switch_to_device {
                ERROR_OIDC
            } else {
                ERROR
            })
        } else {
            Self::CenteredKeys(if can_switch_to_device {
                PENDING_OIDC
            } else {
                PENDING
            })
        }
    }

    /// The rows the hint takes at the panel's content `width`.
    pub fn height(&self, width: u16) -> u16 {
        match self {
            Hint::Keys(keys) | Hint::CenteredKeys(keys) => hint_line::height(keys, width).max(1),
        }
    }

    /// The wizard's key affordances, drawn by the panel walk and by its overflow pinning alike.
    pub fn draw(&self, f: &mut Frame, area: Rect) {
        match self {
            Hint::Keys(keys) => hint_line::draw(f, area, keys),
            Hint::CenteredKeys(keys) => {
                for (y, line) in (area.y..area.bottom()).zip(hint_line::lines(keys, area.width)) {
                    let x = area.x + area.width.saturating_sub(line.width() as u16) / 2;
                    f.buffer_mut()
                        .set_line(x, y, &line, area.right().saturating_sub(x));
                }
            }
        }
    }
}
