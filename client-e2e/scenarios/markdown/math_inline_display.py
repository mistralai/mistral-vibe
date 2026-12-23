"""Display dollars inside a sentence render as inline math when they hold TeX; a shell's $$ stays as written."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_PROMPT = "explain the clipped objective"
_ANSWER = "\n".join([
    r"The objective clips the ratio $$r_t = \frac{\pi_\theta}{\pi_{old}}$$ to stay near one:",
    "",
    r"- **Clip:** keep $$r_t$$ within $$1 \pm \epsilon$$ so updates stay small.",
    r"- **Advantage:** $$\hat{A}_t$$ weighs each step.",
    "",
    "In bash, $$ is the shell PID and kill $$ ends it.",
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
]

screen_contains = (
    "The objective clips the ratio rₜ = ((π_θ)/(π_(old))) to stay near one:",
    "within 1 ± ϵ so updates stay small.",
    "Â",
    "In bash, $$ is the shell PID and kill $$ ends it.",
)
screen_excludes = (r"\frac", r"\epsilon", r"\hat")
