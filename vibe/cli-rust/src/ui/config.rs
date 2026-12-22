//! `/config` settings page: full screen, the group sidebar beside the open group's settings.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Clear};
use ratatui::Frame;

use super::notice::Notice;
use super::{config_details, config_edit, config_groups, config_options, theme};
use crate::app::App;
use crate::config::{self, Pane};
use crate::hints::{self, action, key, Hint};
use crate::mouse::{register_region, MouseTarget};
use crate::search_field;

/// Narrower than this, the groups and the settings take turns on screen.
const TWO_PANES_MIN: u16 = 60;
/// From this settings-pane width, the details sit beside the list instead of under it.
const SIDE_DETAILS_MIN: u16 = 84;

/// Draw the page over `area` (the full screen).
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    // The page hides the chat caret and takes the keys.
    app.view.cursor_position = None;
    if area.width < 20 || area.height < 8 {
        config_edit::draw_too_small(
            app,
            f,
            area,
            "Enlarge terminal to browse settings. Esc close",
        );
        return;
    }
    register_region(app, area, MouseTarget::Blocked);
    f.render_widget(Clear, area);
    let bg = theme::background();
    f.buffer_mut().set_style(area, Style::default().bg(bg));
    let primary = Style::default().fg(theme::primary()).bg(bg);
    let title = Line::from(vec![
        Span::styled("─", primary),
        Span::styled(" Settings ", primary.add_modifier(Modifier::BOLD)),
    ]);
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(primary)
        .title(title);
    f.render_widget(block, area);

    let inner = Rect::new(area.x + 2, area.y + 1, area.width - 4, area.height - 2);
    app.config_screen.single_pane = inner.width < TWO_PANES_MIN;
    draw_search(app, f, Rect::new(inner.x, inner.y, inner.width, 1));
    // The details are measured in the layout the scroll hint leaves them, so the hint shows from the first frame.
    let with = help(app, inner.width, true);
    let hints = match details_scroll(app, body_area(app, inner, &with)) {
        true => with,
        false => help(app, inner.width, false),
    };
    let body = body_area(app, inner, &hints);
    draw_body(app, f, body);
    let footer = footer_height(app, inner.width, &hints);
    let footer_area = Rect::new(
        inner.x,
        inner.bottom().saturating_sub(footer),
        inner.width,
        footer,
    );
    match &mut app.config_screen.status {
        Some(status) => draw_status(f, footer_area, status),
        None => super::hint_line::draw(f, footer_area, &hints),
    }
}

/// The footer's rows: the status notice, else the `hints` wrapped to `width`.
fn footer_height(app: &App, width: u16, hints: &[Hint]) -> u16 {
    match app.config_screen.status {
        Some(_) => 1,
        None => super::hint_line::height(hints, width),
    }
}

/// The panes' area between the search row and a footer showing `hints`.
fn body_area(app: &App, inner: Rect, hints: &[Hint]) -> Rect {
    let footer_y = inner
        .bottom()
        .saturating_sub(footer_height(app, inner.width, hints));
    let top = inner.y + 2;
    Rect::new(inner.x, top, inner.width, footer_y.saturating_sub(top + 1))
}

/// Whether the highlighted setting's details overflow their pane in `body`, so they scroll.
fn details_scroll(app: &App, body: Rect) -> bool {
    if app.config_screen.edit.is_some() {
        return false;
    }
    let fields = config::filtered(app);
    let Some(field) = fields.get(app.config_screen.list.selected()) else {
        return false;
    };
    let Some((area, side)) = settings_pane(app, body).and_then(details_area) else {
        return false;
    };
    config_details::overflows(field, side, area)
}

/// The settings pane in `body`: beside the groups, alone when focused on a narrow screen, else hidden.
fn settings_pane(app: &App, body: Rect) -> Option<Rect> {
    if app.config_screen.single_pane {
        return (config::pane(app) == Pane::Settings).then_some(body);
    }
    let x = body.x + groups_width(app, body.width) + 3;
    Some(Rect::new(
        x,
        body.y,
        body.right().saturating_sub(x),
        body.height,
    ))
}

/// The settings pane's rows under the group's title.
fn settings_rows(area: Rect) -> Rect {
    Rect::new(
        area.x,
        area.y + 2,
        area.width,
        area.height.saturating_sub(2),
    )
}

/// The details in a settings pane: a side column (`true`), a strip under the list, or none when too short.
fn details_area(area: Rect) -> Option<(Rect, bool)> {
    let rows = settings_rows(area);
    if rows.width >= SIDE_DETAILS_MIN {
        let side = details_width(rows.width);
        let column = Rect::new(rows.right() - side, rows.y, side, rows.height);
        return Some((column, true));
    }
    let strip = match rows.height {
        14.. => 5,
        9.. => 3,
        _ => return None,
    };
    let strip_area = Rect::new(rows.x, rows.bottom() - strip, rows.width, strip);
    Some((strip_area, false))
}

/// The settings pane's width inside an `inner`-wide page.
fn settings_width(app: &App, inner: u16) -> u16 {
    match inner < TWO_PANES_MIN {
        true => inner,
        false => inner.saturating_sub(groups_width(app, inner) + 3),
    }
}

fn groups_width(app: &App, inner: u16) -> u16 {
    config_groups::width(app).min(inner / 3)
}

fn details_width(settings: u16) -> u16 {
    (settings / 3).clamp(30, 48)
}

/// The editor's width: the details column, else the whole settings pane.
fn editor_width(app: &App, inner: u16) -> u16 {
    let settings = settings_width(app, inner);
    match settings >= SIDE_DETAILS_MIN {
        true => details_width(settings),
        false => settings,
    }
}

/// Both panes with a rule between them, or the focused one alone on a narrow screen.
fn draw_body(app: &mut App, f: &mut Frame, body: Rect) {
    if !app.config_screen.single_pane {
        let side = groups_width(app, body.width);
        config_groups::draw(app, f, Rect::new(body.x, body.y, side, body.height), false);
        super::pane_rule::vertical(f, body.x + side + 1, body.y, body.height);
    }
    match settings_pane(app, body) {
        Some(settings) => draw_settings(app, f, settings),
        None => config_groups::draw(app, f, body, true),
    }
}

/// The open group's title, its settings and the highlighted setting's details.
fn draw_settings(app: &mut App, f: &mut Frame, area: Rect) {
    let editing = app.config_screen.edit.is_some();
    if editing && area.width < SIDE_DETAILS_MIN {
        let crumb = crumb(app);
        config_edit::draw(app, f, area, Some(&crumb));
        return;
    }
    f.buffer_mut()
        .set_line(area.x, area.y, &title(app), area.width);
    let rows = settings_rows(area);
    let Some((details, side)) = details_area(area) else {
        config_options::draw(app, f, rows);
        return;
    };
    let field = config::filtered(app)
        .get(app.config_screen.list.selected())
        .map(|field| (*field).clone());
    if side {
        let list = Rect::new(rows.x, rows.y, details.x - rows.x - 3, rows.height);
        config_options::draw(app, f, list);
        super::pane_rule::vertical(f, details.x - 2, rows.y, rows.height);
        if editing {
            config_edit::draw(app, f, details, None);
            return;
        }
    } else {
        let list = Rect::new(rows.x, rows.y, rows.width, details.y - rows.y - 1);
        config_options::draw(app, f, list);
        super::pane_rule::horizontal(f, rows.x, details.y - 1, rows.width);
    }
    if let Some(field) = field {
        config_details::draw(app, f, details, &field, side);
    }
}

/// The open group and what it holds, or the search's result count.
fn title(app: &App) -> Line<'static> {
    let bg = theme::background();
    let name = Style::default().fg(theme::foreground()).bg(bg);
    let note = theme::dim(theme::muted()).bg(bg);
    if !app.config_screen.search.query.trim().is_empty() {
        let count = config::filtered(app).len();
        let plural = if count == 1 { "" } else { "s" };
        return Line::from(vec![
            Span::styled("Search results", name.add_modifier(Modifier::BOLD)),
            Span::styled(format!("  {count} setting{plural}"), note),
        ]);
    }
    let Some(group) = config::selected_group(app) else {
        return Line::default();
    };
    Line::from(vec![
        Span::styled(group.name.clone(), name.add_modifier(Modifier::BOLD)),
        Span::styled(format!("  {}", group.description), note),
    ])
}

/// What the editor's crumb names: the open group, or the search.
fn crumb(app: &App) -> String {
    match app.config_screen.search.query.trim().is_empty() {
        true => config::selected_group(app).map_or_else(String::new, |group| group.name.clone()),
        false => "Search results".to_owned(),
    }
}

/// The footer's hints; `scroll` adds the details' scroll hint.
fn help(app: &App, inner: u16, scroll: bool) -> Vec<Hint> {
    if app.config_screen.edit.is_some() {
        return config_edit::hints(app, editor_width(app, inner));
    }
    let screen = &app.config_screen;
    let searching = !screen.search.query.trim().is_empty();
    let pane = config::pane(app);
    let mut list = vec![hints::NAVIGATE];
    if !screen.single_pane && !searching {
        list.push((key::TAB_LEFT_RIGHT, action::SWITCH_PANE));
    }
    match pane {
        Pane::Groups => list.push((key::ENTER, action::OPEN)),
        Pane::Settings => list.push((key::ENTER, action::EDIT)),
    }
    list.push(hints::SEARCH);
    if pane == Pane::Settings {
        list.push((key::CTRL_R, action::RESET));
    }
    if scroll {
        list.push((key::SHIFT_ARROWS, action::SCROLL_DETAILS));
    }
    list.push(
        match screen.single_pane && pane == Pane::Settings && !searching {
            true => hints::BACK,
            false => hints::CLOSE,
        },
    );
    search_field::hints(screen.search.focused, searching, &list)
}

/// A failure or refusal in place of the key hints, in the inline notice's color.
fn draw_status(f: &mut Frame, area: Rect, status: &mut Notice) {
    status.mark_shown();
    let style = super::notice::style(status.severity).bg(theme::background());
    let message = crate::utils::text::ellipsize(&status.text, usize::from(area.width));
    f.buffer_mut().set_string(area.x, area.y, message, style);
}

/// The search row: a dim `/` and the shared search field.
fn draw_search(app: &mut App, f: &mut Frame, area: Rect) {
    let input = super::search_field::draw_row(
        f,
        area,
        &app.config_screen.search,
        "Search settings",
        app.view.cursor_on,
        theme::background(),
    );
    app.config_screen.search.area = input;
    if app.config_screen.edit.is_none() {
        register_region(app, input, MouseTarget::Config);
    }
}
