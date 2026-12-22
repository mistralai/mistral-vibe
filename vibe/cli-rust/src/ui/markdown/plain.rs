//! Markdown as the plain text it shows, built from the parsed blocks rather than rendered rows: emphasis and link targets drop, code, rules and tables keep their source shape.

use super::{parse, Block, Item, Sc, IMAGE_PREFIX};

/// The text `source` shows, blocks apart by a blank line. Code shows as rendered: tabs expanded.
pub fn plain(source: &str) -> String {
    let mut out = Vec::new();
    for block in &parse(source) {
        push(&mut out, block, 0);
    }
    out.join("\n\n").trim_matches('\n').to_owned()
}

/// One block's text, nested `indent` columns deep; an empty block adds nothing.
fn push(out: &mut Vec<String>, block: &Block, indent: usize) {
    let text = match block {
        Block::Heading(_, inline) | Block::Paragraph(inline) => chars(inline),
        Block::Quote(inline) => hang(&chars(inline), "> ", "> "),
        Block::Quoted(depth, inner) => {
            let mut rows = Vec::new();
            push(&mut rows, inner, 0);
            let bars = "> ".repeat(*depth);
            let text = rows.join("\n");
            text.lines()
                .map(|line| format!("{bars}{line}").trim_end().to_owned())
                .collect::<Vec<_>>()
                .join("\n")
        }
        Block::Rule => "---".to_owned(),
        Block::Code(_, lines) => lines
            .iter()
            .map(|line| line.iter().map(|span| span.content.as_ref()).collect())
            .collect::<Vec<String>>()
            .join("\n"),
        Block::List { start, items } => list(*start, items, indent),
        Block::Table { headers, rows, .. } => table(headers, rows),
    };
    if !text.trim().is_empty() {
        out.push(text);
    }
}

/// A list, numbered or bulleted; an item's later lines and nested blocks hang under its text, past its marker.
fn list(start: Option<u64>, items: &[Item], indent: usize) -> String {
    let indent = " ".repeat(indent);
    let mut rows = Vec::new();
    for (index, item) in items.iter().enumerate() {
        let marker = match start {
            Some(start) => format!("{}. ", start + index as u64),
            None => "- ".to_owned(),
        };
        let lead = format!("{indent}{marker}");
        let width = lead.chars().count();
        let mut text = chars(&item.inline);
        if let Some(checked) = item.checked {
            text.insert_str(0, if checked { "[x] " } else { "[ ] " });
        }
        // An item holding only a block still shows its marker.
        rows.push(match text.trim().is_empty() {
            true => lead.trim_end().to_owned(),
            false => hang(&text, &lead, &" ".repeat(width)),
        });
        let pad = " ".repeat(width);
        for child in &item.children {
            match child {
                Block::Heading(_, inline) | Block::Paragraph(inline) => {
                    let text = chars(inline);
                    if !text.trim().is_empty() {
                        rows.push(hang(&text, &pad, &pad));
                    }
                }
                Block::Quote(inline) => {
                    let text = chars(inline);
                    if !text.trim().is_empty() {
                        let bar = format!("{pad}> ");
                        rows.push(hang(&text, &bar, &bar));
                    }
                }
                Block::Quoted(..) => {
                    let mut quoted = Vec::new();
                    push(&mut quoted, child, 0);
                    rows.extend(quoted.iter().map(|text| hang(text, &pad, &pad)));
                }
                _ => push(&mut rows, child, width),
            }
        }
    }
    rows.join("\n")
}

/// A table as pipe rows: the header's separator, every row as wide as the header, a `|` in a cell escaped.
fn table(headers: &[Vec<Sc>], rows: &[Vec<Vec<Sc>>]) -> String {
    let columns = headers.len();
    let row = |cells: &[Vec<Sc>]| {
        let mut cells: Vec<String> = cells
            .iter()
            .map(|cell| chars(cell).replace('|', "\\|"))
            .collect();
        cells.resize(columns.max(cells.len()), String::new());
        format!("| {} |", cells.join(" | "))
    };
    let mut out = vec![row(headers), format!("|{}", "---|".repeat(columns))];
    out.extend(rows.iter().map(|cells| row(cells)));
    out.join("\n")
}

/// A styled run's text, an image down to its alt text.
fn chars(inline: &[Sc]) -> String {
    let text: String = inline.iter().map(|(c, _, _)| *c).collect();
    text.replace(IMAGE_PREFIX, "")
}

/// `text` with `first` before its first line and `rest` before the others.
fn hang(text: &str, first: &str, rest: &str) -> String {
    let lines: Vec<String> = text
        .lines()
        .enumerate()
        .map(|(index, line)| format!("{}{line}", if index == 0 { first } else { rest }))
        .collect();
    lines.join("\n")
}
