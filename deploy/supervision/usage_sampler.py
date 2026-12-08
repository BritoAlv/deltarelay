"""Background producer for saved OpenCode Go API-key usage."""

import threading


def sampler_delay(interval, failures):
    """Return the next delay: the interval, or bounded exponential retry."""
    if failures <= 0:
        return interval
    return min(interval, 60 * 2 ** min(failures - 1, 6))


class UsageSampler:
    """Run the Go-key-only usage collector without a browser health read."""

    def __init__(self, health, interval, *, stop=None, wait=None, timeout=30):
        if interval <= 0:
            raise ValueError('invalid sample interval')
        self.health = health
        self.interval = interval
        self.stop = stop or threading.Event()
        self.wait = wait or self.stop.wait
        self.timeout = timeout
        self.thread = None

    def start(self):
        if self.thread is not None:
            return
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        failures = 0
        while not self.stop.is_set():
            finished = self.health.sample_usage()
            if finished is not None:
                finished.wait(self.timeout)
            if self.health.usage_sample_ok():
                failures = 0
            else:
                failures += 1
            if self.wait(sampler_delay(self.interval, failures)):
                return

    def close(self):
        self.stop.set()
        thread, self.thread = self.thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
