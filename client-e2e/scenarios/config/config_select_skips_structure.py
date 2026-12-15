"""A drag across /config selects its text only: the box border, the section rules, the scrollbar and the rail's marker below the list stay unhighlighted and out of the copy, and the highlight follows the text a wheel notch scrolls."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}

# "Popular" starts at column 52 of row 6, under the rule; the drag ends on the rail's ">" at column 2 of row 38, below the list.
_DRAG = "\x1b[<0;52;6M\x1b[<32;60;7M\x1b[<32;2;38M\x1b[<0;2;38m"
_WHEEL_DOWN = "\x1b[<65;50;20M"

expected_clipboard = (
    "Popular settings\n"
    "SETTING                                 VALUE\n"
    "active_model                            mistral-medium-3.5\n"
    "auto_compact_threshold                  200000\n"
    "mcp_servers                             [0 items]\n"
    "default_agent                           accept-edits\n"
    "theme                                   ansi-dark\n"
    "autocopy_to_clipboard                   True\n"
    "ask_confirmation_on_exit                True\n"
    "voice_mode_enabled                      True\n"
    "bypass_tool_permissions                 False\n"
    "enable_telemetry                        True\n"
    "enable_auto_update                      True\n"
    "enable_notifications                    True\n"
    "Advanced settings\n"
    "SETTING                                 VALUE\n"
    "providers                               [1 item]\n"
    "models                                  {2 entries}\n"
    "allowed_models                          [0 items]\n"
    "compaction_model                        —\n"
    "active_transcribe_model                 voxtral-realtime\n"
    "transcribe_providers                    [1 item]\n"
    "transcribe_models                       [1 item]\n"
    "active_tts_model                        voxtral-tts\n"
    "tts_providers                           [1 item]\n"
    "tts_models                              [1 item]\n"
    "enabled_tools                           [0 items]"
)

timeline: Timeline = ["/config\r", _DRAG, take_snapshot(), _WHEEL_DOWN, take_snapshot()]
