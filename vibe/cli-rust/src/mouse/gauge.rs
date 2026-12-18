//! The footer gauges as click targets: each toggles the app it opens.

use std::sync::Arc;

use crate::app::App;
use crate::server::Client;

/// A footer gauge whose click toggles the app it opens.
#[derive(Clone, Copy)]
pub(super) enum Gauge {
    Context,
    Usage,
}

impl Gauge {
    pub(super) const ALL: [Gauge; 2] = [Gauge::Context, Gauge::Usage];

    pub(super) fn at(self, app: &App, at: (u16, u16)) -> bool {
        match self {
            Gauge::Context => crate::ui::bottom_bar::tokens_at(app, at),
            Gauge::Usage => crate::ui::bottom_bar::usage_at(app, at),
        }
    }

    pub(super) fn toggle(self, app: &mut App, client: &Arc<Client>) {
        match self {
            Gauge::Context if app.context_app.open => crate::context_app::close(app),
            Gauge::Context => {
                crate::context_app::open(app, client);
                crate::telemetry::slash_command_clicked(app, "/context", "footer");
            }
            Gauge::Usage if app.usage_app.open => crate::usage_app::close(app),
            Gauge::Usage => {
                crate::usage_app::open(app, client);
                crate::telemetry::slash_command_clicked(app, "/usage", "footer");
            }
        }
    }
}
