//! Pure logic tests for user hints catalog, lifecycle cadence, and rendering.

use std::collections::HashSet;
use std::time::Duration;

use vibe_rs::clock;
use vibe_rs::ui::theme;
use vibe_rs::ui::transcript::GUTTER;
use vibe_rs::ui::user_hint::tip_line;
use vibe_rs::user_hints::catalog::{self, TipContext};
use vibe_rs::user_hints::{
    Kind, Mode, UserHints, COMPLETION_MIN_TURN, COMPLETION_TURN_SPACING, MAX_COMPLETION_TIPS,
    WORKING_DELAY,
};

fn full_context() -> TipContext {
    TipContext {
        file_autocomplete: true,
        images_supported: true,
        pr_monitoring: true,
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
        let line = tip_line(tip, 100 - GUTTER).expect("tip renders at 100 cols");
        assert!(
            !plain(&line).ends_with('…'),
            "tip does not fit one row beside the transcript gutter at 100 cols: {tip}"
        );
    }
}

#[test]
fn catalog_gates_respect_runtime_context() {
    let minimal = TipContext {
        file_autocomplete: false,
        images_supported: false,
        pr_monitoring: false,
        voice_enabled: true,
        collapse_turn_details: true,
        vim_keybindings: true,
        recent_commands: 0,
    };
    let gates = [
        "`/pr`",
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
fn working_tip_waits_for_delay_and_clears_on_completion() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    hints.on_turn_started(Some("t1"), t0);
    assert_eq!(hints.working_deadline(), Some(t0 + WORKING_DELAY));
    assert!(hints.active().is_none());

    // Too early: still nothing.
    hints.on_working_due(
        t0 + (WORKING_DELAY - Duration::from_secs(1)),
        full_context(),
        true,
    );
    assert!(hints.active().is_none());

    // At 30s while calm: picks a working tip and clears the deadline.
    hints.on_working_due(t0 + WORKING_DELAY, full_context(), true);
    let active = hints.active().expect("working tip should appear");
    assert_eq!(active.kind, Kind::Working);
    assert!(!active.rendered);
    assert!(hints.working_deadline().is_none());
    hints.mark_rendered();
    assert!(hints.active().expect("still active").rendered);

    // Completing the turn keeps the painted working tip, and no completion tip replaces it.
    hints.on_turn_completed(Some("t1"), true, full_context(), true);
    assert_eq!(
        hints.active().expect("kept after the turn").kind,
        Kind::Working
    );

    // The next turn clears it.
    hints.on_turn_started(Some("t2"), t0);
    assert!(hints.active().is_none());
}

#[test]
fn unpainted_working_tip_clears_with_its_turn() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    hints.on_turn_started(Some("t1"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, full_context(), true);
    assert!(hints.active().is_some());
    hints.on_turn_completed(Some("t1"), true, full_context(), true);
    assert!(hints.active().is_none());
}

#[test]
fn working_tip_skipped_when_ui_not_calm() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    hints.on_turn_started(Some("t1"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, full_context(), false);
    assert!(hints.active().is_none());
    assert!(hints.working_deadline().is_none());
}

#[test]
fn completion_tip_cadence_spacing_and_session_cap() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    let ctx = full_context();

    // Turns 1 and 2: below COMPLETION_MIN_TURN (3).
    for turn in 1..COMPLETION_MIN_TURN {
        let id = format!("t{turn}");
        hints.on_turn_started(Some(&id), t0);
        hints.on_turn_completed(Some(&id), true, ctx, true);
        assert!(hints.active().is_none(), "unexpected tip on turn {turn}");
    }

    // Turn 3: first completion tip appears.
    hints.on_turn_started(Some("t3"), t0);
    hints.on_turn_completed(Some("t3"), true, ctx, true);
    let first = hints.active().expect("tip on turn 3");
    assert_eq!(first.kind, Kind::Completion);
    hints.mark_rendered();

    // Turns 4 and 5: within spacing window (< 3 turns since turn 3).
    for turn in (COMPLETION_MIN_TURN + 1)..(COMPLETION_MIN_TURN + COMPLETION_TURN_SPACING) {
        let id = format!("t{turn}");
        hints.on_turn_started(Some(&id), t0);
        hints.on_turn_completed(Some(&id), true, ctx, true);
        assert!(hints.active().is_none(), "too soon on turn {turn}");
    }

    // Turn 6: second completion tip appears and differs from the first.
    hints.on_turn_started(Some("t6"), t0);
    hints.on_turn_completed(Some("t6"), true, ctx, true);
    let second = hints.active().expect("tip on turn 6");
    assert_eq!(second.kind, Kind::Completion);
    assert_ne!(second.text, first.text);
    hints.mark_rendered();

    // Turn 9+: capped at MAX_COMPLETION_TIPS (2) per app session.
    assert_eq!(MAX_COMPLETION_TIPS, 2);
    for turn in 7..=10 {
        let id = format!("t{turn}");
        hints.on_turn_started(Some(&id), t0);
        hints.on_turn_completed(Some(&id), true, ctx, true);
        assert!(
            hints.active().is_none(),
            "exceeded session cap on turn {turn}"
        );
    }
}

#[test]
fn unrendered_completion_tip_does_not_consume_budget() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    let ctx = full_context();

    for turn in 1..=3 {
        let id = format!("t{turn}");
        hints.on_turn_started(Some(&id), t0);
        hints.on_turn_completed(Some(&id), true, ctx, true);
    }
    assert!(hints.active().is_some());
    // Dismiss before mark_rendered: exposure was never painted, so turn 4 is still eligible.
    hints.dismiss_completion();
    assert!(hints.active().is_none());

    hints.on_turn_started(Some("t4"), t0);
    hints.on_turn_completed(Some("t4"), true, ctx, true);
    assert!(hints.active().is_some());
}

#[test]
fn completion_tip_skipped_when_working_tip_rendered_or_turn_failed() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    let ctx = full_context();

    for turn in 1..=2 {
        let id = format!("t{turn}");
        hints.on_turn_started(Some(&id), t0);
        hints.on_turn_completed(Some(&id), true, ctx, true);
    }

    // Turn 3 shows a rendered working tip -> it stays, and no completion tip replaces it.
    hints.on_turn_started(Some("t3"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, ctx, true);
    hints.mark_rendered();
    hints.on_turn_completed(Some("t3"), true, ctx, true);
    assert_eq!(hints.active().map(|tip| tip.kind), Some(Kind::Working));

    // Turn 4 fails (eligible = false) -> no completion tip.
    hints.on_turn_started(Some("t4"), t0);
    hints.on_turn_completed(Some("t4"), false, ctx, true);
    assert!(hints.active().is_none());

    // Turn 5 succeeds -> completion tip appears.
    hints.on_turn_started(Some("t5"), t0);
    hints.on_turn_completed(Some("t5"), true, ctx, true);
    assert_eq!(hints.active().map(|tip| tip.kind), Some(Kind::Completion));
}

#[test]
fn duplicate_turn_notifications_are_ignored() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    let ctx = full_context();

    // Duplicate turn/started must not inflate turn_count to 3.
    hints.on_turn_started(Some("dup"), t0);
    hints.on_turn_started(Some("dup"), t0);
    hints.on_turn_started(Some("dup"), t0);
    hints.on_turn_completed(Some("dup"), true, ctx, true);
    assert!(hints.active().is_none());

    // Reach turn 3, complete, dismiss, then replay duplicate turn/completed.
    hints.on_turn_started(Some("t2"), t0);
    hints.on_turn_completed(Some("t2"), true, ctx, true);
    hints.on_turn_started(Some("t3"), t0);
    hints.on_turn_completed(Some("t3"), true, ctx, true);
    assert!(hints.active().is_some());
    hints.dismiss_completion();
    hints.on_turn_completed(Some("t3"), true, ctx, true);
    assert!(hints.active().is_none());
}

#[test]
fn disable_live_and_session_reset_clear_active_tip() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    let ctx = full_context();

    hints.on_turn_started(Some("t1"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, ctx, true);
    assert!(hints.active().is_some());

    hints.set_enabled(false);
    assert!(hints.active().is_none());
    assert!(hints.working_deadline().is_none());

    hints.set_enabled(true);
    hints.on_turn_started(Some("t2"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, ctx, true);
    assert!(hints.active().is_some());

    hints.on_session_reset();
    assert!(hints.active().is_none());
    assert!(hints.working_deadline().is_none());
}

#[test]
fn clear_working_drops_timer_and_keeps_painted_tips() {
    let mut hints = UserHints::with_mode(Mode::Sequence);
    let t0 = clock::now();
    let ctx = full_context();

    // Clears an armed pending working deadline before WORKING_DELAY elapses.
    hints.on_turn_started(Some("t1"), t0);
    assert!(hints.working_deadline().is_some());
    hints.clear_working();
    assert!(hints.working_deadline().is_none());
    hints.on_turn_completed(Some("t1"), true, ctx, true);

    hints.on_turn_started(Some("t2"), t0);
    hints.on_turn_completed(Some("t2"), true, ctx, true);

    // A rendered working tip outlives clear_working and its turn, so turn 3 shows no completion tip.
    hints.on_turn_started(Some("t3"), t0);
    hints.on_working_due(t0 + WORKING_DELAY, ctx, true);
    hints.mark_rendered();
    hints.clear_working();
    assert_eq!(hints.active().map(|tip| tip.kind), Some(Kind::Working));
    hints.on_turn_completed(Some("t3"), true, ctx, true);
    assert_eq!(hints.active().map(|tip| tip.kind), Some(Kind::Working));

    // Leaves an active completion tip untouched.
    hints.on_turn_started(Some("t4"), t0);
    hints.on_turn_completed(Some("t4"), true, ctx, true);
    let completion = hints.active().expect("completion tip on turn 4");
    assert_eq!(completion.kind, Kind::Completion);
    hints.clear_working();
    assert_eq!(hints.active(), Some(completion));
}

fn plain(line: &ratatui::text::Line) -> String {
    line.spans
        .iter()
        .map(|span| span.content.as_ref())
        .collect()
}

#[test]
fn tip_line_preserves_punctuation_styles_code_and_omits_when_too_narrow() {
    let tip = "Start with `!` to run a shell command (e.g. `!git status`).";
    let line = tip_line(tip, 80).expect("fits");
    assert_eq!(
        plain(&line),
        "? Tip: Start with ! to run a shell command (e.g. !git status)."
    );
    let code_style = theme::text(theme::secondary());
    assert!(line
        .spans
        .iter()
        .any(|span| span.content == "!git status" && span.style == code_style));
    assert!(tip_line(tip, 20).is_none());
}

#[test]
fn tip_line_cuts_after_a_whole_word_with_an_ellipsis() {
    let tip = "Start with `!` to run a shell command (e.g. `!git status`).";
    let line = tip_line(tip, 40).expect("fits");
    assert_eq!(plain(&line), "? Tip: Start with ! to run a shell…");
    assert!(line.width() <= 40);
    let exact = tip_line(tip, 62).expect("fits");
    assert_eq!(exact.width(), 62);
    assert!(!plain(&exact).ends_with('…'));
}
