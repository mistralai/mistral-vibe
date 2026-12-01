//! `/skill` mentions typed mid-prompt: where one starts, and the skills matching it.

use super::{CompletionEntry, Origin};
use crate::app::App;
use crate::input_modes::InputMode;
use crate::utils::fuzzy;

/// Start of a `/skill` token ending at the caret: the whitespace-delimited
/// word must begin with `/` past the start of the input, like the app
/// server's mention parsing. Shell mode keeps paths literal, and the command
/// word a leading `/` opens stays a slash command.
pub(super) fn mention_start(app: &App) -> Option<usize> {
    let input = &app.chat_input.input;
    let end = crate::chat_input::clamp_offset(input, app.chat_input.cursor);
    let start = input[..end]
        .char_indices()
        .rev()
        .find(|(_, character)| character.is_whitespace())
        .map_or(0, |(index, character)| index + character.len_utf8());
    let command_word = start == 0 && app.chat_input.mode == InputMode::Slash;
    let mentionable = matches!(app.chat_input.mode, InputMode::Prompt | InputMode::Slash);
    let mention = start > 0 && input[start..end].starts_with('/');
    (mentionable && !command_word && mention).then_some(start)
}

/// User-invocable skills matching the `/` query, best score first; ties keep
/// the discovery order.
pub(super) fn entries(app: &App, start: usize, end: usize) -> Vec<CompletionEntry> {
    let query = app.chat_input.input[start + 1..end].to_lowercase();
    let mut scored: Vec<(i64, CompletionEntry)> = app
        .completion
        .skills
        .iter()
        .filter_map(|skill| {
            let score = fuzzy::score(&query, &skill.name.to_lowercase())?;
            Some((
                score,
                CompletionEntry {
                    label: format!("/{}", skill.name),
                    description: skill.description.clone(),
                    origin: Some(Origin::Skill(skill.origin)),
                },
            ))
        })
        .collect();
    scored.sort_by_key(|(score, _)| std::cmp::Reverse(*score));
    scored.into_iter().map(|(_, entry)| entry).collect()
}
