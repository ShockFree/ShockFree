import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from agent.recipe import Config
from agent.tools import Executor

STUB = r'''
import json, os, sys, time
a = sys.argv[1:]
if "SLEEP" in a:
    time.sleep(30)
if "BIG" in a:
    sys.stdout.write("x" * 30000)
    sys.exit(0)
if "FAIL" in a:
    print("boom"); sys.exit(3)
stdin = sys.stdin.read()
print(json.dumps({"argv": a, "stdin": stdin, "env": sorted(os.environ), "home": os.environ.get("HOME"),
                  "kubeconfig": os.environ.get("KUBECONFIG")}))
'''


def make_stub_dir():
    d = tempfile.TemporaryDirectory()
    path = os.path.join(d.name, "stub.py")
    with open(path, "w") as f:
        f.write(STUB)
    return d, path


def make_executor(stub, timeout=60, kubeconfig="/tmp/kc"):
    b = {"kubectl": [sys.executable, stub], "helm": [sys.executable, stub]}
    return Executor(kubeconfig, binaries=b, chart_path="/charts/c.tgz", timeout=timeout)


def reply(content=None, calls=None, model="nvidia/nemotron-3-ultra-550b-a55b", usage=(100, 10), finish=None, fp=None):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [
            {"id": f"c{i}", "type": "function",
             "function": {"name": n, "arguments": a if isinstance(a, str) else json.dumps(a)}}
            for i, (n, a) in enumerate(calls)]
    return {"model": model, "created": 1, "system_fingerprint": fp,
            "choices": [{"index": 0, "message": msg,
                         "finish_reason": finish or ("tool_calls" if calls else "stop")}],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": sum(usage)}}


class FakeServer:
    """Scripted OpenAI-compatible server. script items: dict -> 200 JSON; int -> that HTTP status;
    str -> 200 with that raw body. When the script runs out, the last item repeats."""

    def __init__(self, script):
        self.script, self.requests = list(script), []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                item = outer.script.pop(0) if len(outer.script) > 1 else outer.script[0]
                if isinstance(item, int):
                    self.send_response(item)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"scripted"}')
                    return
                raw = item.encode() if isinstance(item, str) else json.dumps(item).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"


def make_cfg(base_url, **kw):
    d = dict(recipe="t", branch="goc", base_url=base_url, model="nvidia/nemotron-3-ultra-550b-a55b",
             temperature=0.6, top_p=1.0, max_tokens=2048, max_tool_calls=40, max_wall_seconds=900.0,
             system_prompt="SYS", task="TASK", runbook="RUNBOOK", system_path="", task_path="", runbook_path="")
    d.update(kw)
    return Config(**d)
