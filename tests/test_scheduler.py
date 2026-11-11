from terminal_agent.scheduler import run_worker

from .helpers import Clock


class StopClock:
    def __init__(self, clock, after_wait=None):
        self.clock, self.after_wait, self.stopped = clock, after_wait, False

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        self.clock.advance(seconds)
        if self.after_wait:
            self.after_wait()
        return self.stopped


def test_poll_interval_counts_sampling_time_instead_of_adding_extra_delay():
    clock, starts = Clock(), []
    stop = StopClock(clock)

    def operation():
        starts.append(clock())
        clock.advance(0.75)
        if len(starts) == 2:
            stop.stopped = True

    run_worker(operation, lambda: 2, stop, clock=clock)
    assert starts == [0, 2]


def test_saved_poll_interval_is_read_again_during_wait():
    clock, starts = Clock(), []
    interval = [60]
    stop = StopClock(clock, lambda: interval.__setitem__(0, 1))

    def operation():
        starts.append(clock())
        if len(starts) == 2:
            stop.stopped = True

    run_worker(operation, lambda: interval[0], stop, clock=clock)
    assert starts == [0, 1]
