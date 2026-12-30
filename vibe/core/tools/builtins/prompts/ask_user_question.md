Ask the user questions with structured options and wait for their answers. Put every blocking decision in this call, one question per decision. A decision is blocking when only the user can settle it (not the request, the code, or the project's conventions) and its answer changes what you do next; settle the rest yourself.

The user may not have read your tool output, so make each item self-contained: write a short, direct question in `question` naming the subject, and put supporting background (status, findings, links, why you ask) in `context` rather than cramming it into `question` or referring to "these three" or "the above". After tool calls, first say in a sentence or two what you found, then ask.

When you have a clear recommendation, put that option first and set `recommended: true` on it instead of writing "(Recommended)" in the label or description. Leave `recommended` unset when no option is clearly better.

An answer can be a question or a request to talk it through before choosing. Answer it in chat, reading what you need first, then end your turn; ask again only once the user says they are ready to choose. When the answer or the user's next message already makes the choice, act on it and answer their question along the way.
