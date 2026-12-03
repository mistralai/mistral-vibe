//! Regression (VIBE-6461): in a short terminal the trust gate keeps its title and options visible.

use ratatui::backend::TestBackend;
use ratatui::Terminal;
use vibe_rs::app::App;
use vibe_rs::server::WorkspaceTrustDetails;

fn screen(height: u16) -> String {
    let mut app = App::default();
    let details = WorkspaceTrustDetails {
        cwd: "/home/user/untrusted".into(),
        detected_files: (0..12).map(|i| format!("file{i}.md")).collect(),
        settings_path: "/home/user/.vibe/trusted_folders.toml".into(),
        available_decisions: vec!["trust_cwd".into(), "decline".into()],
        ..Default::default()
    };
    vibe_rs::trust_folders::open(&mut app, details);
    let mut terminal = Terminal::new(TestBackend::new(100, height)).expect("terminal");
    terminal
        .draw(|frame| vibe_rs::ui::draw(&mut app, frame))
        .expect("draw");
    let buffer = terminal.backend().buffer();
    (0..height)
        .map(|y| {
            (0..100)
                .map(|x| buffer[(x, y)].symbol())
                .collect::<String>()
                + "\n"
        })
        .collect()
}

#[test]
fn options_and_title_stay_visible_in_short_terminals() {
    for height in 13..=40 {
        let screen = screen(height);
        assert!(
            screen.contains("1. Trust folder"),
            "{height} rows:\n{screen}"
        );
        assert!(
            screen.contains("Trust this folder?"),
            "{height} rows:\n{screen}"
        );
    }
}

#[test]
fn tiny_terminals_do_not_panic() {
    for height in 1..13 {
        screen(height);
    }
}
