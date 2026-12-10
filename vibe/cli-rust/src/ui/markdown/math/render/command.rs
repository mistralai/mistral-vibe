//! TeX commands: operators, fractions, roots, delimiters and symbols.

use super::script::script_letters;
use super::structured::AnnotationPosition;
use super::symbols::{delimiter, operator, symbol, Limits};
use super::{Layout, MathMode, MathParser, SequenceEnd, MAX_COLUMNS};

impl MathParser<'_> {
    pub(super) fn command(&mut self) -> Option<Layout> {
        let length = self
            .remaining
            .bytes()
            .take_while(u8::is_ascii_alphabetic)
            .count();
        if length == 0 {
            return match self.take()? {
                ',' | ';' | ':' | '>' | ' ' => Some(Layout::text(" ")),
                '!' => Some(Layout::text("")),
                ch @ ('%' | '{' | '}' | '#' | '&' | '_' | '$') => {
                    Some(Layout::text(ch.to_string()))
                }
                '|' => Some(Layout::text("‖")),
                _ => None,
            };
        }
        let name = &self.remaining[..length];
        self.remaining = &self.remaining[length..];
        if let Some((text, limits)) = operator(name) {
            return self.operator(text, limits);
        }
        match name {
            "begin" | "boxed" | "underset" | "overset" | "underbrace" | "overbrace"
            | "substack" => self.structured_command(name),
            "frac" | "dfrac" | "tfrac" | "cfrac" => self.fraction(false),
            "binom" | "dbinom" | "tbinom" => self.fraction(true),
            "sqrt" => self.root(),
            "operatorname" => {
                let stacked = self.remaining.starts_with('*');
                self.remaining = self.remaining.trim_start_matches('*');
                let text = self.raw_text()?;
                let limits = if stacked {
                    Limits::Stacked
                } else {
                    Limits::Beside
                };
                self.operator(&text, limits)
            }
            "pmod" => {
                let argument = self.argument()?;
                Some(Layout::text(format!(" (mod {})", argument.single()?)))
            }
            "left" => {
                let open = self.delimiter_argument()?;
                let inner = self.sequence(SequenceEnd::Right)?;
                self.remaining = self.remaining.strip_prefix(r"\right")?;
                let close = self.delimiter_argument()?;
                inner.fenced(open, close)
            }
            "right" | "middle" | "big" | "Big" | "bigg" | "Bigg" | "bigl" | "bigr" | "bigm"
            | "Bigl" | "Bigr" | "Bigm" | "biggl" | "biggr" | "Biggl" | "Biggr" => {
                self.delimiter_argument().map(Layout::text)
            }
            "quad" | "qquad" => Some(Layout::text(" ")),
            "displaystyle" | "textstyle" | "scriptstyle" | "limits" | "nolimits" => {
                Some(Layout::text(""))
            }
            _ => self
                .font_command(name)
                .or_else(|| symbol(name).map(Layout::text)),
        }
    }

    fn operator(&mut self, text: &str, limits: Limits) -> Option<Layout> {
        let stacked = match limits {
            Limits::Beside => false,
            Limits::Stacked => true,
            Limits::Integral => self.mode == MathMode::Display,
        };
        if self.stack_annotations && stacked {
            return self.display_operator(text);
        }
        Some(Layout::text(text))
    }

    fn fraction(&mut self, binomial: bool) -> Option<Layout> {
        let numerator = self.compact_argument()?;
        let denominator = self.compact_argument()?;
        if self.mode == MathMode::Inline || self.in_script {
            let (numerator, denominator) = (numerator.single()?, denominator.single()?);
            return Some(Layout::text(if binomial {
                format!("({numerator} choose {denominator})")
            } else {
                format!("(({numerator})/({denominator}))")
            }));
        }
        if binomial {
            return denominator
                .annotated(numerator, AnnotationPosition::Above)?
                .fenced("(", ")");
        }
        // A longer outer bar keeps a nested fraction's bar inside the numerator or denominator.
        let nested = numerator.rows.len() + denominator.rows.len() > 2;
        let width = numerator.width().max(denominator.width()).max(1) + 2 * usize::from(nested);
        if width > MAX_COLUMNS {
            return None;
        }
        Layout::text("─".repeat(width))
            .annotated(denominator, AnnotationPosition::Below)?
            .annotated(numerator, AnnotationPosition::Above)
    }

    fn root(&mut self) -> Option<Layout> {
        let mut sign = "√".to_owned();
        if let Some(rest) = self.remaining.trim_start().strip_prefix('[') {
            let (index, rest) = rest.split_once(']')?;
            self.remaining = rest;
            sign = match index.trim() {
                "3" => "∛".to_owned(),
                "4" => "∜".to_owned(),
                index => format!("{}√", script_letters(index, /*upper*/ true)?),
            };
        }
        let radicand = self.compact_argument()?;
        match radicand.single() {
            Some(radicand) => Some(Layout::text(format!("{sign}({radicand})"))),
            None => Layout::text(sign).join(radicand.fenced("(", ")")?),
        }
    }

    fn delimiter_argument(&mut self) -> Option<&'static str> {
        self.remaining = self.remaining.trim_start();
        Some(match self.take()? {
            '.' => "",
            '(' => "(",
            ')' => ")",
            '[' => "[",
            ']' => "]",
            '|' => "|",
            '<' => "⟨",
            '>' => "⟩",
            '\\' => {
                let length = self
                    .remaining
                    .bytes()
                    .take_while(u8::is_ascii_alphabetic)
                    .count()
                    .max(/*other*/ 1);
                let (name, remaining) = self.remaining.split_at_checked(length)?;
                self.remaining = remaining;
                delimiter(name)?
            }
            _ => return None,
        })
    }
}
