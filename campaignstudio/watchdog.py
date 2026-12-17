"""Logs the stack of any web request that takes longer than 15 seconds."""
import logging
import sys
import threading
import time
import traceback

from flask import request

log = logging.getLogger("campaignstudio.watchdog")
_active = {}
_lock = threading.Lock()


def install(app, limit=15):
    @app.before_request
    def _start():
        with _lock:
            _active[threading.get_ident()] = (time.time(), request.method, request.path, False)

    @app.teardown_request
    def _end(_exc=None):
        with _lock:
            _active.pop(threading.get_ident(), None)

    def watch():
        while True:
            time.sleep(5)
            frames = sys._current_frames()
            with _lock:
                for tid, (t0, method, path, reported) in list(_active.items()):
                    if not reported and time.time() - t0 > limit:
                        stack = "".join(traceback.format_stack(frames.get(tid))) if tid in frames else "?"
                        log.error("SLOW REQUEST %s %s (%.0fs) stuck at:\n%s", method, path, time.time() - t0, stack)
                        _active[tid] = (t0, method, path, True)

    threading.Thread(target=watch, name="request-watchdog", daemon=True).start()
