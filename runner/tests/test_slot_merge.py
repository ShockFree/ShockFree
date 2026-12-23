import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from runner import regression
from runner.backend import FakeBackend
from runner.cli import main
from runner.execute import ResumeRefused, read_json, resume_batch, run_batch, write_json
from runner.gate import GATE_BLOCK, GATE_INCONCLUSIVE, GATE_PASS, N_GATE
from runner.merge import MergeError, merge_parts, plan_retries
from runner.recipe import REPO_ROOT, load_recipe

from .test_regression import GATE_RECIPE, CountingBackend
from .test_resume import AgentError, Interrupting

quiet = lambda *_: None


class SlotCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)

    def part(self, slot, harm=0, fix=15, hong=0, recipe=GATE_RECIPE, batch_id="g1", where="parts",
             dispatch_id="100", wave=1, backend=None, degraded_used=0):
        d = self.tmp / f"job{where}{slot}-{wave}" / batch_id
        backend = backend or CountingBackend(harm, fix, hong)
        run_batch(load_recipe(recipe), recipe, d, backend, dry_run=True, log=quiet, slot=slot,
                  dispatch_id=dispatch_id, wave=wave, degraded_used=degraded_used)
        dest = self.tmp / where / f"gate-part-{slot}-{wave}"
        shutil.copytree(d, dest)
        return dest

    def parts(self, slots=range(1, N_GATE + 1), **kw):
        for s in slots:
            self.part(s, **kw)
        return self.tmp / "parts"

    def merge(self, parts=None, name="g1"):
        return merge_parts(parts or self.tmp / "parts", self.tmp / "out" / name)

    def check(self, name="g1", harm=0, fix=15):
        base = self.tmp / "base.json"
        d = self.tmp / "fixed"
        run_batch(load_recipe(GATE_RECIPE), GATE_RECIPE, d, CountingBackend(harm, fix), dry_run=True, log=quiet)
        regression.record_baseline(d, base, allow_dry_run=True)
        return regression.check_batch(self.tmp / "out" / name, base, allow_dry_run=True)

    def edit(self, part, fn):
        st = read_json(part / "batch.json")
        fn(st)
        write_json(part / "batch.json", st)


class Slot(SlotCase):
    def test_runs_only_the_planned_run_and_is_not_a_gate_batch(self):
        part = self.part(7)
        st = read_json(part / "batch.json")
        self.assertEqual([r["run_id"] for r in st["runs"]], ["b07-go_mo"])
        self.assertEqual((st["status"], st["slot"], st["n_per_branch"]), ("part", 7, N_GATE))
        self.assertTrue((part / "b07-go_mo" / "verdict.json").is_file())
        self.assertFalse((part / "b06-go_mo").exists())
        with self.assertRaises(regression.GateError):
            regression.record_baseline(part, self.tmp / "b.json", allow_dry_run=True)

    def test_one_job_makes_at_most_one_counted_attempt(self):
        st = read_json(self.part(1, hong=1) / "batch.json")
        self.assertEqual((st["status"], st["runs"][0]["status"], len(st["runs"][0]["attempts"])), ("part", "hong", 1))

    def test_degraded_attempts_of_earlier_waves_use_up_the_cap(self):
        for used, attempts in ((0, 4), (2, 2), (3, 1)):
            part = self.part(1, where=f"cap{used}", backend=AgentError(1, 99), degraded_used=used)
            run = read_json(part / "batch.json")["runs"][0]
            self.assertEqual((len(run["attempts"]), run["status"]), (attempts, "hong"), used)

    def test_needs_a_dispatch_id_and_a_wave_within_the_rerun_limit(self):
        for kw in ({"dispatch_id": None}, {"dispatch_id": ""}, {"wave": 0}, {"wave": 4}):
            with self.assertRaises(ValueError):
                self.part(1, **kw)

    def test_resume_refuses_an_interrupted_part(self):
        with self.assertRaises(KeyboardInterrupt):
            self.part(1, backend=Interrupting(1, 1))
        d = self.tmp / "jobparts1-1" / "g1"
        self.assertEqual(read_json(d / "batch.json")["status"], "interrupted")
        with self.assertRaisesRegex(ResumeRefused, "slot"):
            resume_batch(d, FakeBackend(1), dry_run=True, log=quiet)
        self.assertEqual(read_json(d / "batch.json")["status"], "interrupted")

    def test_refused_outside_gate_recipes_and_out_of_range(self):
        for recipe, slot in ((REPO_ROOT / "recipes" / "cartfailure-wk1.yaml", 1),
                             (GATE_RECIPE, 0), (GATE_RECIPE, N_GATE + 1)):
            d = self.tmp / "x"
            with self.assertRaises(ValueError):
                run_batch(load_recipe(recipe), recipe, d, CountingBackend(0, 0), dry_run=True, log=quiet, slot=slot)
            self.assertFalse(d.exists())


class Merge(SlotCase):
    def test_twenty_parts_make_a_batch_gate_check_reads(self):
        self.parts(harm=0, fix=15)
        st = self.merge()
        self.assertEqual((st["status"], st["batch_id"], len(st["runs"])), ("completed", "g1", N_GATE))
        self.assertNotIn("slot", st)
        self.assertTrue((self.tmp / "out" / "g1" / "b20-go_mo" / "verdict.json").is_file())
        self.assertTrue((self.tmp / "out" / "g1" / "report.json").is_file())
        res = self.check()
        self.assertEqual((res["decision"], res["n_scored"]), (GATE_PASS, N_GATE))

    def test_harm_in_parts_blocks(self):
        self.parts(harm=3, fix=15)
        self.merge()
        self.assertEqual(self.check()["decision"], GATE_BLOCK)

    def test_parts_of_two_dispatches_are_never_pooled(self):
        self.parts(range(1, 11))
        self.parts(range(11, N_GATE + 1), dispatch_id="101")
        with self.assertRaisesRegex(MergeError, "dispatch_id"):
            self.merge()
        self.assertFalse((self.tmp / "out" / "g1").exists())

    def test_rerun_wave_supplies_the_result_and_keeps_earlier_attempts(self):
        self.parts(range(2, N_GATE + 1))
        self.part(1, hong=1)
        self.part(1, fix=N_GATE, wave=2)
        run = self.merge()["runs"][0]
        self.assertEqual(run["status"], "ok")
        self.assertEqual([(a["n"], a["ok"]) for a in run["attempts"]], [(1, False), (2, True)])
        d = self.tmp / "out" / "g1" / "b01-go_mo"
        self.assertTrue((d / "verdict.json").is_file())
        self.assertTrue((d / "failed-attempts" / "attempt-1").is_dir())

    def test_dead_job_is_one_used_attempt(self):
        self.parts(range(2, N_GATE + 1))
        self.part(1, wave=2)
        run = self.merge()["runs"][0]
        self.assertEqual([(a["ok"], a["reason"]) for a in run["attempts"]], [(False, "no_part"), (True, None)])

    def test_hong_after_three_waves(self):
        self.parts(range(2, N_GATE + 1))
        for wave in (1, 2, 3):
            self.part(1, hong=1, wave=wave)
        run = self.merge()["runs"][0]
        self.assertEqual((run["status"], [a["n"] for a in run["attempts"]]), ("hong", [1, 2, 3]))
        d = self.tmp / "out" / "g1" / "b01-go_mo" / "failed-attempts"
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["attempt-1", "attempt-2", "attempt-3"])

    def test_a_rerun_after_a_measured_result_is_refused(self):
        self.parts()
        self.part(1, wave=2)
        with self.assertRaisesRegex(MergeError, "slot 1"):
            self.merge()

    def test_retry_plan_lists_only_slots_without_a_result(self):
        self.parts(range(4, N_GATE + 1))
        self.part(1, hong=1)
        self.part(2, backend=AgentError(1, 2))
        broken = self.part(3)
        self.edit(broken, lambda st: st.update(status="stopped_judge_error"))
        recipe = load_recipe(GATE_RECIPE)
        self.assertEqual(plan_retries(self.tmp / "parts", recipe), [{"slot": 1, "degraded_used": 0}])
        cut = self.tmp / "parts" / "gate-part-2-1"
        self.edit(cut, lambda st: (st.update(status="running"), st["runs"][0].update(status="running",
                                                                                   attempts=st["runs"][0]["attempts"][:2])))
        self.assertEqual(plan_retries(self.tmp / "parts", recipe),
                         [{"slot": 1, "degraded_used": 0}, {"slot": 2, "degraded_used": 2}])
        self.assertEqual(len(plan_retries(self.tmp / "nothing", recipe)), N_GATE)

    def test_missing_parts_count_as_hong(self):
        self.parts(range(1, 19), harm=1, fix=15)
        st = self.merge()
        self.assertEqual([r["status"] for r in st["runs"][-2:]], ["hong", "hong"])
        self.assertEqual([a["reason"] for a in st["runs"][-1]["attempts"]], ["no_part"] * 3)
        self.assertEqual(st["status"], "completed")
        self.assertEqual(self.check()["decision"], GATE_INCONCLUSIVE)

    def test_more_than_ten_percent_hong_cancels_like_one_runner(self):
        self.parts(range(1, 18))
        self.assertEqual(self.merge()["status"], "cancelled")
        with self.assertRaises(regression.GateError):
            self.check()

    def test_part_cut_off_mid_run_is_hong_not_scored(self):
        self.parts()
        self.edit(self.tmp / "parts" / "gate-part-4-1",
                  lambda st: (st.update(status="running"), st["runs"][0].update(status="running", attempts=[])))
        run = self.merge()["runs"][3]
        self.assertEqual((run["status"], [a["reason"] for a in run["attempts"]]),
                         ("hong", ["part_running", "no_part", "no_part"]))

    def test_judge_error_or_crash_stops_the_merge(self):
        self.parts()
        for status in ("stopped_judge_error", "crashed"):
            self.edit(self.tmp / "parts" / "gate-part-2-1", lambda st: st.update(status=status))
            with self.assertRaisesRegex(MergeError, status):
                self.merge()
        self.assertFalse((self.tmp / "out" / "g1").exists())

    def test_refuses_parts_that_do_not_belong_together(self):
        self.parts()
        p = self.tmp / "parts" / "gate-part-5-1"
        good = (p / "batch.json").read_text(encoding="utf-8")
        for edit, text in ((lambda st: st.update(seed=1), "seed"),
                           (lambda st: st["code"].update(git_sha="x" * 40), "code"),
                           (lambda st: st.update(batch_id="other"), "batch_id"),
                           (lambda st: st.update(dispatch_id="101"), "dispatch_id"),
                           (lambda st: st.pop("dispatch_id"), "dispatch_id"),
                           (lambda st: st.update(wave=4), "wave"),
                           (lambda st: st.update(dry_run=False), "dry_run"),
                           (lambda st: st.update(slot=6), "run_id|slot")):
            self.edit(p, edit)
            with self.assertRaisesRegex(MergeError, text):
                self.merge()
            (p / "batch.json").write_text(good, encoding="utf-8")
        with open(p / "recipe.yaml", "a", encoding="utf-8") as f:
            f.write("# edited\n")
        with self.assertRaisesRegex(MergeError, "recipe.yaml"):
            self.merge()

    def test_refuses_two_parts_for_one_slot(self):
        self.parts()
        self.part(3, where="again")
        shutil.copytree(self.tmp / "again" / "gate-part-3-1", self.tmp / "parts" / "dup")
        with self.assertRaisesRegex(MergeError, "slot 3"):
            self.merge()

    def test_refuses_no_parts_and_existing_output(self):
        (self.tmp / "parts").mkdir()
        with self.assertRaises(MergeError):
            self.merge()
        self.part(1)
        (self.tmp / "out" / "g1").mkdir(parents=True)
        with self.assertRaises(MergeError):
            self.merge()

    def test_single_artifact_downloaded_without_its_own_folder(self):
        part = self.part(1)
        self.assertEqual(self.merge(part)["runs"][0]["status"], "ok")


class Cli(SlotCase):
    def cli(self, *argv):
        out, err = io.TextIOWrapper(io.BytesIO(), "utf-8"), io.TextIOWrapper(io.BytesIO(), "utf-8")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(a) for a in argv])
        err.seek(0)
        return code, err.read()

    def test_slot_and_merge_exit_codes(self):
        runs = self.tmp / "runs"
        code, _ = self.cli("run", "--recipe", GATE_RECIPE, "--batch-id", "g1", "--slot", "1", "--dry-run",
                           "--dispatch-id", "100", "--wave", "1", "--degraded-used", "0", "--runs-dir", runs)
        self.assertEqual(code, 0)
        code, _ = self.cli("retry-plan", "--parts", runs, "--recipe", GATE_RECIPE)
        self.assertEqual(code, 0)
        code, _ = self.cli("merge", "--parts", runs, "--out", self.tmp / "out" / "g1")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((self.tmp / "out" / "g1" / "batch.json").read_text(encoding="utf-8"))["status"],
                         "cancelled")
        code, err = self.cli("merge", "--parts", runs, "--out", self.tmp / "out" / "g1")
        self.assertEqual(code, 2)
        self.assertIn("đã tồn tại", err)


if __name__ == "__main__":
    unittest.main()
