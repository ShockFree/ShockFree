import io
import json
import logging
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from runner.backend import FakeBackend, RealBackend, StepResult
from runner.cli import main
from runner.execute import resume_batch, run_batch
from runner.nim import NimWait
from runner.recipe import REPO_ROOT, load_recipe
from runner.tests.test_resume import Interrupting, fake_git

CORE = "nvapi-FAKE-test-0000"
SECRET = "FAKE"
BAD = ["nvapi-FAKE\r-test-0000", "nvapi-FAKE\n-test-0000", "nvapi-FAKE\r\n-test-0000\r\n",
       "nvapi-FAKE-test-0000\x7f", "nvapi-FAKE-test-0000\u201d"]
RECIPE = REPO_ROOT / "recipes" / "gate-cartfailure-wk1.yaml"


class RealHealth(FakeBackend):
    nim_health = RealBackend.nim_health


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class TestKeyInBatch(unittest.TestCase):
    def run_with(self, key):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        out, err, lines = io.StringIO(), io.StringIO(), []
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": key}), mock.patch("agent.envfile.load_env"), \
                redirect_stdout(out), redirect_stderr(err), self.assertNoLogs(level=logging.DEBUG):
            state = run_batch(load_recipe(RECIPE), RECIPE, tmp / "b", RealHealth(1), dry_run=True,
                              log=lines.append, wait=NimWait(max_s=0, every_s=1))
        files = "".join(p.read_text(encoding="utf-8", errors="replace")
                        for p in (tmp / "b").rglob("*") if p.is_file() and p.name != "runner.lock")
        return state, files + out.getvalue() + err.getvalue() + "\n".join(map(str, lines))

    def test_bad_key_never_reaches_batch_files_or_output(self):
        for value in BAD:
            with mock.patch("socket.create_connection", side_effect=AssertionError("network")):
                try:
                    state, text = self.run_with(value)
                except ValueError as e:
                    self.fail(f"health check raised {type(e).__name__}")
            self.assertEqual(state["status"], "completed")
            self.assertNotIn(SECRET, text)

    def test_padded_key_reaches_the_header_of_the_health_check(self):
        body = json.dumps({"choices": [{"message": {}}]}).encode()
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: Response(body)) as opened:
            state, text = self.run_with(f" {CORE}\r\n")
        self.assertEqual(state["status"], "completed")
        self.assertEqual({c.args[0].get_header("Authorization") for c in opened.call_args_list}, {f"Bearer {CORE}"})
        self.assertNotIn(SECRET, text)


class TestPreflight(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for patcher in (mock.patch("agent.envfile.load_env"),
                        mock.patch.object(RealBackend, "_run", return_value=StepResult(1)),
                        mock.patch("socket.create_connection", side_effect=AssertionError("network"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, key):
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": key}), redirect_stdout(out), redirect_stderr(err):
            code = main(["run", "--recipe", str(RECIPE), "--batch-id", "b", "--runs-dir", str(self.tmp),
                         "--nim-wait-max", "0"])
        out.flush()
        err.flush()
        return code, (out.buffer.getvalue() + err.buffer.getvalue()).decode("utf-8")

    def test_bad_or_missing_key_stops_before_the_batch_starts(self):
        for value in BAD + ["", " \r\n"]:
            code, text = self.cli(value)
            self.assertEqual(code, 2, repr(value))
            self.assertIn("NVIDIA_API_KEY", text)
            self.assertNotIn(SECRET, text)
            self.assertFalse((self.tmp / "b").exists())
        RealBackend._run.assert_not_called()

    def test_resume_with_a_bad_key_leaves_the_batch_untouched(self):
        fake_git(self)
        batch = self.tmp / "b"
        with self.assertRaises(KeyboardInterrupt):
            run_batch(load_recipe(RECIPE), RECIPE, batch, Interrupting(1, 3), dry_run=True, log=lambda s: None)
        before = (batch / "batch.json").read_bytes()
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": BAD[0]}), self.assertRaises(ValueError) as caught:
            resume_batch(batch, RealBackend(), dry_run=True, log=lambda s: None)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertEqual((batch / "batch.json").read_bytes(), before)

    def test_control_batch_needs_no_key(self):
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": ""}):
            RealBackend().preflight(load_recipe(REPO_ROOT / "recipes" / "control-noop.yaml"))


if __name__ == "__main__":
    unittest.main()
