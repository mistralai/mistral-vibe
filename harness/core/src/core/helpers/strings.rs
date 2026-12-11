pub(crate) fn normalized_similarity_score(left: &str, right: &str) -> f64 {
    let left = normalize_for_similarity(left);
    let right = normalize_for_similarity(right);
    if left.is_empty() || right.is_empty() {
        return 0.0;
    }
    if left == right {
        return 1.0;
    }
    if left.contains(&right) || right.contains(&left) {
        return 0.9;
    }
    let max_len = left.chars().count().max(right.chars().count());
    1.0 - edit_distance(&left, &right) as f64 / max_len as f64
}

fn normalize_for_similarity(value: &str) -> String {
    value
        .chars()
        .filter(|character| character.is_ascii_alphanumeric())
        .map(|character| character.to_ascii_lowercase())
        .collect()
}

/// Levenshtein distance over Unicode scalar values. Normalized similarity
/// values are ASCII, so for them this counts bytes and scalar values alike.
pub(crate) fn edit_distance(left: &str, right: &str) -> usize {
    let right: Vec<char> = right.chars().collect();
    let mut previous: Vec<usize> = (0..=right.len()).collect();
    for (row, left_char) in left.chars().enumerate() {
        let mut current = vec![row + 1];
        for (column, right_char) in right.iter().enumerate() {
            let substitution = previous[column] + usize::from(left_char != *right_char);
            current.push(
                substitution
                    .min(previous[column + 1] + 1)
                    .min(current[column] + 1),
            );
        }
        previous = current;
    }
    previous[right.len()]
}

/// Collapses every run of whitespace, line breaks included, into one space, so
/// that text fits on one line of a prompt list.
pub(crate) fn single_line(value: &str) -> String {
    value.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// Replaces each line break with a space and keeps every other character, so
/// that an identifier such as a name or a path fits on one line of a prompt
/// list without changing its text.
pub(crate) fn without_line_breaks(value: &str) -> String {
    value
        .chars()
        .map(|character| match character {
            '\n' | '\r' | '\u{0B}' | '\u{0C}' | '\u{85}' | '\u{2028}' | '\u{2029}' => ' ',
            other => other,
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::{normalized_similarity_score, single_line, without_line_breaks};

    #[test]
    fn single_line_collapses_line_breaks_and_runs_of_spaces() {
        assert_eq!(
            single_line("  Review\n\tcode   now \r\n"),
            "Review code now"
        );
    }

    #[test]
    fn without_line_breaks_keeps_other_whitespace() {
        assert_eq!(
            without_line_breaks("/knowledge/Q3  plans\n/KNOWLEDGE.md"),
            "/knowledge/Q3  plans /KNOWLEDGE.md"
        );
    }

    #[test]
    fn similarity_ignores_ascii_case_and_separators() {
        assert_eq!(normalized_similarity_score("RDE veille", "rde-veille"), 1.0);
    }

    #[test]
    fn similarity_prefers_contained_names() {
        assert_eq!(
            normalized_similarity_score("rde-veille-collecte", "rde-veille"),
            0.9
        );
    }

    #[test]
    fn similarity_rejects_empty_normalized_values() {
        assert_eq!(normalized_similarity_score("---", "rde-veille"), 0.0);
    }
}
