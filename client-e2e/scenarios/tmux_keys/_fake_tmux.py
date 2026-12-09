"""Fake tmuxes on PATH: the default `extended-keys off` and a client without `extkeys`, with `mouse on` or `mouse off`; and tmux 3.5a set up for Shift+Enter but without `hyperlinks`."""

from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import tempfile

_bin = tempfile.mkdtemp(prefix="e2e_fake_tmux_keys_")
atexit.register(shutil.rmtree, _bin, True)
_tmux = Path(_bin, "tmux")
_tmux.write_text(
    '#!/bin/sh\n[ "$1" = display-message ] && printf "1\\t\\toff\\ttitle,focus\\n"\n'
)
_tmux.chmod(0o755)

TMUX_DEFAULTS_ENV = {
    "PATH": f"{_bin}{os.pathsep}{os.environ['PATH']}",
    "TMUX": "/tmp/vibe-e2e-tmux/default,1,0",
    "TMUX_PANE": "%1",
    "TERM_PROGRAM": "tmux",
}

_mouse_off_bin = tempfile.mkdtemp(prefix="e2e_fake_tmux_keys_mouse_off_")
atexit.register(shutil.rmtree, _mouse_off_bin, True)
_mouse_off_tmux = Path(_mouse_off_bin, "tmux")
# The focus poll gets no answer, so the pane stays focused.
_mouse_off_tmux.write_text(
    '#!/bin/sh\ncase "$*" in *focus-events*) exit 0;; esac\n'
    '[ "$1" = display-message ] && printf "0\\t\\toff\\ttitle,focus\\n"\n'
)
_mouse_off_tmux.chmod(0o755)

TMUX_MOUSE_OFF_DEFAULTS_ENV = {
    **TMUX_DEFAULTS_ENV,
    "PATH": f"{_mouse_off_bin}{os.pathsep}{os.environ['PATH']}",
}

_links_bin = tempfile.mkdtemp(prefix="e2e_fake_tmux_links_")
atexit.register(shutil.rmtree, _links_bin, True)
_links_tmux = Path(_links_bin, "tmux")
# tmux 3.5a with Shift+Enter set up but a client without `hyperlinks`.
_links_tmux.write_text(
    '#!/bin/sh\n[ "$1" = display-message ] && printf "1\\t\\ton\\ttitle,extkeys\\t3.5a\\n"\n'
)
_links_tmux.chmod(0o755)

TMUX_NO_HYPERLINKS_ENV = {
    **TMUX_DEFAULTS_ENV,
    "PATH": f"{_links_bin}{os.pathsep}{os.environ['PATH']}",
}
