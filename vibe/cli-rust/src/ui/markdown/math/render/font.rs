//! Text, font styles, colors and accents.

use super::{display_width, Layout, MathParser};
use unicode_segmentation::UnicodeSegmentation;

const LETTERS: &str = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";

impl MathParser<'_> {
    /// Fonts, text and accents; `None` for any other command, without consuming input.
    pub(super) fn font_command(&mut self, name: &str) -> Option<Layout> {
        match name {
            "mathrm" | "mathbf" | "mathit" | "mathsf" | "mathtt" | "mathnormal" | "boldsymbol"
            | "bm" => self.argument(),
            "text" | "textrm" | "textbf" | "textit" | "textsf" | "texttt" | "textnormal"
            | "mbox" => self.raw_text().map(Layout::text),
            "mathbb" => self.letters("𝔸𝔹ℂ𝔻𝔼𝔽𝔾ℍ𝕀𝕁𝕂𝕃𝕄ℕ𝕆ℙℚℝ𝕊𝕋𝕌𝕍𝕎𝕏𝕐ℤ"),
            "mathcal" | "mathscr" => self.letters("𝒜ℬ𝒞𝒟ℰℱ𝒢ℋℐ𝒥𝒦ℒℳ𝒩𝒪𝒫𝒬ℛ𝒮𝒯𝒰𝒱𝒲𝒳𝒴𝒵"),
            // A terminal answer has one color: keep the content, drop the color.
            "color" => self.raw_text().map(|_| Layout::text("")),
            "textcolor" => {
                self.raw_text()?;
                self.argument()
            }
            _ => self.accent(name),
        }
    }

    pub(super) fn raw_text(&mut self) -> Option<String> {
        self.remaining = self.remaining.trim_start().strip_prefix('{')?;
        let end = self.remaining.find('}')?;
        let text = &self.remaining[..end];
        if text.contains(['{', '\\', '$', '%', '#', '&']) || text.chars().any(char::is_control) {
            return None;
        }
        self.remaining = &self.remaining[end + 1..];
        Some(text.to_owned())
    }

    fn letters(&mut self, alphabet: &str) -> Option<Layout> {
        let argument = self.argument()?;
        let text: Option<String> = argument
            .single()?
            .chars()
            .map(|ch| alphabet.chars().nth(LETTERS.find(ch)?))
            .collect();
        Some(Layout::text(text?))
    }

    fn accent(&mut self, name: &str) -> Option<Layout> {
        let accent = match name {
            "hat" | "widehat" => '\u{0302}',
            "bar" => '\u{0304}',
            "tilde" | "widetilde" => '\u{0303}',
            "vec" | "overrightarrow" => '\u{20d7}',
            "dot" => '\u{0307}',
            "ddot" => '\u{0308}',
            "acute" => '\u{0301}',
            "grave" => '\u{0300}',
            "breve" => '\u{0306}',
            "check" => '\u{030c}',
            "overline" => '\u{0305}',
            "underline" => '\u{0332}',
            _ => return None,
        };
        let argument = self.argument()?;
        let text = argument.single()?;
        let graphemes: Vec<_> = text.graphemes(/*is_extended*/ true).collect();
        // Lines cover a whole word; other accents sit on one letter.
        let whole_word = matches!(name, "overline" | "underline");
        if graphemes.is_empty()
            || !whole_word && graphemes.len() != 1
            || text.trim().is_empty()
            || display_width(text) == 0
        {
            return None;
        }
        Some(Layout::text(
            graphemes
                .iter()
                .map(|grapheme| format!("{grapheme}{accent}"))
                .collect::<String>(),
        ))
    }
}
