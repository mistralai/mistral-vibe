"""Programs the peer-check tests run: copies of one program under other names
and paths, so only the file tells them apart.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys


def copy_of_sleep(destination: Path) -> Path:
    """A runnable copy of ``/bin/sleep`` at ``destination``.

    macOS kills a copied system binary at exec (it keeps the platform
    signature of a file it no longer is), so the copy is signed again, ad hoc.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy("/bin/sleep", destination)
    if sys.platform == "darwin":
        subprocess.run(
            ["/usr/bin/codesign", "--force", "--sign", "-", str(destination)],
            check=True,
            capture_output=True,
        )
    return destination
