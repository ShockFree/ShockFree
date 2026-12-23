"""Guard giống agent/tests: test không bao giờ đọc .env thật (chứa NVIDIA_API_KEY)."""
import atexit
import shutil
import tempfile
from pathlib import Path

from agent import envfile

REAL_REPO_ROOT = envfile.REPO_ROOT
_empty_root = Path(tempfile.mkdtemp(prefix="aftershock-hypothesis-tests-"))
envfile.REPO_ROOT = _empty_root


def _restore():
    envfile.REPO_ROOT = REAL_REPO_ROOT
    shutil.rmtree(str(_empty_root), ignore_errors=True)


atexit.register(_restore)
