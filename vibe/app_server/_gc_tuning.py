from __future__ import annotations

import gc

# With the default young threshold, objects that only live through one streamed
# batch or one store load reach the old generation, and with ~24 active
# sessions full collections of the multi-GB heap then ran every ~12 s, each
# stopping every thread for 1-1.7 s.
_YOUNG_THRESHOLD = 50_000


def tune_gc_for_serving() -> None:
    """For the app server's own process, once its serving modules are loaded:
    they live as long as the process, so no collection needs to walk them.
    No collection first: it would cost startup ~30 ms for the little garbage
    imports leave, which the freeze keeps.
    """
    gc.freeze()
    _, middle, old = gc.get_threshold()
    gc.set_threshold(_YOUNG_THRESHOLD, middle, old)
