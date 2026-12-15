//! A saved key finishes the pick on the model the prompt was opened for.

use vibe_rs::provider_key;

use crate::provider_key::{config, prompt, stored};
use crate::support::stub;

#[test]
fn a_saved_key_picks_the_prompted_model_even_if_the_highlight_moved() {
    let mut app = prompt();
    // A config update while the prompt is open can move the highlight.
    app.model_picker.list.highlight(1);
    let event = stored(&app, Ok(()), Some(config(false)));

    provider_key::apply_event(&mut app, &stub(), event);

    let pick = app.thinking_picker.model_pick.clone().expect("the pick");
    assert_eq!(pick.target, "glm-5.3");
}
