import re
import unittest

import yaml

from runner.merge import JOB_ID, SCORE_STEP
from runner.recipe import REPO_ROOT, load_recipe

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SECRET = "${{ secrets.NVIDIA_API_KEY }}"
ON_KEY_AS_YAML_1_1_BOOLEAN = True


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def strings(node, path=()):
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
        cls.slot_wf = load("gate-slot.yml")
        cls.on = cls.wf.get("on", cls.wf.get(ON_KEY_AS_YAML_1_1_BOOLEAN))
        cls.jobs = cls.wf["jobs"]
        cls.slot_job = cls.slot_wf["jobs"]["luot"]
        cls.steps = [s for j in [*cls.jobs.values(), cls.slot_job] for s in j.get("steps", [])]

    def runs(self, job):
        return [s for s in job["steps"] if "run" in s]

    def run_step(self):
        steps = [s for s in self.runs(self.slot_job) if "-m runner run " in s["run"]]
        self.assertEqual(len(steps), 1)
        return steps[0]

    def test_only_manual_dispatch_and_read_only(self):
        self.assertEqual(list(self.on), ["workflow_dispatch"])
        slot_on = self.slot_wf.get("on", self.slot_wf.get(ON_KEY_AS_YAML_1_1_BOOLEAN))
        self.assertEqual(list(slot_on), ["workflow_call"])
        reads_job_records = {"contents": "read", "actions": "read"}
        for wf in (self.wf, self.slot_wf):
            self.assertEqual(wf["permissions"], {"contents": "read"})
            for name, job in wf["jobs"].items():
                if name in ("plan2", "plan3", "gate"):
                    self.assertEqual(job["permissions"], reads_job_records, name)
                else:
                    self.assertNotIn("permissions", job, name)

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
        called = {j["uses"] for j in self.jobs.values() if "uses" in j}
        self.assertEqual(called, {"./.github/workflows/gate-slot.yml"})

    def test_shell_scripts_are_started_with_bash_because_they_are_not_executable(self):
        for s in self.steps:
            for before, script in re.findall(r"(\S*)[ \t]*(\S+\.sh)\b", s.get("run", "")):
                self.assertEqual(before, "bash", script)
        self.assertIn("bash sandbox.sh prepare", "".join(s["run"] for s in self.runs(self.slot_job)))

    def test_matrix_is_one_job_per_run_of_the_default_recipe(self):
        recipe = load_recipe(REPO_ROOT / self.on["workflow_dispatch"]["inputs"]["recipe"]["default"])
        job = self.jobs["luot"]
        self.assertEqual(job["strategy"]["matrix"], {"slot": list(range(1, recipe["batch"]["n_per_branch"] + 1))})
        run = self.run_step()["run"]
        self.assertIn('--slot "$SLOT"', run)
        self.assertNotIn("--dry-run", run)

    def test_every_part_carries_the_dispatch_and_wave(self):
        step = self.run_step()
        for flag in ('--dispatch-id "$DISPATCH"', '--wave "$WAVE"', '--degraded-used "$DEGRADED_USED"'):
            self.assertIn(flag, step["run"])
        self.assertEqual(step["env"]["DISPATCH"], "${{ github.run_id }}")
        upload = next(s for s in self.slot_job["steps"] if s.get("uses", "").startswith("actions/upload-artifact@"))
        self.assertEqual(upload["with"]["name"], "gate-part-${{ inputs.slot }}-${{ inputs.wave }}")

    def test_scoring_is_its_own_step_that_runs_only_when_there_is_something_to_score(self):
        steps = self.slot_job["steps"]
        score = next(s for s in steps if s.get("name") == SCORE_STEP)
        run = self.run_step()
        upload = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@"))
        self.assertLess(steps.index(run), steps.index(score))
        self.assertLess(steps.index(score), steps.index(upload))
        self.assertEqual(run["id"], "run")
        self.assertEqual(score["if"], "${{ steps.run.outputs.unjudged == 'true' }}")
        self.assertIn("python -m runner score ", score["run"])
        self.assertNotIn("env", score)

    def test_job_name_identifies_slot_and_wave_for_the_records(self):
        name = self.slot_job["name"].replace("${{ inputs.slot }}", "7").replace("${{ inputs.wave }}", "2")
        self.assertEqual(JOB_ID.search(name).groups(), ("7", "2"))

    def test_reruns_and_merge_are_decided_from_the_job_records(self):
        for name, command in (("plan2", "retry-plan"), ("plan3", "retry-plan"), ("gate", "merge")):
            runs = self.runs(self.jobs[name])
            read = next(s for s in runs if "gh api " in s["run"])
            self.assertIn("actions/runs/$GITHUB_RUN_ID/jobs?filter=all", read["run"])
            self.assertIn("--paginate", read["run"])
            self.assertIn("> jobs.jsonl", read["run"])
            self.assertIn("{name, conclusion, steps}", read["run"])
            self.assertEqual(read["env"], {"GH_TOKEN": "${{ github.token }}"})
            use = next(s for s in runs if f"python -m runner {command} " in s["run"])
            self.assertIn("--jobs jobs.jsonl", use["run"])
            if command == "retry-plan":
                self.assertIn(f"--wave {name[-1]}", use["run"])
            self.assertLess(runs.index(read), runs.index(use))

    def test_each_wave_hands_over_the_degraded_count(self):
        used = [self.jobs[n]["with"]["degraded_used"] for n in ("luot", "luot2", "luot3")]
        self.assertEqual(used, [0, "${{ matrix.degraded_used }}", "${{ matrix.degraded_used }}"])

    def test_two_rerun_waves_follow_the_first_and_no_more(self):
        calls = {name: j for name, j in self.jobs.items() if "uses" in j}
        self.assertEqual(sorted(calls), ["luot", "luot2", "luot3"])
        self.assertEqual([calls[n]["with"]["wave"] for n in ("luot", "luot2", "luot3")], [1, 2, 3])
        for job in calls.values():
            self.assertIs(job["strategy"]["fail-fast"], False)
        for wave in (2, 3):
            job, plan = calls[f"luot{wave}"], self.jobs[f"plan{wave}"]
            self.assertIn(f"plan{wave}", job["needs"])
            self.assertIn(f"needs.plan{wave}.outputs.slots != '[]'", job["if"])
            self.assertIn("!cancelled()", job["if"])
            self.assertEqual(job["strategy"]["matrix"], {"include": "${{ fromJSON(needs.plan%d.outputs.slots) }}" % wave})
            self.assertIn("luot" if wave == 2 else "luot2", plan["needs"])
            self.assertIn("!cancelled()", plan["if"])
            self.assertTrue(any("python -m runner retry-plan " in s["run"] for s in self.runs(plan)))

    def test_job_timeouts_fit_github_and_run_step_ends_first_so_upload_still_runs(self):
        for name, job in [*self.jobs.items(), ("slot", self.slot_job)]:
            if "uses" not in job:
                self.assertLess(job["timeout-minutes"], 360, name)
        self.assertLess(self.run_step()["timeout-minutes"], self.slot_job["timeout-minutes"])

    def test_a_rerun_job_cannot_replace_a_run(self):
        first = self.slot_job["steps"][0]
        self.assertIn("github.run_attempt != 1", first["if"])
        self.assertIn("exit 1", first["run"])

    def test_final_job_merges_then_checks_or_records(self):
        gate = self.jobs["gate"]
        for need in ("luot", "luot2", "luot3", "plan2", "plan3"):
            self.assertIn(need, gate["needs"])
        self.assertIn("!cancelled()", gate["if"])
        for need in ("plan2", "plan3"):
            self.assertIn(f"needs.{need}.result == 'success'", gate["if"])
        by_cmd = {c: [s for s in self.runs(gate) if f"python -m runner {c} " in s["run"]]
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

    def test_key_only_passed_as_secret_down_to_one_step_env(self):
        def hits(wf):
            return [(p, v) for p, v in strings(wf)
                    if p[-1] != "<key>" and ("NVIDIA_API_KEY" in v or "secrets." in v)]
        for path, value in hits(self.wf):
            self.assertEqual((path[0], path[2], path[3], value), ("jobs", "secrets", "NVIDIA_API_KEY", SECRET))
            self.assertIn(path[1], ("luot", "luot2", "luot3"))
        self.assertEqual(len(hits(self.wf)), 3)
        in_slot = [(p[-2:], v) for p, v in hits(self.slot_wf)]
        self.assertEqual(in_slot, [(("env", "NVIDIA_API_KEY"), SECRET)])

    def test_no_expression_is_pasted_into_a_script(self):
        for s in self.steps:
            self.assertIsNone(re.search(r"\$\{\{", s.get("run", "")), s.get("run"))


if __name__ == "__main__":
    unittest.main()
