//! The rows above the conversation's entries: the welcome banner, the promo, the plan offer and an empty child view's placeholder.

use ratatui::text::{Line, Span};

use super::{entry, markdown, theme};
use crate::app::{App, Status};

/// The rows above the entries: the welcome banner, naming a viewed child's own model, the promo and plan offer with their links, then an empty child view's placeholder.
pub(super) fn banner(app: &App, width: u16, transcript_empty: bool) -> markdown::LinkedLines {
    let model = app.subagents.viewed_model();
    let starting = matches!(app.session.status, Status::Starting);
    let mut banner = app.view.banner.view(
        &app.session.startup_config,
        model.as_deref(),
        starting,
        width,
    );
    if let Some(promo) = &app.view.promo {
        banner.append(markdown::guttered(promo, width, theme::ORANGE));
    }
    if let Some(offer) = crate::startup::banners::switch_key_offer(app) {
        entry::startup::push_plan_offer(&mut banner, &offer, width);
    }
    // The subagent transcript placeholder (one blank row above) flows under the banner.
    if let (Some(child_id), true) = (
        app.subagents.viewed_subagent_id.as_deref(),
        transcript_empty,
    ) {
        if let Some(placeholder) = app
            .subagents
            .transcripts
            .child(child_id)
            .and_then(|child| child.placeholder_with(true))
        {
            banner.push_gap();
            banner.push(Line::from(Span::styled(placeholder, theme::muted_style())));
        }
    }
    banner
}
