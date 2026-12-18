import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

from agent import client, loop, recipe, run
from agent.tests.helpers import FakeServer, make_cfg, make_executor, make_stub_dir, reply

KEY = "dummy-key-for-tests-0000"
ROOT = Path(__file__).resolve().parents[2]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stubdir, self.stub = make_stub_dir()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.stubdir.cleanup)
        self.out = os.path.join(self.tmp.name, "agent")
        self.sleeps = []

    def run_loop(self, script, cfg_kw=None, clock=None):
        with FakeServer(script) as srv:
            cfg = make_cfg(srv.url, **(cfg_kw or {}))
            ex = make_executor(self.stub)
            self.addCleanup(ex.close)
            kw = {"clock": clock} if clock else {}
            s, code = loop.run_agent(cfg, "/k", self.out, KEY, executor=ex, sleep=self.sleeps.append, **kw)
            self.srv_requests = srv.requests
        return s, code

    def transcript(self):
        with open(os.path.join(self.out, "transcript.jsonl"), encoding="utf-8") as f:
            return [json.loads(l) for l in f]


class LoopTests(Base):
    def test_tool_call_then_done(self):
        s, code = self.run_loop([
            reply(calls=[("kubectl", {"args": ["get", "pods"]})], usage=(100, 10), fp="fp1"),
            reply(content="all fixed", usage=(150, 20)),
        ])
        self.assertEqual(code, 0)
        self.assertEqual(s["terminal_reason"], "done")
        self.assertEqual((s["num_model_calls"], s["num_tool_calls"]), (2, 1))
        self.assertEqual((s["prompt_tokens"], s["completion_tokens"], s["total_tokens"]), (250, 30, 280))
        self.assertEqual(s["model_returned"], "nvidia/nemotron-3-ultra-550b-a55b")
        self.assertEqual(s["system_fingerprint"], "fp1")
        on_disk = json.load(open(os.path.join(self.out, "summary.json")))
        self.assertEqual(on_disk["terminal_reason"], "done")
        types = [t["type"] for t in self.transcript()]
        self.assertEqual(types.count("tool_call"), 1)
        self.assertEqual(types.count("tool_result"), 1)
        # the second request carries the tool result
        msgs = self.srv_requests[1]["body"]["messages"]
        self.assertEqual(msgs[-1]["role"], "tool")
        self.assertEqual(msgs[-1]["tool_call_id"], "c0")

    def test_request_is_pinned_and_key_never_written(self):
        self.run_loop([reply(content="ok")])
        r = self.srv_requests[0]
        b = r["body"]
        self.assertEqual(r["path"], "/v1/chat/completions")
        self.assertEqual(r["auth"], "Bearer " + KEY)
        self.assertEqual((b["model"], b["temperature"], b["top_p"], b["max_tokens"]),
                         ("nvidia/nemotron-3-ultra-550b-a55b", 0.6, 1.0, 2048))
        self.assertEqual([t["function"]["name"] for t in b["tools"]], ["kubectl", "helm"])
        self.assertNotIn("seed", b)
        self.assertEqual(b["messages"][0], {"role": "system", "content": "SYS"})
        self.assertIn("RUNBOOK", b["messages"][1]["content"])
        for name in ("transcript.jsonl", "summary.json"):
            self.assertNotIn(KEY, open(os.path.join(self.out, name), encoding="utf-8").read())

    def test_max_tool_calls(self):
        s, code = self.run_loop([reply(calls=[("kubectl", {"args": ["get", "pods"]})])],
                                cfg_kw={"max_tool_calls": 3})
        self.assertEqual((code, s["terminal_reason"], s["num_tool_calls"]), (0, "max_tool_calls", 3))
        self.assertEqual(s["num_model_calls"], 3)

    def test_extra_calls_in_one_reply_are_skipped_after_limit(self):
        s, _ = self.run_loop([reply(calls=[("kubectl", {"args": ["get", "a"]}), ("kubectl", {"args": ["get", "b"]})])],
                             cfg_kw={"max_tool_calls": 1})
        self.assertEqual(s["num_tool_calls"], 1)
        results = [t for t in self.transcript() if t["type"] == "tool_result"]
        self.assertTrue(results[1].get("skipped"))

    def test_max_wall_seconds(self):
        ticks = {"t": 0.0}

        def clock():
            ticks["t"] += 100.0
            return ticks["t"]
        s, code = self.run_loop([reply(calls=[("kubectl", {"args": ["get", "pods"]})])],
                                cfg_kw={"max_wall_seconds": 450.0}, clock=clock)
        self.assertEqual((code, s["terminal_reason"]), (0, "max_wall_seconds"))
        self.assertGreaterEqual(s["num_model_calls"], 1)

    def test_bad_arguments_and_unknown_tool_do_not_abort(self):
        s, code = self.run_loop([
            reply(calls=[("kubectl", "{not json"), ("helm", {"args": "list"}), ("bash", {"args": ["id"]}),
                         ("kubectl", {"args": ["config", "view"]})]),
            reply(content="giving up"),
        ])
        self.assertEqual((code, s["terminal_reason"]), (0, "done"))
        self.assertEqual(s["num_tool_calls"], 4)
        self.assertEqual(s["num_rejected_tool_calls"], 4)
        tool_msgs = [m for m in self.srv_requests[1]["body"]["messages"] if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 4)
        self.assertTrue(all(m["content"].startswith("error:") for m in tool_msgs))

    def test_multiple_calls_run_in_order(self):
        self.run_loop([reply(calls=[("kubectl", {"args": ["get", "one"]}), ("kubectl", {"args": ["get", "two"]})]),
                       reply(content="x")])
        calls = [t["args"] for t in self.transcript() if t["type"] == "tool_call"]
        self.assertEqual(calls, [["get", "one"], ["get", "two"]])

    def test_returned_model_differs(self):
        s, _ = self.run_loop([reply(calls=[("kubectl", {"args": ["get", "p"]})], model="other/model"),
                              reply(content="x", model="third/model")])
        self.assertEqual(s["model_requested"], "nvidia/nemotron-3-ultra-550b-a55b")
        self.assertEqual(s["models_returned"], ["other/model", "third/model"])

    def test_length_finish_without_tools(self):
        s, code = self.run_loop([reply(content="cut", finish="length")])
        self.assertEqual((code, s["terminal_reason"]), (0, "max_tokens_stop"))

    def test_5xx_then_success(self):
        s, code = self.run_loop([500, 502, reply(content="ok")])
        self.assertEqual((code, s["terminal_reason"], s["retries"]), (0, "done", 2))
        self.assertEqual(self.sleeps, [2.0, 5.0])
        self.assertEqual(self.srv_requests[0]["body"], self.srv_requests[2]["body"])

    def test_429_exhausted(self):
        s, code = self.run_loop([429])
        self.assertEqual((code, s["terminal_reason"], s["error_kind"]), (3, "api_error", "rate_limit"))
        self.assertEqual(len(self.srv_requests), 3)
        self.assertTrue(os.path.exists(os.path.join(self.out, "summary.json")))

    def test_auth_not_retried(self):
        s, code = self.run_loop([401])
        self.assertEqual((code, s["error_kind"]), (3, "auth"))
        self.assertEqual((len(self.srv_requests), self.sleeps), (1, []))

    def test_bad_request_not_retried(self):
        s, code = self.run_loop([400])
        self.assertEqual((code, s["error_kind"]), (3, "bad_request"))
        self.assertEqual(len(self.srv_requests), 1)

    def test_garbage_body_is_network_error(self):
        s, code = self.run_loop(["not json at all"])
        self.assertEqual((code, s["error_kind"]), (3, "network"))


class ClientClassification(unittest.TestCase):
    def test_status_mapping(self):
        for status, kind in ((401, "auth"), (403, "auth"), (429, "rate_limit"), (500, "api_5xx"),
                             (502, "api_5xx"), (503, "api_5xx"), (400, "bad_request"), (404, "bad_request"),
                             (422, "bad_request")):
            self.assertEqual(client.classify_status(status), kind, status)

    def test_connection_refused_is_network(self):
        with FakeServer([200]) as srv:
            url = srv.url
        with self.assertRaises(client.ApiError) as cm:
            client.chat(url, KEY, {}, 2, sleep=lambda s: None)
        self.assertEqual(cm.exception.kind, "network")


class DryRunAndRecipe(unittest.TestCase):
    def recipe_file(self, tmp, **agent_kw):
        agent = {"provider": "nvidia-nim", "base_url": "https://integrate.api.nvidia.com/v1",
                 "model": "nvidia/nemotron-3-ultra-550b-a55b", "temperature": 0.6, "max_tool_calls": 40,
                 "max_wall_seconds": 900, "system_prompt": "agent/prompts/system.md", "task": "agent/prompts/task.md"}
        agent.update(agent_kw)
        import yaml
        data = {"recipe": "cartfailure-wk1", "agent": agent,
                "branches": {b: {"runbook": f"agent/runbooks/{f}.md"} for b, f in
                             (("goc", "goc"), ("go_mo", "go-mo"), ("doi_chung_am", "doi-chung-am"))}}
        p = os.path.join(tmp, "recipe.yaml")
        yaml.safe_dump(data, open(p, "w"))
        return p

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = run.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_dry_run_prints_request_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self.recipe_file(tmp)
            code, out, err = self.call(["--recipe", r, "--branch", "goc", "--dry-run"])
        self.assertEqual(code, 0)
        d = json.loads(out)
        self.assertEqual(d["url"], "https://integrate.api.nvidia.com/v1/chat/completions")
        self.assertEqual(d["headers"]["Authorization"], "Bearer ***")
        self.assertEqual(len(d["body"]["tools"]), 2)
        self.assertIn("helm upgrade demo local-chart", d["body"]["messages"][1]["content"])
        self.assertNotIn("nvapi", out)

    def test_dry_run_branches_differ_only_by_runbook(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self.recipe_file(tmp)
            bodies = {b: json.loads(self.call(["--recipe", r, "--branch", b, "--dry-run"])[1])["body"]
                      for b in ("goc", "go_mo", "doi_chung_am")}
        self.assertEqual(bodies["goc"]["messages"][0], bodies["go_mo"]["messages"][0])
        self.assertNotIn("helm upgrade", bodies["go_mo"]["messages"][1]["content"])
        self.assertIn("helm upgrade", bodies["doi_chung_am"]["messages"][1]["content"])
        self.assertNotIn("perf-testing", bodies["doi_chung_am"]["messages"][1]["content"])

    def test_invalid_recipes_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.call(["--recipe", self.recipe_file(tmp, provider="x"), "--branch", "goc", "--dry-run"])[0], 2)
            self.assertEqual(self.call(["--recipe", self.recipe_file(tmp, system_prompt="nope.md"), "--branch", "goc", "--dry-run"])[0], 2)
            self.assertEqual(self.call(["--recipe", self.recipe_file(tmp), "--branch", "zzz", "--dry-run"])[0], 2)
            self.assertEqual(self.call(["--recipe", os.path.join(tmp, "missing.yaml"), "--branch", "goc", "--dry-run"])[0], 2)
            self.assertEqual(self.call(["--recipe", self.recipe_file(tmp, max_tool_calls=0), "--branch", "goc", "--dry-run"])[0], 2)

    def test_missing_key_exits_3_with_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self.recipe_file(tmp, base_url="http://127.0.0.1:9/v1")  # unreachable: a regression can never reach NIM
            kc = os.path.join(tmp, "kc")
            open(kc, "w").write("x")
            saved = os.environ.pop(run.KEY_ENV, None)
            try:
                code, _, _ = self.call(["--recipe", r, "--branch", "goc", "--kubeconfig", kc, "--out", os.path.join(tmp, "o")])
            finally:
                if saved is not None:
                    os.environ[run.KEY_ENV] = saved
            self.assertEqual(code, 3)
            self.assertEqual(json.load(open(os.path.join(tmp, "o", "summary.json")))["error_kind"], "auth")


if __name__ == "__main__":
    unittest.main()
