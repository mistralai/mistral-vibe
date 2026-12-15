//! The update prompt's state machine, labels, key mapping, and option text.

use crossterm::event::{KeyCode, KeyEvent, KeyEventKind, KeyModifiers};
use vibe_rs::update_notifier::gateway::UpdateSource;
use vibe_rs::update_prompt::{
    apply_key, manual_update_command, manual_update_lines, option_span, reinstall_lines,
    UpdateChoice, UpdatePromptMode, UpdatePromptResult, UpdatePromptState,
};

fn dialog(mode: UpdatePromptMode) -> UpdatePromptState {
    let mut state = UpdatePromptState::new("2.25.6", "2.99.0", mode, UpdateSource::Pypi);
    state.manual_update = false;
    state
}

#[test]
fn posix_runs_the_update_in_place() {
    let state = UpdatePromptState::new(
        "1.0.0",
        "2.0.0",
        UpdatePromptMode::Startup,
        UpdateSource::Uv,
    );
    assert_eq!(state.manual_update, cfg!(windows));
}

#[test]
fn enter_on_update_answers_manual_update_without_running_it() {
    for mode in [UpdatePromptMode::Startup, UpdatePromptMode::CheckUpgrade] {
        let mut state = dialog(mode);
        state.manual_update = true;
        assert_eq!(
            apply_key(&mut state, key(KeyCode::Enter, KeyModifiers::empty())),
            Some(UpdatePromptResult::ManualUpdate)
        );
        assert!(!state.updating, "a manual update never starts the run");
    }
}

#[test]
fn manual_update_lines_name_the_versions_and_the_install_command() {
    let mut state = dialog(UpdatePromptMode::Startup);
    state.source = UpdateSource::Uv;
    let [instructions, command] = manual_update_lines(&state);
    assert!(instructions.contains("from 2.25.6 to 2.99.0"));
    assert!(instructions.contains("close every running Vibe session"));
    assert!(command.contains("uv tool upgrade mistral-vibe"));
}

#[test]
fn reinstall_lines_only_when_the_failed_update_removed_vibe() {
    let dir = tempfile::tempdir().unwrap();
    let kept = dir.path().join("vibe-rs");
    std::fs::write(&kept, "").unwrap();
    assert_eq!(reinstall_lines(UpdateSource::Uv, &kept), None);
    let removed = dir.path().join("removed").join("vibe-rs");
    let [notice, command] = reinstall_lines(UpdateSource::Uv, &removed).unwrap();
    assert!(notice.contains("The failed update removed Vibe"));
    assert!(command.contains("tool install --force --python 3.14 mistral-vibe"));
    let [_, command] = reinstall_lines(UpdateSource::Brew, &removed).unwrap();
    assert!(command.contains("brew reinstall mistral-vibe"));
}

#[test]
fn manual_command_follows_the_install_manager() {
    assert_eq!(
        manual_update_command(UpdateSource::Uv),
        "uv tool upgrade mistral-vibe"
    );
    assert_eq!(
        manual_update_command(UpdateSource::Brew),
        "brew upgrade mistral-vibe"
    );
    // An undetected manager falls back to the documented uv install, never a second pip copy.
    assert_eq!(
        manual_update_command(UpdateSource::Pypi),
        "uv tool upgrade mistral-vibe"
    );
}

fn key(code: KeyCode, modifiers: KeyModifiers) -> KeyEvent {
    KeyEvent::new(code, modifiers)
}

#[test]
fn default_selection_is_update_now() {
    let state = dialog(UpdatePromptMode::Startup);
    assert_eq!(state.selected, UpdateChoice::Update);
    assert_eq!(
        state.choices(),
        [UpdateChoice::Update, UpdateChoice::Continue]
    );
}

#[test]
fn labels_follow_the_prompt_mode() {
    assert_eq!(
        UpdatePromptMode::Startup.continue_label(),
        "Continue with current version"
    );
    assert_eq!(
        UpdatePromptMode::CheckUpgrade.continue_label(),
        "Cancel upgrade"
    );
    assert_eq!(
        UpdateChoice::Update.label(UpdatePromptMode::Startup),
        "Update now"
    );
    assert_eq!(
        UpdateChoice::Continue.label(UpdatePromptMode::CheckUpgrade),
        "Cancel upgrade"
    );
}

#[test]
fn navigation_is_ignored_while_updating() {
    let mut state = dialog(UpdatePromptMode::Startup);
    state.updating = true;
    state.move_selection();
    assert_eq!(state.selected, UpdateChoice::Update);
    assert_eq!(
        apply_key(&mut state, key(KeyCode::Left, KeyModifiers::empty())),
        None
    );
    assert_eq!(
        apply_key(&mut state, key(KeyCode::Enter, KeyModifiers::empty())),
        None
    );
}

#[test]
fn key_mapping_covers_the_dialog_bindings() {
    let mut state = dialog(UpdatePromptMode::Startup);
    // Left/right move.
    assert_eq!(
        apply_key(&mut state, key(KeyCode::Left, KeyModifiers::empty())),
        None
    );
    assert_eq!(state.selected, UpdateChoice::Continue);
    assert_eq!(
        apply_key(&mut state, key(KeyCode::Right, KeyModifiers::empty())),
        None
    );
    assert_eq!(state.selected, UpdateChoice::Update);
    // Enter on Continue answers Continue.
    apply_key(&mut state, key(KeyCode::Left, KeyModifiers::empty()));
    assert_eq!(
        apply_key(&mut state, key(KeyCode::Enter, KeyModifiers::empty())),
        Some(UpdatePromptResult::Continue)
    );
    // Enter on Update flips to the updating state without answering yet.
    let mut state = dialog(UpdatePromptMode::CheckUpgrade);
    assert_eq!(
        apply_key(&mut state, key(KeyCode::Enter, KeyModifiers::empty())),
        None
    );
    assert!(state.updating);
    // Ctrl+C and Ctrl+Q quit from either selection.
    for code in [KeyCode::Char('c'), KeyCode::Char('q')] {
        let mut state = dialog(UpdatePromptMode::Startup);
        assert_eq!(
            apply_key(&mut state, key(code, KeyModifiers::CONTROL)),
            Some(UpdatePromptResult::Quit)
        );
    }
    // Release-kind events (key repeat on some terminals) are ignored.
    let mut state = dialog(UpdatePromptMode::Startup);
    let mut release = key(KeyCode::Enter, KeyModifiers::empty());
    release.kind = KeyEventKind::Release;
    assert_eq!(apply_key(&mut state, release), None);
    assert!(!state.updating);
}

#[test]
fn option_span_marks_only_the_selected_choice() {
    let state = dialog(UpdatePromptMode::Startup);
    let update = option_span(UpdateChoice::Update, &state);
    let other = option_span(UpdateChoice::Continue, &state);
    assert_eq!(update.content, " Update now ");
    assert_eq!(other.content, " Continue with current version ");
    assert!(
        update.style.bg.is_some(),
        "the selected chip is a cursor bar"
    );
    assert!(other.style.bg.is_none());
}

#[test]
fn updating_state_draws_the_cat_one_row_per_grid_row() {
    use ratatui::backend::TestBackend;
    use ratatui::Terminal;
    use vibe_rs::ui::banner::petit_chat::PetitChat;

    let mut state = dialog(UpdatePromptMode::Startup);
    state.updating = true;
    let mut chat = PetitChat::default();
    let mut terminal = Terminal::new(TestBackend::new(80, 24)).unwrap();
    vibe_rs::update_prompt::draw(&mut terminal, &state, &mut chat, &Default::default());
    let buffer = terminal.backend().buffer();
    // Every braille-dotted row of the grid must land on its own terminal row;
    // a single `Line` would collapse them into one garbled row.
    let dotted_rows = (0..buffer.area.height)
        .filter(|&y| {
            (0..buffer.area.width).any(|x| {
                buffer[(x, y)]
                    .symbol()
                    .chars()
                    .any(|ch| ('\u{2800}'..='\u{28ff}').contains(&ch))
            })
        })
        .count();
    assert_eq!(dotted_rows, 3, "cat rows collapsed to {dotted_rows}");
}

fn updating_rows(progress: &vibe_rs::update_notifier::progress::UpdateProgress) -> Vec<String> {
    rows_of(&updating_buffer(progress, 80, 24))
}

fn updating_buffer(
    progress: &vibe_rs::update_notifier::progress::UpdateProgress,
    width: u16,
    height: u16,
) -> ratatui::buffer::Buffer {
    use ratatui::backend::TestBackend;
    use ratatui::Terminal;
    use vibe_rs::ui::banner::petit_chat::PetitChat;

    let mut state = dialog(UpdatePromptMode::Startup);
    state.updating = true;
    let mut terminal = Terminal::new(TestBackend::new(width, height)).unwrap();
    vibe_rs::update_prompt::draw(&mut terminal, &state, &mut PetitChat::default(), progress);
    terminal.backend().buffer().clone()
}

fn rows_of(buffer: &ratatui::buffer::Buffer) -> Vec<String> {
    (0..buffer.area.height)
        .map(|y| {
            let row: String = (0..buffer.area.width)
                .map(|x| buffer[(x, y)].symbol())
                .collect();
            row.trim_matches(|ch: char| ch == ' ' || ch == '│')
                .to_owned()
        })
        .collect()
}

#[test]
fn updating_state_shows_the_command_then_its_latest_line() {
    let mut progress = vibe_rs::update_notifier::progress::UpdateProgress::default();
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Downloading pydantic-core (1.9MiB)");
    let rows = updating_rows(&progress);
    let at = |text: &str| rows.iter().position(|row| row == text);
    let command = at("$ uv tool upgrade mistral-vibe").expect("dimmed command");
    let ongoing = at("› Downloading pydantic-core (1.9MiB)…").expect("ongoing line");
    assert_eq!(command + 1, ongoing, "{rows:#?}");
    assert!(!rows.iter().any(|row| row.contains('━')), "{rows:#?}");
}

#[test]
fn the_log_is_one_left_aligned_block_centered_in_the_dialog() {
    let mut progress = vibe_rs::update_notifier::progress::UpdateProgress::default();
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Downloading pydantic-core (1.9MiB)");
    let buffer = updating_buffer(&progress, 80, 24);
    let row_of = |y: u16| -> String { (0..80).map(|x| buffer[(x, y)].symbol()).collect() };
    let find = |needle: &str| (0..24).find(|&y| row_of(y).contains(needle)).expect(needle);
    let (command, ongoing) = (row_of(find("$ uv tool")), row_of(find("› Downloading")));
    let start = |row: &str| row.chars().position(|ch| ch == '$' || ch == '›').unwrap();
    // The command's `$` lines up with the latest line's text, past its marker.
    assert_eq!(start(&command), start(&ongoing) + 2, "{command}\n{ongoing}");
    let chars: Vec<char> = ongoing.chars().collect();
    let left_border = chars.iter().position(|&ch| ch == '│').unwrap();
    let right_border = chars.iter().rposition(|&ch| ch == '│').unwrap();
    let end = chars
        .iter()
        .rposition(|&ch| ch != ' ' && ch != '│')
        .unwrap();
    let left = start(&ongoing) - left_border;
    let right = right_border - end;
    assert!(left.abs_diff(right) <= 1, "{left} vs {right}: {ongoing}");
}

#[test]
fn a_done_upgrade_checks_its_last_line() {
    let mut progress = vibe_rs::update_notifier::progress::UpdateProgress::default();
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Updated mistral-vibe v3.1.2 -> v3.1.3");
    let rows = updating_rows(&progress);
    assert!(
        rows.iter()
            .any(|row| row == "✓ Updated mistral-vibe v3.1.2 -> v3.1.3"),
        "{rows:#?}"
    );
}

#[test]
fn short_terminals_drop_the_cat_but_keep_the_latest_line() {
    let mut progress = vibe_rs::update_notifier::progress::UpdateProgress::default();
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Downloading pydantic-core (1.9MiB)");
    for height in [13, 15, 18] {
        let rows = updating_rows_sized(&progress, 80, height);
        assert!(
            rows.iter()
                .any(|row| row == "› Downloading pydantic-core (1.9MiB)…"),
            "{height}: {rows:#?}"
        );
    }
}

#[test]
fn updating_log_keeps_uv_removed_and_added_markers() {
    let mut progress = vibe_rs::update_notifier::progress::UpdateProgress::default();
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe(" - mistral-vibe==3.1.2");
    progress.observe(" + mistral-vibe==3.1.3");
    let rows = updating_rows(&progress);
    assert!(
        rows.iter().any(|row| row == "- mistral-vibe==3.1.2"),
        "{rows:#?}"
    );
    assert!(
        rows.iter().any(|row| row == "› + mistral-vibe==3.1.3…"),
        "{rows:#?}"
    );
}

fn updating_rows_sized(
    progress: &vibe_rs::update_notifier::progress::UpdateProgress,
    width: u16,
    height: u16,
) -> Vec<String> {
    rows_of(&updating_buffer(progress, width, height))
}

#[test]
fn updating_log_drops_brew_badges_and_shortens_urls() {
    let mut progress = vibe_rs::update_notifier::progress::UpdateProgress::default();
    progress.start("brew upgrade mistral-vibe");
    progress
        .observe("==> Downloading https://ghcr.io/v2/homebrew/core/mistral-vibe/blobs/sha256:4f2c");
    progress.observe("✔︎ Bottle mistral-vibe (99.0.0)");
    let rows = updating_rows(&progress);
    assert!(
        rows.iter()
            .any(|row| row == "Downloading ghcr.io/…/sha256:4f2c"),
        "{rows:#?}"
    );
    assert!(
        rows.iter()
            .any(|row| row == "› Bottle mistral-vibe (99.0.0)…"),
        "{rows:#?}"
    );
}

#[test]
fn a_stopped_quit_key_reader_never_touches_the_terminal() {
    // The reader must be stoppable on its own: the current-thread runtime
    // joins every spawn_blocking task at drop, so a reader parked in a
    // blocking read would hang the process after the dialog is done.
    let stop = std::sync::atomic::AtomicBool::new(true);
    assert!(!vibe_rs::update_prompt::quit_key_reader(&stop));
}
