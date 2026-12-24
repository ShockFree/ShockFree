import time

DEGRADED_STATUS = 400
DEGRADED_TEXT = "DEGRADED"
MAX_UNCOUNTED_DEGRADED = 3


def is_degraded(detail):
    detail = str(detail or "")
    return detail.startswith(f"HTTP {DEGRADED_STATUS} ") and DEGRADED_TEXT in detail


class NimUnavailable(Exception):
    pass


class NimWait:

    def __init__(self, max_s=7200, every_s=300, sleep=time.sleep, clock=time.monotonic):
        if max_s < 0 or every_s <= 0:
            raise ValueError("nim wait: max phải >= 0 và every phải > 0")
        self.max_s, self.every_s, self.sleep, self.clock = max_s, every_s, sleep, clock

    def until_healthy(self, check, on_wait):
        start, checks, last = self.clock(), 0, None
        while True:
            reason = check()
            checks += 1
            waited = self.clock() - start
            if reason is None:
                return checks, last, waited, True
            last = reason
            if waited >= self.max_s:
                return checks, last, waited, False
            on_wait(reason)
            self.sleep(min(self.every_s, self.max_s - waited))
