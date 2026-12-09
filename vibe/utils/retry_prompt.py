from __future__ import annotations

from vibe.utils import VIBE_WARNING_TAG

# The CLI builds its own copy of this prompt (cli-rust/src/commands/retry_prompt.rs);
# the app server recognises it by this start, so the two must agree.
_RETRY_PROMPT_START = (
    "Your previous response was interrupted before it finished, and its "
    "unfinished output was discarded."
)


def is_retry_prompt(text: str) -> bool:
    return text.startswith(f"<{VIBE_WARNING_TAG}>{_RETRY_PROMPT_START}")


def build_retry_prompt(additional_instructions: str) -> str:
    message = (
        f"{_RETRY_PROMPT_START} Continue working on the pending user "
        "request from where the work stands, and write your reply in full."
    )
    if instructions := additional_instructions.strip():
        message += (
            f"\n\nFollow these additional instructions from the user:\n{instructions}"
        )
    return f"<{VIBE_WARNING_TAG}>{message}</{VIBE_WARNING_TAG}>"
