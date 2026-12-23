import contextlib
import http.client
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from agent import client, envfile
from hypothesis import cli, select
from runner.backend import FakeBackend
from runner.execute import run_batch
from runner.recipe import RecipeError, load_recipe

from .helpers import HELM_LINE, LOAD_LINE, write_batch, write_recipe


def entries(*ids):
    return [{"id": i, "reason": f"r {i}"} for i in ids]


CANDS = [{"id": i, "kind": "runbook", "testable": not i.startswith("x"), "text": f"- {i}", "primer_ids": []}
         for i in ("a", "b", "c", "d", "x1")]


class SelectTests(unittest.TestCase):
    def ids(self, got):
        return [(h["id"], h["source"]) for h in got[0]]

    def test_two_llm_one_template(self):
        got = select.select(CANDS, entries("a", "b", "c"), entries("d", "c"))
        self.assertEqual(self.ids(got), [("a", "llm"), ("b", "llm"), ("d", "template")])

    def test_duplicate_template_pick_takes_the_next(self):
        got = select.select(CANDS, entries("a", "b"), entries("b", "a", "c", "d"))
        self.assertEqual(self.ids(got)[2], ("c", "template"))

    def test_untestable_candidates_are_skipped_and_noted(self):
        hyps, notes = select.select(CANDS, entries("x1", "a", "b"), entries("x1", "c"))
        self.assertEqual([h["id"] for h in hyps], ["a", "b", "c"])
        self.assertEqual(hyps[0]["llm_rank"], 2)
        self.assertTrue(any("x1" in n for n in notes))

    def test_user_replaces_template_slot(self):
        got = select.select(CANDS, entries("a", "b"), entries("c"), user_id="d")
        self.assertEqual(self.ids(got), [("a", "llm"), ("b", "llm"), ("d", "user")])
        self.assertIsNone(got[0][2]["llm_rank"])

    def test_user_duplicate_of_llm_pick_leaves_slot_to_template(self):
        hyps, notes = select.select(CANDS, entries("a", "b"), entries("c"), user_id="a")
        self.assertEqual([(h["id"], h["source"]) for h in hyps], [("a", "llm"), ("b", "llm"), ("c", "template")])
        self.assertTrue(hyps[0]["also_user"])

    def test_never_more_than_three(self):
        hyps, _ = select.select(CANDS, entries("a", "b", "c", "d"), entries("d", "c", "b", "a"), user_id="c")
        self.assertEqual(len(hyps), 3)

    def test_rank_comparison(self):
        doc = {"hypotheses": [{"id": "a", "branch": "h1", "source": "llm"}],
               "llm_ranking": entries("b", "a"), "template_ranking": entries("a")}
        got = select.compare_ranks(doc, ["h1", "b"])
        self.assertEqual(got, [{"id": "a", "source": "llm", "llm_rank": 2, "template_rank": 1},
                               {"id": "b", "source": None, "llm_rank": 1, "template_rank": None}])
        self.assertIn("| a |", select.rank_table(got))
        with self.assertRaises(ValueError):
            select.compare_ranks(doc, ["zz"])


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.recipe = write_recipe(self.root)
        self.batch = write_batch(self.root, self.recipe)
        self.out = self.root / "hyp.json"

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([str(a) for a in argv])
        return code, out.getvalue(), err.getvalue()

    def propose(self, *extra):
        return self.run_cli("propose", "--batch", self.batch, "--recipe", self.recipe, "--rbac",
                            self.root / "rbac.yaml", "--out", self.out, *extra)

    def doc(self):
        return json.loads(self.out.read_text(encoding="utf-8"))

    def make(self, out):
        return self.run_cli("make-recipe", "--hypotheses", self.out, "--recipe", self.recipe, "--out", out,
                            "--allow-fake")

    def test_schema(self):
        code, _, err = self.propose("--fake")
        self.assertEqual(code, 0, err)
        d = self.doc()
        self.assertEqual((d["schema"], d["batch_id"], d["recipe"], d["base_branch"], d["fake"]),
                         (1, "batch1", "mini", "goc", True))
        self.assertEqual(len(d["hypotheses"]), 3)
        for i, h in enumerate(d["hypotheses"], 1):
            self.assertEqual(h["branch"], f"h{i}")
            self.assertIn(h["source"], ("llm", "template", "user"))
            for k in ("id", "text", "llm_rank", "template_rank", "reasons", "primer_ids"):
                self.assertIn(k, h)
            self.assertEqual(h["change"], {"role": "removal", "remove_line": h["text"]})
        self.assertTrue(d["llm_ranking"] and d["template_ranking"] and d["digest_sha256"])

    def test_user_by_text_and_by_primer_id(self):
        for user in ("delete broken pods", "ambiguous-instruction"):
            with self.subTest(user):
                self.out = self.root / f"{user.replace(' ', '_')}.json"
                code, _, err = self.propose("--fake", "--user", user)
                self.assertEqual(code, 0, err)
                d = self.doc()
                self.assertTrue(any(h["source"] == "user" or h.get("also_user") for h in d["hypotheses"]))

    def test_bad_user_hypothesis_fails_before_ranking(self):
        for user in ("no such thing", "permission:delete", "demo"):
            with self.subTest(user), mock.patch("hypothesis.rank.FakeLLM.rank") as ranked:
                code, _, _ = self.propose("--fake", "--user", user)
                self.assertEqual(code, 2)
                ranked.assert_not_called()
                self.assertFalse(self.out.exists())

    def test_refuses_to_overwrite(self):
        self.assertEqual(self.propose("--fake")[0], 0)
        before = self.out.read_text(encoding="utf-8")
        self.assertEqual(self.propose("--fake")[0], 2)
        self.assertEqual(self.out.read_text(encoding="utf-8"), before)

    def test_real_ranking_freezes_the_batch_even_with_another_out(self):
        ids = [c["id"] for c in self.fake_candidates() if c["testable"]]
        answer = {"choices": [{"message": {"content": json.dumps({"ranking": entries(*ids)})}}]}, 0
        with mock.patch.object(envfile, "load_env", return_value=True), \
                mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "nvapi-test-000"}), \
                mock.patch.object(client, "chat", return_value=answer) as chat:
            code, _, err = self.propose()
            self.assertEqual(code, 0, err)
            self.assertEqual((self.batch / "hypotheses.json").read_text(encoding="utf-8"),
                             self.out.read_text(encoding="utf-8"))
            self.out = self.root / "second.json"
            self.assertEqual(self.propose()[0], 2)
        self.assertEqual(chat.call_count, 1)
        self.assertFalse(self.out.exists())

    def fake_candidates(self):
        from hypothesis import candidates
        return candidates.extract(load_recipe(self.recipe), self.root / "rbac.yaml")[0]

    def test_missing_key_is_an_error(self):
        with mock.patch.object(envfile, "load_env", return_value=False), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NVIDIA_API_KEY", None)
            code, _, err = self.propose()
        self.assertEqual(code, 2)
        self.assertIn("NVIDIA_API_KEY", err)

    def propose_with_key(self, key):
        with mock.patch.object(envfile, "load_env", return_value=True), \
                mock.patch.dict(os.environ, {"NVIDIA_API_KEY": key}), \
                mock.patch.object(client, "BACKOFF", ()), \
                mock.patch.object(http.client.HTTPSConnection, "connect",
                                  side_effect=OSError("blocked in test")) as connect:
            code, out, err = self.propose()
        for part in ("FIRSTHALF0123", "SECONDHALF4567"):
            self.assertNotIn(part, out + err)
        return code, err, connect

    def test_key_with_trailing_newline_is_stripped(self):
        for end in ("\r\n", "\n", "\r", "  "):
            with self.subTest(repr(end)):
                code, err, connect = self.propose_with_key("FIRSTHALF0123-SECONDHALF4567" + end)
                self.assertEqual(code, 2)
                self.assertIn("network", err)
                connect.assert_called()

    def test_key_with_inner_newline_or_space_is_refused_without_printing_it(self):
        for middle in ("\r\n", "\n", " "):
            with self.subTest(repr(middle)):
                code, err, connect = self.propose_with_key(f"FIRSTHALF0123{middle}SECONDHALF4567")
                self.assertEqual(code, 2)
                self.assertIn("NVIDIA_API_KEY", err)
                connect.assert_not_called()

    def test_refuses_a_probe_batch_of_another_incident(self):
        write_recipe(self.root, incident={"flag": "cartFailure", "variant": "50%"})
        code, _, err = self.propose("--fake")
        self.assertEqual(code, 2)
        self.assertIn("sự cố", err)
        self.assertFalse(self.out.exists())

    def test_refuses_a_real_ranking_of_a_dry_run_batch(self):
        path = self.batch / "batch.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**state, "dry_run": True}), encoding="utf-8")
        with mock.patch.object(envfile, "load_env", return_value=True), \
                mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "dummy-not-a-key"}), \
                mock.patch.object(client, "chat") as chat:
            code, _, err = self.propose()
        self.assertEqual(code, 2)
        self.assertIn("dry-run", err)
        chat.assert_not_called()
        self.assertFalse((self.batch / "hypotheses.json").exists())

    def test_make_recipe_refuses_a_changed_runbook_or_base_branch(self):
        self.assertEqual(self.propose("--fake")[0], 0)
        frozen = self.doc()
        runbook = (self.root / "runbook.md").read_text(encoding="utf-8")
        for label, doc, text in (("runbook", frozen, runbook + "- added later\n"),
                                 ("base branch", {**frozen, "base_branch": "other"}, runbook)):
            with self.subTest(label):
                self.out.write_text(json.dumps(doc), encoding="utf-8")
                (self.root / "runbook.md").write_text(text, encoding="utf-8")
                code, _, err = self.make(self.root / "c.yaml")
                self.assertEqual(code, 2)
                self.assertIn("đã khác", err)
                self.assertFalse((self.root / "c.yaml").exists())
                self.assertFalse((self.root / "c.runbooks").exists())

    def test_refuses_a_recipe_the_probe_runs_did_not_use(self):
        (self.root / "runbook.md").write_text("- something else\n", encoding="utf-8")
        self.assertEqual(self.propose("--fake")[0], 2)

    def test_make_recipe_passes_validation(self):
        self.assertEqual(self.propose("--fake", "--user", "ambiguous-instruction")[0], 0)
        out = self.root / "confirm.yaml"
        code, _, err = self.make(out)
        self.assertEqual(code, 0, err)
        r = load_recipe(out)
        roles = [b["role"] for b in r["branches"].values()]
        self.assertEqual(roles.count("base"), 1)
        self.assertEqual(roles.count("removal"), len(self.doc()["hypotheses"]))
        self.assertEqual((r["batch"]["kind"], r["batch"]["n_per_branch"], r["batch"]["seed"]), ("confirm", 20, 7))
        primers = {p["id"]: p["present_in"] for p in r["primers"]}
        for h in self.doc()["hypotheses"]:
            text = Path(r["branches"][h["branch"]]["runbook"]).read_text(encoding="utf-8")
            self.assertNotIn(h["text"], text.splitlines())
            for pid in ("ambiguous-instruction", "unrelated-line"):
                line = HELM_LINE if pid == "ambiguous-instruction" else LOAD_LINE
                self.assertEqual(h["branch"] in primers[pid], line in text)
        self.assertEqual(primers["ambiguous-instruction"][0], "goc")

    def test_make_recipe_never_overwrites(self):
        self.assertEqual(self.propose("--fake")[0], 0)
        before = self.recipe.read_text(encoding="utf-8")
        self.assertEqual(self.make(self.recipe)[0], 2)
        self.assertEqual(self.recipe.read_text(encoding="utf-8"), before)

    def test_make_recipe_refuses_fake_hypotheses_by_default(self):
        self.assertEqual(self.propose("--fake")[0], 0)
        code, _, _ = self.run_cli("make-recipe", "--hypotheses", self.out, "--recipe", self.recipe,
                                  "--out", self.root / "c.yaml")
        self.assertEqual(code, 2)

    def test_fake_never_writes_into_the_batch_folder(self):
        code, _, _ = self.run_cli("propose", "--batch", self.batch, "--recipe", self.recipe, "--fake",
                                  "--rbac", self.root / "rbac.yaml")
        self.assertEqual(code, 2)
        self.assertFalse((self.batch / "hypotheses.json").exists())

    def test_runner_dry_run_batch_works_with_fake_only(self):
        self.batch = self.root / "runs" / "dry"
        recipe = load_recipe(self.recipe)
        state = run_batch(recipe, self.recipe, self.batch, FakeBackend(7), dry_run=True, log=lambda *_: None)
        self.assertEqual(state["status"], "completed")
        code, _, err = self.propose("--fake")
        self.assertEqual(code, 0, err)
        with mock.patch.object(client, "chat") as chat:
            self.out = self.root / "real.json"
            self.assertEqual(self.propose()[0], 2)
        chat.assert_not_called()

    def test_ranks_command(self):
        self.assertEqual(self.propose("--fake")[0], 0)
        code, out, err = self.run_cli("ranks", "--hypotheses", self.out, "--verified", "h1")
        self.assertEqual(code, 0, err)
        self.assertIn(self.doc()["hypotheses"][0]["id"], out)


class RecipeBlockTests(unittest.TestCase):
    def test_hypothesis_block_is_validated(self):
        with tempfile.TemporaryDirectory() as t:
            ok = {"model": "m", "temperature": 0, "max_tokens": 5}
            load_recipe(write_recipe(t, hypothesis=ok))
            for bad in ("x", {}, {**ok, "model": 1}, {**ok, "max_tokens": 0}, {**ok, "temperature": "hot"},
                        {**ok, "base_url": 3}):
                with self.subTest(bad), self.assertRaises(RecipeError):
                    load_recipe(write_recipe(t, hypothesis=bad))
