//! The preview's own view of the conversation it shows: scrolled from its end, its folds, and where it was painted.

use std::collections::HashSet;

use ratatui::layout::Rect;

use crate::app::App;
use crate::selection::{Folds, Region, RowChrome, RowSpan};
use crate::transcript::Transcript;

/// Rows Shift+↑↓ and one wheel notch scroll the preview.
pub const STEP: u16 = 3;

#[derive(Default)]
pub struct View {
    /// The session this view is of: another one starts from its end, all folded.
    pub id: Option<String>,
    /// Rows scrolled up from the conversation's end; `0` shows the end.
    pub scroll: u16,
    /// Folded-open entries and groups, apart from the conversation's own.
    pub expanded: HashSet<String>,
    /// Whether every tool call shows (Ctrl+O), as in the conversation.
    pub tools_open: bool,
    /// The conversation's painted area last frame, for the wheel and clicks.
    pub area: Rect,
    /// `(top, bottom, header, id)` screen rows of each painted entry last frame.
    pub entries: Vec<(u16, u16, Option<u16>, String)>,
    /// The outlines of folded-open groups painted last frame.
    pub outlines: Vec<crate::ui::transcript::Outline>,
    /// The conversation's height last frame.
    pub total: u16,
    /// A click folded an entry since: the next frame keeps it under the pointer.
    pub pin: bool,
    /// What a drag over the conversation selects and copies, painted last frame:
    /// its region, then the transcript's chrome, `/raw` rows, wrap hangs and
    /// folds, the spacing rows between blocks, and the cells no copy takes
    /// (the pinned prompt).
    pub selection: Region,
    pub row_chrome: Vec<RowChrome>,
    pub raws: Vec<(u16, u16)>,
    pub hangs: Vec<RowSpan>,
    pub folds: Folds,
    pub margins: Vec<u16>,
    pub gaps: Vec<RowSpan>,
    /// The markdown links painted in the conversation last frame.
    pub links: Vec<crate::ui::markdown::Link>,
}

/// The link painted under `at` in the conversation, if any.
pub fn link_at(app: &App, at: (u16, u16)) -> Option<&crate::ui::markdown::Link> {
    let view = &app.sessions_page.preview.view;
    view.links.iter().find(|link| link.contains(at))
}

/// The conversation the preview shows: the open session's own, or a loaded one.
pub fn shown(app: &App) -> Option<&Transcript> {
    let id = super::selected(app)?.id.as_str();
    if app.session.session_id.as_deref() == Some(id) {
        return Some(&app.view.transcript);
    }
    let sessions = &app.sessions_page.preview.sessions;
    let cached = sessions.iter().find(|cached| cached.id == id)?;
    cached.transcript.as_ref()
}

/// Whether `at` is on the painted conversation.
pub fn contains(app: &App, at: (u16, u16)) -> bool {
    app.sessions_page.preview.view.area.contains(at.into())
}

/// Scroll the conversation up (toward its start) or down; drawing clamps it.
pub fn scroll(app: &mut App, up: bool, rows: u16) {
    let view = &mut app.sessions_page.preview.view;
    view.scroll = match up {
        true => view.scroll.saturating_add(rows),
        false => view.scroll.saturating_sub(rows),
    };
}

/// Show the conversation `rows` up from its end, as its scrollbar sets it.
pub fn scroll_to(app: &mut App, rows: u16) {
    app.sessions_page.preview.view.scroll = rows;
}

/// Open the link painted at `at`: an inline image and a paste come from the previewed
/// session's own conversation, not the attached one's.
pub fn open_link(app: &mut App, link: &crate::ui::markdown::Link) {
    let target = link.target().to_owned();
    match link.kind() {
        crate::ui::markdown::LinkKind::InlineImage => {
            with_shown(app, |transcript, _, _| {
                crate::inline_images::open_from(transcript, &target);
                false
            });
        }
        // The side chat belongs to the live session, not to a preview.
        crate::ui::markdown::LinkKind::SideChat | crate::ui::markdown::LinkKind::SideInput => {}
        crate::ui::markdown::LinkKind::Paste if app.selection.had_selection_at_press => {}
        crate::ui::markdown::LinkKind::Paste => {
            with_shown(app, |transcript, view, _| {
                let toggled = transcript
                    .toggle_fold(&mut view.expanded, &target)
                    .is_some();
                view.pin |= toggled;
                toggled
            });
        }
        _ => crate::mouse::open_link(app, link),
    }
}

/// Fold open or shut the group whose outline is at `at`, else the entry painted on its row; whether one was there.
pub fn toggle_at(app: &mut App, at: (u16, u16)) -> bool {
    let (view, row) = (&app.sessions_page.preview.view, at.1);
    let Some((header, id)) =
        crate::ui::transcript::fold_target_at(&view.outlines, &view.entries, at)
            .map(|target| (target.header, target.key.to_owned()))
    else {
        return false;
    };
    // With a selection showing, a click clears it: only the header row folds,
    // as in the conversation.
    if app.selection.had_selection_at_press && header != Some(row) {
        return false;
    }
    with_shown(app, |transcript, view, _| {
        let toggled = transcript.toggle_fold(&mut view.expanded, &id).is_some();
        view.pin |= toggled;
        toggled
    })
}

/// Ctrl+O: every tool call of the shown conversation opens, or all fold back.
pub fn toggle_tools(app: &mut App) {
    with_shown(app, |transcript, view, details| {
        view.tools_open = !view.tools_open;
        // A paste shown in full is the user's choice, which neither direction overrides, as in the conversation.
        view.expanded
            .retain(|id| crate::transcript::is_paste_key(id));
        if view.tools_open {
            view.expanded.extend(transcript.expandable_ids());
            if details {
                view.expanded.extend(transcript.details_keys());
            }
        }
        true
    });
}

/// Run `change` on the highlighted session's conversation and the preview's
/// view; when it changed the folds, the conversation's layouts are redone.
fn with_shown(app: &mut App, change: impl FnOnce(&Transcript, &mut View, bool) -> bool) -> bool {
    let Some(id) = super::selected(app).map(|session| session.id.clone()) else {
        return false;
    };
    let details = app.view.collapse_turn_details;
    let preview = &mut app.sessions_page.preview;
    if app.session.session_id.as_deref() == Some(id.as_str()) {
        let changed = change(&app.view.transcript, &mut preview.view, details);
        if changed {
            preview.current.invalidate_layout();
        }
        return changed;
    }
    let Some(cached) = preview.sessions.iter_mut().find(|cached| cached.id == id) else {
        return false;
    };
    let Some(transcript) = cached.transcript.as_ref() else {
        return false;
    };
    let changed = change(transcript, &mut preview.view, details);
    if changed {
        cached.cache.invalidate_layout();
    }
    changed
}
