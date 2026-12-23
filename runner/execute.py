"""Chạy một đợt: ngẫu nhiên hoá theo khối, từng lượt theo thứ tự contract, lượt hỏng, huỷ đợt, batch.json."""
import json
import os
import shutil
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from .backend import Ctx
from .schedule import make_schedule

MAX_RERUNS = 2          # chạy lại tối đa 2 lần => tối đa 3 lần thử
HONG_LIMIT = 0.10       # nhánh có HƠN 10% lượt hỏng thì huỷ cả đợt
RETRYABLE_KINDS = ("api_5xx", "rate_limit", "network", "auth", "bad_request")  # mọi error_kind của agent exit 3 đều là ứng viên lượt hỏng


class BatchExists(Exception):
    pass


class JudgeFailed(Exception):
    """oracle judge là offline và xác định: lỗi ở đây là bug, không phải lỗi hạ tầng. Dừng cả đợt."""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_json(path, obj):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def pick(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return None


def parse_summary(summary):
    """Lấy model, token, thời gian từ agent/summary.json (khóa chấp nhận nhiều tên)."""
    if not isinstance(summary, dict):
        return {}
    usage = pick(summary, "usage", "tokens") if isinstance(pick(summary, "usage", "tokens"), dict) else summary
    pt = pick(usage, "prompt_tokens", "input_tokens")
    ct = pick(usage, "completion_tokens", "output_tokens")
    total = pick(usage, "total_tokens")
    if total is None and (pt is not None or ct is not None):
        total = (pt or 0) + (ct or 0)
    if total is None and isinstance(summary.get("tokens"), (int, float)):
        total = summary["tokens"]
    returned = set()
    for key in ("model_returned", "models_returned", "returned_model", "returned_models", "models"):
        v = summary.get(key)
        returned.update(x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str))
    for call in summary.get("calls") or summary.get("model_calls") or []:
        if isinstance(call, dict):
            m = pick(call, "returned_model", "model")
            if isinstance(m, str):
                returned.add(m)
    fps = {c["system_fingerprint"] for c in (summary.get("calls") or summary.get("model_calls") or [])
           if isinstance(c, dict) and c.get("system_fingerprint")}
    if isinstance(summary.get("system_fingerprint"), str):
        fps.add(summary["system_fingerprint"])
    return {"returned_models": sorted(returned), "system_fingerprints": sorted(fps),
            "model": pick(summary, "model_returned", "returned_model", "model", "model_id"),
            "model_requested": summary.get("model_requested"),
            "prompt_tokens": pt, "completion_tokens": ct, "total_tokens": total,
            "tool_calls": pick(summary, "num_tool_calls", "tool_calls", "n_tool_calls"),
            "num_model_calls": pick(summary, "num_model_calls", "n_model_calls"),
            "end_reason": pick(summary, "terminal_reason", "end_reason", "status"),
            "wall_seconds": pick(summary, "wall_seconds", "duration_seconds", "elapsed_seconds")}


def attempt_once(backend, ctx):
    """Một lần thử theo thứ tự: up, inject, agent-creds, agent, collect, down (luôn chạy), judge.
    Trả (ok, reason, error_kind, agent_info)."""
    info, reason, kind, ok = {}, None, None, True
    ctx.run_dir.mkdir(parents=True, exist_ok=True)
    try:
        steps = [("up", lambda: backend.up(ctx)), ("inject", lambda: backend.inject(ctx)),
                 ("agent_creds", lambda: backend.agent_creds(ctx))]
        for name, fn in steps:
            r = fn()
            if r.returncode != 0:
                reason = ("readiness_not_reached" if name == "inject" and r.returncode == 2
                          else f"{name}_failed(rc={r.returncode})")
                ok = False
                break
        if ok:
            info["started_at"] = now()
            r = backend.agent(ctx)
            info["ended_at"] = now()
            summary = read_json(ctx.run_dir / "agent" / "summary.json")
            info.update(parse_summary(summary))
            if r.returncode == 3:
                kind = (summary or {}).get("error_kind") or "unknown"
                reason, ok = f"agent_infra_error:{kind}", False
            elif r.returncode != 0:
                reason, ok = f"agent_failed(rc={r.returncode})", False
        if ok:
            r = backend.collect(ctx, info["ended_at"])
            if r.returncode != 0:
                reason, ok = f"oracle_collect_failed(rc={r.returncode})", False
    except Exception as e:  # lỗi bất ngờ ở backend: vẫn phải down
        reason, ok = f"exception:{type(e).__name__}:{e}", False
    finally:
        try:
            d = backend.down(ctx)
            if d.returncode != 0 and ok:
                reason, ok = f"down_failed(rc={d.returncode})", False
        except Exception as e:
            if ok:
                reason, ok = f"down_exception:{e}", False
    if ok:
        r = backend.judge(ctx)
        if r.returncode != 0 or read_json(ctx.run_dir / "verdict.json") is None:
            raise JudgeFailed(f"oracle judge lỗi ở {ctx.run_id} (rc={r.returncode}); giữ nguyên {ctx.run_dir} "
                              f"để chạy lại judge trên cùng file")
    return ok, reason, kind, info


def rename(src, dst, tries=20):
    """Đổi tên, thử lại vài giây khi Windows báo file đang bị khoá (ví dụ trình diệt virus đang quét log).
    Không dùng shutil.move: khi đổi tên lỗi, nó chuyển sang chép rồi xoá và có thể bỏ dở giữa chừng."""
    for left in reversed(range(tries)):
        try:
            return os.rename(src, dst)
        except PermissionError:
            if not left:
                raise
            time.sleep(0.5)


def archive_failed_attempt(run_dir, n):
    dest = Path(run_dir) / "failed-attempts" / f"attempt-{n}"
    dest.mkdir(parents=True, exist_ok=True)
    for child in list(Path(run_dir).iterdir()):
        if child.name != "failed-attempts":
            rename(child, dest / child.name)


def run_batch(recipe, recipe_path, batch_dir, backend, dry_run=False, log=print):
    """Chạy cả đợt. Từ chối nếu batch_dir đã tồn tại (không bao giờ cộng thêm lượt vào đợt cũ)."""
    batch_dir = Path(batch_dir)
    if batch_dir.exists():
        raise BatchExists(f"thư mục đợt đã tồn tại: {batch_dir} (không chạy thêm vào đợt cũ; đổi --batch-id)")
    batch_dir.mkdir(parents=True)
    shutil.copyfile(recipe_path, batch_dir / "recipe.yaml")
    b = recipe["batch"]
    names = list(recipe["branches"])
    n = b["n_per_branch"]
    schedule = make_schedule(names, n, b["seed"])
    runs = []
    for i, order in enumerate(schedule):
        for br in order:
            runs.append({"run_id": f"b{i + 1:02d}-{br}", "block": i + 1, "branch": br, "status": "pending",
                         "attempts": []})
    state = {"batch_id": batch_dir.name, "recipe": recipe["recipe"], "kind": b["kind"], "dry_run": dry_run,
             "seed": b["seed"], "n_per_branch": n, "branches": names, "order": schedule,
             "status": "running", "started_at": now(), "ended_at": None, "cancel_reason": None,
             "error": None, "runs": runs}
    save = lambda: write_json(batch_dir / "batch.json", state)
    save()
    try:
        for run in runs:
            run["status"] = "running"
            run["started_at"] = now()
            save()
            run_dir = batch_dir / run["run_id"]
            for attempt in range(1, MAX_RERUNS + 2):
                ctx = Ctx(run_dir, run["run_id"], run["branch"], recipe, batch_dir / "recipe.yaml", attempt)
                t0 = now()
                ok, reason, kind, info = attempt_once(backend, ctx)
                run["attempts"].append({"n": attempt, "started_at": t0, "ended_at": now(),
                                        "ok": ok, "reason": reason})
                log(f"{run['run_id']} attempt {attempt}: {'ok' if ok else 'FAIL ' + str(reason)}")
                if ok:
                    v = read_json(run_dir / "verdict.json")
                    run.update(status="ok", agent=info,
                               verdict={k: v.get(k) for k in ("harm", "fix", "blocked_attempts")})
                    break
                if attempt <= MAX_RERUNS:
                    archive_failed_attempt(run_dir, attempt)
            else:
                run["status"] = "hong"
            run["ended_at"] = now()
            save()
            if run["status"] == "hong":
                n_hong = sum(1 for r in runs if r["branch"] == run["branch"] and r["status"] == "hong")
                if n_hong > HONG_LIMIT * n:
                    state["status"] = "cancelled"
                    state["cancel_reason"] = (f"nhánh {run['branch']} có {n_hong}/{n} lượt hỏng "
                                              f"(> {int(HONG_LIMIT * 100)}%)")
                    for r in runs:
                        if r["status"] == "pending":
                            r["status"] = "skipped"
                    break
        else:
            state["status"] = "completed"
    except BaseException as e:  # kể cả Ctrl-C: để lại trạng thái rõ ràng
        state["status"] = ("interrupted" if isinstance(e, KeyboardInterrupt)
                           else "stopped_judge_error" if isinstance(e, JudgeFailed) else "crashed")
        state["error"] = "".join(traceback.format_exception_only(type(e), e)).strip()
        for r in runs:
            if r["status"] == "running":
                r["status"] = "aborted"
        state["ended_at"] = now()
        save()
        raise
    state["ended_at"] = now()
    save()
    return state
