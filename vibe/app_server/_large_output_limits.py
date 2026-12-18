"""How much of a large tool result the model sees, on every runtime."""

from __future__ import annotations

# A tool result past about 16,000 characters is saved to a file, and the model
# gets its first and last 4,000 or so with the file's path. The Harness Core
# counts about four characters a token. The gap between the two keeps a result
# just over the threshold from being saved for little gain.
LARGE_OUTPUT_MAX_TOKENS = 4_000
LARGE_OUTPUT_VISIBLE_TOKENS = 2_000
