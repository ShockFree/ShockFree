import ctypes
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from runner import execute, proc
from runner.backend import Ctx, FakeBackend, RealBackend, StepResult, find_bash

HEARTBEAT = "import sys, time\nfor i in range(300):\n    open(sys.argv[1], 'w').write(str(i)); time.sleep(0.1)\n"
RECIPE = {"recipe": "x", "incident": {"flag": "f", "variant": "v"}, "branches": {"goc": {}},
          "batch": {"kind": "probe", "n_per_branch": 1, "seed": 1}}


class TempCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)
        self.run_dir = self.tmp / "b01-goc"
        self.run_dir.mkdir()
        self.ctx = Ctx(self.run_dir, "b01-goc", "goc", RECIPE, "r.yaml", 1)


class StepTimeout(TempCase):
    def step(self, argv, timeout):
        t0 = time.monotonic()
        r = RealBackend()._run(self.ctx, "sandbox-up", argv, self.tmp, timeout)
        return r, time.monotonic() - t0

    def test_exit_code_and_output_of_a_normal_step(self):
        r, _ = self.step([sys.executable, "-c", "print('xin chao'); raise SystemExit(7)"], 60)
        self.assertEqual(r.returncode, 7)
        self.assertIn(b"xin chao", (self.run_dir / "logs" / "sandbox-up.log").read_bytes())

    def test_missing_program(self):
        self.assertEqual(self.step([str(self.tmp / "nope.exe")], 60)[0].returncode, 127)

    def test_grandchildren_are_stopped_and_the_log_is_released(self):
        (self.tmp / "hb.py").write_text(HEARTBEAT)
        beat = self.tmp / "beat"
        script = f'( "{Path(sys.executable).as_posix()}" hb.py beat; true ) & wait'
        r, secs = self.step([find_bash(), "-c", script], 3)
        self.assertEqual(r.returncode, 124)
        self.assertLess(secs, 15)
        self.assertTrue(beat.exists(), "tiến trình cháu chưa kịp chạy: phép thử không có giá trị")
        execute.archive_failed_attempt(self.run_dir, 1)
        self.assertTrue((self.run_dir / "failed-attempts" / "attempt-1" / "logs" / "sandbox-up.log").is_file())
        before = beat.read_text()
        time.sleep(1)
        self.assertEqual(beat.read_text(), before, "tiến trình cháu vẫn chạy sau khi bước quá hạn")

    def test_interrupt_also_stops_the_tree(self):
        (self.tmp / "hb.py").write_text(HEARTBEAT)
        beat = self.tmp / "beat"
        with mock.patch("subprocess.Popen.wait", autospec=True, side_effect=self.interrupt_first_wait(beat)):
            with self.assertRaises(KeyboardInterrupt):
                self.step([sys.executable, "hb.py", "beat"], 60)
        before = beat.read_text()
        time.sleep(1)
        self.assertEqual(beat.read_text(), before)

    @staticmethod
    def interrupt_first_wait(beat):
        wait, seen = subprocess.Popen.wait, []

        def fake(self, timeout=None):
            if not seen:
                seen.append(1)
                while not beat.exists():
                    time.sleep(0.05)
                raise KeyboardInterrupt()
            return wait(self, timeout)
        return fake


@unittest.skipUnless(os.name == "nt", "Job Object chỉ có trên Windows")
class WindowsJobAssignment(TempCase):
    def run_tree(self, code, timeout):
        with open(self.tmp / "out.log", "wb") as f:
            return proc.run_tree([sys.executable, "-c", code], self.tmp, f, timeout)

    def test_grandchild_started_before_the_job_is_assigned_does_not_escape(self):
        (self.tmp / "hb.py").write_text(HEARTBEAT)
        beat, pid = self.tmp / "beat", self.tmp / "pid"
        self.addCleanup(self.stop, pid)
        code = ("import subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, 'hb.py', 'beat'])\n"
                "open('pid', 'w').write(str(p.pid))\n"
                "time.sleep(30)\n")
        init = proc._WindowsJob.__init__

        def slow(job, p):
            time.sleep(1.5)
            init(job, p)
        with mock.patch.object(proc._WindowsJob, "__init__", slow):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.run_tree(code, 3)
        self.assertTrue(beat.exists(), "tiến trình cháu chưa kịp chạy: phép thử không có giá trị")
        before = beat.read_text()
        time.sleep(1)
        self.assertEqual(beat.read_text(), before, "tiến trình cháu thoát khỏi job")

    @staticmethod
    def stop(pid):
        try:
            os.kill(int(pid.read_text()), signal.SIGTERM)
            time.sleep(0.5)
        except (OSError, ValueError):
            pass

    def test_command_still_runs_and_times_out_without_a_job(self):
        real = ctypes.WinDLL
        for broken, result in (("CreateJobObjectW", None), ("AssignProcessToJobObject", 0)):
            def fake(name, *args, **kwargs):
                dll = real(name, *args, **kwargs)
                if name == "kernel32":
                    setattr(dll, broken, lambda *a: result)
                return dll
            with self.subTest(broken), mock.patch("ctypes.WinDLL", fake):
                self.assertEqual(self.run_tree("raise SystemExit(7)", 30), 7)
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.run_tree("import time; time.sleep(30)", 1)
                self.remove_when_released(self.tmp / "out.log")

    @staticmethod
    def remove_when_released(path, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            try:
                return path.unlink()
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def test_job_handle_is_closed_when_init_raises(self):
        from ctypes import wintypes
        real_dll, real_popen = ctypes.WinDLL, subprocess.Popen
        cases = (("AssignProcessToJobObject ném", RuntimeError("assign"), None, RuntimeError),
                 ("NtResumeProcess ném", None, KeyboardInterrupt(), KeyboardInterrupt),
                 ("NTSTATUS âm", None, -1, OSError))
        for name, assign, resume, raised in cases:
            jobs, closed, procs = [], [], []

            def fake_assign(job, process):
                jobs.append(job)
                if assign:
                    raise assign
                return 1

            def fake_resume(process):
                if isinstance(resume, BaseException):
                    raise resume
                return resume

            def fake_dll(dll_name, *args, **kwargs):
                dll = real_dll(dll_name, *args, **kwargs)
                if dll_name == "kernel32":
                    close = dll.CloseHandle
                    close.argtypes = [wintypes.HANDLE]

                    def spy_close(handle):
                        closed.append(handle)
                        return close(handle)
                    dll.CloseHandle = spy_close
                    dll.AssignProcessToJobObject = fake_assign
                elif dll_name == "ntdll":
                    dll.NtResumeProcess = fake_resume
                return dll

            class Recorded(real_popen):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    procs.append(self)

            with self.subTest(name), mock.patch("ctypes.WinDLL", fake_dll), mock.patch("subprocess.Popen", Recorded):
                with self.assertRaises(raised):
                    self.run_tree("import time; time.sleep(30)", 10)
                self.assertEqual(len(jobs), 1)
                self.assertEqual(closed, jobs, "handle của job phải được đóng đúng một lần")
                self.assertIsNotNone(procs[0].returncode, "tiến trình treo chưa bị dừng và thu dọn")


class Archive(TempCase):
    def test_short_lock_is_retried(self):
        (self.run_dir / "logs").mkdir()
        (self.run_dir / "logs" / "a.log").write_text("x")
        real, fails = os.rename, [PermissionError("khoá"), PermissionError("khoá")]

        def rename(src, dst):
            if fails:
                raise fails.pop()
            return real(src, dst)
        with mock.patch("runner.execute.os.rename", rename), mock.patch("runner.execute.time.sleep"):
            execute.archive_failed_attempt(self.run_dir, 1)
        self.assertEqual([p.name for p in self.run_dir.iterdir()], ["failed-attempts"])
        self.assertTrue((self.run_dir / "failed-attempts" / "attempt-1" / "logs" / "a.log").is_file())


class DownNeedsTheAuditLog(TempCase):
    def down(self, rc=0, audit=None):
        def sb(self_, ctx, step, *args, timeout=0):
            if audit is not None:
                Path(args[0]).write_text(audit)
            return StepResult(rc)
        with mock.patch.object(RealBackend, "_sb", sb):
            return RealBackend().down(self.ctx).returncode

    def test_down(self):
        self.assertNotEqual(self.down(), 0)
        self.assertNotEqual(self.down(audit=""), 0)
        self.assertEqual(self.down(audit="{}\n"), 0)
        self.assertEqual(self.down(rc=5, audit="{}\n"), 5)

    def test_lost_audit_log_reruns_the_run_instead_of_stopping_the_batch(self):
        class LosesFirstLog(FakeBackend):
            def down(self, ctx):
                if ctx.attempt > 1:
                    return super().down(ctx)
                with mock.patch.object(RealBackend, "_sb", lambda *a, **k: StepResult(0)):
                    return RealBackend().down(ctx)
        recipe = self.tmp / "r.yaml"
        recipe.write_text("x")
        st = execute.run_batch(RECIPE, recipe, self.tmp / "b", LosesFirstLog(1), log=lambda *_: None)
        self.assertEqual(st["status"], "completed")
        self.assertEqual([a["ok"] for a in st["runs"][0]["attempts"]], [False, True])
        self.assertIn("down_failed", json.loads((self.tmp / "b" / "batch.json").read_text(encoding="utf-8"))["runs"][0]["attempts"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
