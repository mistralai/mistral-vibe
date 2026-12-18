from __future__ import annotations

import sys

if sys.argv[1:2] == ["--internal-posix-pty-helper"]:
    from mistralai_vibe_local_harness.vibe._processes._posix_helper import (
        main as _pty_helper_main,
    )

    raise SystemExit(_pty_helper_main(sys.argv[2:]))

if sys.argv[1:2] == ["--internal-background-worker"]:
    from vibe.app_server._background_worker_process import (
        main as _background_worker_main,
    )

    _background_worker_main(sys.argv[1:])
    raise SystemExit(0)

if sys.argv[1:2] == ["--internal-output-discard"]:
    from vibe.app_server._posix_output_discard import main as _output_discard_main

    raise SystemExit(_output_discard_main(sys.argv[2:]))

if __name__ == "__main__" and sys.argv[1:]:
    from mistralai.vibe.harness._frozen_helpers import dispatch_frozen_helper

    if (exit_code := dispatch_frozen_helper()) is not None:
        raise SystemExit(exit_code)

from vibe.app_server.stdio import main

if __name__ == "__main__":
    main()
