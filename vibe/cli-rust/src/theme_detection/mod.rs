//! Terminal and operating-system theme detection.

use std::sync::OnceLock;

#[cfg(unix)]
mod unix;
#[cfg(windows)]
mod windows;

#[cfg(unix)]
use unix as platform;
#[cfg(windows)]
use windows as platform;

#[cfg(not(any(unix, windows)))]
mod platform {
    pub(super) fn detect_terminal_dark() -> Option<bool> {
        None
    }

    pub(super) fn detect_system_preferred_dark() -> Option<bool> {
        None
    }
}

#[cfg(unix)]
pub use unix::{detect_terminal_dark_from, detect_terminal_dark_in_tmux_from};

pub const OSC11_QUERY: &[u8] = b"\x1b]11;?\x07";
const OSC11_RESPONSE_PREFIX: &[u8] = b"11;rgb:";
const LUMINANCE_DARK_THRESHOLD: f64 = 0.5;
const SRGB_LINEARIZE_CUTOFF: f64 = 0.03928;
const DARK_THEME: &str = "ansi-dark";
const LIGHT_THEME: &str = "ansi-light";
static AUTO_THEME: OnceLock<&'static str> = OnceLock::new();

pub fn resolve_auto_theme() -> &'static str {
    AUTO_THEME.get_or_init(|| {
        theme_from_preferences(
            platform::detect_terminal_dark().or_else(platform::detect_system_preferred_dark),
        )
    })
}

pub fn theme_from_preferences(dark: Option<bool>) -> &'static str {
    match dark {
        Some(false) => LIGHT_THEME,
        Some(true) | None => DARK_THEME,
    }
}

pub fn classify_macos_appearance(success: bool, output: &str) -> bool {
    success && output.contains("Dark")
}

pub fn classify_linux_appearance(success: bool, output: &str) -> Option<bool> {
    if !success {
        return None;
    }
    match output.trim().trim_matches('\'') {
        "prefer-dark" => Some(true),
        "prefer-light" => Some(false),
        _ => None,
    }
}

pub fn classify_windows_appearance(success: bool, output: &str) -> Option<bool> {
    if !success {
        return None;
    }
    let raw = output
        .lines()
        .find(|line| line.contains("AppsUseLightTheme"))?
        .split_whitespace()
        .next_back()?;
    let value = u32::from_str_radix(raw.trim_start_matches("0x"), 16).ok()?;
    Some(value == 0)
}

pub fn classify_osc11_response(response: &[u8]) -> Option<bool> {
    let [red, green, blue] = osc_payloads(response)
        .find_map(|payload| parse_rgb(payload.strip_prefix(b"11;")?))?
        .map(|channel| f64::from(channel) / 255.0);
    Some(relative_luminance(red, green, blue) < LUMINANCE_DARK_THRESHOLD)
}

/// Complete OSC payloads only: an ESC starting another report is not a string terminator.
pub(crate) fn osc_payloads(mut response: &[u8]) -> impl Iterator<Item = &[u8]> {
    std::iter::from_fn(move || loop {
        let start = response.windows(2).position(|w| w == b"\x1b]")?;
        let payload = &response[start + 2..];
        let end = payload
            .iter()
            .position(|&byte| matches!(byte, 0x07 | 0x1b))?;
        response = &payload[end..];
        if response.starts_with(b"\x07") || response.starts_with(b"\x1b\\") {
            return Some(&payload[..end]);
        }
    })
}

/// An X11 `rgb:` color, with one to four hex digits per channel.
pub(crate) fn parse_rgb(payload: &[u8]) -> Option<[u8; 3]> {
    let text = std::str::from_utf8(payload.strip_prefix(b"rgb:")?).ok()?;
    let mut channels = text.split('/').map(|hex| {
        let digits = u32::try_from(hex.len())
            .ok()
            .filter(|len| (1..=4).contains(len))?;
        if !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        let value = u32::from_str_radix(hex, 16).ok()?;
        let maximum = 16u32.pow(digits) - 1;
        u8::try_from((value * 255 + maximum / 2) / maximum).ok()
    });
    let rgb = [channels.next()??, channels.next()??, channels.next()??];
    channels.next().is_none().then_some(rgb)
}

pub(super) fn is_complete_osc11_response(response: &[u8]) -> bool {
    osc_payloads(response).any(|payload| payload.starts_with(OSC11_RESPONSE_PREFIX))
}

fn relative_luminance(red: f64, green: f64, blue: f64) -> f64 {
    fn linearize(component: f64) -> f64 {
        if component <= SRGB_LINEARIZE_CUTOFF {
            component / 12.92
        } else {
            ((component + 0.055) / 1.055).powf(2.4)
        }
    }

    0.2126 * linearize(red) + 0.7152 * linearize(green) + 0.0722 * linearize(blue)
}
