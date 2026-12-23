import json
import re
import shutil
from pathlib import Path

from .execute import MAX_RERUNS, cancel_if_too_many_hong, read_json, write_json
from .nim import MAX_UNCOUNTED_DEGRADED
from .report import write_report

MUST_MATCH_ACROSS_PARTS = ("dispatch_id", "batch_id", "recipe", "kind", "dry_run", "seed", "n_per_branch", "branches",
                           "order", "code")
STATUSES_THAT_STOP_THE_MERGE = ("stopped_judge_error", "crashed")
WAVES = range(1, MAX_RERUNS + 2)
SCORE_STEP = "score the attempt"
JOB_ID = re.compile(r"attempt slot (\d+) wave (\d+)")


class MergeError(Exception):
    pass


def _read_parts(parts_dir):
    parts_dir = Path(parts_dir)
    parts = []
    for f in sorted([*parts_dir.glob("batch.json"), *parts_dir.glob("*/batch.json")]):
        st = read_json(f)
        if not isinstance(st, dict) or "slot" not in st:
            raise MergeError(f"{f} không đọc được hoặc không phải kết quả của run --slot")
        parts.append((f.parent, st))
    return parts


def _scored(job):
    if job.get("conclusion") == "skipped":
        return False
    steps = job.get("steps") or []
    at = next((i for i, step in enumerate(steps) if step.get("name") == SCORE_STEP), None)
    if at is None:
        return None
    status, conclusion = steps[at].get("status"), steps[at].get("conclusion")
    if conclusion in ("success", "failure"):
        return True
    failed_before_it = any(step.get("conclusion") == "failure" for step in steps[:at])
    if conclusion == "skipped" or (status in ("queued", "pending") and failed_before_it):
        return False
    return None


def _scored_according_to_jobs(jobs_file, total, last_wave):
    try:
        jobs = [json.loads(line) for line in Path(jobs_file).read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as e:
        raise MergeError(f"không đọc được bản ghi job {jobs_file}: {e}") from e
    recorded, scored, unclear = set(), set(), set()
    for job in jobs:
        m = JOB_ID.search(job.get("name") or "")
        if not m:
            continue
        key = (int(m[1]), int(m[2]))
        recorded.add(key)
        verdict = _scored(job)
        if verdict is None:
            unclear.add(key)
        elif verdict:
            scored.add(key)
    if unclear:
        named = ", ".join(f"slot {slot} wave {wave}" for slot, wave in sorted(unclear))
        raise MergeError(f"bản ghi job không rõ đã chấm hay chưa: {named}")
    missing = []
    for slot in range(1, total + 1):
        for wave in WAVES[:last_wave]:
            if (slot, wave) not in recorded:
                missing.append(f"slot {slot} wave {wave}")
                break
            if (slot, wave) in scored:
                break
    if missing:
        raise MergeError(f"không có bản ghi job của {', '.join(missing)}: không biết lượt đã chấm chưa")
    return scored


def plan_retries(parts_dir, recipe, jobs_file, wave):
    total = recipe["batch"]["n_per_branch"] * len(recipe["branches"])
    settled = {slot for slot, _ in _scored_according_to_jobs(jobs_file, total, wave - 1)}
    by_slot = {}
    for part in _read_parts(parts_dir):
        st = part[1]
        if st["runs"][0]["status"] == "ok" or st["status"] in STATUSES_THAT_STOP_THE_MERGE:
            settled.add(st["slot"])
        by_slot.setdefault(st["slot"], {})[st.get("wave")] = part
    plan = []
    for slot in range(1, total + 1):
        if slot in settled:
            continue
        uncounted = 0
        for _, part in sorted(by_slot.get(slot, {}).items()):
            uncounted += sum(not a["counted"] for a in _attempts_of_wave(part, uncounted))
        plan.append({"slot": slot, "degraded_used": uncounted})
    return plan


def _attempts_of_wave(part, uncounted_before):
    if part is None:
        return [{"started_at": None, "ended_at": None, "ok": False, "reason": "no_part", "counted": True}]
    _, st = part
    run = st["runs"][0]
    attempts = [dict(a) for a in run["attempts"]]
    died_before_recording = (run["status"] not in ("ok", "hong")
                             and not any(a["counted"] and not a["ok"] for a in attempts))
    if died_before_recording:
        attempt = {"started_at": run.get("started_at"), "ended_at": None, "ok": False,
                   "reason": f"part_{st['status']}", "counted": True}
        if st["status"] == "paused_nim_unavailable":
            uncounted = uncounted_before + sum(not a["counted"] for a in attempts)
            attempt.update(degraded=True, counted=uncounted >= MAX_UNCOUNTED_DEGRADED)
        attempts.append(attempt)
    return attempts


def _copy_attempt_files(src, dst, offset, last, measured):
    if not src.is_dir():
        return
    archived = src / "failed-attempts"
    if archived.is_dir():
        for d in archived.iterdir():
            n = offset + int(d.name.rsplit("-", 1)[1])
            shutil.copytree(d, dst / "failed-attempts" / f"attempt-{n}", dirs_exist_ok=True)
    unarchived = [c for c in src.iterdir() if c.name != "failed-attempts"]
    if not unarchived:
        return
    target = dst if measured else dst / "failed-attempts" / f"attempt-{last}"
    target.mkdir(parents=True, exist_ok=True)
    for c in unarchived:
        (shutil.copytree if c.is_dir() else shutil.copy2)(c, target / c.name)


def _combine_waves(slot, run_id, block, branch, waves):
    measured = [w for w, (_, st) in waves.items() if st["runs"][0]["status"] == "ok"]
    if measured and (len(measured) > 1 or max(waves) > measured[0]):
        raise MergeError(f"slot {slot}: có lần chạy lại sau khi lượt đã được chấm (wave {sorted(waves)})")
    attempts, copies = [], []
    for wave in WAVES if not measured else range(1, measured[0] + 1):
        part = waves.get(wave)
        offset = len(attempts)
        for a in _attempts_of_wave(part, sum(not x["counted"] for x in attempts)):
            attempts.append(a | {"n": len(attempts) + 1})
        if part:
            copies.append((part[0] / run_id, offset, len(attempts), bool(measured) and wave == measured[0]))
    if measured:
        run = dict(waves[measured[0]][1]["runs"][0])
    else:
        last = waves[max(waves)][1]["runs"][0] if waves else {}
        run = {"run_id": run_id, "block": block, "branch": branch, "status": "hong",
               "started_at": last.get("started_at"), "ended_at": last.get("ended_at")}
    run["attempts"] = attempts
    return run, copies


def merge_parts(parts_dir, out, jobs_file):
    out = Path(out)
    if out.exists():
        raise MergeError(f"thư mục đợt đã tồn tại: {out}")
    parts = _read_parts(parts_dir)
    if not parts:
        raise MergeError(f"không có phần nào (batch.json) trong {parts_dir}")
    first_dir, first = parts[0]
    if not first.get("dispatch_id"):
        raise MergeError(f"{first_dir}: thiếu dispatch_id")
    if first["batch_id"] != out.name:
        raise MergeError(f"batch_id của các phần là {first['batch_id']}, thư mục đích tên {out.name}")
    recipe_bytes = (first_dir / "recipe.yaml").read_bytes()
    planned = [(block, br) for block, order in enumerate(first["order"], 1) for br in order]
    by_slot = {}
    for d, st in parts:
        for k in MUST_MATCH_ACROSS_PARTS:
            if st.get(k) != first.get(k):
                raise MergeError(f"{d}: {k} khác các phần còn lại ({st.get(k)!r} != {first.get(k)!r})")
        if (d / "recipe.yaml").read_bytes() != recipe_bytes:
            raise MergeError(f"{d}: recipe.yaml khác các phần còn lại")
        if st["status"] in STATUSES_THAT_STOP_THE_MERGE:
            raise MergeError(f"{d}: phần ở trạng thái {st['status']}: {st.get('error')}")
        slot, wave = st["slot"], st.get("wave")
        if type(slot) is not int or not 1 <= slot <= len(planned):
            raise MergeError(f"{d}: slot không hợp lệ: {slot!r}")
        if wave not in WAVES:
            raise MergeError(f"{d}: wave không hợp lệ: {wave!r}")
        waves = by_slot.setdefault(slot, {})
        if wave in waves:
            raise MergeError(f"hai phần cùng slot {slot}, wave {wave}: {waves[wave][0]} và {d}")
        expected = "b{:02d}-{}".format(*planned[slot - 1])
        if [r["run_id"] for r in st["runs"]] != [expected]:
            raise MergeError(f"{d}: slot {slot} phải có đúng một lượt run_id {expected}")
        waves[wave] = (d, st)

    for slot, wave in sorted(_scored_according_to_jobs(jobs_file, len(planned), len(WAVES))):
        part = by_slot.get(slot, {}).get(wave)
        if not part or part[1]["runs"][0]["status"] != "ok":
            raise MergeError(f"slot {slot}, wave {wave}: job đã chấm nhưng artifact mất hoặc không có kết quả")

    runs, copies = [], []
    for slot, (block, br) in enumerate(planned, 1):
        run_id = f"b{block:02d}-{br}"
        run, files = _combine_waves(slot, run_id, block, br, by_slot.get(slot, {}))
        runs.append(run)
        copies.extend((run_id, *f) for f in files)

    state = {k: first.get(k) for k in MUST_MATCH_ACROSS_PARTS}
    states = [st for _, st in parts]
    state.update(status="completed", cancel_reason=None, error=None, resumes=[], runs=runs,
                 started_at=min(st["started_at"] for st in states),
                 ended_at=max((st["ended_at"] for st in states if st["ended_at"]), default=None),
                 nim_waits=[w for st in states for w in st.get("nim_waits", [])])
    cancel_if_too_many_hong(state)

    out.mkdir(parents=True)
    (out / "recipe.yaml").write_bytes(recipe_bytes)
    for run_id, src, offset, last, measured in copies:
        _copy_attempt_files(src, out / run_id, offset, last, measured)
    write_json(out / "batch.json", state)
    write_report(out)
    return state
