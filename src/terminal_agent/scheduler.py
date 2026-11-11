"""Interruptible background cycles with live intervals and no added sampling delay."""

import logging
import time

log = logging.getLogger(__name__)


def run_worker(operation, interval, stop, *, clock=time.monotonic):
    while not stop.is_set():
        started = clock()
        try:
            operation()
        except Exception as exc:
            log.error("Background cycle failed (%s)", type(exc).__name__)
        while not stop.is_set():
            remaining = interval() - (clock() - started)
            if remaining <= 0:
                break
            # Re-read saved settings even while waiting for an old, longer interval.
            stop.wait(min(remaining, 0.5))
