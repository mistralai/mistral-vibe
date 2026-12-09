//! Footer `← sessions` hint beside the working directory, shown immediately whenever Left opens Sessions.

use ratatui::style::Modifier;
use vibe_rs::app::{App, Status};
use vibe_rs::input_modes::InputMode;
use vibe_rs::sessions_page::{self, actions, Trigger};
use vibe_rs::trust_gate::Outcome;
use vibe_rs::ui::footer_fit::{self, Inputs};
use vibe_rs::voice::TranscribeState;

use crate::support::{bottom_bar, bottom_bar_row, stub};

fn app() -> App {
    let mut app = App::default();
    app.session.cwd = Some("/tmp/project".into());
    app.session.tokens = (23_000, 600_000);
    app
}

#[test]
fn shows_immediately_left_of_cwd_without_dim_on_the_key() {
    let mut app = app();
    let buffer = bottom_bar(&mut app, 120);
    let row = bottom_bar_row(&mut app, 120);

    assert!(row.starts_with("← sessions · /tmp/project "), "{row:?}");
    assert!(
        !buffer[(0, 0)].modifier.contains(Modifier::DIM),
        "keybinding glyph must not be dimmed"
    );
    assert!(buffer[(0, 0)].modifier.contains(Modifier::BOLD));
    // Navigation mode's cwd highlight starts at the path, past the hint.
    assert_eq!(
        app.view.footer_cwd_area.x,
        "← sessions · ".chars().count() as u16
    );
}

#[test]
fn hides_when_typing_in_other_modes_or_when_left_cannot_open() {
    let mut app = app();

    app.chat_input.input = "hello".into();
    assert!(!bottom_bar_row(&mut app, 120).contains("← sessions"));

    app.chat_input.input.clear();
    app.chat_input.mode = InputMode::Slash;
    assert!(!bottom_bar_row(&mut app, 120).contains("← sessions"));

    app.chat_input.mode = InputMode::Prompt;
    app.vim.enabled = true;
    app.vim.mode = vibe_rs::vim::Mode::Normal;
    assert!(bottom_bar_row(&mut app, 120).starts_with("← sessions · /tmp/project "));

    app.vim.pending = Some('d');
    assert!(!bottom_bar_row(&mut app, 120).contains("← sessions"));

    app.vim.pending = None;
    app.vim.mode = vibe_rs::vim::Mode::Insert;
    assert!(bottom_bar_row(&mut app, 120).starts_with("← sessions · /tmp/project "));

    app.voice.transcribe_state = TranscribeState::Recording;
    assert!(!bottom_bar_row(&mut app, 120).contains("← sessions"));
    app.voice.transcribe_state = TranscribeState::Idle;

    app.sessions_page.busy = Some("other".into());
    actions::after_trust_open(&mut app, &stub(), "other".into(), 0, Outcome::Trusted);
    assert!(sessions_page::switching(&app));
    assert!(!bottom_bar_row(&mut app, 120).contains("← sessions"));

    let mut failed = self::app();
    failed.session.status = Status::Failed;
    assert!(!bottom_bar_row(&mut failed, 120).contains("← sessions"));
}

#[test]
fn returns_after_opening_and_closing_sessions_with_left() {
    let mut app = app();
    let client = stub();

    sessions_page::open(&mut app, &client, Trigger::Left);
    assert!(!bottom_bar_row(&mut app, 120).contains("← sessions"));

    sessions_page::close(&mut app, &client);
    assert!(bottom_bar_row(&mut app, 120).starts_with("← sessions · /tmp/project "));
}

#[test]
fn drops_before_shrinking_gauges_or_pushing_the_cwd_past_its_floor() {
    let mut app = app();
    app.session.cwd = Some("~/work/dashboard/vibe/cli-rust".into());

    // Narrow row: hint drops first so the cwd floor and gauge stay intact.
    let narrow = bottom_bar_row(&mut app, 30);
    assert_eq!(narrow, "…/vibe/cli-rust ⧉     ctx ▁ 4%");

    // Wide row with full bar gauge: hint stays beside the path.
    let wide = bottom_bar_row(&mut app, 120);
    assert!(wide.starts_with("← sessions · ~/work/dashboard/vibe/cli-rust "));
    assert!(wide.ends_with(" ctx ▎      23k/600k"));
}

#[test]
fn footer_fit_drops_lead_for_empty_cwd_and_keeps_lead_when_unshortened_cwd_is_narrower_than_floor_with_icon(
) {
    let empty = footer_fit::fit(Inputs {
        width: 80,
        cwd: "",
        lead: 13,
        copy_icon: true,
        quit: None,
        tokens: (0, 0),
        context_unmeasured: false,
        usage: None,
    });
    assert!(!empty.lead, "no dangling separator when cwd is empty");

    // "/a/project" is 10 cols full (no icon), while its floor "…/project" + " ⧉" is 11 cols.
    let exact = footer_fit::fit(Inputs {
        width: 23,
        cwd: "/a/project",
        lead: 13,
        copy_icon: true,
        quit: None,
        tokens: (0, 0),
        context_unmeasured: false,
        usage: None,
    });
    assert!(exact.lead);
    assert_eq!(exact.cwd, "/a/project");
    assert!(!exact.copy_icon);
}
