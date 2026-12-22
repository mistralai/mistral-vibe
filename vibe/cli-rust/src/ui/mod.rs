//! UI components; each submodule owns one region of the screen.

pub mod approval;
pub mod artifacts_modal;
pub mod auth_app;
pub mod banner;
pub(crate) mod bottom_app;
pub mod bottom_bar;
pub(crate) mod bottom_bar_parts;
mod bottom_bar_targets;
pub mod braille_renderer;
pub mod branch_app;
pub(crate) mod browser_box;
pub mod chat_input;
pub mod code_preview;
pub mod completion_popup;
pub(crate) mod composer_layout;
pub mod composer_title;
pub mod config;
mod config_details;
pub mod config_edit;
mod config_groups;
mod config_options;
pub mod connector_auth;
pub mod context_app;
pub mod context_bar;
pub mod copy_light;
pub mod debug_console;
pub mod feedback_bar;
pub mod footer_fit;
pub mod footer_gauge;
pub mod goal_edit;
pub mod goal_panel;
pub mod goal_row;
pub mod highlight;
pub(crate) mod hint_line;
pub mod hooks;
pub(crate) mod interrupt_keys;
pub mod jump_to_bottom;
pub(crate) mod list_cursor;
pub(crate) mod list_hover;
pub mod list_scroll;
pub mod loading;
mod loading_area;
pub(crate) use loading_area::{draw_loading_area, loading_height};
pub mod log_level_picker;
pub mod loops;
pub mod markdown;
pub mod mcp;
pub mod mcp_oauth;
pub mod mode_picker;
pub mod model_picker;
pub mod narrator;
pub mod notice;
pub mod oidc_migration;
pub mod oidc_recovery;
pub mod org_picker;
pub mod pane_rule;
pub mod plugins;
mod popup_box;
pub mod pr_row;
pub mod provider_key;
pub mod proxy_setup;
pub mod pulse;
pub mod question_app;
mod question_layout;
pub(crate) mod question_other;
mod question_rows;
mod question_tabs;
pub mod rail;
pub mod rail_window;
pub mod recording_indicator;
pub mod release_notes;
pub mod reverse_search;
pub mod rewind;
pub mod rng;
mod runs;
pub mod scratchpad;
pub mod scrollbar;
pub(crate) mod search_field;
pub mod selection;
pub mod sessions_page;
pub mod skills_browser;
pub mod storage_panel;
mod storage_review;
pub mod storage_rows;
mod styled_text;
pub mod subagent_list;
pub mod tab_cells;
pub mod task_output;
pub mod tasks_window;
pub mod tenant_picker;
pub mod text_cell;
pub mod theme;
pub mod theme_picker;
pub mod thinking_picker;
pub mod todo;
pub mod transcript;
pub mod transcript_search;
pub mod trust_folders;
mod trust_folders_layout;
mod trust_folders_paint;
pub(crate) mod trust_folders_selection;
mod trust_folders_text;
pub mod trusted_folders;
pub mod trusted_folders_add;
pub mod usage_app;
pub mod user_hint;
pub mod visual_lines;
pub mod voice_app;
mod working_tip;

use ratatui::layout::{Constraint, Layout, Rect};
use ratatui::Frame;

use crate::app::App;
use crate::focus::Focus;

/// Lay out the screen and draw every component.
pub fn draw(app: &mut App, f: &mut Frame) {
    crate::side_question::sync_input(app);
    // A /btw box typing in holds the composer's input: the frame draws the composer's own draft.
    let typing = app.side_question.typing;
    if typing {
        crate::side_question::swap_drafts(app);
    }
    crate::usage_limit::set_vibe_plan(crate::usage_gauge::vibe_key(app));
    app.chat_input.sync_mentions();
    app.view.loading_selection_folds.rows.clear();
    code_preview::reset(app);
    let area = f.area();
    app.view.screen_selection_region = selection::frame_region(area);
    draw_active_screen(app, f, area);
    crate::selection::screen::keep_pane(app);
    app.view.screen_selection_chrome.clear();
    crate::selection::structure::collect_chrome(
        f.buffer_mut(),
        area,
        &mut app.view.screen_selection_chrome,
        |_, _| None,
    );
    // A selection over the whole frame paints last, over every surface it crosses.
    selection::overlay_region(app, f, crate::selection::RegionId::Screen);
    list_hover::paint(app, f);
    if typing {
        crate::side_question::swap_drafts(app);
    }
}

/// The width the session screen gets in a `width`-column terminal, beside
/// the docked plan panel and debug console.
pub fn session_screen_width(app: &App, width: u16) -> u16 {
    let area = ratatui::layout::Rect::new(0, 0, width, u16::MAX);
    let (main, _) = todo::split(app, area);
    debug_console::split(app, main).0.width
}

fn draw_active_screen(app: &mut App, f: &mut Frame, area: ratatui::layout::Rect) {
    // Only a bottom app drawn this frame publishes a box a press can select in.
    app.view.bottom_app_selection_region = crate::selection::Region::default();
    // The trust gate runs before the session, so it owns the whole screen.
    if app.focus() == Focus::Trust {
        trust_folders::draw(app, f, area);
        return;
    }
    // Docked, not an overlay: reserving the columns first lets bottom-apps reflow into the rest.
    let (main, sidebar) = todo::split(app, area);
    app.todo_sidebar.visible = sidebar.is_some();
    let (main, console) = debug_console::split(app, main);
    app.debug_console.visible = console.is_some();
    draw_session_screen(app, f, main);
    if let Some(sidebar) = sidebar {
        f.buffer_mut().set_style(sidebar, theme::screen_style());
        todo::draw_sidebar(app, f, sidebar);
    }
    if let Some(panel) = console {
        debug_console::draw(app, f, panel);
    }
}

fn draw_session_screen(app: &mut App, f: &mut Frame, area: ratatui::layout::Rect) {
    // Bottom apps replace the input box; `/config` and `/release-notes` overlay the base.
    match app.focus() {
        Focus::Approval => approval::draw(app, f, area),
        Focus::Question => question_app::draw(app, f, area),
        Focus::VoiceApp => voice_app::draw(app, f, area),
        Focus::BranchApp => branch_app::draw(app, f, area),
        Focus::ProxySetup => proxy_setup::draw(app, f, area),
        Focus::SessionsPage => sessions_page::draw(app, f, area),
        Focus::Storage => storage_panel::draw(app, f, area),
        Focus::Mcp => mcp::draw(app, f, area),
        Focus::Plugins => plugins::draw(app, f, area),
        Focus::TrustedFolders => trusted_folders::draw(app, f, area),
        Focus::Hooks => hooks::draw(app, f, area),
        Focus::Skills => skills_browser::draw(app, f, area),
        Focus::ContextApp => context_app::draw(app, f, area),
        Focus::Scratchpad => scratchpad::draw(app, f, area),
        Focus::UsageApp => usage_app::draw(app, f, area),
        Focus::McpOAuth => mcp_oauth::draw(app, f, area),
        Focus::ConnectorAuth => connector_auth::draw(app, f, area),
        Focus::OidcRecovery => oidc_recovery::draw(app, f, area),
        Focus::OidcMigration => oidc_migration::draw(app, f, area),
        Focus::Rewind => rewind::draw(app, f, area),
        Focus::ProviderKey => provider_key::draw(app, f, area),
        Focus::ThemePicker => theme_picker::draw(app, f, area),
        Focus::ModelPicker => model_picker::draw(app, f, area),
        Focus::OrgPicker => org_picker::draw(app, f, area),
        Focus::LogLevelPicker => log_level_picker::draw(app, f, area),
        Focus::ThinkingPicker => thinking_picker::draw(app, f, area),
        Focus::ModePicker => mode_picker::draw(app, f, area),
        // The rail's letters over the loop list keep the list drawn, like the other rail windows.
        Focus::Loops | Focus::Rail if app.loops.open => loops::draw(app, f, area),
        // Navigation mode entered from an approval or question keeps its box drawn until a window opens.
        Focus::Rail if app.approval.open && !crate::rail::window_open(app) => {
            approval::draw(app, f, area)
        }
        Focus::Rail if app.question_app.open && !crate::rail::window_open(app) => {
            question_app::draw(app, f, area)
        }
        Focus::Goal => goal_panel::draw(app, f, area),
        Focus::Config => {
            draw_base(app, f, area);
            config::draw(app, f, area);
        }
        Focus::ReleaseNotes => {
            draw_base(app, f, area);
            release_notes::draw(app, f, area);
        }
        // The composer, the rail and the windows it opens in the composer's place.
        _ => draw_base(app, f, area),
    }
}

/// Input-box height: rendered chat rows, capped near 50vh.
pub fn input_box_height(app: &App, area_width: u16, area_height: u16) -> u16 {
    let (i, cap) = (&app.chat_input, (area_height / 2).max(1));
    let n = composer_layout::capped_height(&i.input, i.mode.marker(), area_width, cap);
    n.clamp(1, cap) + 2
}

/// Transcript rows an expanded rail window leaves above the loading row.
pub(crate) const MIN_TRANSCRIPT_ROWS: u16 = 2;

/// Render the main chat UI (chat, loading, popup, todo, input, footer).
fn draw_base(app: &mut App, f: &mut Frame, area: ratatui::layout::Rect) {
    // The input box is back: the last bottom app's box selection goes with it.
    if app.view.bottom_app.take().is_some() {
        crate::selection::clear_region(app, crate::selection::RegionId::BottomApp);
    }
    // Paint the theme background on every cell first, since widgets set only fg.
    f.buffer_mut().set_style(area, theme::screen_style());

    // `#loading-area`: a blank row over 1 row by default, expanding for wrapping or a failure block.
    let loading_height = loading_height(app, area.width);
    // The shared slash-command/file popup sits above the input box.
    completion_popup::reconcile_scroll(app, area.width);
    let popup_height = completion_popup::popup_height(app, area.width);
    // A rail item's window takes the input box's place; the box is also hidden while a child is viewed.
    let box_height = input_box_height(app, area.width, area.height);
    let room = bottom_app::room(app, area).saturating_sub(popup_height);
    let window_height = rail_window::slot_height(app, area, box_height, room);
    let hide_input = app.subagents.viewed_subagent_id.is_some() || window_height > 0;
    let input_height = if hide_input { 0 } else { box_height };
    let chunks = Layout::vertical([
        Constraint::Min(1),                                          // #chat — height: 1fr
        Constraint::Length(loading_height),                          // #loading-area — height: auto
        Constraint::Length(popup_height), // #completion-popup — height: auto, max 12
        Constraint::Length(goal_row::height(app)), // the goal's resume choice
        Constraint::Length(input_height), // #input-box (grows with rendered rows)
        Constraint::Length(window_height), // the rail item's window, in the box's place
        Constraint::Length(reverse_search::height(app, area.width)), // #bottom-bar — height: auto
    ])
    .split(area);

    app.view.input_area = chunks[4];
    // A child view swaps the rendered transcript in the same scroll region.
    let viewed_child = app.subagents.viewed_subagent_id.clone();
    let mut swapped = false;
    if let Some(child_id) = &viewed_child {
        if let Some(child) = app.subagents.transcripts.child_mut(child_id) {
            child.swap_with(&mut app.view);
            swapped = true;
        }
    }
    let (tail, tip_lines) = working_tip::layout(app, chunks[0], area.height);
    let end = transcript::draw(app, f, chunks[0], tail);
    let tip_area = working_tip::draw(app, f, chunks[0], end, tip_lines);
    // The tip copies with the loading row: the transcript's selection, set by its draw, stops above it.
    if !tip_area.is_empty() {
        let selection = &mut app.view.selection_region.area;
        selection.height = selection
            .height
            .min(tip_area.y.saturating_sub(selection.y + 1));
    }
    crate::session_nav::settled(app);
    if swapped {
        let child_id = viewed_child.clone().unwrap_or_default();
        if let Some(child) = app.subagents.transcripts.child_mut(&child_id) {
            child.swap_with(&mut app.view);
        }
        // The placeholder sits on the gap row above the first rendered row; with none, transcript::draw owns it.
        if let Some(placeholder) = app
            .subagents
            .transcripts
            .child(&child_id)
            .and_then(|c| c.placeholder())
        {
            if let Some(top) = app.view.entry_hitmap.first().map(|(top, _, _, _)| *top) {
                if top > chunks[0].y {
                    let row = Rect::new(
                        chunks[0].x + 1,
                        top - 1,
                        chunks[0].width.saturating_sub(1),
                        1,
                    );
                    f.render_widget(
                        ratatui::widgets::Paragraph::new(placeholder).style(theme::muted_style()),
                        row,
                    );
                }
            }
        }
    }
    if popup_height > 0 {
        crate::mouse::register_region(app, chunks[2], crate::mouse::MouseTarget::Completion);
        completion_popup::draw(app, f, chunks[2]);
    }
    goal_row::draw(app, f, chunks[3]);
    if input_height > 0 {
        crate::mouse::register_region(app, chunks[4], crate::mouse::MouseTarget::Composer);
        app.view.cursor_position = chat_input::draw(app, f, chunks[4]);
    }
    rail_window::draw(app, f, chunks[5]);
    bottom_bar::draw(app, f, chunks[6]);
    selection::overlay(app, f);
    code_preview::draw(app, f, chunks[0]);
    draw_loading_area(app, f, chunks[1]);
    selection::loading_region(app, f, chunks[1], tip_area);
}
