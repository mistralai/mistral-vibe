use crate::core::config::ImageDelivery;
use crate::core::error::CoreError;
use crate::core::helpers::{
    MAX_IMAGE_BASE64_BYTES, MAX_IMAGE_SIDE_PX, NormalizedImage, normalize_image,
};
use crate::core::model_input_projection::{
    ImageOmission, embedded_image, project_model_input_messages, project_model_input_request,
};
use crate::core::older_images::OlderImages;
use crate::core::step_protocol::ModelMessageUpdate;
use crate::core::wire::content::{ContentBlock, ImageSource, ResourceContents, is_source_image};
use crate::core::wire::message::{AssistantPart, Message, StoredMessage, StoredMessageSource};

/// Where the running Turn's input landed when a compaction rebuilt the history.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum RebuiltTurnInput {
    /// Survived in the kept tail (whole or cut in place) at this index in the
    /// rebuilt messages.
    Kept(usize),
    /// Was in the kept tail, then reduced into the view or omitted for size.
    Reduced,
    /// Was in the summarized prefix (or there was no running Turn input); it
    /// may still appear among carried user messages.
    Summarized,
}

/// Gives every message except the generated system prompt a Turn group, numbered from zero.
///
/// A message joins the current group unless it starts a new one: an indexed message whose
/// index differs from the group's, or an unindexed user message when the group already has
/// one. Unindexed history, from older checkpoints or imported history, therefore forms one
/// group per user message, and unindexed messages after a Turn join that Turn.
pub(crate) fn assign_turn_indexes(messages: &mut [StoredMessage]) {
    struct Group {
        source_index: Option<u64>,
        has_user: bool,
    }
    let mut group: Option<Group> = None;
    let mut next = 0;
    for message in messages
        .iter_mut()
        .filter(|message| !message.is_generated_system())
    {
        let user = message.source == StoredMessageSource::History
            && matches!(message.message, Message::User { .. });
        let starts_group = match (&group, message.turn_index) {
            (None, _) => true,
            (Some(current), Some(index)) => current
                .source_index
                .map_or(current.has_user, |source| source != index),
            (Some(current), None) => user && current.has_user,
        };
        if starts_group {
            group = Some(Group {
                source_index: None,
                has_user: false,
            });
            next += 1;
        }
        let current = group.as_mut().expect("a group was started above");
        current.source_index = current.source_index.or(message.turn_index);
        current.has_user |= user;
        message.turn_index = Some(next - 1);
    }
}

#[derive(Clone, Copy, Debug, Default)]
enum ContextChange {
    #[default]
    Clean,
    Append,
    Replace,
}

/// Everything the model sees, plus the bookkeeping `HarnessSession` needs to
/// ship it incrementally.
#[derive(Clone, Debug)]
pub(crate) struct ModelContext {
    messages: Vec<StoredMessage>,
    /// The index of the running Turn's input message, whatever its source, or `None` when the
    /// Turn has none or none is running.
    turn_input: Option<usize>,
    /// Count of trailing messages pushed via `push_before_next_turn` that wait for the next Turn
    /// to start.
    waiting_context: usize,
    revision: u64,
    replacement_revision: u64,
    change: ContextChange,
    /// Fields a newer build wrote on the context object, written back as they were (ADR 0044).
    unknown: crate::core::wire::message::UnknownFields,
}

impl PartialEq for ModelContext {
    fn eq(&self, other: &Self) -> bool {
        self.messages == other.messages
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) struct ModelContextCursor {
    len: usize,
    revision: u64,
}

impl ModelContext {
    /// Every message enters history through `new`, `push`, `extend`,
    /// `push_initial_instructions` or `replace_messages`, which normalize its images: history
    /// never holds an image over the size limits or whose header does not parse. A history
    /// restored with a larger image, kept before this rule, is replaced in the Runtime's model
    /// messages.
    pub(crate) fn new(mut messages: Vec<StoredMessage>) -> Self {
        let mut normalized = false;
        for message in &mut messages {
            normalized |= normalize_images(message);
        }
        assign_turn_indexes(&mut messages);
        Self {
            messages,
            turn_input: None,
            waiting_context: 0,
            unknown: Default::default(),
            revision: 0,
            replacement_revision: 0,
            change: if normalized {
                ContextChange::Replace
            } else {
                ContextChange::Clean
            },
        }
    }

    /// Older checkpoints carry messages without a Turn group; restoring assigns them one.
    pub(crate) fn restored(messages: Vec<StoredMessage>) -> Self {
        Self::new(messages)
    }

    /// The fields a newer build wrote on the context object, as a checkpoint keeps them.
    pub(crate) fn unknown_fields(&self) -> &crate::core::wire::message::UnknownFields {
        &self.unknown
    }

    /// Sets the fields a newer build wrote on the context object, as a checkpoint restore does.
    pub(crate) fn with_unknown_fields(
        mut self,
        unknown: crate::core::wire::message::UnknownFields,
    ) -> Self {
        self.unknown = unknown;
        self
    }

    pub(crate) fn push(&mut self, mut message: StoredMessage) {
        normalize_images(&mut message);
        self.messages.push(message);
        self.mark_appended();
    }

    pub(crate) fn extend(&mut self, messages: impl IntoIterator<Item = StoredMessage>) {
        let previous_len = self.messages.len();
        self.messages
            .extend(messages.into_iter().map(|mut message| {
                normalize_images(&mut message);
                message
            }));
        if self.messages.len() != previous_len {
            self.mark_appended();
        }
    }

    /// Adds a message to the latest Turn's group, or to Turn 0 before any Turn exists.
    pub(crate) fn push_in_current_turn(&mut self, mut message: StoredMessage) {
        message.turn_index = Some(self.current_turn_index());
        message.turn_id = self.current_turn_label();
        self.push(message);
        self.waiting_context = 0;
    }

    pub(crate) fn extend_current_turn(
        &mut self,
        messages: impl IntoIterator<Item = StoredMessage>,
    ) {
        let previous_len = self.messages.len();
        let turn_index = Some(self.current_turn_index());
        let turn_id = self.current_turn_label();
        self.extend(messages.into_iter().map(|mut message| {
            message.turn_index = turn_index;
            message.turn_id.clone_from(&turn_id);
            message
        }));
        if self.messages.len() != previous_len {
            self.waiting_context = 0;
        }
    }

    /// Replaces history with a compacted form that becomes Turn 0. A Turn in progress
    /// continues in that group, and later Turns count up from it. The group is unlabelled until
    /// [`Self::label_compacted_turn`] names its Turn.
    ///
    /// `rebuilt_turn_input` records where the running Turn's input landed in `messages`, so
    /// kept inputs (including cut or injected context inputs) keep their exact index, reduced
    /// kept inputs clear `turn_input`, and summarized inputs look for their carried copy.
    pub(crate) fn replace_with_compacted(
        &mut self,
        mut messages: Vec<StoredMessage>,
        rebuilt_turn_input: RebuiltTurnInput,
    ) {
        for message in &mut messages {
            normalize_images(message);
        }
        for message in messages
            .iter_mut()
            .filter(|message| !message.is_generated_system())
        {
            message.turn_index = Some(0);
            message.turn_id = None;
        }
        let turn_input = match rebuilt_turn_input {
            RebuiltTurnInput::Kept(index) => Some(index),
            RebuiltTurnInput::Reduced => None,
            RebuiltTurnInput::Summarized => self
                .turn_input
                .and_then(|input| self.carried_input(input, &messages)),
        };
        self.replace_recording_input(messages, turn_input, 0);
    }

    /// Labels every message with `turn_id`, the Turn running or last ended when a compaction
    /// rebuilt the history into one group.
    pub(crate) fn label_compacted_turn(&mut self, turn_id: Option<&str>) {
        for message in self
            .messages
            .iter_mut()
            .filter(|message| !message.is_generated_system())
        {
            message.turn_id = turn_id.map(str::to_owned);
        }
    }

    /// Restores the running Turn's input message from a checkpoint.
    pub(crate) fn restore_turn_input(&mut self, index: Option<usize>) -> Result<(), String> {
        let is_input = |index: usize| {
            self.messages.get(index).is_some_and(|message| {
                !message.is_generated_system() && matches!(message.message, Message::User { .. })
            })
        };
        if index.is_some_and(|index| !is_input(index)) {
            return Err("turn input index must name a user or context message".to_string());
        }
        self.turn_input = index;
        Ok(())
    }

    /// Where a checkpoint that does not record the running Turn's input finds it: the
    /// historical user message with `delivered_steering` such messages after it in the latest
    /// Turn's group, the Turn's own message, since the user's steering follows it. It cannot find
    /// an input that a context input brought, which is injected.
    pub(crate) fn legacy_turn_input(&self, delivered_steering: u32) -> Option<usize> {
        let latest = self.latest_turn_index()?;
        self.messages
            .iter()
            .enumerate()
            .rev()
            .take_while(|(_, message)| message.turn_index == Some(latest))
            .filter(|(_, message)| message.is_sent_user_message())
            .nth(usize::try_from(delivered_steering).unwrap_or(usize::MAX))
            .map(|(index, _)| index)
    }

    pub(crate) fn turn_input(&self) -> Option<usize> {
        self.turn_input
    }

    /// Forgets the input of the Turn that ended.
    pub(crate) fn end_turn_input(&mut self) {
        self.turn_input = None;
    }

    /// Replaces the input of the running Turn, whose request the provider rejected, with an
    /// injected context message holding `note`, so later Turns do not send the input again.
    /// Returns whether it replaced a message.
    ///
    /// The input is the message the Turn started with, whatever its source: a user's message
    /// or the context a context input brought, or its copy after a compaction during the Turn.
    /// Everything else stays, such as steering, notifications, context messages and a
    /// compaction summary. Nothing is replaced when the Turn started without a message, or
    /// when the model already answered in the Turn: an assistant message or a tool result
    /// follows the input.
    ///
    /// Replacing keeps the message count, which identities such as completion Action IDs
    /// derive from, and keeps a context that holds only the system prompt from arising.
    pub(crate) fn replace_rejected_turn_input(&mut self, note: &str) -> bool {
        let Some(input) = self.turn_input else {
            return false;
        };
        let answered = self.messages[input..].iter().any(|message| {
            matches!(
                message.message,
                Message::Assistant { .. } | Message::Tool { .. }
            )
        });
        if answered {
            return false;
        }
        let replaced = &mut self.messages[input];
        replaced.message = Message::context(vec![ContentBlock::text(note)]);
        replaced.source = StoredMessageSource::Injection;
        replaced.unknown.clear();
        self.turn_input = None;
        self.mark_replaced();
        true
    }

    /// Replaces each image from the model's last answer on with a note, after the provider
    /// rejected a request because of an image: no accepted request held these images, and
    /// sent again they fail every later Turn. They include the answer's own, a tool
    /// result's, and a context message's or steering's that arrived before the Turn's input.
    /// Replacing keeps the message count, as `replace_rejected_turn_input` does.
    pub(crate) fn omit_images_since_last_answer(&mut self) {
        // shortcut: with no answer left (a compaction that reduces the Turn's reply leaves
        // none), images an earlier request held are replaced too; track the accepted prefix if
        // users report lost images.
        let since = self
            .messages
            .iter()
            .rposition(|message| matches!(message.message, Message::Assistant { .. }))
            .unwrap_or(0);
        let mut replaced = false;
        for message in &mut self.messages[since..] {
            replaced |= omit_images(message);
        }
        if replaced {
            self.mark_replaced();
        }
    }

    /// The images an omission replaces so that history fits a host's limit on the size of the
    /// state it saves: each that holds its bytes, oldest first, but the newest `keep_latest`.
    ///
    /// The running Turn's input and the messages waiting for the next Turn keep their images:
    /// a restore finds both again by their content. A source image holds no bytes and stays.
    pub(crate) fn older_images(&self, keep_latest: usize) -> OlderImages {
        let waiting_from = self.messages.len().saturating_sub(self.waiting_context);
        let turn_input = self.turn_input;
        OlderImages::choose(&self.messages, keep_latest, |index, message| {
            !message.is_generated_system() && Some(index) != turn_input && index < waiting_from
        })
    }

    /// Replaces the images `older` chose on this history with notes. Replacing keeps the
    /// message count, as `replace_rejected_turn_input` does. Returns how many it replaced.
    pub(crate) fn omit_images_chosen(&mut self, older: &OlderImages) -> usize {
        let omitted = older.apply(&mut self.messages);
        if omitted > 0 {
            self.mark_replaced();
        }
        omitted
    }

    /// Replaces each image [`Self::older_images`] chooses with a note.
    #[cfg(test)]
    pub(crate) fn omit_older_images(&mut self, keep_latest: usize) -> usize {
        let older = self.older_images(keep_latest);
        self.omit_images_chosen(&older)
    }

    /// Restores the count of trailing messages waiting for the next Turn from a checkpoint.
    pub(crate) fn restore_waiting_context(&mut self, count: usize) -> Result<(), String> {
        if count == 0 {
            self.waiting_context = 0;
            return Ok(());
        }
        let Some(latest) = self.latest_turn_index() else {
            return Err("waiting context requires messages in model context".to_string());
        };
        let Some(start) = self.messages.len().checked_sub(count) else {
            return Err("waiting context count exceeds model context length".to_string());
        };
        let valid_tail = self.messages[start..].iter().all(|message| {
            !message.is_generated_system()
                && message.is_injected()
                && message.turn_index == Some(latest)
        });
        let precedes_same_group = start > 0
            && !self.messages[start - 1].is_generated_system()
            && self.messages[start - 1].turn_index == Some(latest);
        if !valid_tail || precedes_same_group {
            return Err(
                "waiting context must cover the entire latest injected turn group".to_string(),
            );
        }
        self.waiting_context = count;
        Ok(())
    }

    pub(crate) fn waiting_context_count(&self) -> usize {
        self.waiting_context
    }

    /// Where a checkpoint that does not record waiting context infers it (only while idle,
    /// compacting, or awaiting a pre-agent hook): the latest Turn group when every message in it
    /// is injected.
    pub(crate) fn legacy_waiting_context(&self) -> usize {
        let Some(latest) = self.latest_turn_index() else {
            return 0;
        };
        let mut count = 0;
        for message in self
            .messages
            .iter()
            .rev()
            .filter(|message| !message.is_generated_system())
            .take_while(|message| message.turn_index == Some(latest))
        {
            if !message.is_injected() {
                return 0;
            }
            count += 1;
        }
        count
    }

    /// Adds context that arrives between Turns to the group of the Turn that follows it.
    pub(crate) fn push_before_next_turn(
        &mut self,
        mut message: StoredMessage,
    ) -> Result<(), CoreError> {
        message.turn_index = Some(self.next_turn_index()?);
        message.turn_id = None;
        self.push(message);
        self.waiting_context += 1;
        Ok(())
    }

    /// Context messages added between Turns that wait for the next Turn.
    pub(crate) fn has_context_waiting_for_next_turn(&self) -> bool {
        self.waiting_context_start() < self.messages.len()
    }

    /// The content of each context message added between Turns that waits for the next Turn,
    /// in order.
    pub(crate) fn context_waiting_for_next_turn(&self) -> Vec<Vec<ContentBlock>> {
        self.messages[self.waiting_context_start()..]
            .iter()
            .filter_map(|message| match &message.message {
                Message::User { content, .. } => Some(content.clone()),
                _ => None,
            })
            .collect()
    }

    /// Where the context messages waiting for the next Turn start: the end of the messages when
    /// none waits.
    fn waiting_context_start(&self) -> usize {
        let floor = self.messages.len().saturating_sub(self.waiting_context);
        let mut waiting_from = self.messages.len();
        while waiting_from > floor {
            let previous = &self.messages[waiting_from - 1];
            if !matches!(previous.message, Message::User { context: true, .. }) {
                break;
            }
            waiting_from -= 1;
        }
        waiting_from
    }

    /// Adds an instructions note right after the system prompt and the notes already there,
    /// ahead of the history, when every note sits there; otherwise before the next Turn.
    /// A catalog note goes before the Runtime's notes there: a Session syncs its catalogs before
    /// its first upsert, so a Session seeded with those notes sends them in the same order.
    pub(crate) fn push_initial_instructions(
        &mut self,
        mut message: StoredMessage,
    ) -> Result<(), CoreError> {
        let start = usize::from(
            self.messages
                .first()
                .is_some_and(StoredMessage::is_generated_system),
        );
        let end = start
            + self.messages[start..]
                .iter()
                .take_while(|message| message.instructions.is_some())
                .count();
        let Some(next) = self.messages.get(end) else {
            return self.push_before_next_turn(message);
        };
        if self.messages[end..]
            .iter()
            .any(|message| message.instructions.is_some())
        {
            return self.push_before_next_turn(message);
        }
        let position = if message.is_core_instructions() {
            start
                + self.messages[start..end]
                    .iter()
                    .take_while(|message| message.is_core_instructions())
                    .count()
        } else {
            end
        };
        message.turn_index = next.turn_index;
        message.turn_id.clone_from(&next.turn_id);
        normalize_images(&mut message);
        self.messages.insert(position, message);
        self.mark_replaced();
        Ok(())
    }

    /// Starts the Turn `turn_id` with the inputs retained while idle, then `message` (none for a
    /// Turn whose input is what was retained or waits for it). Context
    /// messages waiting for this Turn move after the retained inputs, so that each stays
    /// right before the message it came with. The Turn's group, waiting context included,
    /// takes its ID.
    pub(crate) fn extend_new_turn(
        &mut self,
        turn_id: &str,
        retained: Vec<StoredMessage>,
        message: Option<StoredMessage>,
    ) -> Result<(), CoreError> {
        let has_message = message.is_some();
        let index = self.next_turn_index()?;
        let waiting_from = self.waiting_context_start();
        let reorders = waiting_from < self.messages.len() && !retained.is_empty();
        let waiting = self.messages.split_off(waiting_from);
        let messages = retained
            .into_iter()
            .chain(waiting)
            .chain(message)
            .map(|mut message| {
                message.turn_index = Some(index);
                message
            });
        self.extend(messages);
        for message in self
            .messages
            .iter_mut()
            .rev()
            .filter(|message| !message.is_generated_system())
            .take_while(|message| message.turn_index == Some(index))
        {
            message.turn_id = Some(turn_id.to_owned());
        }
        self.waiting_context = 0;
        self.turn_input = has_message.then(|| self.messages.len() - 1);
        if reorders {
            self.mark_replaced();
        }
        Ok(())
    }

    /// A group holding context pushed between Turns is still waiting for its Turn, which joins it.
    fn next_turn_index(&self) -> Result<u64, CoreError> {
        let Some(latest) = self.latest_turn_index() else {
            return Ok(0);
        };
        if self.waiting_context > 0 {
            return Ok(latest);
        }
        latest
            .checked_add(1)
            .ok_or_else(|| CoreError::invalid_command("conversation Turn index overflowed"))
    }

    fn current_turn_index(&self) -> u64 {
        self.latest_turn_index().unwrap_or(0)
    }

    /// The label of the latest labelled group, skipping context that waits for its Turn.
    pub(crate) fn latest_turn_label(&self) -> Option<&str> {
        self.messages
            .iter()
            .rev()
            .find_map(|message| message.turn_id.as_deref())
    }

    /// The Turn ID of the latest group, which all its messages share.
    fn current_turn_label(&self) -> Option<String> {
        self.messages
            .iter()
            .rev()
            .find(|message| !message.is_generated_system())
            .and_then(|message| message.turn_id.clone())
    }

    fn latest_turn_index(&self) -> Option<u64> {
        self.messages
            .iter()
            .rev()
            .find_map(|message| message.turn_index)
    }

    /// The content a final answer would carry, taken from the current Turn's latest assistant
    /// message: no reasoning, tool calls, or tool results.
    pub(crate) fn latest_assistant_content_in_current_turn(&self) -> Vec<ContentBlock> {
        let turn_index = Some(self.current_turn_index());
        self.messages
            .iter()
            .rev()
            .filter(|message| !message.is_generated_system())
            .take_while(|message| message.turn_index == turn_index)
            .find_map(|message| match &message.message {
                Message::Assistant { content, .. } => Some(content),
                _ => None,
            })
            .map(|content| {
                content
                    .iter()
                    .filter_map(|part| match part {
                        AssistantPart::Content(block) => Some(block.clone()),
                        AssistantPart::Semantic(_) => None,
                    })
                    .collect()
            })
            .unwrap_or_default()
    }

    pub(crate) fn messages(&self) -> &[StoredMessage] {
        &self.messages
    }

    pub(crate) fn message_count(&self) -> usize {
        self.messages.len()
    }

    pub(crate) fn is_empty(&self) -> bool {
        self.messages.is_empty()
    }

    pub(crate) fn revision(&self) -> u64 {
        self.revision
    }

    /// The revision, unless the messages or their projection changed since it
    /// was committed.
    pub(crate) fn committed_revision(&self) -> Option<u64> {
        matches!(self.change, ContextChange::Clean).then_some(self.revision)
    }

    pub(crate) fn cursor(&self) -> ModelContextCursor {
        ModelContextCursor {
            len: self.messages.len(),
            revision: self.revision,
        }
    }

    pub(crate) fn replace_all(&self, image_delivery: ImageDelivery) -> ModelMessageUpdate {
        ModelMessageUpdate::Replace {
            revision: self.revision,
            messages: project_model_input_request(&self.messages, image_delivery),
        }
    }

    /// An append when the messages sent at `cursor` still read the same, else
    /// a replacement. They no longer do once the image limit leaves out one
    /// more of their images: an append never holds an omitted image then,
    /// since the omission is unchanged.
    pub(crate) fn message_update_since(
        &self,
        cursor: Option<ModelContextCursor>,
        image_delivery: ImageDelivery,
    ) -> ModelMessageUpdate {
        if let Some(cursor) = cursor
            && cursor.revision >= self.replacement_revision
            && cursor.len <= self.messages.len()
            && ImageOmission::of(&self.messages[..cursor.len], image_delivery)
                == ImageOmission::of(&self.messages, image_delivery)
        {
            return ModelMessageUpdate::Append {
                base_revision: cursor.revision,
                revision: self.revision,
                messages: project_model_input_messages(
                    &self.messages[cursor.len..],
                    image_delivery.mode,
                    ImageOmission::NONE,
                ),
            };
        }
        self.replace_all(image_delivery)
    }

    /// Replaces the messages. The running Turn's input keeps its place counted from the end,
    /// as a compaction keeps the messages after the last reply; when no message equal to it
    /// stands there, it was rewritten and no input is recorded any more.
    pub(crate) fn replace_messages(&mut self, mut messages: Vec<StoredMessage>) {
        for message in &mut messages {
            normalize_images(message);
        }
        let turn_input = self
            .turn_input
            .and_then(|input| self.kept_input(input, &messages));
        let waiting_context = self.kept_waiting_context(&messages);
        self.replace_recording_input(messages, turn_input, waiting_context);
    }

    fn replace_recording_input(
        &mut self,
        messages: Vec<StoredMessage>,
        turn_input: Option<usize>,
        waiting_context: usize,
    ) {
        self.messages = messages;
        self.turn_input = turn_input;
        self.waiting_context = waiting_context;
        self.mark_replaced();
    }

    fn kept_waiting_context(&self, messages: &[StoredMessage]) -> usize {
        if self.waiting_context == 0 || messages.len() < self.waiting_context {
            return 0;
        }
        let old_tail = &self.messages[self.messages.len() - self.waiting_context..];
        let new_tail = &messages[messages.len() - self.waiting_context..];
        if old_tail == new_tail {
            self.waiting_context
        } else {
            0
        }
    }

    /// Where `messages` keep the input at `input` after the last reply: at the same place
    /// counted from the end, unchanged.
    fn kept_input(&self, input: usize, messages: &[StoredMessage]) -> Option<usize> {
        let from_end = self.messages.len() - input;
        let moved = messages.len().checked_sub(from_end)?;
        let (old, new) = (&self.messages[input], &messages[moved]);
        (old.message == new.message && old.source == new.source).then_some(moved)
    }

    /// Where a compaction carried the input at `input` among the previous user messages it
    /// keeps before its summary: a Turn not yet answered after any reply is summarized whole,
    /// and the carry keeps the newest user messages from the history, the oldest one perhaps
    /// cut. The input is the one with as many such messages after it as before the
    /// compaction; none when the carry left it out, or when it was injected context, which
    /// the carry never keeps.
    fn carried_input(&self, input: usize, messages: &[StoredMessage]) -> Option<usize> {
        if !self.messages[input].is_sent_user_message() {
            return None;
        }
        let after = self.messages[input + 1..]
            .iter()
            .filter(|message| message.is_sent_user_message())
            .count();
        messages
            .iter()
            .enumerate()
            .rev()
            .filter(|(_, message)| message.is_sent_user_message())
            .nth(after)
            .map(|(index, _)| index)
    }

    pub(crate) fn mark_projection_replacement(&mut self) {
        self.mark_replaced();
    }

    fn mark_replaced(&mut self) {
        self.change = ContextChange::Replace;
    }

    fn mark_appended(&mut self) {
        if matches!(self.change, ContextChange::Clean) {
            self.change = ContextChange::Append;
        }
    }

    pub(crate) fn commit_revision(&mut self) -> Result<(), CoreError> {
        if matches!(self.change, ContextChange::Clean) {
            return Ok(());
        }
        self.revision = self
            .revision
            .checked_add(1)
            .ok_or_else(|| CoreError::invalid_command("model context revision overflowed"))?;
        if matches!(self.change, ContextChange::Replace) {
            self.replacement_revision = self.revision;
        }
        self.change = ContextChange::Clean;
        Ok(())
    }
}

/// Normalizes each image `message` holds, an embedded image resource's
/// included. Returns whether it changed one. Messages restored outside
/// `ModelContext`, such as a compaction in progress, go through it too.
pub(crate) fn normalize_images(message: &mut StoredMessage) -> bool {
    let mut changed = false;
    for_each_block(&mut message.message, |block| {
        if let Some(normalized) = normalized_image_block(block) {
            *block = normalized;
            changed = true;
        }
    });
    changed
}

/// The note history keeps in place of an image no accepted request held, after a refusal
/// that names an image. A constant, as the other omitted-image notes: the model reads it, the
/// user never does.
const REJECTED_IMAGE_NOTE: &str =
    "[Image omitted: the model provider rejected the request that held it.]";

/// Replaces each image `message` holds, an embedded image resource's included, with
/// `REJECTED_IMAGE_NOTE` and the image's URI, if any. Returns whether it replaced one.
fn omit_images(message: &mut StoredMessage) -> bool {
    let mut changed = false;
    for_each_block(&mut message.message, |block| {
        let uri = match block.block() {
            rmcp::model::ContentBlock::Image(_) => {
                ImageSource::of(block).map(|ImageSource::Uri(uri)| uri.to_string())
            }
            rmcp::model::ContentBlock::Resource(resource) => {
                match embedded_image(&resource.resource) {
                    Some((uri, _, _)) => Some(uri.to_string()),
                    None => return,
                }
            }
            _ => return,
        };
        *block = omitted_image_note(REJECTED_IMAGE_NOTE, uri.as_deref());
        changed = true;
    });
    changed
}

pub(super) fn for_each_block(message: &mut Message, mut visit: impl FnMut(&mut ContentBlock)) {
    match message {
        Message::System { content, .. }
        | Message::User { content, .. }
        | Message::Tool { content, .. } => content.iter_mut().for_each(visit),
        Message::Assistant { content, .. } => {
            for part in content {
                if let AssistantPart::Content(block) = part {
                    visit(block);
                }
            }
        }
    }
}

/// The block history keeps in place of an image block over the limits or not
/// valid, if any.
/// A source image holds no bytes; the Runtime normalizes the ones it puts in.
fn normalized_image_block(block: &ContentBlock) -> Option<ContentBlock> {
    if is_source_image(block) {
        return None;
    }
    let (data, uri) = match block.block() {
        rmcp::model::ContentBlock::Image(image) => (image.data.as_str(), None),
        rmcp::model::ContentBlock::Resource(resource) => {
            let (uri, blob, _) = embedded_image(&resource.resource)?;
            (blob, Some(uri))
        }
        _ => return None,
    };
    match normalize_image(data) {
        NormalizedImage::Unchanged => None,
        NormalizedImage::Replaced { data, mime_type } => {
            let mut normalized = block.clone();
            match normalized.block_mut() {
                rmcp::model::ContentBlock::Image(image) => {
                    image.data = data;
                    image.mime_type = mime_type.to_string();
                }
                rmcp::model::ContentBlock::Resource(resource) => {
                    if let ResourceContents::BlobResourceContents {
                        blob,
                        mime_type: resource_mime_type,
                        ..
                    } = &mut resource.resource
                    {
                        *blob = data;
                        *resource_mime_type = Some(mime_type.to_string());
                    }
                }
                _ => {}
            }
            Some(normalized)
        }
        NormalizedImage::Omitted => Some(omitted_image_note(
            &format!(
                "[Image omitted: it could not be shrunk to {MAX_IMAGE_SIDE_PX} px and {} MB. Crop or convert it.]",
                MAX_IMAGE_BASE64_BYTES / (1024 * 1024)
            ),
            uri,
        )),
        NormalizedImage::Invalid => Some(omitted_image_note(
            "[Image omitted: it could not be read as a PNG, JPEG, GIF or WebP image.]",
            uri,
        )),
    }
}

/// The text history keeps in place of an omitted image: `note`, followed by the
/// resource that holds the image when `uri` names one.
pub(super) fn omitted_image_note(note: &str, uri: Option<&str>) -> ContentBlock {
    ContentBlock::text(match uri {
        Some(uri) => format!("{note} [resource: {uri}]"),
        None => note.to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::wire::message::InstructionsNote;

    /// *Prepare*: A user message that holds a source image.
    /// *Do*: Normalize its images.
    /// *Assert*: The source image is left as it is: it holds no bytes.
    #[test]
    fn normalizing_images_leaves_a_source_image() {
        // Prepare
        let image = serde_json::from_value::<ContentBlock>(serde_json::json!({
            "type": "image",
            "data": "",
            "mimeType": "image/png",
            "_meta": {"ai.mistral.agents/source": {"version": 1, "type": "uri", "uri": "upload://agents/x"}},
        }))
        .expect("the source image decodes");
        let mut message = StoredMessage::visible(Message::user(vec![image.clone()]));

        // Do
        let changed = normalize_images(&mut message);

        // Assert
        assert!(!changed);
        assert_eq!(message.message, Message::user(vec![image]));
    }

    /// *Prepare*: A user message that holds a source image.
    /// *Do*: Omit its images after an image refusal.
    /// *Assert*: The note names the image's source URI, as for an embedded resource.
    #[test]
    fn omitting_a_source_image_keeps_its_uri_in_the_note() {
        // Prepare
        let image = serde_json::from_value::<ContentBlock>(serde_json::json!({
            "type": "image",
            "data": "",
            "mimeType": "image/png",
            "_meta": {"ai.mistral.agents/source": {"version": 1, "type": "uri", "uri": "upload://agents/x"}},
        }))
        .expect("the source image decodes");
        let mut message = StoredMessage::visible(Message::user(vec![image]));

        // Do
        let changed = omit_images(&mut message);

        // Assert
        assert!(changed);
        assert_eq!(
            message.message,
            Message::user(vec![ContentBlock::text(format!(
                "{REJECTED_IMAGE_NOTE} [resource: upload://agents/x]"
            ))])
        );
    }

    fn note(key: &str) -> StoredMessage {
        StoredMessage::instructions(
            InstructionsNote::Upsert {
                key: key.into(),
                unknown: Default::default(),
            },
            key.into(),
        )
    }

    fn keys(context: &ModelContext) -> Vec<Option<&str>> {
        context
            .messages()
            .iter()
            .map(|stored| stored.instructions.as_ref().map(InstructionsNote::key))
            .collect()
    }

    /// *Prepare*: A context whose history holds a note after its first message.
    /// *Do*: Add initial instructions.
    /// *Assert*: The note goes after the history, not between the leading
    /// messages: placing it earlier would move it before a note it follows.
    #[test]
    fn initial_instructions_after_a_note_in_the_history_go_last() {
        // Prepare
        let mut context = ModelContext::new(vec![
            StoredMessage::generated_system(Message::system_text("system")),
            StoredMessage::visible(Message::user_text("hello")),
            note("first"),
            StoredMessage::visible(Message::user_text("again")),
        ]);

        // Do
        context
            .push_initial_instructions(note("second"))
            .expect("the note is added");

        // Assert
        assert_eq!(
            keys(&context),
            [None, None, Some("first"), None, Some("second")]
        );
        assert_eq!(context.messages()[4].turn_index, Some(2));
    }

    /// *Prepare*: A context with a system prompt, a leading note and history.
    /// *Do*: Add initial instructions.
    /// *Assert*: The note joins the leading notes, ahead of the history.
    #[test]
    fn initial_instructions_join_the_leading_notes() {
        // Prepare
        let mut context = ModelContext::new(vec![
            StoredMessage::generated_system(Message::system_text("system")),
            note("first"),
            StoredMessage::visible(Message::user_text("hello")),
        ]);

        // Do
        context
            .push_initial_instructions(note("second"))
            .expect("the note is added");

        // Assert
        assert_eq!(keys(&context), [None, Some("first"), Some("second"), None]);
    }

    /// *Prepare*: A running turn whose input message carries unknown checkpoint fields.
    /// *Do*: Replace the rejected turn input with a synthetic context note.
    /// *Assert*: The replacement message starts with no unknown fields carried over from the
    /// rejected input (ADR 0044 rule 7).
    #[test]
    fn replacing_a_rejected_turn_input_clears_unknown_fields() {
        // Prepare
        let mut context = ModelContext::new(vec![StoredMessage::generated_system(
            Message::system_text("system"),
        )]);
        let mut input = StoredMessage::visible(Message::user_text("rejected input"));
        input
            .unknown
            .insert("future_field".to_string(), serde_json::json!(1));
        context
            .extend_new_turn("turn-1", Vec::new(), Some(input))
            .expect("the turn starts");

        // Do
        let replaced = context.replace_rejected_turn_input("input was rejected");

        // Assert
        assert!(replaced);
        let stored = &context.messages()[1];
        assert_eq!(stored.source, StoredMessageSource::Injection);
        assert_eq!(
            stored.message,
            Message::context(vec![ContentBlock::text("input was rejected")])
        );
        assert!(
            stored.unknown.is_empty(),
            "synthetic replacement kept stale unknown fields: {:?}",
            stored.unknown
        );
    }
}
