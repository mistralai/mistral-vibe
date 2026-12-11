//! TeX spacing, scripts, operators, nested fractions, stretched delimiters and environments.

use vibe_rs::ui::markdown::render;

fn shown(source: &str) -> String {
    render(source, 80)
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
fn inline_math_follows_tex_spacing_and_scripts() {
    let cases: &[(&str, &str)] = &[
        (r"e^{-x^2}", "e^(-x²)"),
        (r"a_{i,j}", "aᵢ,ⱼ"),
        (r"\partial f / \partial x", "∂f/∂x"),
        (r"\alpha \beta", "αβ"),
        (r"\sin^2 x", "sin² x"),
        (r"\log_2 n", "log₂ n"),
        (r"O(n \log n)", "O(n log n)"),
        (r"x^\prime", "x′"),
        (r"90^\circ", "90°"),
        (r"A^T", "Aᵀ"),
        (r"A^\top", "Aᵀ"),
        (r"\left( x \right)", "(x)"),
        (r"\big( x \big)", "(x)"),
        (r"\langle u, v \rangle", "⟨u, v⟩"),
        (r"\lfloor x \rfloor", "⌊x⌋"),
        (r"\sqrt[3]{x}", "∛(x)"),
        (r"\text{if } x > 0", "if x > 0"),
        (r"\operatorname{argmax}_x f", "argmaxₓ f"),
        (r"\binom{n}{k}", "(n choose k)"),
        (r"\det A", "det A"),
        (r"a \bmod b", "a mod b"),
        (r"a \equiv b \pmod n", "a ≡ b (mod n)"),
        (r"\nabla f", "∇f"),
        (r"\int_0^1 x\,dx", "∫₀¹ x dx"),
        (r"\overline{AB}", "A̅B̅"),
        (r"\mathbb{E}[X]", "𝔼[X]"),
        (r"\mathcal{O}(n)", "𝒪(n)"),
        (r"P(A \mid B)", "P(A ∣ B)"),
        (r"\neg p \land q", "¬p ∧ q"),
        (r"\displaystyle\sum_i x_i", "∑ᵢ xᵢ"),
        (r"\arg\max", "arg max"),
        (r"\lim_{x \to 0} f(x)", "lim_(x → 0) f(x)"),
        (r"\limsup", "lim sup"),
        (r"\color{red}{x}", "x"),
        (r"\boldsymbol{\alpha}", "α"),
        (r"\# \therefore \longrightarrow", "# ∴ ⟶"),
        (r"e^{i\pi}", "e^(iπ)"),
        (r"x^{\alpha}", "xᵅ"),
        (r"\int(f+g) + \sum(a_i)", "∫(f+g) + ∑(aᵢ)"),
        (r"x^* \ne \theta^*", "x* ≠ θ*"),
        (r"2^{2^n} \ne 2^{2n}", "2^(2ⁿ) ≠ 2²ⁿ"),
        (r"x_{i_j}", "x_(iⱼ)"),
        (r"\sin\theta + \cos(x)", "sin θ + cos(x)"),
    ];
    for (source, expected) in cases {
        assert_eq!(shown(&format!("${source}$")), *expected, "{source}");
    }
}

#[test]
fn display_math_lays_out_like_tex() {
    let cases: &[(&str, &[&str])] = &[
        (
            r"\begin{pmatrix} a & b \\ c & d \end{pmatrix}^{-1}",
            &[r"⎛ a  b ⎞⁻¹", r"⎝ c  d ⎠"],
        ),
        (
            r"\begin{pmatrix} 1 \\ 2 \end{pmatrix}_x",
            &[r"⎛ 1 ⎞", r"⎝ 2 ⎠ₓ"],
        ),
        (r"\left(\frac{a}{b}\right)^2", &[r"⎛a⎞²", r"⎜─⎟", r"⎝b⎠"]),
        (r"{}^{14}_{6}C", &[r"¹⁴₆C"]),
        (r"\sum_{k=0}^{n} e^{i\pi k}", &[r" n  iπk", r" ∑ e", r"k=0"]),
        (r"\frac{a}{b}^2", &[r"⎛a⎞²", r"⎜─⎟", r"⎝b⎠"]),
        (
            r"\left\{ x \;\middle|\; \frac{x}{2} > 1 \right\}",
            &[r"⎧    x    ⎫", r"⎨x | ─ > 1⎬", r"⎩    2    ⎭"],
        ),
        (r"e^{i\pi} + 1 = 0", &[r" iπ", r"e   + 1 = 0"]),
        (r"\frac{\partial E}{\partial t}", &[r"∂E", r"──", r"∂t"]),
        (
            r"\frac{\frac{a}{b}}{c}",
            &[r" a", r" ─", r" b", r"───", r" c"],
        ),
        (
            r"\frac{1}{1 + \frac{1}{x}}",
            &[r"   1", r"───────", r"     1", r" 1 + ─", r"     x"],
        ),
        (r"\sqrt{\frac{a}{b}}", &[r" ⎛a⎞", r"√⎜─⎟", r" ⎝b⎠"]),
        (
            r"\sum_{i=1}^{n} \frac{1}{i}",
            &[r" n  1", r" ∑  ─", r"i=1 i"],
        ),
        (
            r"\lim_{n \to \infty} \left(1 + \frac{1}{n}\right)^n = e",
            &[r"      ⎛    1⎞ⁿ", r" lim  ⎜1 + ─⎟  = e", r"n → ∞ ⎝    n⎠"],
        ),
        (r"\prod_{k=1}^{n} k = n!", &[r" n", r" ∏ k = n!", r"k=1"]),
        (
            r"\begin{bmatrix} 1 & 0 \\ 0 & 1 \end{bmatrix}",
            &[r"⎡ 1  0 ⎤", r"⎣ 0  1 ⎦"],
        ),
        (
            r"\begin{vmatrix} a & b \\ c & d \end{vmatrix}",
            &[r"│ a  b │", r"│ c  d │"],
        ),
        (
            r"\begin{matrix} a & b \\ c & d \end{matrix}",
            &[r"a  b", r"c  d"],
        ),
        (
            r"|x| = \begin{cases} x & \text{if } x \ge 0 \\ -x & \text{otherwise} \end{cases}",
            &[r"|x| = ⎧ x   if x ≥ 0", r"      ⎩ -x  otherwise"],
        ),
        (
            r"\begin{align} a &= b \\ c &= d \end{align}",
            &[r"a = b", r"c = d"],
        ),
        (
            r"\begin{array}{cc} a & b \\ c & d \end{array}",
            &[r"a  b", r"c  d"],
        ),
        (
            r"\binom{n}{k} = \frac{n!}{k!(n-k)!}",
            &[r"⎛n⎞      n!", r"⎝k⎠ = ────────", r"      k!(n-k)!"],
        ),
        (
            r"\hat{\theta} = \arg\max_\theta L(\theta)",
            &[r"θ̂ = arg max L(θ)", r"         θ"],
        ),
        (
            r"\sum_{n=1}^{\infty} \frac{1}{n^2} = \frac{\pi^2}{6}",
            &[r" ∞  1    π²", r" ∑  ── = ──", r"n=1 n²   6"],
        ),
        (
            r"\int_{-\infty}^{\infty} e^{-x^2}\,dx = \sqrt{\pi}",
            &[r"∞  -x²", r"∫ e    dx = √(π)", r"-∞"],
        ),
        (r"\overbrace{a+b}^{c}", &[r" c", r"┌┴┐", r"a+b"]),
        (
            r"\det \begin{pmatrix} a & b \\ c & d \end{pmatrix} = ad - bc",
            &[r"det ⎛ a  b ⎞ = ad - bc", r"    ⎝ c  d ⎠"],
        ),
        (
            r"\text{Attention}(Q,K,V) = \text{softmax}\left(\frac{QK^T}{\sqrt{d_k}}\right)V",
            &[
                r"                          ⎛ QKᵀ ⎞",
                r"Attention(Q,K,V) = softmax⎜─────⎟V",
                r"                          ⎝√(dₖ)⎠",
            ],
        ),
        (
            r"\oint_C \mathbf{F} \cdot d\mathbf{r}",
            &[r"∮ F · dr", r"C"],
        ),
        (
            r"\lim_{h \to 0} \frac{f(x+h) - f(x)}{h}",
            &[
                r"     f(x+h) - f(x)",
                r" lim ─────────────",
                r"h → 0      h",
            ],
        ),
        (
            r"\sum_{\substack{i=1 \\ i \ne j}}^n a_i",
            &[r"  n", r"  ∑  aᵢ", r" i=1", r"i ≠ j"],
        ),
        (
            r"\frac{\partial^2 u}{\partial t^2} = c^2 \nabla^2 u",
            &[r"∂²u", r"─── = c²∇²u", r"∂t²"],
        ),
    ];
    for (source, expected) in cases {
        assert_eq!(
            shown(&format!("$$\n{source}\n$$")),
            expected.join("\n"),
            "{source}"
        );
    }
}

#[test]
fn a_display_inside_a_list_keeps_scripts_on_one_row() {
    assert_eq!(shown("- $$e^{i\\pi} + 1 = 0$$"), "• e^(iπ) + 1 = 0");
}

#[test]
fn a_script_on_any_unclosed_tall_base_brackets_the_base() {
    for source in [
        r"{x\frac{a}{b}}^2",
        r"{2\left(\frac{a}{b}\right)}^2",
        r"\mathbf{2\left(\frac{a}{b}\right)}^2",
        r"\begin{matrix}a\\b\end{matrix}^2",
        r"\left\langle\frac{a}{b}\right\rangle^2",
    ] {
        let shown = shown(&format!("$$\n{source}\n$$"));
        assert!(
            shown.lines().next().is_some_and(|row| row.ends_with("⎞²")),
            "{source} became\n{shown}"
        );
    }
}

#[test]
fn an_empty_environment_under_an_annotation_stays_as_written() {
    for source in [
        r"\overset{a}\begin{aligned}\end{aligned}",
        r"\sqrt\begin{aligned}\end{aligned}",
    ] {
        assert!(shown(&format!("$$\n{source}\n$$")).contains(r"\begin{aligned}"));
    }
}
