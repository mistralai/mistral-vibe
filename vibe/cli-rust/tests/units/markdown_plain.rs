//! `markdown::plain`: the text an answer shows, built from its parsed blocks.

use vibe_rs::ui::markdown::plain;

#[test]
fn each_markdown_shape_copies_as_its_plain_source() {
    let cases: &[(&str, &str, &str)] = &[
        (
            "emphasis drops",
            "Some **bold** and `code`.",
            "Some bold and code.",
        ),
        (
            "a link keeps its text",
            "See [the docs](https://example.com).",
            "See the docs.",
        ),
        ("an image keeps its alt text", "![a cat](cat.png)", "a cat"),
        ("a soft break joins the paragraph", "one\ntwo", "one two"),
        (
            "a nested list indents",
            "- a\n  - b\n- c",
            "- a\n  - b\n- c",
        ),
        (
            "tasks keep their state and nesting",
            "- [x] **build**\n  - [ ] ship",
            "- [x] build\n  - [ ] ship",
        ),
        (
            "a numbered list keeps its start",
            "3. three\n4. four",
            "3. three\n4. four",
        ),
        (
            "an item's hard break hangs under it",
            "- a  \n  b",
            "- a\n  b",
        ),
        ("code keeps its lines", "```\nx │ y\n  z\n```", "x │ y\n  z"),
        (
            "a quote's hard break stays quoted",
            "> one  \n> two",
            "> one\n> two",
        ),
        ("a rule", "a\n\n---\n\nb", "a\n\n---\n\nb"),
        (
            "a table escapes pipes and pads rows",
            "| a | b |\n|---|---|\n| `x\\|y` |\n",
            "| a | b |\n|---|---|\n| x\\|y |  |",
        ),
        (
            "an empty fence adds no blank lines",
            "a\n\n```\n```\n\nb",
            "a\n\nb",
        ),
        (
            "an empty heading adds no blank lines",
            "a\n\n#\n\nb",
            "a\n\nb",
        ),
        (
            "a leading code line keeps its indent",
            "```\n  x\n```",
            "  x",
        ),
        ("a list nests past a number", "1. a\n   - b", "1. a\n   - b"),
        (
            "an item holding only code keeps its marker",
            "- ```\n  x\n  ```",
            "-\nx",
        ),
    ];
    for (name, source, expected) in cases {
        assert_eq!(plain(source), *expected, "{name}");
    }
}
