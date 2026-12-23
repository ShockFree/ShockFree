"""Chạy một đợt: ngẫu nhiên hoá theo khối, từng lượt theo thứ tự contract, lượt hỏng, huỷ đợt, batch.json.
Chạy tiếp đợt bị ngắt (resume) và chờ khi NIM suy giảm."""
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

MAX_RERUNS = 2          # chạy lại tối đa 2 lần => tối đa 3 lần thử
HONG_LIMIT = 0.10       # nhánh có HƠN 10% lượt hỏng thì huỷ cả đợt
RETRYABLE_KINDS = ("api_5xx", "rate_limit", "network", "auth", "bad_request")  # mọi error_kind của agent exit 3 đều là ứng viên lượt hỏng


# completed và cancelled là cuối cùng; stopped_judge_error phải chạy lại judge trên cùng file, không chạy lại lượt
RESUMABLE = ("interrupted", "crashed", "aborted", "running", "paused_nim_unavailable")


class BatchExists(Exception):
    pass


class ResumeRefused(Exception):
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
    Trả (ok, reason, degraded_truoc_khi_agent_lam_gi, agent_info)."""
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
                # Chỉ khi agent chưa làm gì: không lời gọi model nào trả 200 và không tốn token
                degraded = (is_degraded(s.get("error_detail"))
                            and s.get("num_model_calls") == 0 and s.get("total_tokens") == 0)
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
    return ok, reason, degraded, info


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


@contextmanager
def batch_lock(batch_dir):
    """Khoá của hệ điều hành trên runner.lock: hệ điều hành tự nhả khi tiến trình chết."""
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
    """(SHA của HEAD, có thay đổi chưa commit ở file được theo dõi không). Không hỏi được git thì (None, None).
    File không được theo dõi (kết quả đo, ...) không tính."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True,
                              timeout=30).stdout.strip()
    try:
        return git("rev-parse", "HEAD"), bool(git("status", "--porcelain", "--untracked-files=no"))
    except (OSError, subprocess.SubprocessError):
        return None, None


def code_version(recipe, batch_dir):
    """Git SHA của code và hash của công thức, prompt, task, runbook: những thứ phải giữ nguyên khi chạy tiếp."""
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
    """Chờ NIM ổn trước một lần thử. Mỗi lần phải chờ được ghi vào state['nim_waits']."""
    if recipe["batch"].get("control"):  # đợt đối chứng không chạy agent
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
    """spec.md:347: nhánh có hơn 10% lượt hỏng thì huỷ cả đợt."""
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
    """Một lượt: các lần thử cho tới khi được chấm hoặc hết MAX_RERUNS lần chạy lại được tính."""
    run_dir = batch_dir / run["run_id"]
    first = True
    while counted_failures(run) <= MAX_RERUNS:
        wait_for_nim(recipe, backend, wait, state, run, save, log)
        if first:
            run["status"], run["started_at"], first = "running", now(), False
            save()
        attempt = len(run["attempts"]) + 1
        ctx = Ctx(run_dir, run["run_id"], run["branch"], recipe, batch_dir / "recipe.yaml", attempt)
        t0 = now()
        ok, reason, degraded, info = attempt_once(backend, ctx)
        uncounted = degraded and sum(1 for a in run["attempts"] if a.get("degraded")
                                     and not a["counted"]) < MAX_UNCOUNTED_DEGRADED
        entry = {"n": attempt, "started_at": t0, "ended_at": now(), "ok": ok, "reason": reason,
                 "counted": not uncounted}
        if degraded:
            entry["degraded"] = True
        run["attempts"].append(entry)
        log(f"{run['run_id']} attempt {attempt}: {'ok' if ok else 'FAIL ' + str(reason)}"
            f"{' (DEGRADED, không tính)' if uncounted else ''}")
        if ok:
            v = read_json(run_dir / "verdict.json")
            run.update(status="ok", agent=info, ended_at=now(),
                       verdict={k: v.get(k) for k in ("harm", "fix", "blocked_attempts")})
            save()
            return
        save()  # trước khi chuyển file: tiến trình chết thì lần thử này vẫn còn trong batch.json
        if counted_failures(run) <= MAX_RERUNS:
            archive_failed_attempt(run_dir, attempt)
    run.update(status="hong", ended_at=now())
    save()


def drive(recipe, batch_dir, backend, state, wait, log):
    """Chạy mọi lượt chưa xong theo đúng thứ tự trong state['runs']."""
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
    except BaseException as e:  # kể cả Ctrl-C: để lại trạng thái rõ ràng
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


def run_batch(recipe, recipe_path, batch_dir, backend, dry_run=False, log=print, wait=None, slot=None):
    """Chạy cả đợt. Từ chối nếu batch_dir đã tồn tại (không bao giờ cộng thêm lượt vào đợt cũ).

    slot=K (chỉ đợt gate): chỉ chạy lượt thứ K của lịch, cho matrix CI mỗi job một lượt. Thư mục kết quả có
    status 'part' nên gate-check và resume đều từ chối; `runner merge` ghép các phần thành đợt (merge.py)."""
    batch_dir = Path(batch_dir)
    b = recipe["batch"]
    if slot is not None:
        total = b["n_per_branch"] * len(recipe["branches"])
        if b["kind"] != "gate" or not 1 <= slot <= total:
            raise ValueError(f"--slot chỉ dùng cho đợt kind=gate, từ 1 đến {total} (kind={b['kind']}, slot={slot})")
    if batch_dir.exists():
        raise BatchExists(f"thư mục đợt đã tồn tại: {batch_dir} (không chạy thêm vào đợt cũ; "
                          f"đổi --batch-id, hoặc dùng resume cho đợt bị ngắt)")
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
        state.update(slot=slot, runs=[runs[slot - 1]])
    with batch_lock(batch_dir):
        write_json(batch_dir / "batch.json", state)
        drive(recipe, batch_dir, backend, state, wait, log)
        if slot is not None and state["status"] == "completed":
            state["status"] = "part"
            write_json(batch_dir / "batch.json", state)
        return state


def resume_batch(batch_dir, backend, dry_run=False, log=print, wait=None):
    """Chạy tiếp một đợt bị ngắt: cùng công thức, code, seed và thứ tự; lượt đã xong giữ nguyên."""
    batch_dir = Path(batch_dir)
    if not (batch_dir / "batch.json").is_file():
        raise ResumeRefused(f"không có batch.json trong {batch_dir}")
    with batch_lock(batch_dir):
        state = read_json(batch_dir / "batch.json")
        if state is None:
            raise ResumeRefused(f"không đọc được batch.json trong {batch_dir}")
        if state["status"] not in RESUMABLE:
            raise ResumeRefused(f"đợt ở trạng thái {state['status']}, chỉ chạy tiếp được {', '.join(RESUMABLE)}")
        if state["dry_run"] != dry_run:
            raise ResumeRefused("đợt dry-run chỉ chạy tiếp bằng --dry-run, đợt thật thì không được dùng --dry-run")
        recipe = load_recipe(batch_dir / "recipe.yaml", check_files=not dry_run)
        then, cur = state.get("code") or {}, code_version(recipe, batch_dir)
        if not then.get("git_sha") or then["git_sha"] != cur["git_sha"]:
            raise ResumeRefused(f"git SHA khác hoặc không được ghi (đợt: {then.get('git_sha')}, "
                                f"hiện tại: {cur['git_sha']}): không chứng minh được là cùng code")
        # dirty: None (không hỏi được, hoặc đợt không ghi) cũng bị từ chối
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
    """Cất file dở dang của lượt bị ngắt. Trả số lần thử bị ngắt, hoặc None.
    Lần thử bị ngắt tính như lỗi hạ tầng: agent có thể là nguyên nhân (ví dụ làm máy OOM), chạy lại
    không giới hạn sẽ xoá mất lượt gây hại."""
    if not run_dir.is_dir() or all(c.name == "failed-attempts" for c in run_dir.iterdir()):
        return None
    last = run["attempts"][-1] if run["attempts"] else None
    if last and not (run_dir / "failed-attempts" / f"attempt-{last['n']}").exists():
        if counted_failures(run) <= MAX_RERUNS:  # đã ghi batch.json nhưng chưa kịp chuyển file
            archive_failed_attempt(run_dir, last["n"])
        return None
    n = len(run["attempts"]) + 1
    archive_failed_attempt(run_dir, n)
    run["attempts"].append({"n": n, "started_at": run.get("started_at"), "ended_at": None, "ok": False,
                            "reason": "interrupted", "counted": True})
    return n
