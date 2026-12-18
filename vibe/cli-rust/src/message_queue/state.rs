//! Desired and in-flight state for queue item replacements.

use super::QueueController;

impl QueueController {
    /// Uncapped: every removed prompt's answer is still owed, however many overlap.
    pub(super) fn remember_removed(&mut self, message_id: String) {
        self.removed_unanswered.push(message_id);
    }

    /// Forget a removed prompt the server refused: nothing of it is left to remove.
    pub(super) fn forget_removed(&mut self, message_id: &str) -> bool {
        super::take_id(&mut self.removed_unanswered, message_id)
    }

    /// A removed prompt the server accepted: it waits for its `queue/remove`, so queue updates still skip it.
    pub(super) fn accept_removed(&mut self, message_id: &str) -> bool {
        if !super::take_id(&mut self.removed_unanswered, message_id) {
            return false;
        }
        self.removed_accepted.push(message_id.to_owned());
        true
    }

    /// Forget accepted removals a queue update no longer lists: the server dropped their items.
    pub(super) fn forget_unlisted_removals(&mut self, listed: &[&str]) {
        self.removed_accepted
            .retain(|message_id| listed.contains(&message_id.as_str()));
    }

    pub(super) fn was_removed(&self, message_id: &str) -> bool {
        (self.removed_unanswered.iter())
            .chain(&self.removed_accepted)
            .any(|known| known == message_id)
    }

    pub(super) fn revise_group(&mut self, server_message_id: &str) -> u64 {
        self.next_revision = self.next_revision.wrapping_add(1);
        let revision = self.next_revision;
        for item in &mut self.items {
            if item.server_message_id == server_message_id {
                item.revision = revision;
            }
        }
        revision
    }

    pub(super) fn begin_replace(&mut self, server_message_id: &str) -> Option<u64> {
        if self.replacement_in_flight(server_message_id) {
            return None;
        }
        let revision = self.group_revision(server_message_id)?;
        for item in &mut self.items {
            if item.server_message_id == server_message_id {
                item.replacing = true;
            }
        }
        Some(revision)
    }

    pub(super) fn finish_replace(&mut self, server_message_id: &str) {
        for item in &mut self.items {
            if item.server_message_id == server_message_id {
                item.replacing = false;
            }
        }
    }

    pub(super) fn replacement_in_flight(&self, server_message_id: &str) -> bool {
        self.items
            .iter()
            .any(|item| item.server_message_id == server_message_id && item.replacing)
    }

    pub(super) fn any_replacement_in_flight(&self) -> bool {
        self.items.iter().any(|item| item.replacing)
    }

    pub(super) fn group_revision(&self, server_message_id: &str) -> Option<u64> {
        self.items
            .iter()
            .find(|item| item.server_message_id == server_message_id)
            .map(|item| item.revision)
    }
}
