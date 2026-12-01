"""Without `OSC7577_TOKEN`, the client emits no OSC 7577 reports."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

exit_after_last_step = True

timeline: Timeline = ["/exit\r"]
expected_resume_reports = ()
