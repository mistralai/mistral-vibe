//! What may open or close a formula: escapes, block prefixes, prices and shell variables.

/// `$5 and $10` or `$PATH`: dollars around a bare number or an all-caps name are not math.
pub(super) fn is_money_or_variable(formula: &str) -> bool {
    formula != "0"
        && formula.starts_with(|ch: char| ch.is_ascii_digit())
        && !formula.contains(['\\', '^', '_', '=', '+', '-', '*', '/', '<', '>'])
        || formula.len() > 1 && formula.chars().all(|ch| ch.is_ascii_uppercase())
}

/// A `$$` pair inside a sentence reads as inline math when it holds a TeX command or a
/// spaceless `r_t`/`x^2`; prose between two shell `$$` (`my_script`) has neither.
pub(super) fn is_inline_tex(open: &str, formula: &str) -> bool {
    let command = formula
        .split('\\')
        .skip(1)
        .any(|rest| rest.starts_with(char::is_alphabetic));
    let script = formula.contains(['^', '_']) && !formula.contains(char::is_whitespace);
    open == "$$" && !formula.contains('\n') && (command || script)
}

/// Only list markers and quote bars precede the opener: the display starts its block's content.
pub(super) fn is_block_prefix(prefix: &str) -> bool {
    let mut rest = prefix.trim_start();
    while !rest.is_empty() {
        let digits = rest.len() - rest.trim_start_matches(|c: char| c.is_ascii_digit()).len();
        let marker = match rest[digits..].chars().next() {
            Some('.' | ')') if digits > 0 => digits + 1,
            Some('-' | '*' | '+') if digits == 0 => 1,
            Some('>') if digits == 0 => 1,
            _ => return false,
        };
        let after = &rest[marker..];
        // Only a quote bar may run straight into the opener; a list marker needs a space.
        if !rest.starts_with('>') && !after.starts_with(char::is_whitespace) {
            return false;
        }
        rest = after.trim_start();
    }
    true
}

pub(super) fn escaped(input: &str, offset: usize) -> bool {
    input[..offset]
        .bytes()
        .rev()
        .take_while(|byte| *byte == b'\\')
        .count()
        % 2
        == 1
}

/// `5$,` is a price written in the French or Canadian way, not an opener.
pub(super) fn is_trailing_price(before: &str, after: &str) -> bool {
    before.ends_with(|ch: char| ch.is_ascii_digit())
        && after.chars().next().is_none_or(|ch| {
            ch.is_whitespace() || ch.is_ascii_punctuation() && !"\\^_".contains(ch)
        })
}

/// Where each blank line starts: a blank line ends a Markdown block.
pub(super) fn blank_line_starts(input: &str) -> Vec<usize> {
    let mut line = 0;
    input
        .split_inclusive('\n')
        .filter_map(|text| {
            let start = line;
            line += text.len();
            text.trim().is_empty().then_some(start)
        })
        .collect()
}
