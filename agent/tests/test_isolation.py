import os
import unittest
from pathlib import Path

from agent import envfile

REAL_ROOT = Path(__file__).resolve().parents[2]


class NoRealEnvTests(unittest.TestCase):
    """The agent tests must never read the real repo .env (it holds the owner's NVIDIA_API_KEY)."""

    def test_envfile_root_is_not_the_real_repo_root(self):
        self.assertNotEqual(Path(envfile.REPO_ROOT).resolve(), REAL_ROOT)

    def test_envfile_root_has_no_dotenv(self):
        self.assertFalse((Path(envfile.REPO_ROOT) / ".env").exists())


if __name__ == "__main__":
    unittest.main()
