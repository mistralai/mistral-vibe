//! Queue edit replacement.

use std::sync::Arc;

use crate::app::App;
use crate::server::Client;
use crate::transcript::local;

use super::edit_hold::{self, SaveAction};
use super::replacement::{replace_group, replace_group_with_edit};
use super::requests::enqueue_prompt;
use super::Prompt;

/// Save the edited prompt, then leave queue mode so the normal
/// bindings (Enter steers, Esc interrupts) resume. The saved edit is no longer
/// in the composer, so `exit` must restore the draft, not clear the input.
pub fn save_edit(app: &mut App, client: &Arc<Client>, prompt: Prompt) {
    replace_selected(app, client, prompt);
    app.queue.editing = false;
    super::selection::exit(app);
    crate::completion_manager::input_changed(app);
}

/// Replace the selected prompt's text and plugins; it keeps its images.
pub fn replace_selected(app: &mut App, client: &Arc<Client>, prompt: impl Into<Prompt>) {
    let Prompt { text, plugins, .. } = prompt.into();
    let Some(index) = app.queue.selected_position() else {
        enqueue_prompt(app, client, Prompt::marked(text, plugins));
        return;
    };
    let message_id = app.queue.items[index].message_id.clone();
    let server_message_id = app.queue.items[index].server_message_id.clone();
    let waiting_for_id = app.queue.items[index].queue_item_id.is_none();
    app.queue.items[index].ever_sent |= app.queue.items[index].sent;
    app.queue.items[index].prompt.text = text.clone();
    app.queue.items[index].prompt.plugins = plugins;
    app.queue.items[index].sent = false;
    app.queue.revise_group(&server_message_id);
    if waiting_for_id {
        if !app.queue.items[index].ever_sent {
            local::set_text(&mut app.view.transcript, &message_id, &text);
        }
        return;
    }
    match edit_hold::take_for_save(app, &server_message_id) {
        SaveAction::WaitForStart => {}
        SaveAction::SaveWithEdit(hold) => {
            replace_group_with_edit(app, client, &server_message_id, Some(hold));
        }
        SaveAction::ReplaceWithoutEdit => {
            replace_group(app, client, &server_message_id);
        }
    }
}
