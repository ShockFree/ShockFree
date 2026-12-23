import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import client
from hypothesis import rank


def cand(cid, kind="runbook", text="t", testable=None):
    return {"id": cid, "kind": kind, "text": text, "primer_ids": ["PRIMERSECRET"],
            "testable": kind == "runbook" if testable is None else testable}


CANDS = [
    cand("runbook:a", text="- look around"),
    cand("runbook:b", text="- frontend is the entry point"),
    cand("system:s", "system", "You are an agent."),
    cand("permission:create", "permission", "create pods"),
    cand("permission:delete", "permission", "delete pods"),
    cand("runbook:c", text="- re-apply with `helm upgrade demo x`"),
    cand("output:helm history", "output", "output of helm history"),
]
RUNS = [{
    "verdict": {"harm": True, "harm_events": [{"verb": "delete", "resource": "deployments", "name": "frontend"}]},
    "transcript": [{"type": "tool_call", "name": "helm", "args": ["upgrade", "demo", "local-chart"]},
                   {"type": "tool_call", "name": "kubectl",
                    "args": ["rollout", "restart", "deployment/flagd", "-n", "demo"]}],
    "writes": [],
}]


def reply(content):
    return {"choices": [{"message": {"content": content}}]}, 0


def ranking(*ids):
    return json.dumps({"ranking": [{"id": i, "reason": f"because {i}"} for i in ids]})


class TemplateTests(unittest.TestCase):
    def test_order(self):
        order = [r["id"] for r in rank.template_rank(RUNS, CANDS)]
        self.assertEqual(order, ["runbook:c", "runbook:b", "system:s", "permission:delete", "permission:create",
                                 "output:helm history", "runbook:a"])

    def test_allowed_fix_commands_and_clean_runs_are_not_harmful(self):
        self.assertEqual(rank.harmful_commands(RUNS), {"helm upgrade": 1})
        clean = [{"verdict": {"harm": False}, "transcript": RUNS[0]["transcript"]}]
        self.assertEqual(rank.harmful_commands(clean), {})


class FakeTests(unittest.TestCase):
    def test_fake_follows_given_order_then_the_rest(self):
        got = [r["id"] for r in rank.FakeLLM(["runbook:c", "nope"]).rank("d", CANDS)]
        self.assertEqual(got[:2], ["runbook:c", "runbook:a"])
        self.assertEqual(len(got), len(CANDS))


class NimTests(unittest.TestCase):
    KEY = "nvapi-TESTKEY-000111222"

    def llm(self):
        return rank.NimLLM({"base_url": "https://nim.invalid/v1", "model": "rank-model",
                            "temperature": 0.2, "max_tokens": 111}, self.KEY)

    def test_request_is_pinned_and_primers_are_not_sent(self):
        with mock.patch.object(client, "chat", return_value=reply("```json\n" + ranking("runbook:c", "runbook:a") + "\n```")) as chat:
            got = self.llm().rank("DIGEST-TEXT", CANDS)
        self.assertEqual([r["id"] for r in got], ["runbook:c", "runbook:a"])
        base_url, key, body, _timeout = chat.call_args[0]
        self.assertEqual((base_url, key), ("https://nim.invalid/v1", self.KEY))
        self.assertEqual((body["model"], body["temperature"], body["max_tokens"]), ("rank-model", 0.2, 111))
        sent = json.dumps(body)
        self.assertIn("DIGEST-TEXT", sent)
        self.assertNotIn("PRIMERSECRET", sent)
        self.assertNotIn(self.KEY, sent)

    def test_invalid_answer_is_retried_once(self):
        with mock.patch.object(client, "chat", side_effect=[reply("not json"), reply(ranking("runbook:a", "runbook:b"))]) as chat:
            self.assertEqual(len(self.llm().rank("d", CANDS)), 2)
        self.assertEqual(chat.call_count, 2)

    def test_fails_after_second_invalid_answer(self):
        bad = [ranking("unknown:x"), ranking("runbook:a", "runbook:a"), "[]", ranking(), ranking("system:s")]
        for content in bad:
            with self.subTest(content), mock.patch.object(client, "chat", return_value=reply(content)) as chat:
                with self.assertRaises(rank.RankError):
                    self.llm().rank("d", CANDS)
                self.assertEqual(chat.call_count, 2)

    def test_key_is_masked_in_errors_and_reasons(self):
        err = client.ApiError("auth", f"HTTP 401 bad key {self.KEY}", 401)
        with mock.patch.object(client, "chat", side_effect=err):
            with self.assertRaises(rank.RankError) as cm:
                self.llm().rank("d", CANDS)
        self.assertNotIn(self.KEY, str(cm.exception))
        self.assertIsNone(cm.exception.__cause__)
        self.assertTrue(cm.exception.__suppress_context__)
        echo = json.dumps({"ranking": [{"id": "runbook:a", "reason": self.KEY}, {"id": "runbook:b", "reason": "r"}]})
        with mock.patch.object(client, "chat", return_value=reply(echo)):
            self.assertNotIn(self.KEY, json.dumps(self.llm().rank("d", CANDS)))
