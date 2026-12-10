"""Display math puts scripts on tall bases, stretches delimiters and lays out cases; inline math follows TeX spacing."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_PROMPT = "show the inverse and the limit"
_ANSWER = "\n".join([
    r"$$\begin{pmatrix} a & b \\ c & d \end{pmatrix}^{-1} = \frac{1}{ad - bc} \begin{pmatrix} d & -b \\ -c & a \end{pmatrix}$$",
    "",
    r"$$|x| = \begin{cases} x & \text{if } x \ge 0 \\ -x & \text{otherwise} \end{cases}$$",
    "",
    r"$$\lim_{n \to \infty} \left(1 + \frac{1}{n}\right)^n = e$$",
    "",
    r"Inline: $\partial f / \partial x$, $\sin^2 x$, $A^T$ and $90^\circ$.",
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
]
screen_contains = (
    "  ⎛ a  b ⎞⁻¹ = ─────── ⎛ d   -b ⎞",
    "  ⎝ c  d ⎠     ad - bc ⎝ -c  a  ⎠",
    "  |x| = ⎧ x   if x ≥ 0",
    "        ⎩ -x  otherwise",
    "   lim  ⎜1 + ─⎟  = e",
    "  n → ∞ ⎝    n⎠",
    "  Inline: ∂f/∂x, sin² x, Aᵀ and 90°.",
)
screen_excludes = ("\\begin", "\\frac", "$$")
