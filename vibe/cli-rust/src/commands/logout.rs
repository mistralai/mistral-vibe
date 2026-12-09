//! `/logout`: clear persisted credentials via `setup/logout`.

use std::sync::Arc;

use serde_json::json;

use super::event::CommandEvent;
use crate::app::App;
use crate::logout_command::{
    cli_message, error_message, tui_message, LogoutResponse, LOGOUT_TIMEOUT,
};
use crate::server::deadline::within;
use crate::server::{method, Client};

pub(super) fn run(app: &mut App, client: &Arc<Client>) {
    let Some(tx) = app.command_tx.clone() else {
        return;
    };
    app.begin_command_loading(crate::ui::loading::COMMAND_LOADING_STATUS);
    let client = client.clone();
    crate::work::spawn(async move {
        let event = match within(
            method::SETUP_LOGOUT,
            LOGOUT_TIMEOUT,
            client.request_err(method::SETUP_LOGOUT, json!({})),
        )
        .await
        {
            Ok(Ok(value)) => match serde_json::from_value::<LogoutResponse>(value) {
                Ok(response) if response.signed_out => {
                    CommandEvent::LoggedOut(cli_message(&response))
                }
                Ok(response) => CommandEvent::Status(tui_message(&response)),
                Err(_) => CommandEvent::Error("Failed to sign out: invalid response".to_owned()),
            },
            Ok(Err(error)) => CommandEvent::Error(error_message(&error)),
            Err(error) => CommandEvent::Error(format!("Failed to sign out: {error}")),
        };
        let _ = tx.try_send(event);
    });
}
