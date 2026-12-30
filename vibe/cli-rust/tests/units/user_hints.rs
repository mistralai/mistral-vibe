//! Pure logic tests for user hints catalog, lifecycle cadence, and rendering.

use std::collections::HashSet;
use std::time::Duration;

use ratatui::style::Modifier;
use vibe_rs::clock;
use vibe_rs::ui::transcript::GUTTER;
use vibe_rs::ui::user_hint::tip_lines;
use vibe_rs::user_hints::catalog::{self, TipContext};
use vibe_rs::user_hints::{Mode, UserHints, WORKING_DELAY};

fn full_context() -> TipContext {
    TipContext {
        file_autocomplete: true,
        images_supported: true,
        pr_monitoring: true,
        sandbox_available: true,
        voice_enabled: false,
        collapse_turn_details: false,
        vim_keybindings: false,
        recent_commands: 0,
    }
}

#[test]
fn catalog_entries_are_unique_balanced_and_fit_one_row_at_100_cols() {
    let mut seen = HashSet::new();
    for tip in catalog::all_tips() {
        assert!(!tip.trim().is_empty(), "empty tip in catalog");
        assert!(seen.insert(tip), "duplicate tip: {tip}");
        assert_eq!(
            tip.matches('`').count() % 2,
            0,
            "unbalanced backticks in tip: {tip}"
        );
        let lines = tip_lines(tip, 100 - GUTTER).expect("tip renders at 100 cols");
        assert_eq!(
            lines.len(),
            1,
            "tip takes more than one row at 100 cols: {tip}"
        );
    }
}

#[test]
fn catalog_gates_respect_runtime_context() {
    let minimal = TipContext {
        file_autocomplete: false,
        images_supported: false,
        pr_monitoring: false,
        sandbox_available: false,
        voice_enabled: true,
        collapse_turn_details: true,
        vim_keybindings: true,
        recent_commands: 0,
    };
    let gates = [
        "`/pr`",
        "`/sandbox`",
        "`/voice`",
        catalog::PASTE_IMAGE_TIP,
        "`@`",
        "`collapse_turn_details`",
        "`vim_keybindings`",
    ];
    let hidden = catalog::eligible(minimal);
    let all = catalog::eligible(full_context());
    for needle in gates {
        assert!(!hidden.iter().any(|t| t.contains(needle)), "hide {needle}");
        assert!(all.iter().any(|t| t.contains(needle)), "include {needle}");
    }
}

#[test]
fn catalog_hides_tips_for_recently_ran_commands() {
    let history = ["/GOAL ship it", "!git status", "/copy", "/fork", "/proxy"];
    let ctx = TipContext {
        recent_commands: catalog::recently_ran(history),
        ..full_context()
    };
    let shown = catalog::eligible(ctx);
    for hidden in [
        "`/goal <objective>`",
        "`!git status`",
        "`/copy`",
        "`/branch`",
    ] {
        assert!(!shown.iter().any(|t| t.contains(hidden)), "hide {hidden}");
    }
    for kept in ["`/pr`", "`/sessions`", "`Ctrl+R`"] {
        assert!(shown.iter().any(|t| t.contains(kept)), "keep {kept}");
    }
    let resumed = TipContext {
        recent_commands: catalog::recently_ran(["/continue"]),
        ..full_context()
    };
    assert!(!catalog::eligible(resumed)
        .iter()
        .any(|t| t.contains("`/sessions`")));
}

#[test]
fn the_scratchpad_tip_shows_until_the_command_runs() {
    let teaches = |tip: &&str| tip.contains("`/scratchpad`");
    assert!(catalog::eligible(full_context()).iter().any(teaches));
    let ran = TipContext {
        recent_commands: catalog::recently_ran(["/scratchpad"]),
        ..full_context()
    };
    assert!(!catalog::eligible(ran).iter().any(teaches));
}

const TIP: &str = "An occasional tip.";

#[test]
fn working_tip_waits_for_delay_and_clears_when_work_ends() {
    let mut hints = UserHints::with_mode(Mode::Forced(TIP));
    let t0 = clock::now();
    hints.on_turn_started(Some("t1"), t0);
    hints.on_working_due(
        t0 + (WORKING_DELAY - Duration::from_secs(1)),
        full_context(),
        true,
    );
    assert!(hints.active().is_none());

    hints.on_working_due(t0 + WORKING_DELAY, full_context(), true);
    assert_eq!(hints.active().unwrap().text, TIP);
    assert!(hints.mark_rendered());
    hints.clear_working();
    assert!(hints.active().is_none());
    assert!(hints.working_deadline().is_none());
}

#[test]
fn busy_ui_skips_the_only_opportunity_for_the_turn() {
    let mut hints = UserHints::with_mode(Mode::Forced(TIP));
    let t0 = clock::now();
    hints.on_turn_started(Some("t1"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, full_context(), false);
    hints.on_turn_started(Some("t1"), t0 + WORKING_DELAY);
    hints.on_working_due(t0 + WORKING_DELAY + WORKING_DELAY, full_context(), true);
    assert!(hints.active().is_none());
    assert!(hints.working_deadline().is_none());
}

#[test]
fn disabling_hints_clears_the_active_tip_and_prevents_new_ones() {
    let mut hints = UserHints::with_mode(Mode::Forced(TIP));
    let t0 = clock::now();
    hints.on_turn_started(Some("t1"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, full_context(), true);
    assert!(hints.active().is_some());
    hints.set_enabled(false);
    assert!(hints.active().is_none());
    hints.on_turn_started(Some("t2"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, full_context(), true);
    assert!(hints.active().is_none());
}

fn plain(line: &ratatui::text::Line) -> String {
    line.spans
        .iter()
        .map(|span| span.content.as_ref())
        .collect()
}

#[test]
fn tip_uses_the_muted_style_with_bold_emphasis() {
    let tip = "Start with `!` to run a shell command (e.g. `!git status`).";
    let lines = tip_lines(tip, 80).expect("fits");
    let line = &lines[0].0;
    assert_eq!(
        plain(line),
        "? Tip: Start with ! to run a shell command (e.g. !git status)."
    );
    let muted = vibe_rs::ui::theme::muted_style();
    assert_eq!(line.style, muted);
    let bold = muted.add_modifier(Modifier::BOLD);
    assert_eq!(line.spans.first().unwrap().style, bold);
    assert!(line
        .spans
        .iter()
        .any(|span| span.content == "!git status" && span.style == bold));
    assert!(line
        .spans
        .iter()
        .any(|span| span.content.contains("shell command") && span.style == muted));
}

#[test]
fn tip_wraps_below_the_old_width_limit_without_losing_text_or_style() {
    let tip = "Start with `!` to run a shell command (e.g. `!git status`).";
    let lines = tip_lines(tip, 28).expect("fits");
    let (first, _) = &lines[0];
    assert!(lines.len() > 1);
    assert!(lines.iter().all(|(line, _)| line.width() <= 28));
    let text = lines
        .iter()
        .map(|(line, _)| plain(line))
        .collect::<Vec<_>>()
        .join(" ");
    assert_eq!(
        text,
        "? Tip: Start with ! to run a shell command (e.g. !git status)."
    );
    let bold = first.style.add_modifier(Modifier::BOLD);
    for width in [28, 38] {
        let lines = tip_lines(tip, width).expect("fits");
        assert!(lines
            .iter()
            .skip(1)
            .flat_map(|(line, _)| &line.spans)
            .any(|span| span.content == "!git status" && span.style == bold));
    }
}
