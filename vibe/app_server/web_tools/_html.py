"""Content classification, HTML sanitization/Markdown conversion, and untrusted wrapping."""

from __future__ import annotations

from html import escape as html_escape
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, Tag
from charset_normalizer import from_bytes as detect_charset
from markdownify import MarkdownConverter

_SNIFF_BYTES = 1_024
_WEBP_HEADER_MIN_BYTES = 12
_FTYP_MIN_BYTES = 8
_TAR_USTAR_END = 262
_TAR_USTAR_START = 257
_CONTROL_RATIO_THRESHOLD = 0.30
_CONTROL_SNIFF_MIN_BYTES = 16
_JSON_PRETTY_MAX_BYTES = 200_000
_MIN_MAIN_TEXT_CHARS = 100

_HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_JSON_MEDIA_TYPES = frozenset({"application/json", "text/json"})

_BINARY_MEDIA_FAMILIES = ("image/", "audio/", "video/", "font/", "model/")
_BINARY_MEDIA_TYPES = frozenset({
    "application/pdf",
    "application/zip",
    "application/gzip",
    "application/x-gzip",
    "application/x-tar",
    "application/x-bzip2",
    "application/x-xz",
    "application/zstd",
    "application/x-7z-compressed",
    "application/x-rar-compressed",
    "application/vnd.rar",
    "application/msword",
    "application/wasm",
    "application/octet-stream",
    "application/x-executable",
    "application/x-mach-binary",
    "application/x-dosexec",
    "application/x-msdownload",
    "application/x-elf",
    "application/x-sharedlib",
})
_BINARY_MEDIA_PREFIXES = (
    "application/vnd.ms-",
    "application/vnd.openxmlformats-",
    "application/vnd.oasis.opendocument.",
)

# Magic byte signatures for common binary formats.
_BINARY_MAGIC_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"PK\x03\x04", "application/zip"),
    (b"PK\x05\x06", "application/zip"),
    (b"\x1f\x8b", "application/gzip"),
    (b"BZh", "application/x-bzip2"),
    (b"\xfd7zXZ\x00", "application/x-xz"),
    (b"\x28\xb5\x2f\xfd", "application/zstd"),
    (b"Rar!\x1a\x07", "application/vnd.rar"),
    (b"7z\xbc\xaf\x27\x1c", "application/x-7z-compressed"),
    (b"\x7fELF", "application/x-elf"),
    (b"\xfe\xed\xfa\xce", "application/x-mach-binary"),
    (b"\xfe\xed\xfa\xcf", "application/x-mach-binary"),
    (b"\xce\xfa\xed\xfe", "application/x-mach-binary"),
    (b"\xcf\xfa\xed\xfe", "application/x-mach-binary"),
    (b"\xca\xfe\xba\xbe", "application/x-mach-binary"),
    (b"\x00asm", "application/wasm"),
)

_STRIP_TAGS = frozenset({
    "script",
    "style",
    "noscript",
    "template",
    "iframe",
    "object",
    "embed",
})

_HIDDEN_STYLE_RE = re.compile(
    r"(?:^|;)\s*(?:"
    r"display\s*:\s*none"
    r"|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*0(?:\.0+)?(?=\s*(?:!important)?\s*(?:;|$))"
    r"|font-size\s*:\s*0(?:\.0+)?(?:px|em|rem|pt|%|ex|ch|vw|vh)?(?=\s*(?:!important)?\s*(?:;|$))"
    r"|color\s*:\s*transparent(?=\s*(?:!important)?\s*(?:;|$))"
    r")\s*(?:!important)?\s*(?:;|$)",
    re.IGNORECASE,
)
_UNTRUSTED_TAG_RE = re.compile(r"<(\s*/?\s*)(untrusted_web_content)\b", re.IGNORECASE)
_INVISIBLE_UNICODE_RE = re.compile(
    r"[\U000e0000-\U000e007f\u202a-\u202e\u2066-\u2069\u200b-\u200f\u2060\ufeff\u061c]"
)
_EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")
_ALLOWED_TEXT_CONTROLS = frozenset({0x09, 0x0A, 0x0B, 0x0C, 0x0D})
_PRINTABLE_ASCII_MIN = 0x20
_ASCII_DEL = 0x7F


def parse_media_type(content_type: str | None) -> str:
    if not content_type:
        return "text/plain"
    return content_type.split(";", 1)[0].strip().lower() or "text/plain"


def is_html_media_type(media_type: str) -> bool:
    return media_type in _HTML_MEDIA_TYPES


def is_json_media_type(media_type: str) -> bool:
    return media_type in _JSON_MEDIA_TYPES or media_type.endswith("+json")


def is_binary_media_type(media_type: str) -> bool:
    # Treat all image/* including image/svg+xml as binary so SVG scripts/comments
    # cannot be returned as raw text.
    return (
        media_type.startswith(_BINARY_MEDIA_FAMILIES)
        or media_type in _BINARY_MEDIA_TYPES
        or media_type.startswith(_BINARY_MEDIA_PREFIXES)
    )


_DISALLOWED_CONTROL_BYTES = bytes(
    b
    for b in range(256)
    if (b < _PRINTABLE_ASCII_MIN and b not in _ALLOWED_TEXT_CONTROLS) or b == _ASCII_DEL
)
_NON_CONTROL_BYTES = bytes(b for b in range(256) if b not in _DISALLOWED_CONTROL_BYTES)
_WIDE_CONTROL_DELETE_TABLE: dict[int, None] = {
    b: None for b in _DISALLOWED_CONTROL_BYTES
}


def _is_valid_wide_utf(
    sample: bytes, charset: str | None, *, full: bool = False
) -> bool:
    """Require strict UTF-16/32 decoding without NUL or excessive control chars."""
    norm = (charset or "").lower().replace("_", "-")
    if not norm.startswith(("utf-16", "utf-32")):
        return False
    is_utf32 = norm.startswith("utf-32")
    unit = 4 if is_utf32 else 2
    aligned = sample if full else sample[: (len(sample) // unit) * unit]
    if not aligned or (full and len(sample) % unit != 0):
        return False
    codec = "utf-32" if norm == "utf-32" else "utf-16" if norm == "utf-16" else norm
    try:
        decoded = aligned.decode(codec, errors="strict")
    except (LookupError, UnicodeDecodeError):
        return False
    if "\x00" in decoded:
        return False
    if len(decoded) >= _CONTROL_SNIFF_MIN_BYTES:
        control_count = len(decoded) - len(
            decoded.translate(_WIDE_CONTROL_DELETE_TABLE)
        )
        return (control_count / len(decoded)) <= _CONTROL_RATIO_THRESHOLD
    return True


def _has_excessive_control_bytes(sample: bytes) -> bool:
    if len(sample) < _CONTROL_SNIFF_MIN_BYTES:
        return False
    # C-speed bytes.translate avoids pure-Python iteration over large bodies.
    control_count = len(sample.translate(None, _NON_CONTROL_BYTES))
    return (control_count / len(sample)) > _CONTROL_RATIO_THRESHOLD


def _sniff_magic_signatures(head: bytes) -> str | None:
    for signature, mime in _BINARY_MAGIC_PREFIXES:
        if head.startswith(signature):
            return mime
    checks = (
        (b"%PDF-" in head, "application/pdf"),
        (
            len(head) >= _WEBP_HEADER_MIN_BYTES
            and head[:4] == b"RIFF"
            and head[8:12] == b"WEBP",
            "image/webp",
        ),
        (len(head) >= _FTYP_MIN_BYTES and head[4:8] == b"ftyp", "video/mp4"),
        (
            len(head) >= _TAR_USTAR_END
            and head[_TAR_USTAR_START:_TAR_USTAR_END] == b"ustar",
            "application/x-tar",
        ),
        (head.startswith(b"MZ") and b"\x00" in head[:64], "application/x-dosexec"),
    )
    for matched, mime in checks:
        if matched:
            return mime
    return None


def sniff_binary_type(data: bytes, *, charset: str | None = None) -> str | None:
    """Return a detected binary MIME type if *data* looks binary, else ``None``."""
    head = data[:_SNIFF_BYTES]
    if not head:
        return None
    if (magic := _sniff_magic_signatures(head)) is not None:
        return magic
    wide_utf = _is_valid_wide_utf(head, charset)
    if b"\x00" in head and not wide_utf:
        return "application/octet-stream"
    if not wide_utf and _has_excessive_control_bytes(head):
        return "application/octet-stream"
    return None


def sniff_full_body_binary(data: bytes, *, charset: str | None = None) -> str | None:
    """Check the full accumulated buffer for binary bytes hidden past the first 1 KiB."""
    if (head_mime := sniff_binary_type(data, charset=charset)) is not None:
        return head_mime
    if len(data) <= _SNIFF_BYTES:
        return None
    if _is_valid_wide_utf(data, charset, full=True):
        return None
    if b"\x00" in data:
        return "application/octet-stream"
    if _has_excessive_control_bytes(data):
        return "application/octet-stream"
    return None


def decode_bytes(data: bytes, *, declared_charset: str | None = None) -> str:
    """Decode response bytes safely using declared charset, detection, or UTF-8."""
    if declared_charset:
        try:
            return data.decode(declared_charset, errors="strict")
        except (LookupError, UnicodeDecodeError):
            pass
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        pass
    best = detect_charset(data).best()
    if best is not None:
        return str(best)
    if declared_charset:
        try:
            return data.decode(declared_charset, errors="replace")
        except LookupError:
            pass
    return data.decode("utf-8", errors="replace")


class _SanitizedMarkdownConverter(MarkdownConverter):
    """Markdown converter that strips embedded media and keeps image alt text only."""

    def convert_img(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        alt = el.attrs.get("alt")
        if isinstance(alt, str) and (cleaned := alt.strip()):
            return cleaned
        return ""


def _is_hidden_element(tag: Tag) -> bool:
    if tag.has_attr("hidden"):
        return True
    aria_hidden = tag.attrs.get("aria-hidden")
    if isinstance(aria_hidden, str) and aria_hidden.strip().lower() == "true":
        return True
    style = tag.attrs.get("style")
    return isinstance(style, str) and bool(_HIDDEN_STYLE_RE.search(style))


def _select_main_root(soup: BeautifulSoup) -> Tag | BeautifulSoup:
    body = soup.body
    container: Tag | BeautifulSoup = body if body is not None else soup
    full_text_len = len(container.get_text(" ", strip=True))
    for selector in ("main", "article", '[role="main"]'):
        candidate = container.select_one(selector)
        if candidate is None:
            continue
        candidate_len = len(candidate.get_text(" ", strip=True))
        if candidate_len >= _MIN_MAIN_TEXT_CHARS or (
            full_text_len > 0 and candidate_len >= full_text_len * 0.3
        ):
            return candidate
    return container


def _absolutize_links(root: Tag | BeautifulSoup, base_url: str) -> None:
    for anchor in root.find_all("a", href=True):
        if not isinstance(anchor, Tag):
            continue
        href = anchor.attrs.get("href")
        if not isinstance(href, str):
            continue
        stripped = href.strip()
        if not stripped or stripped.startswith("#"):
            continue
        scheme = urlsplit(stripped).scheme.lower()
        if scheme in {"javascript", "data", "vbscript"}:
            del anchor.attrs["href"]
            continue
        anchor.attrs["href"] = urljoin(base_url, stripped)


def html_to_markdown(html: str, *, base_url: str) -> str:
    """Sanitize HTML/XHTML, extract main content, absolutize links, and render Markdown."""
    soup = BeautifulSoup(html, "html.parser")

    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()

    for tag in list(soup.find_all(_STRIP_TAGS)):
        if isinstance(tag, Tag):
            tag.decompose()

    # Collect hidden elements before decomposing so tree mutation doesn't skip siblings.
    hidden = [
        tag
        for tag in soup.find_all(True)
        if isinstance(tag, Tag) and tag.attrs is not None and _is_hidden_element(tag)
    ]
    for tag in hidden:
        if tag.parent is not None:
            tag.decompose()

    root = _select_main_root(soup)
    _absolutize_links(root, base_url)

    converter = _SanitizedMarkdownConverter(heading_style="ATX", bullets="-")
    markdown = converter.convert_soup(root)
    return _EXCESS_NEWLINES_RE.sub("\n\n", markdown).strip()


def format_text_body(text: str, *, media_type: str, raw_byte_length: int) -> str:
    """Format plain/structured text responses (pretty-print small valid JSON)."""
    if is_json_media_type(media_type) and raw_byte_length <= _JSON_PRETTY_MAX_BYTES:
        try:
            parsed = json.loads(text)
        except ValueError:
            return text
        return json.dumps(parsed, indent=2, ensure_ascii=False)
    return text


def strip_invisible_unicode(text: str) -> str:
    """Strip invisible Unicode tag (U+E0000-U+E007F) and bidi control characters."""
    return _INVISIBLE_UNICODE_RE.sub("", text)


def wrap_untrusted_web_content(content: str, *, url: str, content_type: str) -> str:
    """Wrap fetched text in ``<untrusted_web_content>`` with tags escaped and invisibles stripped."""
    cleaned_content = strip_invisible_unicode(content)
    safe_content = _UNTRUSTED_TAG_RE.sub(r"&lt;\1\2", cleaned_content)
    safe_url = html_escape(strip_invisible_unicode(url), quote=True)
    safe_type = html_escape(strip_invisible_unicode(content_type), quote=True)
    return (
        f'<untrusted_web_content url="{safe_url}" content_type="{safe_type}">\n'
        f"{safe_content}\n"
        "</untrusted_web_content>"
    )


__all__ = [
    "decode_bytes",
    "format_text_body",
    "html_to_markdown",
    "is_binary_media_type",
    "is_html_media_type",
    "is_json_media_type",
    "parse_media_type",
    "sniff_binary_type",
    "sniff_full_body_binary",
    "strip_invisible_unicode",
    "wrap_untrusted_web_content",
]
