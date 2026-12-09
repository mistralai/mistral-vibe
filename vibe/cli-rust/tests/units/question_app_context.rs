//! Per-question context renders as muted lines below the title, and blank context adds no rows.

use ratatui::style::Modifier;
use vibe_rs::app::App;
use vibe_rs::server::UserQuestion;
use vibe_rs::ui::theme;

use crate::support::{question, render, row, with_questions};

const WIDTH: u16 = 60;
const HEIGHT: u16 = 20;

fn question_with_context(context: &str) -> UserQuestion {
    let mut item = question("Enqueue PR #90905?", &["Enqueue now", "Wait"], false);
    item.context = context.into();
    item
}

fn draw_rows(app: &mut App) -> (ratatui::buffer::Buffer, Vec<String>) {
    let buffer = render(WIDTH, HEIGHT, |f| {
        vibe_rs::ui::question_app::draw(app, f, f.area())
    });
    let lines = (0..HEIGHT).map(|y| row(&buffer, y)).collect();
    (buffer, lines)
}

#[test]
fn context_renders_muted_below_the_bold_title_and_above_options() {
    let mut app = with_questions(vec![question_with_context(
        "CI is green on dashboard-prs.\nlgtm passed.",
    )]);
    let (buffer, lines) = draw_rows(&mut app);

    let title_y = lines
        .iter()
        .position(|line| line.contains("Enqueue PR #90905?"))
        .expect("title row missing");
    let ctx1_y = lines
        .iter()
        .position(|line| line.contains("CI is green on dashboard-prs."))
        .expect("first context line missing");
    let ctx2_y = lines
        .iter()
        .position(|line| line.contains("lgtm passed."))
        .expect("second context line missing");
    let option_y = lines
        .iter()
        .position(|line| line.contains("Enqueue now"))
        .expect("first option row missing");

    assert!(title_y < ctx1_y && ctx1_y < ctx2_y && ctx2_y < option_y);

    let title_x = lines[title_y].find("Enqueue").unwrap() as u16;
    assert!(
        buffer[(title_x, title_y as u16)]
            .modifier
            .contains(Modifier::BOLD),
        "title should be bold"
    );

    let ctx_x = lines[ctx1_y].find("CI is green").unwrap() as u16;
    let ctx_cell = &buffer[(ctx_x, ctx1_y as u16)];
    assert_eq!(
        ctx_cell.fg,
        theme::muted_style().fg.unwrap(),
        "context should render in muted foreground color"
    );
    assert!(
        !ctx_cell.modifier.contains(Modifier::BOLD),
        "context should not be bold"
    );
}

#[test]
fn whitespace_only_context_renders_no_extra_rows() {
    let mut empty_app = with_questions(vec![question_with_context("")]);
    let mut blank_app = with_questions(vec![question_with_context("   \n\t  ")]);

    let (_, empty_lines) = draw_rows(&mut empty_app);
    let (_, blank_lines) = draw_rows(&mut blank_app);

    assert_eq!(blank_lines, empty_lines);
}
