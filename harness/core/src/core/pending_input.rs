//! Input admitted for the model but not yet committed to its context.
//!
//! Steering and notifications share one queue in admission order, so Core
//! commits them in the order they arrived without tracking positions between
//! two collections. The queue belongs to the Session: notifications outlive a
//! Turn, while steering only exists while its Turn is active because ending a
//! Turn commits it (see [`PendingInput::take_steering`]).

use std::collections::{BTreeSet, VecDeque};

use crate::core::error::CoreError;
use crate::core::features::notifications::{
    Notification, NotificationSource, Settings as NotificationSettings, encoded_size,
    validate_admission, validate_stored_notification,
};
use crate::core::wire::message::{StoredMessage, UnknownFields};

#[derive(Clone, Debug, PartialEq)]
pub(crate) enum PendingEntry {
    Steering(StoredMessage),
    Notification(Notification),
}

/// A delivered notification identity, with the fields a newer build wrote on
/// its record. Commit and delivery create the record; it starts with none.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ReceivedId {
    pub(crate) id: String,
    pub(crate) unknown: UnknownFields,
}

impl From<String> for ReceivedId {
    fn from(id: String) -> Self {
        Self {
            id,
            unknown: UnknownFields::new(),
        }
    }
}

/// A queued entry with the fields a newer build wrote on its queue object.
///
/// The fields sit beside the entry, not inside it, and travel with it until
/// commit. Commit creates a new message, which starts with none.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct PendingItem {
    entry: PendingEntry,
    pub(crate) unknown: UnknownFields,
}

impl PendingItem {
    pub(crate) fn entry(&self) -> &PendingEntry {
        &self.entry
    }

    pub(crate) fn into_entry(self) -> PendingEntry {
        self.entry
    }

    pub(crate) fn with_unknown(mut self, unknown: UnknownFields) -> Self {
        self.unknown = unknown;
        self
    }
}

impl From<PendingEntry> for PendingItem {
    fn from(entry: PendingEntry) -> Self {
        Self {
            entry,
            unknown: UnknownFields::new(),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Acceptance {
    Duplicate,
    Accepted,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct PendingInput {
    entries: Vec<PendingItem>,
    /// Count and encoded size of pending notifications, kept in step so
    /// admission checks the notification limits without re-encoding the queue.
    notification_count: usize,
    notification_bytes: usize,
    /// Notification identities used for duplicate suppression, oldest first.
    /// Pending identities are always present; delivered ones are bounded.
    received_ids: VecDeque<ReceivedId>,
}

impl PendingInput {
    pub(crate) fn push_steering(&mut self, message: StoredMessage) {
        self.entries.push(PendingEntry::Steering(message).into());
    }

    pub(crate) fn accept_notification(
        &mut self,
        notification: Notification,
        settings: &NotificationSettings,
    ) -> Result<Acceptance, CoreError> {
        validate_admission(&notification)?;
        if self
            .received_ids
            .iter()
            .any(|received| received.id == notification.id)
        {
            return Ok(Acceptance::Duplicate);
        }
        let bytes = self
            .notification_bytes
            .saturating_add(encoded_size(&notification)?);
        if self.notification_count >= settings.pending_count || bytes > settings.pending_bytes {
            return Err(CoreError::QueueFull);
        }
        self.notification_count += 1;
        self.notification_bytes = bytes;
        self.received_ids.push_back(notification.id.clone().into());
        self.entries
            .push(PendingEntry::Notification(notification).into());
        Ok(Acceptance::Accepted)
    }

    /// Removes every pending entry for commit to model context.
    pub(crate) fn take_all(&mut self, recent_limit: usize) -> Vec<PendingEntry> {
        self.notification_count = 0;
        self.notification_bytes = 0;
        let items = std::mem::take(&mut self.entries);
        // The Runtime's process record, not Core, keeps a delivered process
        // notification from being submitted again.
        let delivered_process_ids = notifications(&items)
            .filter(|notification| {
                matches!(
                    notification.source,
                    NotificationSource::BackgroundProcess { .. }
                )
            })
            .map(|notification| notification.id.as_str())
            .collect::<BTreeSet<_>>();
        self.received_ids
            .retain(|received| !delivered_process_ids.contains(received.id.as_str()));
        self.retain_recent(recent_limit);
        items.into_iter().map(PendingItem::into_entry).collect()
    }

    /// Removes pending steering and leaves notifications queued.
    ///
    /// A Turn that ends before its next model call still owes its steering to
    /// model context, because clients have already shown it to the user.
    /// Notifications belong to the Session and wait for the next model call.
    pub(crate) fn take_steering(&mut self) -> Vec<StoredMessage> {
        self.take_steering_items()
            .into_iter()
            .filter_map(|item| match item.into_entry() {
                PendingEntry::Steering(message) => Some(message),
                PendingEntry::Notification(_) => None,
            })
            .collect()
    }

    /// Removes pending steering as queued, with the fields a newer build wrote
    /// on each entry, for [`PendingInput::requeue_steering`] to put back.
    pub(crate) fn take_steering_items(&mut self) -> Vec<PendingItem> {
        let (steering, rest) = std::mem::take(&mut self.entries)
            .into_iter()
            .partition(|item| matches!(item.entry(), PendingEntry::Steering(_)));
        self.entries = rest;
        steering
    }

    /// Queues steering taken with [`PendingInput::take_steering_items`] again,
    /// in order, each entry with the fields it was queued with.
    pub(crate) fn requeue_steering(&mut self, items: Vec<PendingItem>) {
        self.entries.extend(items);
    }

    pub(crate) fn retain_recent(&mut self, recent_limit: usize) {
        let pending_ids = pending_notification_ids(&self.entries);
        let mut excess = (self.received_ids.len() - pending_ids.len()).saturating_sub(recent_limit);
        self.received_ids.retain(|received| {
            if excess == 0 || pending_ids.contains(received.id.as_str()) {
                return true;
            }
            excess -= 1;
            false
        });
    }

    pub(crate) fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub(crate) fn has_steering(&self) -> bool {
        self.steering().next().is_some()
    }

    pub(crate) fn steering(&self) -> impl Iterator<Item = &StoredMessage> {
        self.entries.iter().filter_map(|item| match item.entry() {
            PendingEntry::Steering(message) => Some(message),
            PendingEntry::Notification(_) => None,
        })
    }

    pub(crate) fn entries(&self) -> &[PendingItem] {
        &self.entries
    }

    /// Delivered notification records still kept for duplicate suppression,
    /// oldest first. Pending identities are implied by the queue.
    pub(crate) fn delivered(&self) -> impl Iterator<Item = &ReceivedId> {
        let pending_ids = pending_notification_ids(&self.entries);
        self.received_ids
            .iter()
            .filter(move |received| !pending_ids.contains(received.id.as_str()))
    }

    pub(crate) fn try_from_parts(
        entries: Vec<PendingItem>,
        delivered: Vec<ReceivedId>,
    ) -> Result<Self, CoreError> {
        let mut received = BTreeSet::new();
        for delivered_id in &delivered {
            let id = delivered_id.id.as_str();
            if id.trim().is_empty() {
                return Err(CoreError::invalid_command(
                    "received notification ID must not be empty",
                ));
            }
            if !received.insert(id) {
                return Err(CoreError::invalid_command(format!(
                    "duplicate notification ID {id:?}"
                )));
            }
        }
        let mut notification_count = 0usize;
        let mut notification_bytes = 0usize;
        let mut pending_ids = Vec::new();
        for item in &entries {
            let PendingEntry::Notification(notification) = item.entry() else {
                continue;
            };
            validate_stored_notification(notification)?;
            if !received.insert(notification.id.as_str()) {
                return Err(CoreError::invalid_command(format!(
                    "duplicate notification ID {:?}",
                    notification.id
                )));
            }
            notification_count += 1;
            notification_bytes = notification_bytes.saturating_add(encoded_size(notification)?);
            pending_ids.push(notification.id.clone());
        }
        Ok(Self {
            entries,
            notification_count,
            notification_bytes,
            received_ids: delivered
                .into_iter()
                .chain(pending_ids.into_iter().map(ReceivedId::from))
                .collect(),
        })
    }
}

fn notifications(entries: &[PendingItem]) -> impl Iterator<Item = &Notification> {
    entries.iter().filter_map(|item| match item.entry() {
        PendingEntry::Notification(notification) => Some(notification),
        PendingEntry::Steering(_) => None,
    })
}

fn pending_notification_ids(entries: &[PendingItem]) -> BTreeSet<&str> {
    notifications(entries)
        .map(|notification| notification.id.as_str())
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::features::notifications::{NotificationLevel, ProcessTerminalStatus};
    use crate::core::wire::message::Message;

    fn notification(id: &str) -> Notification {
        Notification {
            unknown: Default::default(),
            id: id.to_string(),
            source: NotificationSource::BackgroundProcess {
                unknown: Default::default(),
                process_id: "process".to_string(),
                status: ProcessTerminalStatus::Completed,
                exit_code: None,
            },
            level: NotificationLevel::Info,
            message: "done".to_string(),
            content: Vec::new(),
        }
    }

    fn steering(text: &str) -> StoredMessage {
        StoredMessage::visible(Message::user_text(text))
    }

    fn restored(queue: &PendingInput) -> PendingInput {
        PendingInput::try_from_parts(
            queue.entries().to_vec(),
            queue.delivered().cloned().collect(),
        )
        .unwrap()
    }

    /// *Prepare*: A byte budget that holds exactly two equal-size notifications.
    /// *Do*: Fill it around steering, deliver, refill, then restore the refilled queue.
    /// *Assert*: Steering never counts against the budget; the size frees on delivery and is rebuilt on restore.
    #[test]
    fn notification_budget_ignores_steering_and_follows_delivery_and_restore() {
        // Prepare
        let size = encoded_size(&notification("n-0")).unwrap();
        let settings = NotificationSettings {
            pending_count: 100,
            pending_bytes: 2 * size,
            recent_ids: 100,
        };
        let mut queue = PendingInput::default();
        let accept = |queue: &mut PendingInput, id: &str| {
            queue.accept_notification(notification(id), &settings)
        };

        // Do
        queue.push_steering(steering("first"));
        accept(&mut queue, "n-0").unwrap();
        queue.push_steering(steering("second"));
        accept(&mut queue, "n-1").unwrap();
        let full = accept(&mut queue, "n-2");
        assert_eq!(queue.take_all(100).len(), 4);
        accept(&mut queue, "n-3").unwrap();
        accept(&mut queue, "n-4").unwrap();
        let mut restored = restored(&queue);
        let restored_full = accept(&mut restored, "n-5");

        // Assert
        assert!(matches!(full, Err(CoreError::QueueFull)));
        assert!(matches!(restored_full, Err(CoreError::QueueFull)));
        assert_eq!(restored, queue);
        assert_eq!(restored.notification_bytes, 2 * size);
    }

    /// *Prepare*: Steering and notifications interleaved in one queue.
    /// *Do*: End the Turn by taking its steering.
    /// *Assert*: Steering leaves in order; notifications stay pending in order and keep their budget.
    #[test]
    fn turn_end_takes_steering_and_keeps_notifications() {
        // Prepare
        let settings = NotificationSettings {
            pending_count: 2,
            pending_bytes: 1 << 20,
            recent_ids: 100,
        };
        let mut queue = PendingInput::default();
        queue
            .accept_notification(notification("n-0"), &settings)
            .unwrap();
        queue.push_steering(steering("first"));
        queue
            .accept_notification(notification("n-1"), &settings)
            .unwrap();
        queue.push_steering(steering("second"));

        // Do
        let taken = queue.take_steering();

        // Assert
        assert_eq!(taken, vec![steering("first"), steering("second")]);
        assert!(!queue.has_steering());
        assert_eq!(
            notifications(queue.entries())
                .map(|n| n.id.as_str())
                .collect::<Vec<_>>(),
            ["n-0", "n-1"]
        );
        assert!(matches!(
            queue.accept_notification(notification("n-2"), &settings),
            Err(CoreError::QueueFull)
        ));
        assert_eq!(restored(&queue), queue);
    }

    /// *Prepare*: Restore parts that repeat one notification identity.
    /// *Do*: Rebuild the queue.
    /// *Assert*: Restore rejects every duplicate placement.
    #[test]
    fn restore_rejects_duplicate_notification_ids() {
        for (entries, delivered) in [
            (
                vec![
                    PendingEntry::Notification(notification("n")).into(),
                    PendingEntry::Notification(notification("n")).into(),
                ],
                vec![],
            ),
            (
                vec![PendingEntry::Notification(notification("n")).into()],
                vec!["n".to_string().into()],
            ),
            (vec![], vec!["n".to_string().into(), "n".to_string().into()]),
            (vec![], vec![" ".to_string().into()]),
        ] {
            assert!(PendingInput::try_from_parts(entries, delivered).is_err());
        }
    }
}
