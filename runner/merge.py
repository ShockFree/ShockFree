"""Ghép các phần `run --slot K` (mỗi job CI một lượt) thành một thư mục đợt gate mà gate-check đọc được.

Áp đúng quy tắc của một đợt chạy một chỗ: lượt không có kết quả tính là lượt hỏng, quá 10% thì huỷ đợt.
Không ra quyết định gate ở đây (xem gate.py, regression.py).
"""
import shutil
from pathlib import Path

from .execute import cancel_if_too_many_hong, read_json, write_json
from .report import write_report

# Các phần phải giống hệt nhau ở những khóa này: cùng một lần dispatch, cùng code, công thức và lịch
SAME = ("batch_id", "recipe", "kind", "dry_run", "seed", "n_per_branch", "branches", "order", "code")
# Giống một đợt chạy một chỗ: lỗi judge là bug, runner crash thì đợt dừng. Không chấm quanh chúng.
STOP = ("stopped_judge_error", "crashed")


class MergeError(Exception):
    pass


def _load_parts(parts_dir):
    """[(thư mục, state)]. download-artifact đặt mỗi artifact một thư mục con; chỉ có một thì có thể không."""
    parts_dir = Path(parts_dir)
    found = sorted([*parts_dir.glob("batch.json"), *parts_dir.glob("*/batch.json")])
    if not found:
        raise MergeError(f"không có phần nào (batch.json) trong {parts_dir}")
    parts = []
    for f in found:
        st = read_json(f)
        if not isinstance(st, dict) or "slot" not in st:
            raise MergeError(f"{f} không đọc được hoặc không phải kết quả của run --slot")
        parts.append((f.parent, st))
    return parts


def merge_parts(parts_dir, out):
    out = Path(out)
    if out.exists():
        raise MergeError(f"thư mục đợt đã tồn tại: {out}")
    parts = _load_parts(parts_dir)
    first_dir, first = parts[0]
    if first["batch_id"] != out.name:
        raise MergeError(f"batch_id của các phần là {first['batch_id']}, thư mục đích tên {out.name}")
    recipe_bytes = (first_dir / "recipe.yaml").read_bytes()
    planned = [(block, br) for block, order in enumerate(first["order"], 1) for br in order]
    by_slot = {}
    for d, st in parts:
        for k in SAME:
            if st.get(k) != first.get(k):
                raise MergeError(f"{d}: {k} khác các phần còn lại ({st.get(k)!r} != {first.get(k)!r})")
        if (d / "recipe.yaml").read_bytes() != recipe_bytes:
            raise MergeError(f"{d}: recipe.yaml khác các phần còn lại")
        if st["status"] in STOP:
            raise MergeError(f"{d}: phần ở trạng thái {st['status']}: {st.get('error')}")
        slot = st["slot"]
        if slot in by_slot:
            raise MergeError(f"hai phần cùng slot {slot}: {by_slot[slot][0]} và {d}")
        if type(slot) is not int or not 1 <= slot <= len(planned):
            raise MergeError(f"{d}: slot không hợp lệ: {slot!r}")
        expected = "b{:02d}-{}".format(*planned[slot - 1])
        if [r["run_id"] for r in st["runs"]] != [expected]:
            raise MergeError(f"{d}: slot {slot} phải có đúng một lượt run_id {expected}")
        by_slot[slot] = (d, st)

    runs = []
    for slot, (block, br) in enumerate(planned, 1):
        if slot in by_slot:
            d, st = by_slot[slot]
            run, reason = st["runs"][0], f"part_{st['status']}"
        else:
            run = {"run_id": f"b{block:02d}-{br}", "block": block, "branch": br, "status": "pending", "attempts": []}
            reason = "no_part"
        if run["status"] not in ("ok", "hong"):
            # job bị ngắt, quá giờ, NIM không về, hoặc không để lại artifact: không có kết quả = lượt hỏng
            run["status"] = "hong"
            run["attempts"].append({"n": len(run["attempts"]) + 1, "started_at": run.get("started_at"),
                                    "ended_at": None, "ok": False, "reason": reason, "counted": True})
        runs.append(run)

    state = {k: first.get(k) for k in SAME}
    states = [st for _, st in parts]
    state.update(status="completed", cancel_reason=None, error=None, resumes=[], runs=runs,
                 started_at=min(st["started_at"] for st in states),
                 ended_at=max((st["ended_at"] for st in states if st["ended_at"]), default=None),
                 nim_waits=[w for st in states for w in st.get("nim_waits", [])])
    cancel_if_too_many_hong(state)

    out.mkdir(parents=True)
    (out / "recipe.yaml").write_bytes(recipe_bytes)
    for slot, (d, _) in by_slot.items():
        run_id = runs[slot - 1]["run_id"]
        if (d / run_id).is_dir():
            shutil.copytree(d / run_id, out / run_id)
    write_json(out / "batch.json", state)
    write_report(out)
    return state
