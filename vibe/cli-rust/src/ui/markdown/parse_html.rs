//! Raw HTML blocks stay literal; only inline line breaks and explicit underlines affect rendering.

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

/// Whether an inline HTML tag opens an underline in answers: `<u>`, attributes or not.
/// As in HTML, a trailing slash does not close a `u` element: `<u/>` opens one too.
pub(super) fn is_underline_open(tag: &str) -> bool {
    !tag.starts_with("</") && tag_name(tag) == "u"
}

/// Whether an inline HTML tag is `</u>`, which closes an underline in answers.
pub(super) fn is_underline_close(tag: &str) -> bool {
    tag.starts_with("</") && tag_name(tag) == "u"
}

/// Whether an inline HTML tag is a `<br>` line break, attributes or not.
pub(super) fn is_line_break(tag: &str) -> bool {
    tag_name(tag) == "br"
}

/// A tag's lower-cased element name, up to whitespace, `/` or `>`: `<br class="x"/>` and `</br>` give `br`, `<u-note>` gives `u-note`.
fn tag_name(tag: &str) -> String {
    tag.trim_start_matches('<')
        .trim_start_matches('/')
        .chars()
        .take_while(|c| !c.is_whitespace() && *c != '/' && *c != '>')
        .collect::<String>()
        .to_ascii_lowercase()
}
