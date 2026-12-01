from __future__ import annotations

IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
# Providers refuse a base64-encoded image over 10 MiB, and base64 grows it by 4/3.
MAX_ENCODED_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_BYTES = MAX_ENCODED_IMAGE_BYTES * 3 // 4
MAX_IMAGES_PER_MESSAGE = 8


def image_too_large_message(size: int) -> str:
    return (
        f"image too large ({size} bytes; max {MAX_IMAGE_BYTES / 1_048_576:.1f} MiB, "
        f"so it fits the provider's {MAX_ENCODED_IMAGE_BYTES // 1_048_576} MiB "
        "limit once base64-encoded). Resize or crop it, then use the smaller copy"
    )


__all__ = [
    "IMAGE_EXTENSIONS",
    "MAX_ENCODED_IMAGE_BYTES",
    "MAX_IMAGES_PER_MESSAGE",
    "MAX_IMAGE_BYTES",
    "image_too_large_message",
]
