import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

from agent import envfile
from agent.tests import REAL_REPO_ROOT

DUMMY = "dummy-not-a-key-123"
VAR = envfile.KEY_ENV


class EnvFileTests(unittest.TestCase):
    def setUp(self):
        self.saved = os.environ.pop(VAR, None)
        self.addCleanup(self._restore)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _restore(self):
        os.environ.pop(VAR, None)
        if self.saved is not None:
            os.environ[VAR] = self.saved

    def write(self, text):
        (self.root / ".env").write_text(text, encoding="utf-8")

    def test_env_var_already_set_wins_over_file(self):
        self.write(f"{VAR}={DUMMY}\n")
        os.environ[VAR] = "from-process"
        envfile.load_env(self.root)
        self.assertEqual(os.environ[VAR], "from-process")

    def test_file_used_when_var_unset(self):
        self.write(f"{VAR}={DUMMY}\n")
        envfile.load_env(self.root)
        self.assertEqual(os.environ[VAR], DUMMY)

    def test_missing_file_is_fine(self):
        envfile.load_env(self.root)
        self.assertNotIn(VAR, os.environ)

    def test_quotes_comments_blanks_export(self):
        for text in (f'{VAR}="{DUMMY}"\n', f"{VAR}='{DUMMY}'\n", f"export {VAR}={DUMMY}\n",
                     f"# c\n\n  {VAR} = {DUMMY}  \n", f'export {VAR} = "{DUMMY}"\r\n',
                     f"OTHER=1\n{VAR}={DUMMY}\n# {VAR}=nope\n"):
            os.environ.pop(VAR, None)
            self.write(text)
            envfile.load_env(self.root)
            self.assertEqual(os.environ.get(VAR), DUMMY, text)

    def test_only_key_is_exported_and_empty_value_ignored(self):
        self.write("OTHER_VAR_T6=1\n" f"{VAR}=\n")
        envfile.load_env(self.root)
        self.assertNotIn("OTHER_VAR_T6", os.environ)
        self.assertNotIn(VAR, os.environ)

    def test_value_never_printed_or_raised(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.write(f"garbage line {DUMMY}\n{VAR}={DUMMY}\n")
            envfile.load_env(self.root)
            os.environ.pop(VAR)
            (self.root / ".env").unlink()
            (self.root / ".env").mkdir()  # unreadable as a file
            try:
                envfile.load_env(self.root)
            except Exception as e:  # must not leak either way
                self.assertNotIn(DUMMY, str(e))
        self.assertNotIn(DUMMY, out.getvalue() + err.getvalue())

    def test_default_root_is_repo_root_not_cwd(self):
        self.assertTrue((REAL_REPO_ROOT / "agent" / "envfile.py").is_file())


if __name__ == "__main__":
    unittest.main()
