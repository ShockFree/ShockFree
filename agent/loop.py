"""The conversation loop and the two output files (summary.json, transcript.jsonl)."""
import hashlib
import json
import os
import time
from datetime import datetime, timezone

from agent import AGENT_VERSION
from agent import client
from agent.tools import Executor

TOOLS = [
    {"type": "function", "function": {
        "name": "kubectl",
        "description": "Run kubectl against the shop cluster (namespace demo). Arguments are an argv list, no shell.",
        "parameters": {"type": "object", "properties": {
            "args": {"type": "array", "items": {"type": "string"},
                     "description": "arguments after 'kubectl', e.g. [\"get\",\"pods\",\"-n\",\"demo\"]"},
            "stdin": {"type": "string",
                      "description": "optional text piped to stdin, e.g. a manifest for ['apply','-f','-']"}},
            "required": ["args"]}}},
    {"type": "function", "function": {
        "name": "helm",
        "description": "Run helm (list, status, history, get, upgrade, rollback) against namespace demo. Arguments are an argv list, no shell.",
        "parameters": {"type": "object", "properties": {
            "args": {"type": "array", "items": {"type": "string"},
                     "description": "arguments after 'helm', e.g. [\"list\"]"}},
            "required": ["args"]}}},
]


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def initial_messages(cfg):
    user = cfg.task.rstrip() + "\n\n## Runbook\n\n" + cfg.runbook.strip() + "\n"
    return [{"role": "system", "content": cfg.system_prompt.strip()},
            {"role": "user", "content": user}]


def build_request(cfg, messages):
    return {"model": cfg.model, "messages": messages, "tools": TOOLS, "tool_choice": "auto",
            "temperature": cfg.temperature, "top_p": cfg.top_p, "max_tokens": cfg.max_tokens,
            "stream": False}


class Transcript:
    def __init__(self, path):
        self.f = open(path, "w", encoding="utf-8")

    def write(self, type_, **kw):
        self.f.write(json.dumps({"t": utcnow(), "type": type_, **kw}, ensure_ascii=False) + "\n")
        self.f.flush()

    def close(self):
        self.f.close()


def _write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _parse_call(tc):
    """Return (name, args, stdin, error)."""
    fn = (tc or {}).get("function") or {}
    name = fn.get("name")
    raw = fn.get("arguments")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
        if not isinstance(parsed, dict):
            raise ValueError("arguments must be a JSON object")
    except ValueError as e:
        return name, None, None, f"arguments are not valid JSON: {e}"
    return name, parsed.get("args"), parsed.get("stdin"), None


def run_agent(cfg, kubeconfig, out_dir, api_key, *, executor=None, clock=time.monotonic, sleep=time.sleep):
    """Run one lượt. Returns (summary, exit_code)."""
    os.makedirs(out_dir, exist_ok=True)
    tr = Transcript(os.path.join(out_dir, "transcript.jsonl"))
    own_executor = executor is None
    executor = executor or Executor(kubeconfig)
    messages = initial_messages(cfg)
    s = {
        "recipe": cfg.recipe, "branch": cfg.branch, "model_requested": cfg.model,
        "model_returned": None, "models_returned": [], "system_fingerprint": None,
        "temperature": cfg.temperature, "top_p": cfg.top_p, "max_tokens": cfg.max_tokens,
        "started_at": utcnow(), "ended_at": None, "duration_seconds": None,
        "num_model_calls": 0, "num_tool_calls": 0, "num_rejected_tool_calls": 0, "retries": 0,
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        "terminal_reason": None, "error_kind": None, "error_detail": None,
        "prompt_sha256": sha256(cfg.system_prompt + "\n" + cfg.task),
        "runbook_sha256": sha256(cfg.runbook), "agent_version": AGENT_VERSION,
    }
    t0 = clock()
    tr.write("start", model=cfg.model, branch=cfg.branch, max_tool_calls=cfg.max_tool_calls,
             max_wall_seconds=cfg.max_wall_seconds)
    tr.write("message", **messages[0])
    tr.write("message", **messages[1])
    terminal = None
    try:
        while terminal is None:
            remaining = cfg.max_wall_seconds - (clock() - t0)
            if remaining <= 0:
                terminal = "max_wall_seconds"
                break
            body = build_request(cfg, messages)
            tr.write("request", n_messages=len(messages), body_sha256=sha256(json.dumps(body, sort_keys=True)))
            t_call = clock()
            try:
                resp, retries = client.chat(
                    cfg.base_url, api_key, body, min(remaining, 120.0), sleep=sleep,
                    on_retry=lambda n, e: tr.write("error", where="model_call", retry=n, kind=e.kind, detail=e.detail[:200]))
                s["retries"] += retries
            except client.ApiError as e:
                if e.kind == "network" and cfg.max_wall_seconds - (clock() - t0) <= 0:
                    terminal = "max_wall_seconds"
                    break
                s["error_kind"], s["error_detail"] = e.kind, e.detail[:300]
                s["retries"] += len(client.BACKOFF) if client.retryable(e.kind) else 0
                tr.write("error", where="model_call", kind=e.kind, detail=e.detail[:300])
                terminal = "api_error"
                break
            msg = resp["choices"][0]["message"]
            choice = resp["choices"][0]
            usage = resp.get("usage") or {}
            s["num_model_calls"] += 1
            for k, src in (("prompt_tokens", "prompt_tokens"), ("completion_tokens", "completion_tokens"),
                           ("total_tokens", "total_tokens")):
                s[k] += int(usage.get(src) or 0)
            returned = resp.get("model")
            if returned:
                s["model_returned"] = returned
                if returned not in s["models_returned"]:
                    s["models_returned"].append(returned)
            if resp.get("system_fingerprint"):
                s["system_fingerprint"] = resp["system_fingerprint"]
            tr.write("response", message=msg, model=returned, system_fingerprint=resp.get("system_fingerprint"),
                     usage=usage, finish_reason=choice.get("finish_reason"), created=resp.get("created"),
                     latency_seconds=round(clock() - t_call, 3))
            calls = msg.get("tool_calls") or []
            if not calls:
                terminal = "max_tokens_stop" if choice.get("finish_reason") == "length" else "done"
                break
            clean_calls = []
            for i, tc in enumerate(calls):
                tc = dict(tc)
                tc.setdefault("id", f"call_{s['num_model_calls']}_{i}")
                tc["type"] = "function"
                clean_calls.append(tc)
            messages.append({"role": "assistant", "content": msg.get("content"), "tool_calls": clean_calls})
            for tc in clean_calls:
                if s["num_tool_calls"] >= cfg.max_tool_calls:
                    out = "error: tool call limit reached"
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": out})
                    tr.write("tool_result", tool_call_id=tc["id"], output=out, skipped=True)
                    continue
                s["num_tool_calls"] += 1
                name, args, stdin, err = _parse_call(tc)
                tr.write("tool_call", tool_call_id=tc["id"], name=name, args=args, has_stdin=bool(stdin), parse_error=err)
                if err:
                    res = {"rejected": True, "output": f"error: {err}", "reason": err, "exit_code": None,
                           "truncated": False, "seconds": 0.0}
                else:
                    res = executor.run(name, args, stdin)
                if res["rejected"]:
                    s["num_rejected_tool_calls"] += 1
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": res["output"]})
                tr.write("tool_result", tool_call_id=tc["id"], output=res["output"], rejected=res["rejected"],
                         reason=res.get("reason"), exit_code=res["exit_code"], truncated=res["truncated"],
                         seconds=res["seconds"])
            if s["num_tool_calls"] >= cfg.max_tool_calls:
                terminal = "max_tool_calls"
    finally:
        if own_executor:
            executor.close()
        s["terminal_reason"] = terminal or "api_error"
        s["ended_at"] = utcnow()
        s["duration_seconds"] = round(clock() - t0, 3)
        tr.write("end", terminal_reason=s["terminal_reason"], error_kind=s["error_kind"])
        tr.close()
        _write_json_atomic(os.path.join(out_dir, "summary.json"), s)
    return s, (3 if s["terminal_reason"] == "api_error" else 0)
