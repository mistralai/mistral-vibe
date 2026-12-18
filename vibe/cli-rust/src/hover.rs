//! The click target under the mouse: it takes the hover background and the hand pointer.

use ratatui::layout::Rect;

use crate::app::App;
use crate::mouse::{self, MouseTarget};
use crate::option_list::OptionView;

mod fields;

/// How a hovered click target shows it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Look {
    /// The faint hover background.
    Tint,
    /// The hover background with bold text.
    Button,
    /// The markdown link hover style.
    Link,
    /// The hand alone, nothing painted here: a highlighted row keeps its bar, a surface paints its own hover, or the target is conversation content.
    Own,
    /// A text input a click places the caret in: the I-beam, no hover.
    Caret,
    /// A `/btw` thread's rail, which folds the thread: drawn heavy and bold.
    Rail,
}

/// A hovered click target: how it looks and the rows it tints.
#[derive(Debug, PartialEq, Eq)]
pub struct Hover {
    pub look: Look,
    pub rows: Vec<Rect>,
}

fn hover(look: Look, rows: Vec<Rect>) -> Option<Hover> {
    Some(Hover { look, rows })
}

/// A target over `rows` that takes the hand alone.
fn hand(rows: Vec<Rect>) -> Hover {
    Hover {
        look: Look::Own,
        rows,
    }
}

/// The cells a link's label covers.
fn link_rows(link: &crate::ui::markdown::Link) -> Vec<Rect> {
    (link.rows().iter())
        .map(|&(y, x, width)| Rect::new(x, y, width, 1))
        .collect()
}

/// What a click at `at` would act on, if anything; a target under a selection takes none.
pub fn at(app: &mut App, at: (u16, u16)) -> Option<Hover> {
    target(app, at).filter(|hover| !selected(app, hover, at))
}

/// Whether a click at `at` acts on something, selection or not.
pub fn clickable(app: &mut App, at: (u16, u16)) -> bool {
    target(app, at).is_some()
}

/// Whether a selection covers the click target at `at`, so a press there only clears it.
pub fn inert_at(app: &mut App, at: (u16, u16)) -> bool {
    target(app, at).is_some_and(|hover| selected(app, &hover, at))
}

/// Whether a painted selection touches any cell of `hover`'s rows (anywhere on the target, not only under the pointer) or the pointer cell; a text input keeps its caret click.
fn selected(app: &App, hover: &Hover, at: (u16, u16)) -> bool {
    let cell = Rect::new(at.0, at.1, 1, 1);
    hover.look != Look::Caret
        && app.view.selection_spans.iter().any(|&(y, x0, x1)| {
            let span = Rect::new(x0, y, x1.saturating_sub(x0) + 1, 1);
            hover
                .rows
                .iter()
                .chain([&cell])
                .any(|row| row.intersects(span))
        })
}

fn target(app: &mut App, at: (u16, u16)) -> Option<Hover> {
    if mouse::scrollbar_at(app, at) {
        return None;
    }
    let (target, area) = mouse::region_at(app, at)?;
    if let Some(field) = fields::at(app, target, area, at) {
        return Some(field);
    }
    match target {
        MouseTarget::Question => {
            let state = &app.question_app;
            if let Some(tab) = tab(&state.tab_areas, state.current_question_idx, at) {
                return tab;
            }
        }
        MouseTarget::Skills => {
            let state = &app.skills_browser;
            if let Some(tab) = tab(&state.tab_areas, state.tab, at) {
                return tab;
            }
        }
        MouseTarget::LogLevelPicker => {
            let badges = &app.log_level_picker.badges;
            if let Some((badge, _)) = badges.iter().find(|(badge, _)| badge.contains(at.into())) {
                return hover(Look::Button, vec![*badge]);
            }
        }
        MouseTarget::JumpToBottom => return hover(Look::Button, vec![area]),
        MouseTarget::StickyPrompt => return sticky(app, area, at),
        MouseTarget::Transcript | MouseTarget::OnboardingLinks => return transcript(app, area, at),
        MouseTarget::SessionsPage | MouseTarget::SessionsPreview
            if app.sessions_page.rename.is_some() =>
        {
            return fields::rename(app, at);
        }
        MouseTarget::SessionsPage | MouseTarget::SessionsPreview
            if crate::sessions_page::preview_view::contains(app, at) =>
        {
            return preview(app, at);
        }
        MouseTarget::Composer => return composer(app, at),
        MouseTarget::Rail => return rail(app, at),
        MouseTarget::BottomBar => return bottom_bar(app, at),
        MouseTarget::ReleaseNotes => return release_notes(app, at),
        MouseTarget::DebugConsole => return debug_console(app, at),
        // The wizard's state lives outside `App`: it publishes its click targets and paints their hover.
        MouseTarget::OnboardingThemeList
        | MouseTarget::OnboardingTenantList
        | MouseTarget::OnboardingInputs => {
            let clicks = &app.view.wizard_clicks;
            if let Some(click) = clicks.iter().find(|rect| rect.contains(at.into())) {
                return Some(hand(vec![*click]));
            }
            // Any other input card is filled or focused: a click places its caret.
            return (target == MouseTarget::OnboardingInputs).then(|| Hover {
                look: Look::Caret,
                rows: Vec::new(),
            });
        }
        _ => {}
    }
    option(app, target, at)
}

/// The tab under `at`; the open one takes no click.
fn tab<T: PartialEq + Copy>(tabs: &[(T, Rect)], open: T, at: (u16, u16)) -> Option<Option<Hover>> {
    let (tab, area) = tabs.iter().find(|(_, area)| area.contains(at.into()))?;
    Some((*tab != open).then(|| Hover {
        look: Look::Tint,
        rows: vec![*area],
    }))
}

/// The option row under `at`; the highlighted one keeps its bar, and the subagent list moves its bar to the hovered row.
fn option(app: &mut App, target: MouseTarget, at: (u16, u16)) -> Option<Hover> {
    let list: &dyn OptionView = match target {
        MouseTarget::Approval => &app.approval.list,
        MouseTarget::McpOAuth => &app.mcp_oauth.list,
        MouseTarget::ConnectorAuth => &app.connector_auth.list,
        MouseTarget::OidcRecovery => &app.oidc_recovery.list,
        MouseTarget::OidcMigration => app.oidc_migration.list_at(at),
        MouseTarget::OrgPicker => app.org_picker.list_at(at),
        _ => mouse::option_list(app, target)?,
    };
    let option = list.index_at(at)?;
    // The chosen save target is a radio dot, not a bar, so it takes the tint like the others.
    let bar = option == list.selected() && target != MouseTarget::ConfigTargets;
    let own = bar || target == MouseTarget::SubagentList;
    let look = if own { Look::Own } else { Look::Tint };
    hover(look, list.rows_of(option))
}

/// The pinned prompt scrolls to its prompt, and its steer row to the steer; its last row, the separator, takes no click.
fn sticky(app: &App, area: Rect, at: (u16, u16)) -> Option<Hover> {
    use crate::ui::transcript::sticky::on_separator;
    if on_separator(area, at) {
        return None;
    }
    let steer = app.view.sticky_steer.map(|(_, row)| row);
    let on_steer = steer == Some(at.1);
    let rows = (area.y..area.bottom())
        .filter(|&y| !on_separator(area, (at.0, y)) && (steer == Some(y)) == on_steer)
        .map(|y| Rect {
            y,
            height: 1,
            ..area
        });
    hover(Look::Tint, rows.collect())
}

/// A link paints its own hover; a foldable entry takes the hand alone.
fn transcript(app: &App, area: Rect, at: (u16, u16)) -> Option<Hover> {
    if let Some(link) = app.view.link_hitmap.iter().find(|link| link.contains(at)) {
        return Some(hand(link_rows(link)));
    }
    if let Some(rail) = side_rail(&app.view.outline_hitmap, at) {
        return Some(rail);
    }
    // The banner cat replays its animation on a click, a hidden easter egg: no hover hints it.
    if (app.view.banner_cat_area).is_some_and(|cat| cat.contains(at.into())) {
        return None;
    }
    if !app.view.selection_region.contains(at) {
        return None;
    }
    // The child view swaps its transcript in only at render time; the hit test follows the viewed child.
    let (transcript, _) = crate::subagents::active_transcript(app);
    folds(
        &app.view.outline_hitmap,
        &app.view.entry_hitmap,
        transcript,
        area,
        at,
    )
}

/// A `/btw` thread's rail: every row of it, on every entry of the thread.
fn side_rail(outlines: &[crate::ui::transcript::Outline], at: (u16, u16)) -> Option<Hover> {
    let key = &outlines.iter().find(|outline| outline.contains(at))?.key;
    crate::side_question::row_thread(key)?;
    let rows = outlines
        .iter()
        .filter(|outline| outline.key == *key)
        .flat_map(|outline| {
            let x = outline.columns.start;
            outline.rows.clone().map(move |y| Rect::new(x, y, 1, 1))
        });
    hover(Look::Rail, rows.collect())
}

/// The sessions preview: a link, or a foldable entry.
fn preview(app: &App, at: (u16, u16)) -> Option<Hover> {
    use crate::sessions_page::preview_view;
    if let Some(link) = preview_view::link_at(app, at) {
        return Some(hand(link_rows(link)));
    }
    let view = &app.sessions_page.preview.view;
    folds(
        &view.outlines,
        &view.entries,
        preview_view::shown(app)?,
        // The page's mouse region also spans the session list: a fold's rows stop at the preview.
        view.area,
        at,
    )
}

/// A foldable entry of the conversation (a tool call, thinking, a `Worked for` group) takes the hand but no tint, so the text being read stays calm.
/// Its rows are those a click folds it from: an open group's outline, or the entry's rows across `area`.
fn folds(
    outlines: &[crate::ui::transcript::Outline],
    entries: &[(u16, u16, Option<u16>, String)],
    transcript: &crate::transcript::Transcript,
    area: Rect,
    at: (u16, u16),
) -> Option<Hover> {
    let target = crate::ui::transcript::fold_target_at(outlines, entries, at)?;
    if !transcript.is_expandable(target.key) {
        return None;
    }
    let rows = match outlines.iter().find(|outline| outline.contains(at)) {
        Some(outline) => Rect {
            x: outline.columns.start,
            y: outline.rows.start,
            width: outline.columns.len() as u16,
            height: outline.rows.len() as u16,
        },
        None => {
            let (top, bottom, _, _) = entries
                .iter()
                .find(|(top, bottom, _, _)| (*top..*bottom).contains(&at.1))?;
            Rect {
                y: *top,
                height: bottom - top,
                ..area
            }
        }
    };
    Some(hand(vec![rows]))
}

/// The rail chip under `at`.
fn rail(app: &App, at: (u16, u16)) -> Option<Hover> {
    let row = app.rail.area.y;
    let (_, x, width) = (app.rail.hits.iter())
        .find(|(_, x, width)| at.1 == row && (*x..x + width).contains(&at.0))?;
    Some(hand(vec![Rect::new(*x, row, *width, 1)]))
}

/// The composer's model and mode buttons, which paint their own hover.
fn composer(app: &App, at: (u16, u16)) -> Option<Hover> {
    use crate::ui::composer_title::{mode_at, model_at};
    if model_at(app, at) {
        return Some(hand(vec![app.view.model_area]));
    }
    mode_at(app, at).then(|| hand(vec![app.view.mode_area]))
}

/// The footer's sessions and copy-path buttons, and its gauges, which paint their own hover.
fn bottom_bar(app: &App, at: (u16, u16)) -> Option<Hover> {
    use crate::rail::nav::{self, Chrome};
    use crate::ui::bottom_bar::{link_at, tokens_at, usage_at, BarLinkAction};
    if let Some(link) = link_at(app, at) {
        // Navigation focus already paints the cwd as a button; a second paint would undo it, so it only shows the hand.
        let focused = nav::focused(app) == Some(Chrome::Cwd);
        if focused && matches!(link.action, BarLinkAction::CopyPath(_)) {
            return Some(hand(vec![link.area]));
        }
        return hover(Look::Button, vec![link.area]);
    }
    if tokens_at(app, at) {
        return Some(hand(vec![app.view.footer_tokens_area]));
    }
    usage_at(app, at).then(|| hand(vec![app.view.footer_usage_area]))
}

/// The full-changelog link under the notes, and the links in them, which paint their own hover.
fn release_notes(app: &App, at: (u16, u16)) -> Option<Hover> {
    let state = &app.release_notes;
    if state.link_area.contains(at.into()) {
        return hover(Look::Link, vec![state.link_area]);
    }
    use crate::ui::markdown::LinkKind;
    let link =
        (state.links.iter()).find(|link| link.kind() == LinkKind::External && link.contains(at))?;
    Some(hand(link_rows(link)))
}

/// Every row of the log line a click copies.
fn debug_console(app: &App, at: (u16, u16)) -> Option<Hover> {
    let console = &app.debug_console;
    if !console.body_area.contains(at.into()) {
        return None;
    }
    let index = crate::debug_console::entry_at(console, at.1)?;
    let rows = (console.hitmap.iter())
        .filter(|(_, _, entry)| *entry == index)
        .map(|&(y, bottom, _)| Rect {
            y,
            height: bottom - y,
            ..console.body_area
        });
    hover(Look::Tint, rows.collect())
}
