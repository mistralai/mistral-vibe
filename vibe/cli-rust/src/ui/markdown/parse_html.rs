//! HTML in markdown: a terminal cannot render it. A block shows its source as written, since dropping it loses text; inline, only `<br>` keeps a meaning.

/// The open raw HTML block's source, between its start and end tags.
#[derive(Default)]
pub(super) struct HtmlBlock(Option<String>);

impl HtmlBlock {
    pub(super) fn open(&mut self) {
        self.0 = Some(String::new());
    }

    /// Append to the open block, `false` when none is open.
    pub(super) fn push(&mut self, text: &str) -> bool {
        let Some(html) = &mut self.0 else {
            return false;
        };
        html.push_str(text);
        true
    }

    /// Close the block: its source with tabs expanded and CRs dropped, `None` when blank.
    pub(super) fn close(&mut self) -> Option<String> {
        let html = super::fence::expand_tabs(&self.0.take()?.replace('\r', ""));
        let html = html.trim_end();
        (!html.trim().is_empty()).then(|| html.to_string())
    }
}

/// Whether an inline HTML tag is a `<br>` line break, attributes or not.
pub(super) fn is_line_break(tag: &str) -> bool {
    tag_name(tag) == "br"
}

/// A tag's lower-cased element name: `<br class="x"/>` and `</br>` give `br`.
fn tag_name(tag: &str) -> String {
    tag.trim_start_matches('<')
        .trim_start_matches('/')
        .chars()
        .take_while(char::is_ascii_alphanumeric)
        .collect::<String>()
        .to_ascii_lowercase()
}
