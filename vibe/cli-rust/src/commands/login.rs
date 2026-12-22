//! `/login`: start in-app Mistral OIDC sign-in (browser or device code).

use std::sync::Arc;

use crate::app::App;
use crate::server::Client;

pub(super) fn run(app: &mut App, client: &Arc<Client>) {
    crate::oidc_recovery::start_manual_login(app, client);
}
