"""NIM suy giảm (DEGRADED): nhận diện và chờ. spec.md:347 không nói tới lỗi này."""
import time

# spec.md:347 liệt kê lỗi lượt hỏng (cluster chưa sẵn sàng, 5xx, rate limit) nhưng không có HTTP 400 DEGRADED
# của NIM. Lần thử lỗi DEGRADED trước khi có lời gọi model nào thành công thì không tính vào 3 lần thử.
DEGRADED_STATUS = 400
DEGRADED_TEXT = "DEGRADED"
# spec.md:347: quá số này thì tính như thường, để health check qua mà lượt vẫn lỗi không lặp mãi
MAX_UNCOUNTED_DEGRADED = 3


def is_degraded(detail):
    detail = str(detail or "")
    return detail.startswith(f"HTTP {DEGRADED_STATUS} ") and DEGRADED_TEXT in detail


class NimUnavailable(Exception):
    pass


class NimWait:
    """Hỏi health check mỗi every_s giây, tối đa max_s giây cho một lần NIM gián đoạn."""

    def __init__(self, max_s=7200, every_s=300, sleep=time.sleep, clock=time.monotonic):
        if max_s < 0 or every_s <= 0:
            raise ValueError("nim wait: max phải >= 0 và every phải > 0")
        self.max_s, self.every_s, self.sleep, self.clock = max_s, every_s, sleep, clock

    def until_healthy(self, check, on_wait):
        """check() trả None khi ổn, ngược lại là lý do. Trả (số lần hỏi, lý do gần nhất, số giây, ổn hay không)."""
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
