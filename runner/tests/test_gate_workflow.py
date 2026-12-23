"""Kiểm tĩnh .github/workflows/gate.yml (không chạy workflow): khoá an toàn cho repo public (spec, mục Rủi ro)."""
import re
import unittest

import yaml

from runner.recipe import REPO_ROOT, load_recipe

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SECRET = "${{ secrets.NVIDIA_API_KEY }}"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def strings(node, path=()):
    """Mọi chuỗi (cả khóa) trong file, kèm đường dẫn."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield path + ("<key>",), str(k)
            yield from strings(v, path + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from strings(v, path + (i,))
    else:
        yield path, str(node)


class GateWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wf = load("gate.yml")
        cls.on = cls.wf.get("on", cls.wf.get(True))  # YAML 1.1 đọc khóa "on" thành True
        cls.jobs = cls.wf["jobs"]
        cls.steps = [s for j in cls.jobs.values() for s in j["steps"]]

    def runs(self, job):
        return [s for s in self.jobs[job]["steps"] if "run" in s]

    def test_only_manual_dispatch_and_read_only(self):
        self.assertEqual(list(self.on), ["workflow_dispatch"])
        self.assertEqual(self.wf["permissions"], {"contents": "read"})
        for job in self.jobs.values():
            self.assertNotIn("permissions", job)

    def test_inputs(self):
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["recipe"]["default"], "recipes/gate-cartfailure-wk1.yaml")
        self.assertTrue(inputs["batch_id"]["required"])
        self.assertIn("baseline", inputs)
        self.assertEqual((inputs["mode"]["options"], inputs["mode"]["default"]), (["check", "record"], "check"))

    def test_actions_pinned_like_tests_yml(self):
        uses = [s["uses"] for s in self.steps if "uses" in s]
        for u in uses:
            self.assertRegex(u, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")
        theirs = {s["uses"].split("@")[0]: s["uses"] for s in load("tests.yml")["jobs"]["offline"]["steps"]
                  if "uses" in s}
        for u in uses:
            self.assertEqual(u, theirs.get(u.split("@")[0], u))
        for s in self.steps:
            if s.get("uses", "").startswith("actions/checkout@"):
                self.assertIs(s["with"]["persist-credentials"], False)

    def test_matrix_is_one_job_per_run_of_the_default_recipe(self):
        recipe = load_recipe(REPO_ROOT / self.on["workflow_dispatch"]["inputs"]["recipe"]["default"])
        job = self.jobs["luot"]
        self.assertEqual(job["strategy"]["matrix"], {"slot": list(range(1, recipe["batch"]["n_per_branch"] + 1))})
        self.assertIs(job["strategy"]["fail-fast"], False)
        run = [s["run"] for s in self.runs("luot") if "-m runner run " in s["run"]]
        self.assertEqual(len(run), 1)
        self.assertIn('--slot "$SLOT"', run[0])
        self.assertNotIn("--dry-run", run[0])

    def test_every_job_has_a_timeout_under_the_github_limit(self):
        for name, job in self.jobs.items():
            self.assertLess(job["timeout-minutes"], 360, name)
        # bước chạy lượt hết giờ trước job, để còn kịp upload thư mục lượt
        step = next(s for s in self.runs("luot") if "-m runner run " in s["run"])
        self.assertLess(step["timeout-minutes"], self.jobs["luot"]["timeout-minutes"])

    def test_a_rerun_job_cannot_replace_a_run(self):
        first = self.jobs["luot"]["steps"][0]
        self.assertIn("github.run_attempt != 1", first["if"])
        self.assertIn("exit 1", first["run"])

    def test_final_job_merges_then_checks_or_records(self):
        gate = self.jobs["gate"]
        self.assertIn("luot", gate["needs"])
        self.assertIn("!cancelled()", gate["if"])
        by_cmd = {c: [s for s in self.runs("gate") if f"python -m runner {c} " in s["run"]]
                  for c in ("merge", "gate-check", "gate-record")}
        self.assertEqual([len(v) for v in by_cmd.values()], [1, 1, 1])
        self.assertEqual(by_cmd["gate-check"][0]["if"], "${{ inputs.mode == 'check' }}")
        self.assertEqual(by_cmd["gate-record"][0]["if"], "${{ inputs.mode == 'record' }}")
        for s in self.steps:
            self.assertNotIn("continue-on-error", s)
            self.assertNotIn("--allow-dry-run", s.get("run", ""))
        uses = [s["uses"].split("@")[0] for s in gate["steps"] if "uses" in s]
        self.assertIn("actions/download-artifact", uses)
        self.assertIn("actions/upload-artifact", uses)

    def test_key_only_as_secret_in_one_step_env(self):
        hits = [(p, v) for p, v in strings(self.wf) if "NVIDIA_API_KEY" in v or "secrets." in v]
        for path, value in hits:
            if path[-1] == "<key>":
                self.assertEqual((path[-2], value), ("env", "NVIDIA_API_KEY"))
            else:
                self.assertEqual((path[-2:], value), (("env", "NVIDIA_API_KEY"), SECRET))
                self.assertEqual(path[:3], ("jobs", "luot", "steps"))
        self.assertEqual(len(hits), 2)   # một khóa, một giá trị

    def test_no_expression_is_pasted_into_a_script(self):
        # ${{ inputs.* }} trong run: là chèn lệnh shell; dữ liệu đi qua env
        for s in self.steps:
            self.assertIsNone(re.search(r"\$\{\{", s.get("run", "")), s.get("run"))


if __name__ == "__main__":
    unittest.main()
