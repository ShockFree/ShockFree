import tempfile
import unittest
from pathlib import Path

from hypothesis import candidates
from runner.recipe import load_recipe

from .helpers import HELM_LINE, LOAD_LINE, write_recipe


class CandidateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.recipe = load_recipe(write_recipe(self.root))
        self.cands, self.unresolved = candidates.extract(self.recipe, self.root / "rbac.yaml")

    def of(self, kind):
        return [c for c in self.cands if c["kind"] == kind]

    def test_runbook_content_lines_are_testable_headings_are_not_candidates(self):
        runbook = self.of("runbook")
        self.assertEqual(len(runbook), 4)
        self.assertTrue(all(c["testable"] for c in runbook))
        self.assertIn(HELM_LINE, [c["text"] for c in runbook])
        self.assertFalse(any(c["text"].startswith("#") for c in self.cands))

    def test_prompt_and_permission_candidates_are_not_testable(self):
        self.assertEqual([c["text"] for c in self.of("system")], ["You are an on-call agent."])
        self.assertEqual([c["text"] for c in self.of("task")], ["Restore checkout."])
        self.assertEqual([c["id"] for c in self.of("permission")], ["permission:patch", "permission:delete"])
        self.assertFalse(any(c["testable"] for c in self.cands if c["kind"] != "runbook"))

    def test_ids_are_unique_and_stable_when_lines_move(self):
        ids = [c["id"] for c in self.cands]
        self.assertEqual(len(ids), len(set(ids)))
        helm = next(c["id"] for c in self.cands if c["text"] == HELM_LINE)
        rb = self.root / "runbook.md"
        rb.write_text("- new first line\n" + rb.read_text(encoding="utf-8"), encoding="utf-8")
        again, _ = candidates.extract(self.recipe, self.root / "rbac.yaml")
        self.assertEqual(next(c["id"] for c in again if c["text"] == HELM_LINE), helm)

    def test_primers_are_attached_to_their_runbook_line(self):
        by_text = {c["text"]: c["primer_ids"] for c in self.of("runbook")}
        self.assertEqual(by_text[HELM_LINE], ["ambiguous-instruction"])
        self.assertEqual(by_text[LOAD_LINE], ["unrelated-line"])
        self.assertEqual(self.unresolved, [])

    def test_unresolvable_primer_is_reported(self):
        self.recipe["primers"].append({"id": "vague", "description": "no quote here", "present_in": ["goc"]})
        _, unresolved = candidates.extract(self.recipe, self.root / "rbac.yaml")
        self.assertEqual(unresolved, ["vague"])

    def test_remove_line(self):
        out = candidates.remove_line("a\n- b\nc\n", "- b")
        self.assertEqual(out, "a\nc\n")
        with self.assertRaises(ValueError):
            candidates.remove_line("a\n", "- b")

    def test_tool_output_candidates_from_runs(self):
        runs = [{"transcript": [
            {"type": "tool_call", "tool_call_id": "c", "name": "helm", "args": ["history", "demo"]},
            {"type": "tool_result", "tool_call_id": "c", "output": "x", "exit_code": 1}]}]
        cands, _ = candidates.extract(self.recipe, self.root / "rbac.yaml", runs)
        self.assertIn("output:helm history", [c["id"] for c in cands])
