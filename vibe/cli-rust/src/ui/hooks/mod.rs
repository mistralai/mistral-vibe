//! `/hooks` bottom app: title, search, the highlighted hook's details in a fixed-height pane, then the files and their hooks, the form, or the deletion's confirmation.

mod form;
mod list;

use ratatui::layout::Rect;
use ratatui::Frame;

use super::browser_box::{self, draw_frame};
use super::visual_lines::VisualLine;
use super::{hint_line, theme};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::hooks::rows;
use crate::mouse::MouseTarget;
use crate::utils::text::ellipsize;

/// Borders, the title and its blank row, the blank row above the footer, and the footer.
const FORM_CHROME: u16 = 6;

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let kind = super::bottom_app::Kind::Hooks;
    let error = u16::from(app.hooks.error.is_some());
    if let Some(form) = app.hooks.form.as_ref() {
        let help = form_help(form);
        let rows = form::height(form, &app.hooks.hooks, area.width.saturating_sub(4));
        let height = rows + error + FORM_CHROME + hint_line::extra(&help, area.width);
        return super::bottom_app::draw(app, f, area, height, kind, |app, f, area| {
            draw_form(app, f, area, &help)
        });
    }
    let max_visible = area.height as usize / 2;
    let lines = browser_box::fit(area.width, max_visible, |width| match &app.hooks.confirm {
        Some(confirm) => list::lay_out_confirm(confirm, width),
        None => list::lay_out(&app.hooks, width),
    });
    let details_width = area.width.saturating_sub(browser_box::GUTTER) as usize;
    let detail_rows = match list::details_height(&app.hooks, details_width) {
        0 => 0,
        tallest => tallest.min(max_visible / 2) as u16 + 1,
    };
    let room = max_visible.saturating_sub(usize::from(detail_rows)).max(3);
    let visible = lines.len().min(room) as u16;
    let help = help(app);
    let height = visible + detail_rows + error + browser_box::chrome(true, area.width, &help);
    super::bottom_app::draw(app, f, area, height, kind, |app, f, area| {
        draw_list(app, f, area, &lines, detail_rows, &help)
    });
}

fn help(app: &App) -> Vec<Hint> {
    match app.hooks.confirm {
        Some(_) => vec![
            (key::LEFT_RIGHT, action::SELECT),
            (key::ENTER, action::CONFIRM),
            hints::CANCEL,
        ],
        None => rows::help(&app.hooks),
    }
}

fn form_help(form: &crate::hooks::Form) -> Vec<Hint> {
    let enter = match form.editing {
        Some(_) => action::SAVE,
        None => action::CREATE,
    };
    let mut list = vec![(key::ARROWS_TAB, action::NAVIGATE)];
    if form.focused_field().is_choice() {
        list.push((key::LEFT_RIGHT, action::CHANGE));
    }
    if form.focused_field().is_multi_line() {
        list.push((key::CTRL_J, action::NEWLINE));
    }
    list.extend([(key::ENTER, enter), hints::BACK]);
    list
}

fn draw_list(
    app: &mut App,
    f: &mut Frame,
    area: Rect,
    lines: &[VisualLine],
    detail_rows: u16,
    help: &[Hint],
) {
    let chrome = browser_box::chrome(true, area.width, help);
    if area.height < chrome {
        return;
    }
    draw_frame(f, area, &rows::title(&app.hooks));
    let target = MouseTarget::Hooks;
    super::search_field::draw_under_title(
        app,
        f,
        area,
        |app| &mut app.hooks.filter,
        "Search hooks",
        target,
    );
    let error = u16::from(app.hooks.error.is_some());
    let body = area.height.saturating_sub(chrome + error);
    let detail_rows = detail_rows.min(body.saturating_sub(3));
    if detail_rows > 0 {
        let pane = browser_box::pane(area, true, 0, detail_rows - 1);
        let rows = pane.height.into();
        let details = browser_box::fit(area.width, rows, |width| {
            list::lay_out_details(&app.hooks, width)
        });
        let offset = details_offset(app, details.len(), pane.height);
        crate::mouse::register_region(app, pane, MouseTarget::HooksDetails);
        browser_box::draw_lines(
            app,
            f,
            area,
            pane,
            &details,
            offset,
            MouseTarget::HooksDetails,
        );
        let rule = browser_box::pane(area, true, detail_rows - 1, 1);
        let style = theme::on_bg::border();
        let width = usize::from(rule.width.saturating_sub(4));
        f.buffer_mut()
            .set_string(rule.x + 2, rule.y, "─".repeat(width), style);
    }
    let list_height = body.saturating_sub(detail_rows);
    let list_area = browser_box::pane(area, true, detail_rows, list_height);
    app.hooks.list_area = list_area;
    browser_box::draw_list(app, f, area, list_area, lines, target);
    draw_error(app, f, area, help);
    browser_box::draw_help(f, area, help);
}

/// The details pane's scroll over `lines` in `height` rows; a newly highlighted hook starts at the top.
fn details_offset(app: &mut App, lines: usize, height: u16) -> usize {
    let shown = rows::highlighted(&app.hooks)
        .map(|(file, hook)| format!("{}\n{}", file.path, hook.name))
        .unwrap_or_default();
    app.hooks.details.show(&shown, lines, usize::from(height)).0
}

fn draw_form(app: &mut App, f: &mut Frame, area: Rect, help: &[Hint]) {
    if area.height < FORM_CHROME {
        return;
    }
    let title = match app
        .hooks
        .form
        .as_ref()
        .and_then(|form| form.editing.as_deref())
    {
        Some(name) => format!("Edit hook {name}"),
        None => "New hook".to_owned(),
    };
    draw_frame(f, area, &title);
    let width = area.width.saturating_sub(4);
    let hooks = &app.hooks.hooks;
    let rows = app
        .hooks
        .form
        .as_ref()
        .map_or(0, |form| form::height(form, hooks, width));
    let body = Rect::new(area.x + 2, area.y + 3, width, rows);
    form::draw(app, f, body);
    draw_error(app, f, area, help);
    browser_box::draw_help(f, area, help);
}

/// The last request's failure, on the row above the footer's blank.
fn draw_error(app: &App, f: &mut Frame, area: Rect, help: &[Hint]) {
    let Some(error) = &app.hooks.error else {
        return;
    };
    let footer = hint_line::height(help, area.width.saturating_sub(4));
    let y = area.bottom().saturating_sub(3 + footer);
    let style = theme::on_bg::plain().fg(theme::text_error());
    let width = usize::from(area.width.saturating_sub(4));
    f.buffer_mut()
        .set_string(area.x + 2, y, ellipsize(error, width), style);
}
