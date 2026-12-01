//! The what's-new body is dropped once, on the first submit.

use vibe_rs::app::App;
use vibe_rs::startup::banners;

use crate::common::entries::{assistant, msg};

fn mount_whats_new(app: &mut App, id: &str) {
    app.view.transcript.add(
        &msg(id, "whats_new", "body")
            .completed()
            .local()
            .set("pinnedBottom", true)
            .set("afterHistory", false)
            .wrapped(),
    );
    app.session.whats_new = Some(banners::WhatsNew {
        id: id.to_owned(),
        body: "body".to_owned(),
        promo: false,
        offer_id: None,
    });
}

#[test]
fn dismiss_removes_the_mounted_body() {
    let mut app = App::default();
    mount_whats_new(&mut app, "whats-new");

    banners::dismiss_whats_new(&mut app);

    assert!(!app.view.transcript.contains("whats-new"));
    assert!(app.session.whats_new.is_none());
}

#[test]
fn dismiss_runs_once_and_leaves_other_rows_alone() {
    let mut app = App::default();
    mount_whats_new(&mut app, "whats-new");
    app.view
        .transcript
        .add(&assistant("assistant", "hi").completed().wrapped());

    banners::dismiss_whats_new(&mut app);
    banners::dismiss_whats_new(&mut app);

    assert!(!app.view.transcript.contains("whats-new"));
    assert!(app.view.transcript.contains("assistant"));
}
