//! Ctrl+C in the /config editor copies its selection, but a running recording cancels first.

use serde_json::json;

use super::{step, Step};
use crate::app::App;
use crate::voice::TranscribeState;

fn editing_with_selection() -> App {
    let mut app = App::default();
    app.config_screen.open = true;
    let loaded = crate::config_fields::parse(&json!({
        "fields": [{"name": "otel_endpoint", "path": "/otel_endpoint", "kind": "str", "value": "abc"}],
    }));
    crate::config::apply_loaded(&mut app, loaded);
    let field = app.config_screen.fields[0].clone();
    crate::config_edit::open(&mut app, field);
    app.config_screen.edit.as_mut().unwrap().anchor = Some(0);
    app
}

#[test]
fn ctrl_c_copies_the_config_selection() {
    assert_eq!(step(&editing_with_selection()), Step::CopyConfigField);
}

#[test]
fn a_running_recording_cancels_before_the_config_selection_copies() {
    let mut app = editing_with_selection();
    app.voice.transcribe_state = TranscribeState::Recording;
    assert_eq!(step(&app), Step::CancelRecording);
}
