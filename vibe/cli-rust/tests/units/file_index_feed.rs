//! Which watcher events reach the index thread: access events never do.

use notify::event::{AccessKind, AccessMode, CreateKind, DataChange, Flag, ModifyKind, RemoveKind};
use notify::{Event, EventKind};
use vibe_rs::utils::file_index::feeds_index;

#[test]
fn access_events_are_dropped_before_they_queue() {
    for kind in [
        AccessKind::Open(AccessMode::Any),
        AccessKind::Close(AccessMode::Read),
        AccessKind::Close(AccessMode::Write),
    ] {
        let event = Ok(Event::new(EventKind::Access(kind)).add_path("/repo/a.txt".into()));
        assert!(!feeds_index(&event), "{kind:?}");
    }
}

#[test]
fn changes_rescans_and_errors_still_reach_the_index() {
    let kinds = [
        EventKind::Create(CreateKind::File),
        EventKind::Modify(ModifyKind::Data(DataChange::Any)),
        EventKind::Remove(RemoveKind::Folder),
    ];
    for kind in kinds {
        assert!(feeds_index(&Ok(Event::new(kind))), "{kind:?}");
    }
    let rescan = Event::new(EventKind::Other).set_flag(Flag::Rescan);
    assert!(feeds_index(&Ok(rescan)));
    assert!(feeds_index(&Err(notify::Error::generic("watch limit"))));
}
