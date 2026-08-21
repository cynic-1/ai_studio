from __future__ import annotations

import signal
import threading

import studio_store as legacy_store

from .db import init_schema
from .tasks import worker_loop


def main() -> None:
    legacy_store.init_db()
    init_schema()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    print("[h3-worker] durable task worker started", flush=True)
    try:
        worker_loop(stop)
    except KeyboardInterrupt:
        stop.set()
    print("[h3-worker] stopped", flush=True)


if __name__ == "__main__":
    main()

