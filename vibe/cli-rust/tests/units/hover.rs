//! A click target under the mouse takes the hover look and the hand; anything else takes neither.

use ratatui::layout::Rect;

use vibe_rs::app::{App, ModelOption};
use vibe_rs::hover::{self, Hover, Look};
use vibe_rs::model_picker;
use vibe_rs::mouse::{self, MouseTarget};
use vibe_rs::pointer::{shape, Shape};

use crate::support::{click, redraw, stub};

const AREA: Rect = Rect::new(0, 0, 40, 10);

/// The hover at `at` and the pointer shape it asks for.
fn hovering(app: &mut App, at: (u16, u16)) -> (Option<Hover>, Shape) {
    app.view.mouse_position = Some(at);
    (hover::at(app, at), shape(app))
}

fn look(hovered: Option<Hover>) -> Option<Look> {
    hovered.map(|hover| hover.look)
}

#[test]
fn an_option_row_takes_the_tint_and_the_highlighted_one_keeps_its_bar_with_the_hand() {
    let mut app = App::default();
    app.model_picker.models = ["a", "b"]
        .map(|alias| ModelOption {
            alias: alias.into(),
            ..Default::default()
        })
        .to_vec();
    model_picker::open(&mut app, &stub());
    redraw(&mut app);
    let row = |app: &App, option| app.model_picker.list.rows_of(option).next().unwrap();
    let other = row(&app, 2);
    let highlighted = row(&app, app.model_picker.list.selected());

    let (hovered, pointer) = hovering(&mut app, (other.x + 2, other.y));
    assert_eq!(
        hovered,
        Some(Hover {
            look: Look::Tint,
            rows: vec![other]
        })
    );
    assert_eq!(pointer, Shape::Pointer);
    let (hovered, pointer) = hovering(&mut app, (highlighted.x + 2, highlighted.y));
    assert_eq!(look(hovered), Some(Look::Own));
    assert_eq!(pointer, Shape::Pointer);
}

#[test]
fn a_question_tab_takes_the_tint_but_the_open_one_takes_no_hover() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::Question);
    let open = Rect::new(2, 1, 6, 1);
    let other = Rect::new(10, 1, 6, 1);
    app.question_app.tab_areas = vec![(0, open), (1, other)];

    let (hovered, pointer) = hovering(&mut app, (11, 1));
    assert_eq!(
        hovered,
        Some(Hover {
            look: Look::Tint,
            rows: vec![other]
        })
    );
    assert_eq!(pointer, Shape::Pointer);
    assert_eq!(hovering(&mut app, (3, 1)), (None, Shape::Default));
}

#[test]
fn the_jump_to_bottom_chip_hovers_like_a_button() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::Transcript);
    let chip = Rect::new(10, 9, 18, 1);
    mouse::register_region(&mut app, chip, MouseTarget::JumpToBottom);

    let (hovered, pointer) = hovering(&mut app, (12, 9));
    assert_eq!(
        hovered,
        Some(Hover {
            look: Look::Button,
            rows: vec![chip]
        })
    );
    assert_eq!(pointer, Shape::Pointer);
}

#[test]
fn a_debug_console_line_tints_every_row_it_wraps_over() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::DebugConsole);
    app.debug_console.body_area = AREA;
    app.debug_console.hitmap = vec![(2, 3, 0), (3, 4, 0), (4, 5, 1)];

    let (hovered, pointer) = hovering(&mut app, (5, 3));
    let rows = vec![Rect::new(0, 2, 40, 1), Rect::new(0, 3, 40, 1)];
    assert_eq!(
        hovered,
        Some(Hover {
            look: Look::Tint,
            rows
        })
    );
    assert_eq!(pointer, Shape::Pointer);
    assert_eq!(hovering(&mut app, (5, 8)), (None, Shape::Default));
}

#[test]
fn the_banner_cat_stays_a_hidden_easter_egg() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::Transcript);
    app.view.banner_cat_area = Some(Rect::new(1, 1, 8, 4));

    assert_eq!(hovering(&mut app, (2, 2)), (None, Shape::Default));
}

#[test]
fn the_pinned_prompt_tints_its_rows_and_its_steer_row_alone_and_its_separator_takes_no_click() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::Transcript);
    let pinned = Rect::new(0, 0, 39, 4);
    mouse::register_region(&mut app, pinned, MouseTarget::StickyPrompt);
    app.view.sticky_prompt = Some((0, 4));
    app.view.sticky_steer = Some((1, 2));
    let row = |y| Rect::new(0, y, 39, 1);

    let prompt = hovering(&mut app, (5, 0)).0.map(|hover| hover.rows);
    assert_eq!(prompt, Some(vec![row(0), row(1)]));
    let steer = hovering(&mut app, (5, 2)).0.map(|hover| hover.rows);
    assert_eq!(steer, Some(vec![row(2)]));
    let (separator, pointer) = hovering(&mut app, (5, 3));
    assert_eq!(separator, None);
    assert_ne!(pointer, Shape::Pointer);

    click(&mut app, 5, 3);
    assert_eq!(
        app.view.scroll_to_entry, None,
        "the separator takes no click"
    );
    click(&mut app, 5, 0);
    assert_eq!(app.view.scroll_to_entry, Some(0));
}

#[test]
fn a_foldable_entry_takes_the_hand_but_no_tint() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::Transcript);
    app.view.selection_region.area = AREA;
    app.view.transcript.add(&serde_json::json!({
        "entry": {"id": "r1", "type": "reasoning", "text": "why", "generationStatus": "completed"}
    }));
    app.view.entry_hitmap = vec![(4, 7, Some(4), "r1".to_owned())];

    let (hovered, pointer) = hovering(&mut app, (5, 5));
    assert_eq!(look(hovered), Some(Look::Own));
    assert_eq!(pointer, Shape::Pointer);
}

#[test]
fn the_full_changelog_link_takes_the_link_hover() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::ReleaseNotes);
    let link = Rect::new(4, 8, 20, 1);
    app.release_notes.link_area = link;

    let (hovered, pointer) = hovering(&mut app, (6, 8));
    assert_eq!(
        hovered,
        Some(Hover {
            look: Look::Link,
            rows: vec![link]
        })
    );
    assert_eq!(pointer, Shape::Pointer);
}

#[test]
fn a_log_level_badge_hovers_like_a_button() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::LogLevelPicker);
    let badge = Rect::new(16, 3, 7, 1);
    app.log_level_picker.badges = vec![(badge, "session")];

    let (hovered, pointer) = hovering(&mut app, (17, 3));
    assert_eq!(
        hovered,
        Some(Hover {
            look: Look::Button,
            rows: vec![badge]
        })
    );
    assert_eq!(pointer, Shape::Pointer);
}

#[test]
fn an_oidc_migration_choice_takes_the_hand_and_the_highlighted_one_keeps_its_bar() {
    use vibe_rs::oidc_migration::{self, Phase};

    let mut app = App::default();
    app.oidc_migration.open = true;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration
        .list
        .select(oidc_migration::DEFAULT_CHOICE);
    redraw(&mut app);
    let selected = app.oidc_migration.list.selected();

    // The prompt has CHOICE_COUNT choices (one since the compact prompt): the highlighted
    // choice keeps its own bar, any other choice takes the tint, and each takes the hand.
    for option in 0..oidc_migration::CHOICE_COUNT {
        let row = app.oidc_migration.list.rows_of(option).next().unwrap();
        let (hovered, pointer) = hovering(&mut app, (row.x + 2, row.y));
        let expected = if option == selected {
            Look::Own
        } else {
            Look::Tint
        };
        assert_eq!(look(hovered), Some(expected), "choice {option}");
        assert_eq!(pointer, Shape::Pointer, "choice {option}");
    }
}

#[test]
fn the_multi_select_submit_row_takes_the_tint_below_a_filled_free_text_row() {
    use vibe_rs::question_app::{other_option_idx, submit_option_idx};

    let mut app = crate::support::with_questions(vec![crate::support::pick(true)]);
    let other = other_option_idx(&app).unwrap();
    app.question_app.other_texts.insert(0, "note".into());
    app.question_app
        .multi_selections
        .entry(0)
        .or_default()
        .insert(other);
    redraw(&mut app);
    let submit = app
        .question_app
        .list
        .rows_of(submit_option_idx(&app).unwrap())
        .next()
        .unwrap();
    let field = app.question_app.other_field.unwrap();

    let (hovered, pointer) = hovering(&mut app, (field.x + 1, submit.y));
    assert_eq!(look(hovered), Some(Look::Tint));
    assert_eq!(pointer, Shape::Pointer);
}
