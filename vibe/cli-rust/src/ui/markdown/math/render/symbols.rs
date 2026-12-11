//! TeX symbol and delimiter names to their Unicode characters.

pub(super) fn symbol(name: &str) -> Option<&'static str> {
    Some(match name {
        "alpha" => "α",
        "beta" => "β",
        "gamma" => "γ",
        "delta" => "δ",
        "epsilon" => "ϵ",
        "varepsilon" => "ε",
        "zeta" => "ζ",
        "eta" => "η",
        "theta" => "θ",
        "vartheta" => "ϑ",
        "iota" => "ι",
        "kappa" => "κ",
        "varkappa" => "ϰ",
        "lambda" => "λ",
        "mu" => "μ",
        "nu" => "ν",
        "xi" => "ξ",
        "pi" => "π",
        "varpi" => "ϖ",
        "rho" => "ρ",
        "varrho" => "ϱ",
        "sigma" => "σ",
        "varsigma" => "ς",
        "tau" => "τ",
        "upsilon" => "υ",
        "phi" => "ϕ",
        "varphi" => "φ",
        "chi" => "χ",
        "psi" => "ψ",
        "omega" => "ω",
        "Gamma" => "Γ",
        "Delta" => "Δ",
        "Theta" => "Θ",
        "Lambda" => "Λ",
        "Xi" => "Ξ",
        "Pi" => "Π",
        "Sigma" => "Σ",
        "Upsilon" => "Υ",
        "Phi" => "Φ",
        "Psi" => "Ψ",
        "Omega" => "Ω",
        "infty" => "∞",
        "partial" => "∂",
        "nabla" => "∇",
        "hbar" => "ℏ",
        "ell" => "ℓ",
        "Re" => "ℜ",
        "Im" => "ℑ",
        "aleph" => "ℵ",
        "imath" => "ı",
        "jmath" => "ȷ",
        "prime" => "′",
        "angle" => "∠",
        "dagger" => "†",
        "ddagger" => "‡",
        "pm" => "±",
        "mp" => "∓",
        "times" => "×",
        "cdot" => "·",
        "div" => "÷",
        "circ" => "∘",
        "bullet" => "∙",
        "oplus" => "⊕",
        "otimes" => "⊗",
        "odot" => "⊙",
        "le" | "leq" => "≤",
        "ge" | "geq" => "≥",
        "ne" | "neq" => "≠",
        "approx" => "≈",
        "propto" => "∝",
        "sim" => "∼",
        "simeq" => "≃",
        "cong" => "≅",
        "lesssim" => "≲",
        "gtrsim" => "≳",
        "ll" => "≪",
        "gg" => "≫",
        "perp" => "⊥",
        "parallel" => "∥",
        "equiv" => "≡",
        "in" => "∈",
        "notin" => "∉", // codespell:ignore notin
        "ni" => "∋",
        "subset" => "⊂",
        "subseteq" => "⊆",
        "supset" => "⊃",
        "supseteq" => "⊇",
        "cup" => "∪",
        "cap" => "∩",
        "setminus" => "∖",
        "emptyset" | "varnothing" => "∅",
        "land" | "wedge" => "∧",
        "lor" | "vee" => "∨",
        "neg" | "lnot" => "¬",
        "top" => "⊤",
        "bot" => "⊥",
        "forall" => "∀",
        "exists" => "∃",
        "nexists" => "∄",
        "to" | "rightarrow" => "→",
        "leftarrow" => "←",
        "leftrightarrow" => "↔",
        "mapsto" => "↦",
        "uparrow" => "↑",
        "downarrow" => "↓",
        "updownarrow" => "↕",
        "Leftarrow" | "impliedby" => "⇐",
        "Rightarrow" | "implies" => "⇒",
        "Leftrightarrow" | "iff" => "⇔",
        "ldots" | "dots" => "…",
        "mid" => "∣",
        "nmid" => "∤",
        "star" => "⋆",
        "ast" => "∗",
        "therefore" => "∴",
        "because" => "∵",
        "longrightarrow" => "⟶",
        "longleftarrow" => "⟵",
        "longleftrightarrow" => "⟷",
        "Longrightarrow" => "⟹",
        "Longleftarrow" => "⟸",
        "Longleftrightarrow" => "⟺",
        "longmapsto" => "⟼",
        "hookrightarrow" => "↪",
        "rightleftharpoons" => "⇌",
        "triangle" => "△",
        "square" | "Box" => "□",
        "diamond" => "⋄",
        "checkmark" => "✓",
        "degree" => "°",
        "colon" => ":",
        "leqslant" => "⩽",
        "geqslant" => "⩾",
        "prec" => "≺",
        "succ" => "≻",
        "preceq" => "⪯",
        "succeq" => "⪰",
        "doteq" => "≐",
        "models" => "⊨",
        "vdash" => "⊢",
        "complement" => "∁",
        "sqcup" => "⊔",
        "wp" => "℘",
        "cdots" => "⋯",
        "vdots" => "⋮",
        "ddots" => "⋱",
        _ => return delimiter(name),
    })
}

/// Where an operator's limits go in a standalone display.
#[derive(Clone, Copy, PartialEq)]
pub(super) enum Limits {
    Beside,
    Stacked,
    Integral,
}

const NAMED: &[&str] = &[
    "sin", "cos", "tan", "cot", "sec", "csc", "sinh", "cosh", "tanh", "coth", "arcsin", "arccos",
    "arctan", "log", "ln", "lg", "exp", "deg", "dim", "ker", "arg", "mod",
];
const NAMED_STACKED: &[&str] = &[
    "lim", "max", "min", "sup", "inf", "det", "gcd", "Pr", "argmax", "argmin",
];

/// Operators take scripts after a whole name and keep their surrounding spaces.
pub(super) fn operator(name: &str) -> Option<(&'static str, Limits)> {
    if let Some(name) = NAMED.iter().find(|n| **n == name) {
        return Some((name, Limits::Beside));
    }
    if let Some(name) = NAMED_STACKED.iter().find(|n| **n == name) {
        return Some((name, Limits::Stacked));
    }
    Some(match name {
        "bmod" => ("mod", Limits::Beside),
        "liminf" => ("lim inf", Limits::Stacked),
        "limsup" => ("lim sup", Limits::Stacked),
        "sum" => ("∑", Limits::Stacked),
        "prod" => ("∏", Limits::Stacked),
        "coprod" => ("∐", Limits::Stacked),
        "bigcup" => ("⋃", Limits::Stacked),
        "bigcap" => ("⋂", Limits::Stacked),
        "bigwedge" => ("⋀", Limits::Stacked),
        "bigvee" => ("⋁", Limits::Stacked),
        "bigoplus" => ("⨁", Limits::Stacked),
        "bigotimes" => ("⨂", Limits::Stacked),
        "int" => ("∫", Limits::Integral),
        "iint" => ("∬", Limits::Integral),
        "iiint" => ("∭", Limits::Integral),
        "oint" => ("∮", Limits::Integral),
        _ => return None,
    })
}

#[derive(PartialEq)]
enum Class {
    Ordinary,
    Open,
    Close,
    Punctuation,
    Operator,
}

fn class(ch: char) -> Class {
    match ch {
        '(' | '[' | '{' | '⟨' | '⌊' | '⌈' => Class::Open,
        ')' | ']' | '}' | '⟩' | '⌋' | '⌉' | '!' => Class::Close,
        ',' | ';' => Class::Punctuation,
        '∂' | '∇' | '∞' | 'ℏ' | 'ℓ' | 'ℵ' | '℘' | '′' | '\'' | '∀' | '∃' | '∄' | '¬' | '|'
        | '‖' | '/' | '.' | '…' | '⋯' | '°' | '%' | '∅' | '∠' | '†' | '‡' => {
            Class::Ordinary
        }
        ch if ch.is_alphanumeric() => Class::Ordinary,
        _ => Class::Operator,
    }
}

/// TeX ignores source spaces; keep one only where TeX would put space between the two atoms.
pub(super) fn spaced(
    prev: char,
    next: char,
    space: bool,
    after_operator: bool,
    before_operator: bool,
) -> bool {
    let (prev, next) = (class(prev), class(next));
    if !space {
        // Unlike an opening bracket, a letter after `\sin` needs the space the source left out.
        return after_operator && (before_operator || next == Class::Ordinary);
    }
    before_operator
        || prev == Class::Operator
        || next == Class::Operator
        || prev == Class::Punctuation
        || after_operator && next == Class::Ordinary
}

pub(super) fn delimiter(name: &str) -> Option<&'static str> {
    Some(match name {
        "langle" => "⟨",
        "rangle" => "⟩",
        "lbrace" | "{" => "{",
        "rbrace" | "}" => "}",
        "lbrack" => "[",
        "rbrack" => "]",
        "vert" | "lvert" | "rvert" => "|",
        "Vert" | "lVert" | "rVert" | "|" => "‖",
        "lfloor" => "⌊",
        "rfloor" => "⌋",
        "lceil" => "⌈",
        "rceil" => "⌉",
        _ => return None,
    })
}
