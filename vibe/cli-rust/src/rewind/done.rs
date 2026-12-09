//! Apply an answered rewind or summary: rebuild the session's history and, for a rewind, put the rewound prompt back in the input.

use super::quit;
use crate::app::App;
use crate::commands::submission::new_message_id;
use crate::input_modes::ClassifiedInput;
use crate::server::PublicSessionState;
use crate::transcript::local;

pub(super) fn apply_done(
    app: &mut App,
    entry_id: &str,
    message: String,
    restore_errors: Vec<String>,
    old_session_id: String,
    inplace: bool,
    state: PublicSessionState,
) {
    // Read before the transcript is rebuilt: the rewound message's collapsed
    // pastes and attached images.
    let rewound = app.view.transcript.entry_raw(entry_id);
    let goal_start = rewound.is_some_and(crate::transcript::rewind_targets::is_goal_start);
    let display = rewound
        .and_then(|raw| raw.get("userDisplayContent"))
        .cloned();
    let images = rewound
        .map(crate::inline_images::attachments)
        .unwrap_or_default();
    quit(app);
    app.session.take_back_sent = false;
    let typed =
        std::mem::take(&mut app.session.taking_back) && !app.chat_input.full_text().is_empty();
    rebuild(app, old_session_id, inplace, false, state);
    // After the rebuild, which would otherwise drop them.
    for error in restore_errors {
        crate::notices::refused(app, &error);
    }
    if typed {
        return;
    }
    // The rewound message goes back into the composer, caret at the end, ready to be edited.
    // A skill invocation and a goal start reload in `/` mode as typed; any other message is a prompt.
    match crate::input_modes::classify(&message, &app.completion.skills) {
        ClassifiedInput::Skill { .. } => app.chat_input.load_full_text(message.clone()),
        _ if goal_start => app.chat_input.load_full_text(message.clone()),
        _ => app.chat_input.load_prompt_text(message.clone()),
    }
    crate::long_paste::restore(app, display.as_ref());
    crate::inline_images::restore_placeholders(app, &message, &images);
    let plugins = crate::plugin_mention::names(display.as_ref());
    crate::plugin_mention::restore(&mut app.chat_input, &plugins);
    app.chat_input.cursor = app.chat_input.input.len();
    crate::completion_manager::input_changed(app);
    // A trailing `@file` or `/skill` mention stays closed until the next edit, like a recall.
    if crate::completion_manager::active_is_mention(app) {
        crate::completion_manager::reset_for_recall(app);
    }
}

/// Rebuild the session's rows from the history a rewind or a summary left.
///
/// `keeps_todos` when the host kept the session's todo list, as a summary up to here does.
pub(super) fn rebuild(
    app: &mut App,
    old_session_id: String,
    inplace: bool,
    keeps_todos: bool,
    state: PublicSessionState,
) {
    // The rewound turns are gone, so no `/retry` offer survives them.
    crate::commands::retry::cancel(app);
    let new_session_id = state.session.id.clone();
    crate::background_work::adopt_session(app, &state);
    if app.session.session_log_enabled
        && state
            .history
            .as_ref()
            .is_some_and(|history| !history.is_empty())
    {
        app.session.session_persisted = true;
    }
    app.set_active_turn(None);
    // Drop the queued prompts and rebuild every row from the returned
    // history, so no client-owned entry survives the rewind.
    app.view.transcript.clear();
    crate::transcript_search::reset(app);
    app.user_hints.on_session_reset();
    // Either rewind mode, or a summary from here, leaves the harness session without its todo list.
    if !keeps_todos {
        app.todo_tracker.clear();
    }
    crate::goal::adopt(app, state.session.goal.clone(), false);
    app.queue.clear();
    app.view.expanded.clear();
    app.view.transcript.load_snapshot(&state);
    crate::worktree::adopt_state(app, &state);
    crate::subagents::refresh(app);
    app.expand_rebuilt_tools();
    if !inplace {
        local::add_rewind_fork(
            &mut app.view.transcript,
            &new_message_id(),
            &old_session_id,
            &new_session_id,
        );
    }
    app.view.to_bottom();
}
