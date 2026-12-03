"""A short terminal keeps the trust question and options visible (VIBE-6461)."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize, take_snapshot
from scenarios.trusted_folders.overflow import handshake as handshake

# The scroll region shrinks first; only help and save-info clip at the bottom.
timeline: Timeline = [resize(16, 100), take_snapshot()]

screen_contains = ("1. Trust folder", "Trust this folder?")
