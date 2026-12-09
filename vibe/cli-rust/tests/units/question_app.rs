//! Question viewport, pointer-selection and paste state transitions.

use ratatui::backend::TestBackend;
use ratatui::style::Modifier;
use ratatui::Terminal;
use vibe_rs::question_app::{move_down, OtherField};
use vibe_rs::server::{QuestionChoice, UserQuestion};
use vibe_rs::ui::{self, theme};

use crate::support::{
    down, drag, question_mouse, question_region, set_question_rows, up, with_question,
    with_questions,
};

#[test]
fn keyboard_navigation_reattaches_the_viewport() {
    let mut app = with_question(false);
    app.question_app.list.detach_at(8);

    move_down(&mut app);

    assert_eq!(app.question_app.list.selected(), 1);
    assert!(!app.question_app.list.free_scroll());
}

#[test]
fn clicking_a_wrapped_row_keeps_the_viewport_detached() {
    let mut app = with_question(false);
    app.question_app.other_texts.insert(0, "custom".into());
    app.question_app.list.detach_at(8);
    set_question_rows(&mut app, &[(7, 1)]);
    app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

    question_mouse(&mut app, down(3, 7));
    question_mouse(&mut app, up(3, 7));

    assert_eq!(app.question_app.list.selected(), 1);
    assert_eq!(app.question_app.other_cursor, "custom".len());
    assert!(app.question_app.list.free_scroll());
}

#[test]
fn a_drag_from_an_option_row_selects_instead_of_clicking() {
    let mut app = with_question(false);
    set_question_rows(&mut app, &[(7, 1)]);
    app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

    question_mouse(&mut app, down(3, 7));
    question_mouse(&mut app, drag(30, 9));
    question_mouse(&mut app, up(30, 9));

    assert_eq!(
        app.selection.region.as_ref().map(|sel| sel.pending_copy),
        Some(true)
    );
    assert_eq!(app.question_app.list.selected(), 0);
}

#[test]
fn a_press_on_the_border_never_selects_or_clicks() {
    let mut app = with_question(false);
    set_question_rows(&mut app, &[(7, 1)]);
    app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

    question_mouse(&mut app, down(0, 5));
    question_mouse(&mut app, drag(20, 5));
    question_mouse(&mut app, up(20, 5));

    assert!(app.selection.region.is_none());
    assert_eq!(app.question_app.list.selected(), 0);
}

#[test]
fn one_click_ticks_a_multi_select_option() {
    let mut app = with_question(true);
    set_question_rows(&mut app, &[(7, 0), (8, 1)]);
    app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

    question_mouse(&mut app, down(3, 8));
    question_mouse(&mut app, up(3, 8));

    assert_eq!(app.question_app.list.selected(), 1);
    assert!(app.question_app.multi_selections[&0].contains(&1));
}

#[test]
fn one_click_answers_a_single_select_option() {
    let mut app = with_question(false);
    app.question_app
        .questions
        .push(app.question_app.questions[0].clone());
    set_question_rows(&mut app, &[(7, 0), (8, 1)]);
    app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

    question_mouse(&mut app, down(3, 8));
    question_mouse(&mut app, up(3, 8));

    assert_eq!(app.question_app.answers[&0].0, "Beta");
    assert_eq!(app.question_app.current_question_idx, 1);
}

#[test]
fn a_double_click_on_an_option_toggles_twice_without_selecting_a_word() {
    let mut app = with_question(true);
    set_question_rows(&mut app, &[(7, 0), (8, 1)]);
    app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

    for _ in 0..2 {
        question_mouse(&mut app, down(3, 8));
        question_mouse(&mut app, up(3, 8));
    }

    assert!(!app.question_app.multi_selections[&0].contains(&1));
    assert!(app.selection.region.is_none());
}

#[test]
fn a_jittered_round_trip_still_clicks() {
    let mut app = with_question(false);
    set_question_rows(&mut app, &[(7, 0), (8, 1)]);
    app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

    question_mouse(&mut app, down(3, 8));
    question_mouse(&mut app, drag(4, 8));
    question_mouse(&mut app, drag(3, 8));
    question_mouse(&mut app, up(3, 8));

    assert_eq!(app.question_app.list.selected(), 1);
}

#[test]
fn the_free_text_row_owns_its_mouse() {
    let mut app = with_question(false);
    app.question_app.other_texts.insert(0, "draft".into());
    set_question_rows(&mut app, &[(7, 0), (8, 1), (9, 2)]);
    app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

    question_mouse(&mut app, down(3, 9));
    question_mouse(&mut app, drag(10, 9));
    question_mouse(&mut app, up(3, 9));

    assert!(app.selection.region.is_none());
    assert_eq!(app.question_app.list.selected(), 2);
    assert_eq!(app.question_app.other_cursor, "draft".len());
}

#[test]
fn a_click_on_the_focused_free_text_row_never_answers() {
    for mut app in [with_question(false), with_question(true)] {
        app.question_app.other_texts.insert(0, "draft".into());
        app.question_app
            .multi_selections
            .entry(0)
            .or_default()
            .insert(2);
        set_question_rows(&mut app, &[(7, 0), (8, 1), (9, 2)]);
        app.question_app.list.select(2);
        app.question_app.other_field = Some(OtherField {
            x: 2,
            y: 9,
            text_width: 40,
        });
        app.view.bottom_app_selection_region = question_region(2, 6, 60, 10);

        question_mouse(&mut app, down(3, 9));
        question_mouse(&mut app, up(3, 9));

        assert!(app.question_app.answers.is_empty());
        assert!(app.question_app.multi_selections[&0].contains(&2));
    }
}

#[test]
fn recommended_option_renders_accented_tag_and_strips_duplicate_text() {
    let mut app = with_questions(vec![UserQuestion {
        question: "What should the PR do?".into(),
        context: String::new(),
        header: String::new(),
        options: vec![
            QuestionChoice {
                label: "Tune the local prompt (Recommended)".into(),
                description: "Recommended. Add a rule.".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "No PR".into(),
                description: "Reply in thread".into(),
                recommended: false,
            },
        ],
        multi_select: false,
        hide_other: false,
    }]);
    app.question_app.list.select(1);

    let mut terminal = Terminal::new(TestBackend::new(80, 14)).unwrap();
    terminal.draw(|f| ui::draw(&mut app, f)).unwrap();
    let buf = terminal.backend().buffer();
    let lines: Vec<String> = (0..buf.area.height)
        .map(|y| {
            (0..buf.area.width)
                .map(|x| buf[(x, y)].symbol())
                .collect::<String>()
        })
        .collect();

    let (row, line) = lines
        .iter()
        .enumerate()
        .find(|(_, line)| line.contains("Tune the local prompt"))
        .expect("recommended option row");
    assert!(line.contains("1. Tune the local prompt (Recommended) - Add a rule."));
    assert!(!line.contains("(Recommended) (Recommended)"));
    assert!(!line.contains("Recommended. Add"));

    let tag_col = line.find("(Recommended)").expect("tag column") as u16;
    let tag_cell = &buf[(tag_col, row as u16)];
    assert_eq!(tag_cell.fg, theme::primary());
    assert!(tag_cell.modifier.contains(Modifier::BOLD));

    let other_line = lines
        .iter()
        .find(|line| line.contains("2. No PR"))
        .expect("second option row");
    assert!(!other_line.contains("(Recommended)"));
}

#[test]
fn recommended_description_strips_parenthesized_and_standalone_variants() {
    let mut app = with_questions(vec![UserQuestion {
        question: "Pick".into(),
        context: String::new(),
        header: String::new(),
        options: vec![
            QuestionChoice {
                label: "A".into(),
                description: "(Recommended) add a rule.".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "B".into(),
                description: "(Recommended): keep it simple.".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "C".into(),
                description: "Use this path (Recommended)".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "D".into(),
                description: "Recommended".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "E".into(),
                description: "Merge now (Recommended)..".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "F".into(),
                description: "Recommended..".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "  G (Recommended)  ".into(),
                description: "(Recommended) iOS build".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "Keep (Recommended) settings".into(),
                description: "Recommended: use this".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "  H  ".into(),
                description: "Recommended:".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "(Recommended)".into(),
                description: String::new(),
                recommended: true,
            },
        ],
        multi_select: false,
        hide_other: false,
    }]);

    let mut terminal = Terminal::new(TestBackend::new(80, 22)).unwrap();
    terminal.draw(|f| ui::draw(&mut app, f)).unwrap();
    let buf = terminal.backend().buffer();
    let screen: String = (0..buf.area.height)
        .map(|y| {
            (0..buf.area.width)
                .map(|x| buf[(x, y)].symbol())
                .collect::<String>()
        })
        .collect::<Vec<_>>()
        .join("\n");

    assert!(screen.contains("1. A (Recommended) - Add a rule."));
    assert!(screen.contains("2. B (Recommended) - Keep it simple."));
    assert!(screen.contains("3. C (Recommended) - Use this path"));
    assert!(!screen.contains("Use this path (Recommended)"));
    assert!(screen.contains("4. D (Recommended)"));
    assert!(!screen.contains("4. D (Recommended) -"));
    assert!(screen.contains("5. E (Recommended) - Merge now"));
    assert!(!screen.contains("Merge now (Recommended)"));
    assert!(screen.contains("6. F (Recommended)"));
    assert!(!screen.contains("6. F (Recommended) -"));
    assert!(screen.contains("7. G (Recommended) - iOS build"));
    assert!(screen.contains("8. Keep (Recommended) settings (Recommended) - Use this"));
    assert!(screen.contains("9. H (Recommended)"));
    assert!(!screen.contains("9. H (Recommended) -"));
    assert!(screen.contains("10. (Recommended)"));
    assert!(!screen.contains("(Recommended) (Recommended)"));
}

#[test]
fn recommended_option_keeps_accent_style_when_wrapped_on_narrow_terminal() {
    let mut app = with_questions(vec![UserQuestion {
        question: "Pick".into(),
        context: String::new(),
        header: String::new(),
        options: vec![
            QuestionChoice {
                label: "PostgreSQL database".into(),
                description: "Production default with transactions".into(),
                recommended: true,
            },
            QuestionChoice {
                label: "SQLite".into(),
                description: "Local file".into(),
                recommended: false,
            },
        ],
        multi_select: false,
        hide_other: false,
    }]);
    app.question_app.list.select(1);

    let mut terminal = Terminal::new(TestBackend::new(30, 14)).unwrap();
    terminal.draw(|f| ui::draw(&mut app, f)).unwrap();
    let buf = terminal.backend().buffer();
    let lines: Vec<String> = (0..buf.area.height)
        .map(|y| {
            (0..buf.area.width)
                .map(|x| buf[(x, y)].symbol())
                .collect::<String>()
        })
        .collect();
    let tag_row = lines
        .iter()
        .position(|line| line.contains("(Recommended)"))
        .expect("(Recommended) tag should wrap cleanly onto a row");
    let tag_col = lines[tag_row].find("(Recommended)").unwrap() as u16;
    let cell = &buf[(tag_col, tag_row as u16)];
    assert!(cell.modifier.contains(ratatui::style::Modifier::BOLD));
    assert_eq!(cell.fg, vibe_rs::ui::theme::primary());
    assert!(
        !app.view.bottom_app_selection_folds.rows.is_empty(),
        "wrapped option should record selection folds for copy"
    );
}
