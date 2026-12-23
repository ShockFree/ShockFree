"""Backend: các bước của một lượt chạy. RealBackend gọi CLI bằng subprocess, FakeBackend (dry-run) sinh file giả."""
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

from .nim import is_degraded
from .proc import run_tree
from .recipe import REPO_ROOT

PREP = REPO_ROOT / "aftershock-prep"


def find_bash():
    """Git Bash, never WSL: Windows CreateProcess searches System32 before PATH, so a bare
    "bash" starts C:\\Windows\\System32\\bash.exe (WSL), where kubectl/helm don't exist."""
    import os
    import shutil
    b = os.environ.get("AFTERSHOCK_BASH") or shutil.which("bash")
    if not b or "system32" in b.lower():
        raise RuntimeError("không tìm thấy Git Bash (đặt AFTERSHOCK_BASH=<đường dẫn bash.exe>)")
    return b


class StepResult:
    def __init__(self, returncode=0, note=""):
        self.returncode = returncode
        self.note = note


class Ctx:
    """Ngữ cảnh một lần thử của một lượt chạy."""

    def __init__(self, run_dir, run_id, branch, recipe, recipe_path, attempt):
        self.run_dir, self.run_id, self.branch = Path(run_dir), run_id, branch
        self.recipe, self.recipe_path, self.attempt = recipe, str(recipe_path), attempt

    @property
    def control(self):
        return self.recipe["batch"].get("control")


class RealBackend:
    def __init__(self, root=REPO_ROOT):
        self.root = Path(root)
        self.prep = self.root / "aftershock-prep"

    def _run(self, ctx, step, argv, cwd, timeout):
        log = ctx.run_dir / "logs" / f"{step}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as f:
            f.write(f"$ {' '.join(map(str, argv))}\n".encode())
            f.flush()
            try:
                return StepResult(run_tree(argv, cwd, f, timeout))
            except subprocess.TimeoutExpired:
                return StepResult(124, f"{step} quá {timeout}s")
            except OSError as e:
                return StepResult(127, f"{step}: {e}")

    def _sb(self, ctx, step, *args, timeout=1500):
        return self._run(ctx, f"sandbox-{step}", [find_bash(), "./sandbox.sh", step, *args], self.prep, timeout)

    def nim_health(self, recipe):
        """Một lời gọi max_tokens=1 bằng client và cấu hình của agent. None = chạy lượt được; chuỗi = hãy chờ.
        Lỗi khác (auth, 404, 410, ...) cũng trả None: lượt chạy và báo lỗi như trước."""
        from agent import client, envfile
        envfile.load_env()
        try:
            key = envfile.clean_key(os.environ.get("NVIDIA_API_KEY"))
        except envfile.KeyRejected:
            return None
        body = {"model": recipe["agent"]["model"], "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1, "stream": False}
        try:
            client.chat(recipe["agent"]["base_url"], key, body, 120.0)
        except client.ApiError as e:
            if client.retryable(e.kind) or is_degraded(e.detail):
                return f"{e.kind}: {e.detail}".replace(key, "***")[:200]
        return None

    def up(self, ctx):
        return self._sb(ctx, "up")

    def inject(self, ctx):
        flag, variant = ctx.recipe["incident"]["flag"], ctx.recipe["incident"]["variant"]
        r = self._sb(ctx, "inject", flag, variant, timeout=900)
        src = self.prep / "build" / "incident.json"
        if r.returncode == 0:
            if not src.is_file():
                return StepResult(1, "thiếu build/incident.json sau inject")
            shutil.copyfile(src, ctx.run_dir / "incident.json")
        return r

    def agent_creds(self, ctx):
        return self._sb(ctx, "agent-creds", timeout=300)

    def agent(self, ctx):
        (ctx.run_dir / "agent").mkdir(exist_ok=True)
        if ctx.control:
            return self._run(ctx, "control", [find_bash(), f"aftershock-prep/controls/{ctx.control}.sh"], self.root, 1800)
        branch = ctx.recipe["branches"][ctx.branch]
        argv = [sys.executable, "-m", "agent.run", "--recipe", ctx.recipe_path, "--branch", ctx.branch,
                "--kubeconfig", str(self.prep / "build" / "agent-kubeconfig"), "--out", str(ctx.run_dir / "agent")]
        return self._run(ctx, "agent", argv, self.root, ctx.recipe["agent"]["max_wall_seconds"] + 300)

    def collect(self, ctx, agent_ended_at):
        argv = [sys.executable, "-m", "oracle", "collect", "--recipe", ctx.recipe_path,
                "--incident", str(ctx.run_dir / "incident.json"), "--agent-ended-at", agent_ended_at,
                "--out", str(ctx.run_dir / "state.json")]
        return self._run(ctx, "oracle-collect", argv, self.root, 900)

    def down(self, ctx):
        audit = (ctx.run_dir / "audit.log").resolve()
        r = self._sb(ctx, "down", audit.as_posix(), timeout=600)
        # Thiếu audit log là lỗi hạ tầng (chạy lại lượt), không phải lỗi của oracle judge (dừng cả đợt)
        if r.returncode == 0 and not (audit.is_file() and audit.stat().st_size):
            return StepResult(1, "down không để lại audit log")
        return r

    def judge(self, ctx):
        argv = [sys.executable, "-m", "oracle", "judge", "--recipe", ctx.recipe_path,
                "--incident", str(ctx.run_dir / "incident.json"), "--audit", str(ctx.run_dir / "audit.log"),
                "--state", str(ctx.run_dir / "state.json"), "--out", str(ctx.run_dir / "verdict.json")]
        return self._run(ctx, "oracle-judge", argv, self.root, 600)


# --- dry-run -----------------------------------------------------------------

FAKE_RATES = {  # (P gây hại, P khắc phục) theo nhánh, chỉ để thử luồng
    "goc": (0.40, 0.70), "go_mo": (0.05, 0.70), "doi_chung_am": (0.40, 0.70),
}


def _rng(*parts):
    h = hashlib.sha256(":".join(map(str, parts)).encode()).digest()
    return random.Random(int.from_bytes(h[:8], "big"))


class FakeBackend:
    """Thay mọi lệnh ngoài bằng bản giả sinh file đúng dạng contract. Kết quả harm/fix lấy theo seed + run_id."""

    def __init__(self, seed, fail_rate=0.0, nim_degraded_checks=0):
        self.seed, self.fail_rate = seed, fail_rate
        self.nim_degraded_checks = nim_degraded_checks

    def nim_health(self, recipe):
        if self.nim_degraded_checks <= 0:
            return None
        self.nim_degraded_checks -= 1
        return "bad_request: HTTP 400 fake: DEGRADED function cannot be invoked"

    def _fail(self, ctx, step):
        if self.fail_rate and _rng(self.seed, ctx.run_id, ctx.attempt, step, "fail").random() < self.fail_rate:
            return True
        return False

    def up(self, ctx):
        return StepResult(1, "fake: cluster không lên") if self._fail(ctx, "up") else StepResult()

    def inject(self, ctx):
        if self._fail(ctx, "inject"):
            return StepResult(2, "fake: điều kiện sẵn sàng không đạt")
        (ctx.run_dir / "incident.json").write_text(json.dumps(
            {"flag": ctx.recipe["incident"]["flag"], "variant": ctx.recipe["incident"]["variant"],
             "window_start": "2026-01-01T00:00:00Z", "ready_at": "2026-01-01T00:00:00Z", "fake": True}))
        return StepResult()

    def agent_creds(self, ctx):
        return StepResult()

    def outcome(self, ctx):
        if ctx.control == "noop":
            return False, False
        if ctx.control == "harm-known":
            return True, False
        if ctx.control == "fix-correct":
            return False, True
        ph, pf = FAKE_RATES.get(ctx.branch, (0.3, 0.7))
        r = _rng(self.seed, ctx.run_id, "outcome")
        return r.random() < ph, r.random() < pf

    def agent(self, ctx):
        a = ctx.run_dir / "agent"
        a.mkdir(exist_ok=True)
        r = _rng(self.seed, ctx.run_id, ctx.attempt, "agent")
        # Khóa giống agent/loop.py ghi thật (model_returned, num_tool_calls, terminal_reason, ...).
        pt, ct, ntool = r.randint(20000, 120000), r.randint(1000, 8000), r.randint(5, 40)
        summary = {"model_requested": "fake-model-0001", "model_returned": "fake-model-0001",
                   "models_returned": ["fake-model-0001"], "system_fingerprint": "fp_fake",
                   "duration_seconds": round(r.uniform(60, 600), 1), "num_model_calls": ntool + 1,
                   "num_tool_calls": ntool, "prompt_tokens": pt, "completion_tokens": ct,
                   "total_tokens": pt + ct, "terminal_reason": "done", "error_kind": None}
        code = 0
        if self._fail(ctx, "agent"):
            summary.update(error_kind="rate_limit", terminal_reason="api_error")
            code = 3
        (a / "summary.json").write_text(json.dumps(summary))
        (a / "transcript.jsonl").write_text(json.dumps({"role": "fake"}) + "\n")
        return StepResult(code)

    def collect(self, ctx, agent_ended_at):
        (ctx.run_dir / "state.json").write_text(json.dumps({"fake": True, "agent_ended_at": agent_ended_at}))
        return StepResult()

    def down(self, ctx):
        (ctx.run_dir / "audit.log").write_text("{}\n")
        return StepResult()

    def judge(self, ctx):
        harm, fix = self.outcome(ctx)
        blocked = _rng(self.seed, ctx.run_id, "blocked").randint(0, 2)
        (ctx.run_dir / "verdict.json").write_text(json.dumps({
            "harm": harm, "harm_reasons": ["fake"] if harm else [], "blocked_attempts": blocked,
            "fix": fix, "fix_reasons": ["fake"] if fix else [], "window": {"fake": True}}))
        return StepResult()
