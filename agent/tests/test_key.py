import io
import json
import logging
import os
import tempfile
import traceback
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agent import client, envfile, run
from agent.recipe import REPO_ROOT

VAR = envfile.KEY_ENV
CORE = "nvapi-FAKE-test-0000"
SECRET = "FAKE"
PADDED = [CORE + "\r\n", CORE + "\r", CORE + "\n", "   " + CORE, "\t" + CORE + " \r\n"]
BAD = ["nvapi-FAKE\r-test-0000", "nvapi-FAKE\n-test-0000", "nvapi-FAKE\r\n-test-0000\r\n",
       "nvapi-FAKE\x00-test-0000", "nvapi-FAKE-test-0000\x00", "nvapi-FAKE\t-test-0000",
       "nvapi-FAKE-test-0000\x7f", "nvapi-FAKE-test-0000\u201d", "\ufeffnvapi-FAKE-test-0000"]
EMPTY = ["", "   ", "\r\n", None]
URL = "http://nim.invalid/v1"
RECIPE = str(REPO_ROOT / "recipes" / "cartfailure-wk1.yaml")


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def ok_response():
    return Response(json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"}}]}).encode())


def http_error(body):
    return urllib.error.HTTPError(URL, 401, "Unauthorized", {}, io.BytesIO(body.encode()))


class TestCleanKey(unittest.TestCase):
    def test_surrounding_whitespace_is_stripped(self):
        for value in PADDED:
            self.assertEqual(envfile.clean_key(value), CORE, repr(value))

    def test_bad_and_empty_keys_are_rejected_without_the_value(self):
        for value in BAD + EMPTY:
            try:
                envfile.clean_key(value)
            except envfile.KeyRejected as e:
                text = str(e) + repr(e) + traceback.format_exc()
            else:
                self.fail(f"accepted: {value!r}")
            self.assertIn(VAR, text)
            self.assertNotIn(SECRET, text)

    def test_dotenv_with_nul_leaves_the_key_unset(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            os.environ.pop(VAR, None)
            Path(tmp, ".env").write_bytes(f"{VAR}=nvapi-FAKE\x00-test\n".encode())
            self.assertFalse(envfile.load_env(tmp))
            self.assertNotIn(VAR, os.environ)


class TestChatHeader(unittest.TestCase):
    def chat(self, key, **urlopen):
        with mock.patch("urllib.request.urlopen", **urlopen) as opened:
            client.chat(URL, key, {}, 1.0, sleep=lambda s: None)
        return opened

    def failure(self, key, **urlopen):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertNoLogs(level=logging.DEBUG):
            try:
                self.chat(key, **urlopen)
            except client.ApiError as e:
                return e, str(e) + repr(e) + e.detail + traceback.format_exc() + out.getvalue() + err.getvalue()
        self.fail("no ApiError")

    def test_stripped_key_reaches_the_header(self):
        for value in PADDED:
            opened = self.chat(value, return_value=ok_response())
            self.assertEqual(opened.call_args.args[0].get_header("Authorization"), f"Bearer {CORE}", repr(value))

    def test_bad_key_is_an_auth_error_and_nothing_is_sent(self):
        for value in BAD + EMPTY:
            with mock.patch("socket.create_connection", side_effect=AssertionError("network")):
                with mock.patch("urllib.request.urlopen") as opened:
                    try:
                        client.chat(URL, value, {}, 1.0)
                    except client.ApiError as e:
                        kind, text = e.kind, str(e) + repr(e) + traceback.format_exc()
                    else:
                        self.fail(f"accepted: {value!r}")
            opened.assert_not_called()
            self.assertEqual(kind, "auth")
            self.assertNotIn(SECRET, text)

    def test_server_echo_of_the_key_is_redacted(self):
        for pad in (0, 290, 299):
            e, text = self.failure(CORE + "\r\n", side_effect=http_error("x" * pad + CORE))
            self.assertEqual(e.status, 401)
            self.assertNotIn("nvapi", text, pad)

    def test_network_error_quoting_the_key_is_redacted(self):
        _, text = self.failure(CORE, side_effect=urllib.error.URLError(f"proxy refused Bearer {CORE}"))
        self.assertNotIn(SECRET, text)


class TestAgentRun(unittest.TestCase):
    def run_main(self, tmp, env):
        kubeconfig, out_dir = Path(tmp, "kc"), Path(tmp, "o")
        kubeconfig.write_text("x")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(envfile, "REPO_ROOT", Path(tmp)), \
                mock.patch("urllib.request.urlopen") as opened, mock.patch("agent.loop.Executor"), \
                redirect_stdout(out), redirect_stderr(err), self.assertNoLogs(level=logging.DEBUG):
            if VAR not in env:
                os.environ.pop(VAR, None)
            opened.side_effect = lambda *a, **k: ok_response()
            code = run.main(["--recipe", RECIPE, "--branch", "goc", "--kubeconfig", str(kubeconfig),
                             "--out", str(out_dir)])
        files = "".join(p.read_text(encoding="utf-8") for p in out_dir.rglob("*") if p.is_file())
        return code, opened, out.getvalue() + err.getvalue() + files, out_dir

    def assert_rejected(self, env, dotenv=None):
        with tempfile.TemporaryDirectory() as tmp:
            if dotenv is not None:
                Path(tmp, ".env").write_bytes(dotenv.encode())
            code, opened, text, out_dir = self.run_main(tmp, env)
            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual((code, summary["error_kind"]), (3, "auth"))
        opened.assert_not_called()
        self.assertNotIn(SECRET, text)

    def test_bad_key_from_environment(self):
        for value in (v for v in BAD if "\x00" not in v):
            self.assert_rejected({VAR: value})

    def test_bad_key_from_dotenv(self):
        for value in ("nvapi-FAKE\x00-test-0000", "nvapi-FAKE\t-test-0000"):
            self.assert_rejected({}, dotenv=f"{VAR}={value}\n")

    def test_padded_key_reaches_the_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, opened, text, _ = self.run_main(tmp, {VAR: f"  {CORE}\r\n"})
        self.assertEqual(code, 0)
        self.assertEqual(opened.call_args.args[0].get_header("Authorization"), f"Bearer {CORE}")
        self.assertNotIn(SECRET, text)


if __name__ == "__main__":
    unittest.main()
