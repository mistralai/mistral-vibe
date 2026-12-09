//! A click that only focuses a field takes the tint and the hand; one that places the caret takes the I-beam.

use ratatui::layout::Rect;

use vibe_rs::app::App;
use vibe_rs::hooks::form::FormField;
use vibe_rs::hooks::Form;
use vibe_rs::hover::{self, Hover, Look};
use vibe_rs::mouse::{self, MouseTarget};
use vibe_rs::pointer::{shape, Shape};

const AREA: Rect = Rect::new(0, 0, 60, 12);

fn hovering(app: &mut App, at: (u16, u16)) -> (Option<Hover>, Shape) {
    app.view.mouse_position = Some(at);
    (hover::at(app, at), shape(app))
}

fn tint(rows: Vec<Rect>) -> Option<Hover> {
    Some(Hover {
        look: Look::Tint,
        rows,
    })
}

fn caret() -> Option<Hover> {
    Some(Hover {
        look: Look::Caret,
        rows: Vec::new(),
    })
}

/// A `/hooks` form focused on Name, with an empty Match and a filled Command.
fn hooks_form() -> (App, [(Rect, Rect); 3]) {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::HooksForm);
    let row = |y| (Rect::new(0, y, 60, 1), Rect::new(20, y, 40, 1));
    let rows = [row(1), row(3), row(4)];
    let areas = [FormField::Name, FormField::Match, FormField::Command]
        .into_iter()
        .zip(rows)
        .map(|(which, (row, input))| (which, row, input))
        .collect();
    let mut form = Form {
        focused: Some(FormField::Name),
        areas,
        ..Default::default()
    };
    form.command.text = "make lint".into();
    app.hooks.form = Some(form);
    (app, rows)
}

#[test]
fn an_unfocused_empty_field_is_a_click_target_on_its_whole_row() {
    let (mut app, [_, (row, _), _]) = hooks_form();

    assert_eq!(
        hovering(&mut app, (2, 3)),
        (tint(vec![row]), Shape::Pointer)
    );
    assert_eq!(
        hovering(&mut app, (25, 3)),
        (tint(vec![row]), Shape::Pointer)
    );
}

#[test]
fn a_filled_field_places_the_caret_on_its_text_and_focuses_from_its_label() {
    let (mut app, [_, _, (row, _)]) = hooks_form();

    assert_eq!(hovering(&mut app, (25, 4)), (caret(), Shape::Text));
    assert_eq!(
        hovering(&mut app, (2, 4)),
        (tint(vec![row]), Shape::Pointer)
    );
}

#[test]
fn the_focused_field_takes_the_caret_and_its_label_takes_nothing() {
    let (mut app, _) = hooks_form();

    assert_eq!(hovering(&mut app, (25, 1)), (caret(), Shape::Text));
    assert_eq!(hovering(&mut app, (2, 1)), (None, Shape::Default));
}

#[test]
fn an_unfocused_search_row_is_a_click_target_and_a_focused_one_an_input() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::Plugins);
    let field = Rect::new(4, 2, 50, 1);
    mouse::register_region(&mut app, field, MouseTarget::Plugins);
    app.plugins.filter.area = field;

    assert_eq!(
        hovering(&mut app, (6, 2)),
        (tint(vec![field]), Shape::Pointer)
    );
    app.plugins.filter.focused = true;
    assert_eq!(hovering(&mut app, (6, 2)), (caret(), Shape::Text));
}

#[test]
fn a_stale_search_area_under_another_region_is_no_field() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::Plugins);
    app.plugins.filter.area = Rect::new(4, 2, 50, 1);

    assert_eq!(hovering(&mut app, (6, 2)).0, None);
}

#[test]
fn the_rename_modal_owns_the_hover_over_the_sessions_page() {
    let mut app = App::default();
    mouse::register_region(&mut app, AREA, MouseTarget::SessionsPage);
    let title = Rect::new(10, 5, 30, 1);
    app.sessions_page.rename = Some(vibe_rs::sessions_page::rename::Rename {
        id: "s1".into(),
        text: "Fix auth".into(),
        cursor: 0,
        anchor: None,
        scroll: 0,
        area: title,
    });

    assert_eq!(hovering(&mut app, (12, 5)), (caret(), Shape::Text));
    assert_eq!(hovering(&mut app, (2, 9)), (None, Shape::Default));
}

#[test]
fn a_setup_input_card_takes_the_hand_while_a_click_only_focuses_it_and_the_i_beam_after() {
    let mut app = App::default();
    let card = Rect::new(2, 3, 40, 3);
    mouse::register_region(&mut app, card, MouseTarget::OnboardingInputs);
    app.view.wizard_clicks.push(card);

    let (empty, pointer) = hovering(&mut app, (5, 4));
    assert_eq!(empty.map(|hover| hover.look), Some(Look::Own));
    assert_eq!(pointer, Shape::Pointer);

    app.view.wizard_clicks.clear();
    let (filled, pointer) = hovering(&mut app, (5, 4));
    assert_eq!(filled.map(|hover| hover.look), Some(Look::Caret));
    assert_eq!(pointer, Shape::Text);
}
