from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

_PROMPT = "explain the result with math"
_ANSWER = "\n".join([
    r"That subgroup finding ($n = 42$) holds when $\alpha^2 + \beta_{10} \le \epsilon$ on $\mathbb{R}^n$.",
    "",
    "$$",
    r"\bar{x} = \frac{1}{n} \sum_{i=1}^{n} x_i",
    "$$",
    "",
    r"The KL budget \(D_{KL}(p \parallel q) \le \varepsilon\) keeps $p$ close to $q$:",
    "",
    r"$$\begin{pmatrix} a & b \\ c & d \end{pmatrix} \cdot \vec{v} = \lambda \vec{v}$$",
    "",
    r"Not math: it costs $5 and $10, run `echo $HOME`, and $\unknown{x}$ stays as written.",
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    take_snapshot(),
]
