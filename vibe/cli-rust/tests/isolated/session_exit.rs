//! Session-exit summary formatting and the usage-baseline delta.

use vibe_rs::server::TokenUsage;
use vibe_rs::session_exit::{
    colors_enabled, format_session_usage, orange_span, session_resume_message,
    usage_since_baseline, SessionExitSummary,
};

/// rich's `[bold dark_orange]` span on a 256-color-or-better terminal.
const ORANGE: &str = "\x1b[1;38;5;208m";
/// The same span downgraded by rich on a 16-color terminal.
const ORANGE_16: &str = "\x1b[1;91m";
/// What rich keeps of the span under NO_COLOR: the bold, never the color.
const BOLD: &str = "\x1b[1m";
const RESET: &str = "\x1b[0m";

fn summary(session_id: Option<&str>, usage: TokenUsage) -> SessionExitSummary {
    SessionExitSummary {
        session_id: session_id.map(str::to_owned),
        usage,
    }
}

#[test]
fn usage_line_uses_thousands_separators() {
    assert_eq!(
        format_session_usage(TokenUsage {
            input_tokens: 1234567,
            output_tokens: 890,
            total_tokens: 1235457,
        }),
        "Total tokens used this session: input=1,234,567 output=890 (total=1,235,457)"
    );
    assert_eq!(
        format_session_usage(TokenUsage::default()),
        "Total tokens used this session: input=0 output=0 (total=0)"
    );
}

#[test]
fn without_a_session_id_nothing_prints() {
    assert_eq!(session_resume_message(None, Some(ORANGE)), "");
    assert_eq!(
        session_resume_message(Some(&summary(None, TokenUsage::default())), Some(ORANGE)),
        ""
    );
}

#[test]
fn resume_lines_carry_richs_sgr_spans() {
    assert_eq!(
        session_resume_message(
            Some(&summary(
                Some("abcd1234efgh5678"),
                TokenUsage {
                    input_tokens: 1000,
                    output_tokens: 250,
                    total_tokens: 1250,
                }
            )),
            Some(ORANGE)
        ),
        "\nTotal tokens used this session: input=1,000 output=250 (total=1,250)\n\n\
         To continue this session, run:\n\
         \u{1b}[1;38;5;208mvibe --continue\u{1b}[0m\n\
         Or resume it by ID:\n\
         \u{1b}[1;38;5;208mvibe --resume abcd1234efgh5678\u{1b}[0m\n"
    );
}

#[test]
fn without_color_the_lines_are_plain() {
    assert_eq!(
        session_resume_message(
            Some(&summary(Some("abcd1234efgh"), TokenUsage::default())),
            None
        ),
        "\nTotal tokens used this session: input=0 output=0 (total=0)\n\n\
         To continue this session, run:\n\
         vibe --continue\n\
         Or resume it by ID:\n\
         vibe --resume abcd1234efgh\n"
    );
}

#[test]
fn a_fork_sharing_its_parents_suffix_resumes_by_its_own_id() {
    let fork = "019a6b10-0d22-7e45-9b1e-4f6a2c8d0e17";
    assert!(session_resume_message(
        Some(&summary(Some(fork), TokenUsage::default())),
        Some(ORANGE)
    )
    .ends_with(&format!("\n{ORANGE}vibe --resume {fork}{RESET}\n")));
}

#[test]
fn baseline_delta_clamps_each_component_at_zero() {
    let delta = usage_since_baseline(
        TokenUsage {
            input_tokens: 100,
            output_tokens: 50,
            total_tokens: 150,
        },
        TokenUsage {
            input_tokens: 150,
            output_tokens: 30,
            total_tokens: 180,
        },
    );
    assert_eq!(
        delta,
        TokenUsage {
            input_tokens: 0,
            output_tokens: 20,
            total_tokens: 20,
        }
    );
    assert_eq!(
        usage_since_baseline(TokenUsage::default(), TokenUsage::default()),
        TokenUsage::default()
    );
}

/// One env-mutating test so the parallel tests in this binary never race on it.
#[test]
fn orange_span_matches_richs_color_tiers() {
    // A truecolor COLORTERM overrides every tier, so pin it down first.
    std::env::remove_var("COLORTERM");
    std::env::set_var("TERM", "xterm-256color");
    // NO_COLOR on a piped stdout: plain, the tier a NO_COLOR-first check misses.
    std::env::set_var("NO_COLOR", "1");
    assert_eq!(orange_span(false), None);
    // NO_COLOR on a TTY: rich keeps the bold and drops the color.
    assert_eq!(orange_span(true), Some(BOLD));
    std::env::remove_var("NO_COLOR");
    // Without NO_COLOR the depth-appropriate escape returns.
    assert_eq!(orange_span(false), None);
    assert_eq!(orange_span(true), Some(ORANGE));
    std::env::set_var("COLORTERM", "truecolor");
    assert_eq!(orange_span(true), Some(ORANGE));
    std::env::remove_var("COLORTERM");
    // A 16-color terminal gets rich's dark_orange-to-bright-red downgrade.
    std::env::set_var("TERM", "xterm");
    assert_eq!(orange_span(true), Some(ORANGE_16));
    // A dumb terminal is colorless at every tier, NO_COLOR or not.
    std::env::set_var("TERM", "dumb");
    assert_eq!(orange_span(true), None);
    std::env::set_var("NO_COLOR", "1");
    assert_eq!(orange_span(true), None);
    std::env::remove_var("NO_COLOR");
    std::env::set_var("TERM", "unknown");
    assert_eq!(orange_span(true), None);
    std::env::remove_var("TERM");
    // colors_enabled shares rich's gate for the exit prompts: colors only on
    // a TTY that is neither dumb nor NO_COLOR.
    std::env::set_var("TERM", "xterm-256color");
    assert!(colors_enabled(true));
    assert!(!colors_enabled(false));
    std::env::set_var("TERM", "dumb");
    assert!(!colors_enabled(true));
    std::env::set_var("TERM", "xterm-256color");
    std::env::set_var("NO_COLOR", "1");
    assert!(!colors_enabled(true));
    std::env::remove_var("NO_COLOR");
    assert!(!colors_enabled(false));
}
