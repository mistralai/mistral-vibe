//! TeX math in answers renders as Unicode text; code, links, prices and shell variables stay as written.

use vibe_rs::ui::markdown::{command_result, render};

fn shown(source: &str) -> String {
    shown_at(source, 80)
}

fn shown_at(source: &str, width: u16) -> String {
    render(source, width)
        .iter()
        .map(|line| {
            let text: String = line.spans.iter().map(|s| s.content.as_ref()).collect();
            text.strip_prefix("  ")
                .unwrap_or(&text)
                .trim_end()
                .to_owned()
        })
        .collect::<Vec<_>>()
        .join("\n")
        .trim_matches('\n')
        .to_owned()
}

#[test]
fn inline_math_renders_as_unicode() {
    let cases: &[(&str, &str)] = &[
        ("$n = 42$", "n = 42"),
        (r"$\alpha^2 + \beta_{10}$", "α² + β₁₀"),
        (r"\(x \le \infty\)", "x ≤ ∞"),
        (r"$\sqrt{x^2+y^2}$", "√(x²+y²)"),
        (r"$\mathbb{R}^n$", "ℝⁿ"),
        (r"$\frac{a}{b}$", "((a)/(b))"),
    ];
    for (source, expected) in cases {
        assert_eq!(shown(source), *expected, "{source}");
    }
}

#[test]
fn dollar_text_that_is_not_math_stays_as_written() {
    let cases: &[&str] = &[
        "It costs $5 and $10.",
        "Run `echo $HOME` now.",
        "Set $PATH and $HOME.",
        "Copy $HOME/$USER there.",
        "Use ${HOME} or $(pwd).",
        r"Escaped \$x\$ stays.",
        "```\nlet price = $a$;\n```",
        "    indented $x$ code",
        "[$x$ link](https://example.com)",
    ];
    for source in cases {
        let shown = shown(source);
        assert!(shown.contains('$'), "{source} became {shown}");
    }
}

#[test]
fn unknown_tex_stays_as_written() {
    assert_eq!(shown(r"$\foo{x}$"), r"$\foo{x}$");
    assert_eq!(shown(r"$\foo{a&amp;b}$"), r"$\foo{a&b}$");
}

#[test]
fn display_math_takes_its_own_lines() {
    let shown = shown("Then:\n$$\nx^{2n} \\ge 0\n$$\nDone.");
    assert_eq!(shown, "Then:\nx²ⁿ ≥ 0\nDone.");
}

#[test]
fn display_fraction_stacks() {
    let shown = shown("$$\\frac{a+b}{c}$$");
    assert_eq!(shown, "a+b\n───\n c");
}

#[test]
fn a_display_too_wide_for_the_terminal_stays_as_written() {
    let source = "$$\\frac{a+b+c+d+e+f+g+h}{x}$$";
    assert_eq!(shown_at(source, 80).lines().count(), 3);
    assert_eq!(shown_at(source, 10).replace('\n', ""), source);
}

#[test]
fn ui_text_with_escaped_parentheses_keeps_them() {
    let text: String = command_result(r"Kept 1 item: in use \(target\).", 80)
        .iter()
        .flat_map(|line| line.spans.iter().map(|s| s.content.to_string()))
        .collect();
    assert!(text.contains("in use (target)."), "{text}");
}

#[test]
fn an_unclosed_display_leaves_the_rest_of_the_answer_formatted() {
    let shown = shown("$$\nx^2\n\n```rust\nfn main() {}\n```\n\n# Heading\n\n**bold**");
    assert!(!shown.contains("```"), "{shown}");
    assert!(!shown.contains("# Heading"), "{shown}");
    assert!(!shown.contains("**"), "{shown}");
}

#[test]
fn a_display_closer_followed_by_text_is_not_math_and_breaks_nothing() {
    let shown = shown("$$\nx^2\n$$ is the value\n\n**bold**");
    assert!(shown.contains("x^2"), "{shown}");
    assert!(!shown.contains("**"), "{shown}");
}

#[test]
fn display_math_after_a_list_marker_or_quote_bar_renders() {
    assert!(shown("1. $$\n\\alpha\n$$").contains('α'));
    assert!(shown("> $$\\alpha^2$$").contains("α²"));
    assert!(shown("- see\n\n  $$\n  \\beta\n  $$").contains('β'));
}

#[test]
fn an_unrendered_display_in_a_list_reads_as_before() {
    let shown = shown("- a\n\n  $$\n  \\unknown{x}\n  $$");
    assert!(shown.contains("$$ \\unknown{x} $$"), "{shown}");
}

#[test]
fn an_escaped_bracket_does_not_stop_later_math() {
    assert!(shown(r"Path C:\[foo] and C:\(\alpha\)").contains('α'));
}

#[test]
fn text_after_a_display_starts_its_own_line() {
    assert_eq!(shown("Then\n$$x^2$$\nafter"), "Then\nx²\nafter");
}

#[test]
fn a_multi_line_display_in_a_quote_reads_as_before() {
    let shown = shown("> $$\n> \\alpha\n> $$");
    assert!(shown.contains("$$ \\alpha $$"), "{shown}");
}

#[test]
fn a_marker_running_into_the_opener_is_not_a_list() {
    for source in ["-$$x^2$$", "1.$$x^2$$"] {
        assert_eq!(shown(source).lines().count(), 1, "{source}");
    }
}

#[test]
fn text_beside_math_keeps_entities_and_escapes_decoded() {
    assert_eq!(
        shown(r"Tom &amp; Jerry \* paid $x^2$"),
        "Tom & Jerry * paid x²"
    );
}

#[test]
fn a_display_never_closes_across_a_blank_line() {
    let shown = shown("$$ is the shell pid\n\nThen:\n\n$$\nx^2\n$$");
    assert!(shown.contains("$$ is the shell pid"), "{shown}");
    assert!(shown.contains("x²"), "{shown}");
}

#[test]
fn a_shell_pid_dollar_pair_leaves_later_formulas_alone() {
    let list = shown("Bash:\n\n- $$ is the PID\n- $? is the status\n\nArea:\n\n$$\n\\pi r^2\n$$");
    assert!(
        list.contains("$$ is the PID") && list.ends_with("πr²"),
        "{list}"
    );
    let prose = shown("$$ is the shell PID.\n\nThe energy is\n\n$$\nE = mc^2\n$$\n\nDone.");
    assert_eq!(
        prose,
        "$$ is the shell PID.\n\nThe energy is\n\nE = mc²\n\nDone."
    );
}

#[test]
fn unclosed_display_openers_scan_in_linear_time() {
    let start = std::time::Instant::now();
    shown(&"$$ x\n".repeat(40_000));
    shown(&"\\[ x\n".repeat(40_000));
    shown(&"\\(a ".repeat(50_000));
    shown(&"\\[ x\na \\[ y\n".repeat(20_000));
    shown(&"\\[x \\\\]\n".repeat(25_000));
    shown(&"\\[x `\\]`\n".repeat(20_000));
    shown(&("\\[ x\n".repeat(20_000) + "`\\]`\n\\\\]"));
    shown(&"> $$\n> x\n> $$\n\n".repeat(12_000));
    // Quadratic scanning took minutes here; linear takes well under a second, even unoptimized.
    assert!(start.elapsed() < std::time::Duration::from_secs(10));
}

#[test]
fn prices_with_the_dollar_after_the_number_stay_as_written() {
    for source in [
        "Prix : 5$, 10$, 15$.",
        "It is 5$/mo or 10$/mo.",
        "Range 5$-10$ ok",
    ] {
        assert_eq!(shown(source), source);
    }
}

#[test]
fn a_formula_right_after_a_number_still_renders() {
    assert_eq!(
        shown(r"A rate of 10$^{-3}$ s and 2$^n$ subsets."),
        "A rate of 10⁻³ s and 2ⁿ subsets."
    );
    assert_eq!(
        shown(r"A 3$\times$3 matrix and the 2$n$-th term."),
        "A 3×3 matrix and the 2n-th term."
    );
}

#[test]
fn a_closer_cut_by_the_lookahead_window_still_closes_a_later_formula() {
    let shown = shown(&format!("\\({}\\(y\\)", "a".repeat(4092)));
    assert!(shown.ends_with('y'), "{}", &shown[shown.len() - 10..]);
}

#[test]
fn a_multi_byte_character_at_the_lookahead_window_end_does_not_panic() {
    for length in 4080..4100 {
        shown(&format!(
            "\\( \\( {}é{}",
            "a".repeat(length),
            "b".repeat(10)
        ));
    }
}

#[test]
fn display_dollars_inside_a_sentence_render_inline_when_they_hold_tex() {
    let cases: &[(&str, &str)] = &[
        (
            r"The ratio $$\frac{a}{b}$$ is clipped.",
            "The ratio ((a)/(b)) is clipped.",
        ),
        (
            r"- clip $$\frac{\pi}{\pi_{old}}$$ to $$1 \pm \epsilon$$",
            "• clip ((π)/(π_(old))) to 1 ± ϵ",
        ),
        (r"$$\alpha^2$$ is the area", "α² is the area"),
        ("Keep $$r_t$$ near one.", "Keep rₜ near one."),
    ];
    for (source, expected) in cases {
        assert_eq!(shown(source), *expected, "{source}");
    }
    for source in [
        "Bash keeps $$ as the PID, so kill $$ ends it.",
        "Run `echo $$` and $$ again.",
        "Compare $$x$$ with $$y$$.",
        "The shell's $$ expands in my_script before the next $$ runs.",
        "Both $$ go to x^2 and $$ is the PID.",
        r"Both $$ log to C:\Users and $$ is the PID.",
        r"The ratio $$\unknown{a}$$ stays.",
        "Then $$\n\\alpha\n$$ spans lines.",
    ] {
        assert!(shown(source).contains("$$"), "{source}");
    }
}
