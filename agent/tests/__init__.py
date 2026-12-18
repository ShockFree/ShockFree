"""Agent test package guard: the tests never read the real repo .env.

envfile.REPO_ROOT is pointed at an empty temp directory for the whole test run
(so run.main's envfile.load_env() finds no .env) and restored on exit.
"""
import atexit
import shutil
from pathlib import Path
import tempfile

from agent import envfile

REAL_REPO_ROOT = _real_root = envfile.REPO_ROOT  # for tests that check the production default
_empty_root = Path(tempfile.mkdtemp(prefix="aftershock-agent-tests-"))
envfile.REPO_ROOT = _empty_root


def _restore():
    envfile.REPO_ROOT = _real_root
    shutil.rmtree(str(_empty_root), ignore_errors=True)


atexit.register(_restore)
