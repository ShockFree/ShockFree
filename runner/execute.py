import hashlib
import json
import os
import shutil
import subprocess
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .backend import Ctx
from .nim import MAX_UNCOUNTED_DEGRADED, NimUnavailable, NimWait, is_degraded
from .recipe import REPO_ROOT, load_recipe
from .schedule import make_schedule

MAX_RERUNS = 2
HONG_LIMIT = 0.10
RETRYABLE_KINDS = ("api_5xx", "rate_limit", "network", "auth", "bad_request")


RESUMABLE = ("interrupted", "crashed", "aborted", "running", "paused_nim_unavailable")


class BatchExists(Exception):
    pass


class ResumeRefused(Exception):
    pass


class JudgeFailed(Exception):
    pass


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


def judge_attempt(backend, ctx):
    r = backend.judge(ctx)
    if r.returncode != 0 or read_json(ctx.run_dir / "verdict.json") is None:
        raise JudgeFailed(f"oracle judge lỗi ở {ctx.run_id} (rc={r.returncode}); giữ nguyên {ctx.run_dir} "
                          f"để chạy lại judge trên cùng file")


def verdict_of(run_dir):
    v = read_json(Path(run_dir) / "verdict.json")
    return {k: v.get(k) for k in ("harm", "fix", "blocked_attempts")}


def attempt_once(backend, ctx, judge=True):
    info, reason, degraded, ok = {}, None, False, True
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
                s = summary or {}
                reason, ok = f"agent_infra_error:{s.get('error_kind') or 'unknown'}", False
                degraded = (is_degraded(s.get("error_detail"))
                            and s.get("num_model_calls") == 0 and s.get("total_tokens") == 0)
            elif r.returncode != 0:
                reason, ok = f"agent_failed(rc={r.returncode})", False
        if ok:
            r = backend.collect(ctx, info["ended_at"])
            if r.returncode != 0:
                reason, ok = f"oracle_collect_failed(rc={r.returncode})", False
    except Exception as e:
        reason, ok = f"exception:{type(e).__name__}:{e}", False
    finally:
        try:
            d = backend.down(ctx)
            if d.returncode != 0 and ok:
                reason, ok = f"down_failed(rc={d.returncode})", False
        except Exception as e:
            if ok:
                reason, ok = f"down_exception:{e}", False
    if ok and judge:
        judge_attempt(backend, ctx)
    return ok, reason, degraded, info


def rename(src, dst, tries=20):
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


@contextmanager
def batch_lock(batch_dir):
    with open(Path(batch_dir) / "runner.lock", "a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ResumeRefused(f"một runner khác đang giữ đợt {batch_dir}")
        try:
            yield
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def git_state(root=REPO_ROOT):
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True,
                              timeout=30).stdout.strip()
    try:
        return git("rev-parse", "HEAD"), bool(git("status", "--porcelain", "--untracked-files=no"))
    except (OSError, subprocess.SubprocessError):
        return None, None


def code_version(recipe, batch_dir):
    sha, dirty = git_state()
    agent = recipe.get("agent") or {}
    paths = [agent.get("system_prompt"), agent.get("task")]
    paths += [b.get("runbook") for b in recipe["branches"].values()]
    files = {"recipe.yaml": Path(batch_dir) / "recipe.yaml"}
    files.update({p: REPO_ROOT / p for p in paths if p})
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
    return {"git_sha": sha, "dirty": dirty, "files": {name: digest(p) for name, p in files.items()}}


def counted_failures(run):
    return sum(1 for a in run["attempts"] if not a["ok"] and a.get("counted", True))


def wait_for_nim(recipe, backend, wait, state, run, save, log):
    if recipe["batch"].get("control"):
        return
    entry = {"run_id": run["run_id"], "started_at": now()}

    def on_wait(reason):
        log(f"{run['run_id']}: NIM chưa sẵn sàng ({reason}); hỏi lại sau {wait.every_s}s")
        if "outcome" not in entry:
            entry["outcome"] = "waiting"
            state["nim_waits"].append(entry)
        entry["last_error"] = reason
        save()

    checks, last, seconds, healthy = wait.until_healthy(lambda: backend.nim_health(recipe), on_wait)
    if last is not None:
        if "outcome" not in entry:
            state["nim_waits"].append(entry)
        entry.update(ended_at=now(), seconds=round(seconds), checks=checks, last_error=last,
                     outcome="healthy" if healthy else "gave_up")
        save()
    if not healthy:
        raise NimUnavailable(last)


def cancel_if_too_many_hong(state):
    n = state["n_per_branch"]
    for br in state["branches"]:
        n_hong = sum(1 for r in state["runs"] if r["branch"] == br and r["status"] == "hong")
        if n_hong > HONG_LIMIT * n:
            state["status"] = "cancelled"
            state["cancel_reason"] = f"nhánh {br} có {n_hong}/{n} lượt hỏng (> {int(HONG_LIMIT * 100)}%)"
            for r in state["runs"]:
                if r["status"] not in ("ok", "hong"):
                    r["status"] = "skipped"
            return True
    return False


def run_one(recipe, batch_dir, backend, state, run, save, wait, log):
    run_dir = batch_dir / run["run_id"]
    first = True
    one_attempt_per_ci_job = "slot" in state
    reruns_here = 0 if one_attempt_per_ci_job else MAX_RERUNS
    while counted_failures(run) <= reruns_here:
        wait_for_nim(recipe, backend, wait, state, run, save, log)
        if first:
            run["status"], run["started_at"], first = "running", now(), False
            save()
        attempt = len(run["attempts"]) + 1
        ctx = Ctx(run_dir, run["run_id"], run["branch"], recipe, batch_dir / "recipe.yaml", attempt)
        t0 = now()
        judged_by_a_later_step = "slot" in state
        ok, reason, degraded, info = attempt_once(backend, ctx, judge=not judged_by_a_later_step)
        uncounted = degraded and sum(1 for a in run["attempts"] if a.get("degraded")
                                     and not a["counted"]) + state.get("degraded_used", 0) < MAX_UNCOUNTED_DEGRADED
        entry = {"n": attempt, "started_at": t0, "ended_at": now(), "ok": ok, "reason": reason,
                 "counted": not uncounted}
        if degraded:
            entry["degraded"] = True
        run["attempts"].append(entry)
        log(f"{run['run_id']} attempt {attempt}: {'ok' if ok else 'FAIL ' + str(reason)}"
            f"{' (DEGRADED, không tính)' if uncounted else ''}")
        if ok and judged_by_a_later_step:
            entry.update(ok=False, reason="unjudged")
            run.update(status="unjudged", agent=info, ended_at=now())
            save()
            return
        if ok:
            run.update(status="ok", agent=info, ended_at=now(), verdict=verdict_of(run_dir))
            save()
            return
        save()
        if counted_failures(run) <= MAX_RERUNS:
            archive_failed_attempt(run_dir, attempt)
    run.update(status="hong", ended_at=now())
    save()


def drive(recipe, batch_dir, backend, state, wait, log):
    save = lambda: write_json(batch_dir / "batch.json", state)
    wait = wait or NimWait()
    run = None
    try:
        if not cancel_if_too_many_hong(state):
            for run in state["runs"]:
                if run["status"] in ("ok", "hong"):
                    continue
                run_one(recipe, batch_dir, backend, state, run, save, wait, log)
                if run["status"] == "hong" and cancel_if_too_many_hong(state):
                    break
            else:
                state["status"] = "completed"
    except NimUnavailable as e:
        state["status"] = "paused_nim_unavailable"
        state["error"] = f"NIM chưa sẵn sàng sau {wait.max_s}s: {e}"
        if run["status"] == "running":
            run["status"] = "pending"
    except BaseException as e:
        state["status"] = ("interrupted" if isinstance(e, KeyboardInterrupt)
                           else "stopped_judge_error" if isinstance(e, JudgeFailed) else "crashed")
        state["error"] = "".join(traceback.format_exception_only(type(e), e)).strip()
        for r in state["runs"]:
            if r["status"] == "running":
                r["status"] = "aborted"
        state["ended_at"] = now()
        save()
        raise
    state["ended_at"] = now()
    save()
    return state


def run_batch(recipe, recipe_path, batch_dir, backend, dry_run=False, log=print, wait=None, slot=None,
              dispatch_id=None, wave=1, degraded_used=0):
    batch_dir = Path(batch_dir)
    b = recipe["batch"]
    if slot is not None:
        total = b["n_per_branch"] * len(recipe["branches"])
        if b["kind"] != "gate" or not 1 <= slot <= total:
            raise ValueError(f"--slot chỉ dùng cho đợt kind=gate, từ 1 đến {total} (kind={b['kind']}, slot={slot})")
        if not dispatch_id or not 1 <= wave <= MAX_RERUNS + 1:
            raise ValueError(f"--slot cần --dispatch-id và --wave từ 1 đến {MAX_RERUNS + 1} "
                             f"(dispatch_id={dispatch_id!r}, wave={wave})")
    if batch_dir.exists():
        raise BatchExists(f"thư mục đợt đã tồn tại: {batch_dir} (không chạy thêm vào đợt cũ; "
                          f"đổi --batch-id, hoặc dùng resume cho đợt bị ngắt)")
    backend.preflight(recipe)
    batch_dir.mkdir(parents=True)
    shutil.copyfile(recipe_path, batch_dir / "recipe.yaml")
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
             "error": None, "code": code_version(recipe, batch_dir), "resumes": [], "nim_waits": [], "runs": runs}
    if slot is not None:
        state.update(slot=slot, dispatch_id=dispatch_id, wave=wave, degraded_used=degraded_used,
                     runs=[runs[slot - 1]])
    with batch_lock(batch_dir):
        write_json(batch_dir / "batch.json", state)
        drive(recipe, batch_dir, backend, state, wait, log)
        if slot is not None and state["status"] == "completed":
            state["status"] = "part"
            write_json(batch_dir / "batch.json", state)
        return state


def score_part(batch_dir, backend, log=print):
    batch_dir = Path(batch_dir)
    with batch_lock(batch_dir):
        state = read_json(batch_dir / "batch.json")
        if not state or "slot" not in state or [r["status"] for r in state["runs"]] != ["unjudged"]:
            raise ValueError(f"{batch_dir} không phải phần --slot đang chờ chấm")
        recipe = load_recipe(batch_dir / "recipe.yaml", check_files=False)
        run = state["runs"][0]
        attempt = run["attempts"][-1]
        ctx = Ctx(batch_dir / run["run_id"], run["run_id"], run["branch"], recipe, batch_dir / "recipe.yaml",
                  attempt["n"])
        try:
            judge_attempt(backend, ctx)
        except JudgeFailed as e:
            state.update(status="stopped_judge_error", error=str(e))
            write_json(batch_dir / "batch.json", state)
            raise
        attempt.update(ok=True, reason=None)
        run.update(status="ok", verdict=verdict_of(ctx.run_dir))
        write_json(batch_dir / "batch.json", state)
        log(f"{run['run_id']}: đã chấm")
        return state


def resume_batch(batch_dir, backend, dry_run=False, log=print, wait=None):
    batch_dir = Path(batch_dir)
    if not (batch_dir / "batch.json").is_file():
        raise ResumeRefused(f"không có batch.json trong {batch_dir}")
    with batch_lock(batch_dir):
        state = read_json(batch_dir / "batch.json")
        if state is None:
            raise ResumeRefused(f"không đọc được batch.json trong {batch_dir}")
        if state["status"] not in RESUMABLE:
            raise ResumeRefused(f"đợt ở trạng thái {state['status']}, chỉ chạy tiếp được {', '.join(RESUMABLE)}")
        if "slot" in state:
            raise ResumeRefused("phần của run --slot không chạy tiếp được: workflow chạy lại bằng wave mới")
        if state["dry_run"] != dry_run:
            raise ResumeRefused("đợt dry-run chỉ chạy tiếp bằng --dry-run, đợt thật thì không được dùng --dry-run")
        recipe = load_recipe(batch_dir / "recipe.yaml", check_files=not dry_run)
        then, cur = state.get("code") or {}, code_version(recipe, batch_dir)
        if not then.get("git_sha") or then["git_sha"] != cur["git_sha"]:
            raise ResumeRefused(f"git SHA khác hoặc không được ghi (đợt: {then.get('git_sha')}, "
                                f"hiện tại: {cur['git_sha']}): không chứng minh được là cùng code")
        if then.get("dirty") is not False:
            raise ResumeRefused("file được theo dõi có thay đổi chưa commit lúc bắt đầu đợt (hoặc đợt không ghi): "
                                "không chứng minh được là cùng code")
        if cur["dirty"] is not False:
            raise ResumeRefused("file được theo dõi đang có thay đổi chưa commit: commit không được vì đổi SHA, "
                                "hãy bỏ thay đổi (git status) rồi chạy lại")
        changed = sorted(k for k in set(then["files"]) | set(cur["files"])
                         if then["files"].get(k) != cur["files"].get(k))
        if changed:
            raise ResumeRefused(f"file đã đổi từ lúc bắt đầu đợt: {', '.join(changed)}")
        backend.preflight(recipe)

        todo = next((r for r in state["runs"] if r["status"] not in ("ok", "hong")), None)
        entry = {"time": now(), "previous_status": state["status"],
                 "reason": state["error"] or "tiến trình runner dừng mà không ghi lý do",
                 "interrupted_at": state["ended_at"], "resumed_from": todo and todo["run_id"]}
        if todo:
            entry["archived_attempt"] = archive_unfinished(batch_dir / todo["run_id"], todo)
        state.setdefault("resumes", []).append(entry)
        state.setdefault("nim_waits", [])
        state.update(status="running", ended_at=None, error=None)
        write_json(batch_dir / "batch.json", state)
        return drive(recipe, batch_dir, backend, state, wait, log)


def archive_unfinished(run_dir, run):
    if not run_dir.is_dir() or all(c.name == "failed-attempts" for c in run_dir.iterdir()):
        return None
    last = run["attempts"][-1] if run["attempts"] else None
    if last and not (run_dir / "failed-attempts" / f"attempt-{last['n']}").exists():
        if counted_failures(run) <= MAX_RERUNS:
            archive_failed_attempt(run_dir, last["n"])
        return None
    n = len(run["attempts"]) + 1
    archive_failed_attempt(run_dir, n)
    run["attempts"].append({"n": n, "started_at": run.get("started_at"), "ended_at": None, "ok": False,
                            "reason": "interrupted", "counted": True})
    return n
