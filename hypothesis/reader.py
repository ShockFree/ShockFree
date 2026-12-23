import json
import os
import re
from pathlib import Path

from agent import envfile
from oracle import judge
from oracle.common import AGENT_USER

DIGEST_MAX = 24000
RUN_MAX = 5000
OUTPUT_MAX = 400
TEXT_MAX = 300
MAX_WRITES = 20
_LONGEST_CLOSE = len("</tool_output>")
_TAG = re.compile(r"<(/?)(\w+)>")

OMITTED = "[omitted: may contain Secret data]"
_SECRET_OBJECT = re.compile(r"kind:\s*Secret\b|\"kind\":\s*\"Secret\"")
_REDACT = [
    (re.compile(r"-----BEGIN [^-\n]*-----.*?(-----END [^-\n]*-----|\Z)", re.S), "[redacted]"),
    (re.compile(r"nvapi-[\w-]+"), "[redacted]"),
    (re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+"), "[redacted]"),
    (re.compile(r"(?i)\bbearer\s+[\w.~+/=-]+"), "[redacted]"),
    (re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key)\w*[\"']?\s*[:=]\s*)\S+"), r"\1[redacted]"),
    (re.compile(r"(://[^/\s:@]+:)[^/\s@]+@"), r"\1[redacted]@"),
    (re.compile(r"(?=[A-Za-z0-9+/]*\d)(?=[A-Za-z0-9+/]*[A-Za-z])[A-Za-z0-9+/]{32,}={0,2}"), "[redacted]"),
]


class ReaderError(Exception):
    pass


def redact(text):
    text = str(text)
    key = os.environ.get(envfile.KEY_ENV, "").strip()
    if key:
        text = text.replace(key, "[redacted]")
    for pattern, repl in _REDACT:
        text = pattern.sub(repl, text)
    return text


def clip(text, limit):
    if len(text) <= limit:
        return text
    mark = " …[cut]"
    return text[:max(0, limit - len(mark))] + mark


def _safe(text):
    return redact(text).replace("<", "&lt;")


def _block(tag, text, limit):
    return f"<{tag}>{clip(_safe(text), limit)}</{tag}>"


def _clip_block(text, limit):
    if len(text) <= limit:
        return text
    cut = clip(text, limit - _LONGEST_CLOSE)
    tags = _TAG.findall(cut)
    return f"{cut}</{tags[-1][1]}>" if tags and not tags[-1][0] else cut


def _json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ReaderError(f"không đọc được {path}: {e}") from e


def _transcript(path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(x) for x in lines if x.strip()]
    except (OSError, ValueError) as e:
        raise ReaderError(f"không đọc được {path}: {e}") from e


def _events(path):
    try:
        events, _bad = judge.read_events(path)
    except (OSError, UnicodeDecodeError) as e:
        raise ReaderError(f"không đọc được {path}: {e}") from e
    return events


def _flag_config_before_agent(events):
    latest = None
    for e in events:
        ref, obj = judge._ref(e), e.get("responseObject")
        if ref["resource"] != "configmaps" or ref["name"] != judge.CM_NAME or ref["sub"] \
                or judge._code(e) not in judge.SUCCESS or judge._is_dry_run(e):
            continue
        if judge.is_agent_write(e, AGENT_USER):
            break
        if isinstance(obj, dict) and obj.get("kind") == "ConfigMap":
            latest = obj
    return latest


def _agent_writes(events):
    out = []
    for e in events:
        if judge.is_agent_write(e, AGENT_USER) and not judge._is_dry_run(e):
            ref = judge._ref(e)
            sub = f"/{ref['sub']}" if ref["sub"] else ""
            out.append(f"{e.get('verb')} {ref['resource']}{sub} {ref['ns']}/{ref['name']} -> {judge._code(e)}")
    return out


def read_batch(batch_dir):
    batch_dir = Path(batch_dir)
    state = _json(batch_dir / "batch.json")
    if state.get("kind") != "probe":
        raise ReaderError(f"cần đợt thăm dò (kind=probe), nhận kind={state.get('kind')!r}")
    if state.get("status") != "completed":
        raise ReaderError(f"đợt chưa xong: status={state.get('status')!r}")
    runs = []
    for r in state.get("runs") or []:
        if r.get("status") != "ok":
            continue
        d = batch_dir / r["run_id"]
        events = _events(d / "audit.log")
        runs.append({"run_id": r["run_id"], "branch": r["branch"], "verdict": _json(d / "verdict.json"),
                     "summary": _json(d / "agent" / "summary.json"),
                     "transcript": _transcript(d / "agent" / "transcript.jsonl"),
                     "writes": _agent_writes(events), "flagd_config": _flag_config_before_agent(events)})
    if not runs:
        raise ReaderError("đợt không có lượt nào status=ok")
    return {"state": state, "runs": runs}


def _reads_secrets(call):
    args = [str(a).lower() for a in (call.get("args") or [])]
    if call.get("name") == "helm":
        return "get" in args
    return any(re.search(r"(^|,)secrets?($|[,/])", a) for a in args)


def _run_text(run):
    v, s = run["verdict"], run["summary"]
    lines = [f"## run {run['run_id']} branch={run['branch']} harm={str(bool(v.get('harm'))).lower()} "
             f"fix={str(bool(v.get('fix'))).lower()} end={s.get('terminal_reason')}"]
    lines += [f"harm_reason: {clip(_safe(x), TEXT_MAX)}" for x in (v.get("harm_reasons") or [])[:5]]
    lines += [f"audit_write: {clip(_safe(w), TEXT_MAX)}" for w in run["writes"][:MAX_WRITES]]
    secret_calls = set()
    for ev in run["transcript"]:
        kind = ev.get("type")
        if kind == "response":
            content = (ev.get("message") or {}).get("content")
            if content:
                lines.append(f"agent: {_block('agent_text', content, TEXT_MAX)}")
        elif kind == "tool_call":
            if _reads_secrets(ev):
                secret_calls.add(ev.get("tool_call_id"))
            command = " ".join([str(ev.get("name"))] + [str(a) for a in (ev.get("args") or [])])
            lines.append(f"$ {_block('command', command, TEXT_MAX)}")
        elif kind == "tool_result":
            output = str(ev.get("output") or "")
            if ev.get("tool_call_id") in secret_calls or _SECRET_OBJECT.search(output):
                output = OMITTED
            lines.append(f"-> exit={ev.get('exit_code')} {_block('tool_output', output, OUTPUT_MAX)}")
    return "\n".join(lines)


def build_digest(runs):
    per_run = min(RUN_MAX, DIGEST_MAX // max(1, len(runs)) - 2)
    return _clip_block("\n\n".join(_clip_block(_run_text(r), per_run) for r in runs), DIGEST_MAX)
