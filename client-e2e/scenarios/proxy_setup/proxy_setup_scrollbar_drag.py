"""Dragging the proxy form's scrollbar thumb in a short terminal scrolls its inputs."""

from __future__ import annotations

from e2e.app_server.proxy_setup import METHODS, handshake as proxy_handshake
from e2e.app_server.scenario import Timeline, resize

handshake = proxy_handshake()
request_methods = METHODS
# At 14x80 the thumb covers rows 5-9 of column 79; the drag ends on the bottom border.
_DRAG = "\x1b[<0;79;6M\x1b[<32;79;13M\x1b[<0;79;13m"

timeline: Timeline = ["/proxy-setup\r", resize(14, 80), _DRAG]

screen_contains = ("SSL_CERT_DIR",)
screen_excludes = ("Proxy URL for HTTP requests",)
