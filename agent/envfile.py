"""Load NVIDIA_API_KEY from <repo root>/.env (git-ignored, created by the owner only).

Stdlib only. The process environment wins over the file. The value is never
printed, logged, stored or put into a message: callers only learn "set"/"not set".
"""
import os
from pathlib import Path

KEY_ENV = "NVIDIA_API_KEY"
REPO_ROOT = Path(__file__).resolve().parent.parent


class KeyRejected(ValueError):
    pass


def clean_key(value):
    key = (value or "").strip()
    if not key or not key.isascii() or not key.isprintable():
        raise KeyRejected(f"{KEY_ENV} is missing or holds control or non-ASCII characters")
    return key


def _parse(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export ") or line.startswith("export\t"):
        line = line[7:].lstrip()
    name, sep, value = line.partition("=")
    if not sep:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return name.strip(), value


def load_env(root=None):
    """Set KEY_ENV from <root>/.env if unset. Returns True if the key is set afterwards."""
    if os.environ.get(KEY_ENV):
        return True
    path = Path(root if root is not None else REPO_ROOT) / ".env"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return False  # missing/unreadable file: same as no file; no detail, no value
    for line in text.splitlines():
        kv = _parse(line)
        if kv and kv[0] == KEY_ENV and kv[1] and "\0" not in kv[1]:
            os.environ[KEY_ENV] = kv[1]
            return True
    return False
