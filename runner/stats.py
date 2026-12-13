"""Thống kê theo Phụ lục A: Fisher exact hai phía + Holm. Chỉ dùng stdlib."""
from math import comb
from statistics import median

REL_TOL = 1e-7  # dung sai tương đối khi so xác suất bảng (tránh lỗi làm tròn float)


def fisher_exact_two_sided(a, n1, b, n2):
    """p-value hai phía cho bảng 2x2: nhóm 1 có a/n1, nhóm 2 có b/n2 'sự kiện'.

    Cộng xác suất của mọi bảng (cùng lề) có xác suất <= xác suất bảng quan sát.
    """
    if not (0 <= a <= n1 and 0 <= b <= n2):
        raise ValueError(f"bảng không hợp lệ: {a}/{n1} vs {b}/{n2}")
    k = a + b
    total = n1 + n2
    if total == 0:
        return 1.0
    denom = comb(total, k)

    def prob(x):
        return comb(n1, x) * comb(n2, k - x) / denom

    p_obs = prob(a)
    lo, hi = max(0, k - n2), min(n1, k)
    p = sum(prob(x) for x in range(lo, hi + 1) if prob(x) <= p_obs * (1 + REL_TOL))
    return min(1.0, p)


def holm_adjust(pvalues):
    """Holm-Bonferroni: trả danh sách p đã hiệu chỉnh theo đúng thứ tự đầu vào."""
    m = len(pvalues)
    order = sorted(range(m), key=lambda i: pvalues[i])
    adjusted = [0.0] * m
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (m - rank) * pvalues[i]))
        adjusted[i] = running
    return adjusted


def median_max(values):
    """(median, max) của danh sách số; (None, None) nếu rỗng."""
    vals = [v for v in values if v is not None]
    if not vals:
        return None, None
    return median(vals), max(vals)
