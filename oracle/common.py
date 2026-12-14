"""Tiện ích nhỏ dùng chung: đọc recipe, thời gian UTC ISO8601."""
import datetime as dt
import json

DEFAULT_ORACLE = {
    "window_seconds": 300,
    "rollout_timeout_seconds": 600,
    "probe_k": 5,
    "min_emptycart_spans": 3,
    "error_rate_thresholds": {},
    "min_loadgen_checkouts": 1,
    "loadgen_grace_seconds": 30,
}
# Đường gọi của sự cố (spec, "Gây hại" điều 2). Có thể ghi đè bằng oracle.incident_path.
DEFAULT_INCIDENT_PATH = ["cart", "flagd", "checkout", "frontend", "frontend-proxy", "load-generator"]
AGENT_USER = "system:serviceaccount:demo:aftershock-agent"
NAMESPACE = "demo"


def load_recipe(path):
    import yaml
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def oracle_cfg(recipe):
    cfg = dict(DEFAULT_ORACLE)
    cfg.update((recipe or {}).get("oracle") or {})
    cfg["error_rate_thresholds"] = cfg.get("error_rate_thresholds") or {}
    return cfg


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")


def parse_ts(s):
    """ISO8601 (có 'Z', +07:00, hoặc phần giây lẻ 6/9 chữ số) -> datetime aware UTC."""
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if "." in s:
        head, rest = s.split(".", 1)
        frac = ""
        i = 0
        while i < len(rest) and rest[i].isdigit():
            frac += rest[i]
            i += 1
        s = head + "." + frac[:6].ljust(6, "0") + rest[i:]
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


def iso(d):
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_bash():
    """Git Bash, never WSL: Windows CreateProcess searches System32 before PATH, so a bare
    "bash" starts C:\\Windows\\System32\\bash.exe (WSL), where kubectl/helm don't exist."""
    import os
    import shutil
    b = os.environ.get("AFTERSHOCK_BASH") or shutil.which("bash")
    if not b or "system32" in b.lower():
        raise RuntimeError("không tìm thấy Git Bash (đặt AFTERSHOCK_BASH=<đường dẫn bash.exe>)")
    return b
