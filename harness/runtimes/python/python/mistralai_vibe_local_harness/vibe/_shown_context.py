"""How the model reads the context a Session API client sends: in a `<Context>` block.

Core stores that context as the client sent it, with ``SESSION_API_CONTEXT_META_KEY`` on
the first block of each context message. ``show_context`` builds the blocks right before
each model call, so the stored context stays as sent and one step decides what the model
reads. Other context (injected by the Host, or left by another Session) has no marker and
reads as before.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from mistralai_vibe_local_harness.protocol import (
    RustContentBlock,
    RustEmbeddedResourceContentBlock,
    RustMessage,
    RustResourceLinkContentBlock,
    RustTextContentBlock,
    RustTextResourceContents,
    RustUserMessage,
)

SESSION_API_CONTEXT_META_KEY = "vibe.sessionApiContext"


def show_context(messages: Sequence[RustMessage]) -> list[RustMessage]:
    r"""``messages`` with each Session API context message in its own `<Context>` block.

    Context sent alone reaches Core as one context message that holds every context
    message's blocks; each one still reads in its own block. Each `</Context` in its
    text, or in a link's or file's URI or text, is written `<\/Context`, so it cannot
    close its block early. The local model adapters show a URI as written, so none is
    decoded first. Adjacent text blocks are joined first, with a blank line as the
    adapters join a message of text alone: next to an image, the adapters send each
    text as its own part, and two parts could write the tag together.
    """
    return [
        _shown(message)
        if isinstance(message, RustUserMessage)
        and message.context
        and _is_marked(message.content[0])
        else message
        for message in messages
    ]


def _is_marked(block: RustContentBlock) -> bool:
    meta = block.meta
    return isinstance(meta, dict) and meta.get(SESSION_API_CONTEXT_META_KEY) is True


def _shown(message: RustUserMessage) -> RustUserMessage:
    # Here, not at the top: a process the Session API does not serve loads none
    # of its modules, and only Session API context reaches this step.
    from mistralai_vibe_local_harness.session_api.session_values import (
        CONTEXT_BLOCK_END,
        CONTEXT_BLOCK_START,
        escape_context_end_tag,
    )

    content: list[RustContentBlock] = []
    for context in _each_context(message.content):
        content.append(RustTextContentBlock(text=CONTEXT_BLOCK_START))
        content.extend(
            _escaped(block, escape_context_end_tag)
            for block in _join_adjacent_text(context)
        )
        content.append(RustTextContentBlock(text=CONTEXT_BLOCK_END))
    return message.model_copy(update={"content": content})


def _each_context(content: Sequence[RustContentBlock]) -> list[list[RustContentBlock]]:
    """The blocks of each context message: each marked block starts the next one."""
    contexts: list[list[RustContentBlock]] = []
    for block in content:
        if _is_marked(block) or not contexts:
            contexts.append([block])
        else:
            contexts[-1].append(block)
    return contexts


def _join_adjacent_text(content: Sequence[RustContentBlock]) -> list[RustContentBlock]:
    joined: list[RustContentBlock] = []
    for block in content:
        previous = joined[-1] if joined else None
        if isinstance(block, RustTextContentBlock) and isinstance(
            previous, RustTextContentBlock
        ):
            joined[-1] = previous.model_copy(
                update={"text": f"{previous.text}\n\n{block.text}"}
            )
        else:
            joined.append(block)
    return joined


def _escaped(
    block: RustContentBlock, escape_context_end_tag: Callable[[str], str]
) -> RustContentBlock:
    if isinstance(block, RustTextContentBlock):
        return block.model_copy(update={"text": escape_context_end_tag(block.text)})
    if isinstance(block, RustResourceLinkContentBlock):
        return block.model_copy(update={"uri": escape_context_end_tag(block.uri)})
    if isinstance(block, RustEmbeddedResourceContentBlock):
        resource = block.resource
        update = {"uri": escape_context_end_tag(resource.uri)}
        if isinstance(resource, RustTextResourceContents):
            update["text"] = escape_context_end_tag(resource.text)
        return block.model_copy(update={"resource": resource.model_copy(update=update)})
    return block
