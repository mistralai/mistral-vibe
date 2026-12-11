//! Superscripts and subscripts: Unicode script letters, else a raised or lowered row in a display.

use super::{display_width, Layout, MathMode, MathParser, MAX_COLUMNS, MAX_ROWS};
use unicode_segmentation::UnicodeSegmentation;

const SUPERSCRIPT: (&str, &str) = (
    "0123456789+-=()abcdefghijklmnoprstuvwxyzABDEGHIJKLMNOPRTUVWβγδεϵθιϕφχ∘∗⊤α",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂᵝᵞᵟᵋᵋᶿᶥᵠᵠᵡ°*ᵀᵅ",
);
const SUBSCRIPT: (&str, &str) = (
    "0123456789+-=()aehijklmnoprstuvxβγρϕφχ",
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓᵦᵧᵨᵩᵩᵪ",
);

/// How scripts attach to the last atom; `edge` is the column right after it.
#[derive(Clone, Copy)]
pub(super) enum Base {
    Text {
        edge: usize,
    },
    Rows {
        edge: usize,
    },
    /// A tall atom with no closing bracket, such as a fraction: a script beside one row would read as part of it.
    Bare,
}

/// Script letters for every character, or `None`; characters already in script form are kept.
pub(super) fn script_letters(text: &str, upper: bool) -> Option<String> {
    let (plain, script) = if upper { SUPERSCRIPT } else { SUBSCRIPT };
    let kept = if upper { "′″‴†‡*" } else { "," };
    text.chars()
        .filter(|ch| !ch.is_whitespace())
        .map(|ch| {
            // Letters already raised by a nested script would merge `2^{2^n}` into `2^{2n}`.
            if kept.contains(ch) {
                return Some(ch);
            }
            let index = plain.chars().position(|plain| plain == ch)?;
            script.chars().nth(index)
        })
        .collect()
}

impl Layout {
    fn place(&mut self, row: usize, edge: usize, text: &str) -> Option<()> {
        let rows = self.rows.len();
        let line = self.rows.get_mut(row)?;
        line.push_str(&" ".repeat(edge.saturating_sub(display_width(line))));
        line.push_str(text);
        (rows <= MAX_ROWS && display_width(line) <= MAX_COLUMNS).then_some(())
    }
}

impl MathParser<'_> {
    /// Parse the script after `^` or `_` and attach it to `atom`.
    pub(super) fn script(&mut self, atom: &mut Layout, base: &mut Base, upper: bool) -> Option<()> {
        let in_script = std::mem::replace(&mut self.in_script, true);
        let argument = self.compact_argument();
        self.in_script = in_script;
        let text = argument?.single()?.trim().to_owned();
        let letters = script_letters(&text, upper);
        if let Base::Bare = base {
            *atom = std::mem::replace(atom, Layout::text("")).fenced("(", ")")?;
            *base = Base::Rows { edge: atom.width() };
        }
        match *base {
            Base::Text { .. } if letters.is_some() => atom.place(atom.baseline, 0, &letters?),
            Base::Rows { edge } => {
                let row = if upper { 0 } else { atom.rows.len() - 1 };
                atom.place(row, edge, letters.as_deref().unwrap_or(&text))
            }
            // Only a standalone display can give a script its own row.
            Base::Text { edge } if self.stack_annotations && self.mode == MathMode::Display => {
                let row = if upper {
                    if atom.baseline == 0 {
                        atom.rows.insert(0, String::new());
                        atom.baseline += 1;
                    }
                    atom.baseline - 1
                } else {
                    if atom.baseline + 1 == atom.rows.len() {
                        atom.rows.push(String::new());
                    }
                    atom.baseline + 1
                };
                atom.place(row, edge, &text)
            }
            Base::Text { .. } | Base::Bare => {
                let marker = if upper { '^' } else { '_' };
                let text = if text.graphemes(/*is_extended*/ true).count() == 1 {
                    text
                } else {
                    format!("({text})")
                };
                atom.place(atom.baseline, 0, &format!("{marker}{text}"))
            }
        }
    }
}
