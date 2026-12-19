from collections import defaultdict, deque
from contextlib import contextmanager
from threading import Lock
from time import perf_counter


def durations(values):
    return {
        "count": len(values),
        "last_ms": round(values[-1], 1) if values else None,
        "average_ms": round(sum(values) / len(values), 1) if values else None,
        "max_ms": round(max(values), 1) if values else None,
    }


class SamplingMetrics:
    def __init__(self):
        self._lock = Lock()
        self._rounds = deque(maxlen=60)
        self._captures = deque(maxlen=500)

    @contextmanager
    def round(self):
        started = perf_counter()
        try:
            yield
        finally:
            with self._lock:
                self._rounds.append((perf_counter() - started) * 1000)

    def capture(self, terminal_id, read, window):
        started = perf_counter()
        timed_out = False
        try:
            screen = read(window)
            timed_out = screen.capture_timed_out
            return screen
        finally:
            with self._lock:
                self._captures.append((terminal_id, (perf_counter() - started) * 1000, timed_out))

    def snapshot(self):
        with self._lock:
            rounds, captures = list(self._rounds), list(self._captures)
        windows = defaultdict(list)
        for terminal_id, elapsed, timed_out in captures:
            windows[terminal_id].append((elapsed, timed_out))
        return {
            "rounds": durations(rounds),
            "captures": len(captures),
            "timeouts": sum(timed_out for _, _, timed_out in captures),
            "windows": [
                {
                    "terminal_id": terminal_id,
                    **durations([elapsed for elapsed, _ in samples]),
                    "timeouts": sum(timed_out for _, timed_out in samples),
                }
                for terminal_id, samples in windows.items()
            ],
        }
