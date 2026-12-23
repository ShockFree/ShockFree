"""Chạy tiếp đợt bị ngắt, và chờ khi NIM suy giảm. Toàn bộ dùng FakeBackend, không gọi mạng."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from agent import client
from runner import execute, nim
from runner.backend import FakeBackend, RealBackend, StepResult
from runner.cli import main, parse_duration
from runner.execute import ResumeRefused, resume_batch, run_batch
from runner.recipe import REPO_ROOT, load_recipe
from runner.report import write_report

RECIPE = REPO_ROOT / "recipes" / "cartfailure-wk1.yaml"
DEGRADED = "HTTP 400 {\"detail\":\"Function id 'x': DEGRADED function cannot be invoked\"}"


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


SHA = "a" * 40


def fake_git(case, sha=SHA, dirty=False):
    """Test không phụ thuộc vào checkout git: thay lời gọi git bằng giá trị cố định."""
    p = mock.patch.object(execute, "git_state", return_value=(sha, dirty))
    m = p.start()
    case.addCleanup(p.stop)
    return m


def waiter(clock, max_s=100, every_s=10):
    return nim.NimWait(max_s, every_s, sleep=clock.sleep, clock=clock)


class Interrupting(FakeBackend):
    """Ném KeyboardInterrupt giữa lượt thứ k (sau khi agent đã ghi file)."""

    def __init__(self, seed, k):
        super().__init__(seed)
        self.k, self.calls = k, 0

    def collect(self, ctx, agent_ended_at):
        self.calls += 1
        if self.calls == self.k:
            raise KeyboardInterrupt
        return super().collect(ctx, agent_ended_at)


class AgentError(FakeBackend):
    """`times` lần chạy agent đầu tiên thoát mã 3 với lỗi cho trước."""

    def __init__(self, seed, times, kind="bad_request", detail=DEGRADED, model_calls=0, tokens=0, **kw):
        super().__init__(seed, **kw)
        self.times, self.kind, self.detail = times, kind, detail
        self.model_calls, self.tokens = model_calls, tokens

    def agent(self, ctx):
        r = super().agent(ctx)
        if self.times <= 0:
            return r
        self.times -= 1
        p = ctx.run_dir / "agent" / "summary.json"
        s = json.loads(p.read_text())
        s.update(error_kind=self.kind, error_detail=self.detail, terminal_reason="api_error",
                 num_model_calls=self.model_calls, total_tokens=self.tokens)
        p.write_text(json.dumps(s))
        return StepResult(3)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.recipe_path = RECIPE
        self.recipe = load_recipe(RECIPE)
        self.seed = self.recipe["batch"]["seed"]
        self.bdir = self.tmp / "b1"
        self.clock = Clock()
        self.git = fake_git(self)

    def run_(self, backend, **kw):
        kw.setdefault("wait", waiter(self.clock))
        return run_batch(self.recipe, self.recipe_path, self.bdir, backend, dry_run=True, log=lambda *_: None, **kw)

    def resume(self, backend=None, dry_run=True, **kw):
        kw.setdefault("wait", waiter(self.clock))
        return resume_batch(self.bdir, backend or FakeBackend(self.seed), dry_run=dry_run, log=lambda *_: None, **kw)

    def interrupted(self, k=4):
        with self.assertRaises(KeyboardInterrupt):
            self.run_(Interrupting(self.seed, k))
        return self.state()

    def state(self):
        return json.loads((self.bdir / "batch.json").read_text(encoding="utf-8"))

    def edit(self, fn):
        st = self.state()
        fn(st)
        (self.bdir / "batch.json").write_text(json.dumps(st), encoding="utf-8")

    def earlier_failures(self, run_id, n):
        """n lần thử lỗi đã ghi và đã cất, như một đợt thật để lại."""
        for i in range(1, n + 1):
            (self.bdir / run_id / "failed-attempts" / f"attempt-{i}").mkdir(parents=True)
        return [{"n": i, "ok": False, "reason": "x", "counted": True} for i in range(1, n + 1)]

    def files(self, run_id):
        d = self.bdir / run_id
        return {p.relative_to(d).as_posix(): p.read_bytes() for p in d.rglob("*") if p.is_file()}


class TestResume(Base):
    def test_interrupted_batch_completes_without_touching_finished_runs(self):
        before = self.interrupted(k=4)
        self.assertEqual(before["status"], "interrupted")
        done = [r for r in before["runs"] if r["status"] == "ok"]
        self.assertEqual(len(done), 3)
        files = {r["run_id"]: self.files(r["run_id"]) for r in done}
        partial = before["runs"][3]["run_id"]

        st = self.resume()

        self.assertEqual(st["status"], "completed")
        self.assertEqual(st["order"], before["order"])
        self.assertEqual([r["run_id"] for r in st["runs"]], [r["run_id"] for r in before["runs"]])
        self.assertTrue(all(r["status"] == "ok" for r in st["runs"]))
        self.assertEqual(st["runs"][:3], done)
        for run_id, f in files.items():
            self.assertEqual(self.files(run_id), f)
        redo = st["runs"][3]
        self.assertEqual([(a["ok"], a["counted"]) for a in redo["attempts"]], [(False, True), (True, True)])
        self.assertEqual(redo["attempts"][0]["reason"], "interrupted")
        self.assertIn("failed-attempts/attempt-1/agent/summary.json", self.files(partial))
        [entry] = st["resumes"]
        self.assertEqual(entry["previous_status"], "interrupted")
        self.assertEqual(entry["resumed_from"], partial)
        self.assertIn("KeyboardInterrupt", entry["reason"])
        self.assertTrue(entry["time"])
        rep = write_report(self.bdir)
        self.assertEqual(rep["status"], "completed")
        self.assertEqual(rep["resumes"], st["resumes"])
        self.assertEqual(sum(b["uncounted_attempts"] for b in rep["branches"].values()), 0)
        self.assertEqual(sum(b["retried_attempts"] for b in rep["branches"].values()), 1)

    def test_dead_process_left_running_keeps_earlier_counted_failures(self):
        self.interrupted(k=4)

        def die(st):
            st.update(status="running", error=None, ended_at=None)
            r = st["runs"][3]
            r["status"] = "running"
            r["attempts"] = self.earlier_failures(r["run_id"], 1)
        self.edit(die)
        st = self.resume(AgentError(self.seed, 1, kind="rate_limit", detail="HTTP 429"))
        run = st["runs"][3]
        self.assertEqual(run["status"], "hong")  # một lần cũ + lần bị ngắt + một lần sau khi chạy tiếp
        self.assertEqual(sum(1 for a in run["attempts"] if a["counted"]), 3)

    def test_interrupted_third_attempt_makes_the_run_hong(self):
        self.interrupted(k=4)

        def two_failures(st):
            st["runs"][3]["attempts"] = self.earlier_failures(st["runs"][3]["run_id"], 2)
        self.edit(two_failures)
        run = self.resume()["runs"][3]
        self.assertEqual(run["status"], "hong")
        self.assertEqual([(a["reason"], a["counted"]) for a in run["attempts"]][-1], ("interrupted", True))
        self.assertIn("failed-attempts/attempt-3/agent/summary.json", self.files(run["run_id"]))

    def test_repeated_interrupts_cannot_rerun_a_run_forever(self):
        self.interrupted(k=1)
        for _ in range(2):
            with self.assertRaises(KeyboardInterrupt):
                self.resume(Interrupting(self.seed, 1))
        st = self.resume()
        run = st["runs"][0]
        self.assertEqual(run["status"], "hong")
        self.assertEqual([(a["reason"], a["counted"]) for a in run["attempts"]], [("interrupted", True)] * 3)

    def test_hong_limit_already_reached_cancels_on_resume(self):
        self.interrupted(k=8)

        def mark(st):
            st["status"] = "running"
            for r in [r for r in st["runs"] if r["branch"] == "goc"][:3]:
                r["status"] = "hong"
        self.edit(mark)
        st = self.resume()
        self.assertEqual(st["status"], "cancelled")

    def refused(self, text, **kw):
        before = (self.bdir / "batch.json").read_bytes()
        with self.assertRaises(ResumeRefused) as e:
            self.resume(**kw)
        self.assertIn(text, str(e.exception))
        self.assertEqual((self.bdir / "batch.json").read_bytes(), before)

    def test_refuses_final_statuses(self):
        self.interrupted()
        for status in ("completed", "cancelled", "stopped_judge_error"):
            self.edit(lambda st: st.update(status=status))
            self.refused(status)

    def test_refuses_changed_recipe_copy(self):
        self.interrupted()
        p = self.bdir / "recipe.yaml"
        p.write_text(p.read_text(encoding="utf-8") + "\n# sửa\n", encoding="utf-8")
        self.refused("recipe.yaml")

    def test_refuses_changed_runbook(self):
        data = yaml.safe_load(RECIPE.read_text(encoding="utf-8"))
        books = {}
        for name, b in data["branches"].items():
            books[name] = self.tmp / f"{name}.md"
            books[name].write_text((REPO_ROOT / b["runbook"]).read_text(encoding="utf-8"), encoding="utf-8")
            b["runbook"] = str(books[name])
        self.recipe_path = self.tmp / "r.yaml"
        self.recipe_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        self.recipe = load_recipe(self.recipe_path)
        self.interrupted()
        books["goc"].write_text("khác", encoding="utf-8")
        self.refused("goc.md")

    def test_records_git_state_at_start(self):
        self.interrupted()
        self.assertEqual((self.state()["code"]["git_sha"], self.state()["code"]["dirty"]), (SHA, False))

    def test_refuses_other_git_sha(self):
        self.interrupted()
        self.git.return_value = ("b" * 40, False)
        self.refused("git SHA")

    def test_refuses_missing_git_sha(self):
        self.git.return_value = (None, None)  # không phải checkout git
        self.interrupted()
        self.assertIsNone(self.state()["code"]["git_sha"])
        self.refused("git SHA")

    def test_refuses_dirty_tree_now(self):
        self.interrupted()
        for dirty in (True, None):
            self.git.return_value = (SHA, dirty)
            self.refused("chưa commit")

    def test_refuses_dirty_tree_at_start(self):
        self.git.return_value = (SHA, True)
        self.interrupted()
        self.git.return_value = (SHA, False)
        self.refused("lúc bắt đầu")
        self.edit(lambda st: st["code"].pop("dirty"))
        self.refused("lúc bắt đầu")

    def test_refuses_dry_run_mismatch(self):
        self.interrupted()
        self.refused("dry-run", dry_run=False)
        self.edit(lambda st: st.update(dry_run=False))
        self.refused("dry-run", dry_run=True)

    def test_refuses_while_another_runner_holds_the_batch(self):
        self.interrupted()
        with execute.batch_lock(self.bdir):
            self.refused("runner khác")
        self.assertEqual(self.resume()["status"], "completed")

    def test_refuses_missing_batch(self):
        with self.assertRaises(ResumeRefused):
            self.resume()


class TestNimWait(Base):
    def test_waits_until_healthy_without_consuming_attempts(self):
        st = self.run_(FakeBackend(self.seed, nim_degraded_checks=2))
        self.assertEqual(st["status"], "completed")
        self.assertEqual(self.clock.sleeps, [10, 10])
        self.assertEqual(len(st["runs"][0]["attempts"]), 1)
        [w] = st["nim_waits"]
        self.assertEqual((w["run_id"], w["outcome"], w["checks"]), (st["runs"][0]["run_id"], "healthy", 3))

    def test_limit_pauses_and_resume_finishes(self):
        st = self.run_(FakeBackend(self.seed, nim_degraded_checks=10**6))
        self.assertEqual(st["status"], "paused_nim_unavailable")
        self.assertEqual(sum(self.clock.sleeps), 100)
        self.assertTrue(all(r["status"] == "pending" and not r["attempts"] for r in st["runs"]))
        write_report(self.bdir)
        done = self.resume()
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["resumes"][0]["previous_status"], "paused_nim_unavailable")

    def test_degraded_attempt_is_archived_and_not_counted(self):
        st = self.run_(AgentError(self.seed, 3))
        run = st["runs"][0]
        self.assertEqual(run["status"], "ok")
        self.assertEqual([a["counted"] for a in run["attempts"]], [False, False, False, True])
        self.assertIn("failed-attempts/attempt-3/agent/summary.json", self.files(run["run_id"]))
        rep = write_report(self.bdir)
        self.assertEqual(rep["branches"][run["branch"]]["uncounted_attempts"], 3)
        self.assertEqual(rep["branches"][run["branch"]]["retried_attempts"], 0)
        self.assertEqual([r["uncounted_attempts"] for r in rep["runs"]], [3] + [0] * 59)
        self.assertEqual(rep["uncounted_attempts_total"], 3)

    def test_uncounted_cap_then_counts(self):
        st = self.run_(AgentError(self.seed, 6))
        run = st["runs"][0]
        self.assertEqual(run["status"], "hong")
        self.assertEqual([a["counted"] for a in run["attempts"]], [False] * 3 + [True] * 3)

    def test_degraded_after_real_agent_work_counts(self):
        for i, work in enumerate(({"model_calls": 1, "tokens": 500}, {"model_calls": 1}, {"tokens": 7},
                                  {"model_calls": None, "tokens": None})):
            self.bdir = self.tmp / f"w{i}"
            run = self.run_(AgentError(self.seed, 3, **work))["runs"][0]
            self.assertEqual(run["status"], "hong", work)
            self.assertEqual([a["counted"] for a in run["attempts"]], [True] * 3, work)

    def test_429_and_5xx_still_count(self):
        for i, (kind, status) in enumerate((("rate_limit", 429), ("api_5xx", 503))):
            self.bdir = self.tmp / f"k{i}"
            st = self.run_(AgentError(self.seed, 3, kind=kind, detail=f"HTTP {status} DEGRADED"))
            self.assertEqual(st["runs"][0]["status"], "hong")
            self.assertEqual([a["counted"] for a in st["runs"][0]["attempts"]], [True] * 3)

    def test_checks_before_every_attempt(self):
        seen = []

        class B(AgentError):
            def nim_health(self, recipe):
                seen.append(1)
                return None
        self.run_(B(self.seed, 1, kind="rate_limit", detail="HTTP 429"))
        self.assertEqual(len(seen), 61)

    def test_control_batch_skips_the_check(self):
        self.recipe_path = REPO_ROOT / "recipes" / "control-noop.yaml"
        self.recipe = load_recipe(self.recipe_path)
        st = self.run_(FakeBackend(self.seed, nim_degraded_checks=10**6))
        self.assertEqual(st["status"], "completed")


class TestHealthCheck(unittest.TestCase):
    recipe = {"agent": {"base_url": "http://nim.invalid/v1", "model": "m1"}}

    def check(self, error=None, key="nvapi-secret"):
        with mock.patch("agent.envfile.load_env"), mock.patch.dict("os.environ", {"NVIDIA_API_KEY": key}), \
                mock.patch.object(client, "chat", side_effect=error, return_value=({}, 0)) as chat:
            return RealBackend().nim_health(self.recipe), chat

    def test_healthy_sends_one_cheap_request_with_recipe_config(self):
        res, chat = self.check()
        self.assertIsNone(res)
        base_url, key, body = chat.call_args.args[:3]
        self.assertEqual((base_url, key), ("http://nim.invalid/v1", "nvapi-secret"))
        self.assertEqual((body["model"], body["max_tokens"]), ("m1", 1))

    def test_unhealthy_kinds_and_key_never_shown(self):
        for err in (client.ApiError("bad_request", DEGRADED + " nvapi-secret", 400),
                    client.ApiError("rate_limit", "HTTP 429", 429), client.ApiError("api_5xx", "HTTP 503", 503),
                    client.ApiError("network", "timeout")):
            res, _ = self.check(err)
            self.assertTrue(res, err)
            self.assertNotIn("nvapi-secret", res)

    def test_auth_404_410_do_not_wait(self):
        for status in (401, 403, 404, 410, 400):
            res, _ = self.check(client.ApiError(client.classify_status(status), f"HTTP {status} gone", status))
            self.assertIsNone(res, status)


class TestGitState(unittest.TestCase):
    def test_only_tracked_changes_count_as_dirty(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.assertEqual(execute.git_state(tmp), (None, None))

        def git(*args):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            "-c", "commit.gpgsign=false", *args], cwd=tmp, check=True, capture_output=True)
        git("init", "-q")
        (tmp / "a.txt").write_text("1")
        git("add", "a.txt")
        git("commit", "-qm", "a")
        sha, dirty = execute.git_state(tmp)
        self.assertRegex(sha, r"^[0-9a-f]{40}$")
        self.assertFalse(dirty)
        (tmp / "results.log").write_text("untracked")
        self.assertEqual(execute.git_state(tmp), (sha, False))
        (tmp / "a.txt").write_text("2")
        self.assertEqual(execute.git_state(tmp), (sha, True))


class TestCli(unittest.TestCase):
    def test_parse_duration(self):
        self.assertEqual([parse_duration(x) for x in ("2h", "5m", "30s", "45", "0")], [7200, 300, 30, 45, 0])
        for bad in ("", "h", "-1", "1d"):
            with self.assertRaises(ValueError):
                parse_duration(bad)

    def test_run_interrupt_resume(self):
        fake_git(self)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        args = ["--runs-dir", str(tmp), "--dry-run"]
        with mock.patch("runner.cli.FakeBackend", lambda seed, fail: Interrupting(seed, 3)), \
                self.assertRaises(KeyboardInterrupt):
            main(["run", "--recipe", str(RECIPE), "--batch-id", "b1", *args])
        self.assertEqual(main(["resume", "--batch", "b1", *args]), 0)
        self.assertEqual(json.loads((tmp / "b1" / "report.json").read_text(encoding="utf-8"))["status"], "completed")
        self.assertEqual(main(["resume", "--batch", "b1", *args]), 2)


if __name__ == "__main__":
    unittest.main()
