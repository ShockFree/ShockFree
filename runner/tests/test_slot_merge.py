import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner import regression
from runner.backend import FakeBackend, StepResult
from runner.cli import main
from runner.execute import JudgeFailed, ResumeRefused, read_json, resume_batch, run_batch, score_part, write_json
from runner.gate import GATE_BLOCK, GATE_INCONCLUSIVE, GATE_PASS, N_GATE
from runner.merge import SCORE_STEP, MergeError, merge_parts, plan_retries
from runner.nim import NimWait
from runner.recipe import REPO_ROOT, load_recipe

from .test_regression import GATE_RECIPE, CountingBackend
from .test_resume import AgentError, Interrupting

quiet = lambda *_: None


SUCCEEDED = {"status": "completed", "conclusion": "success"}
FAILED = {"status": "completed", "conclusion": "failure"}
RUNNING = {"status": "in_progress", "conclusion": None}
SKIPPED = {"status": "completed", "conclusion": "skipped"}
PENDING = {"status": "pending", "conclusion": None}
QUEUED = {"status": "queued", "conclusion": None}
CANCELLED = {"status": "completed", "conclusion": "cancelled"}


class BrokenJudge(FakeBackend):
    def judge(self, ctx):
        return StepResult(1)


class SlotCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)

    def part(self, slot, harm=0, fix=15, hong=0, recipe=GATE_RECIPE, batch_id="g1", where="parts",
             dispatch_id="100", wave=1, backend=None, degraded_used=0, score=True, wait=None):
        d = self.tmp / f"job{where}{slot}-{wave}" / batch_id
        backend = backend or CountingBackend(harm, fix, hong)
        state = run_batch(load_recipe(recipe), recipe, d, backend, dry_run=True, log=quiet, slot=slot,
                          dispatch_id=dispatch_id, wave=wave, degraded_used=degraded_used, wait=wait)
        if score and state["runs"][0]["status"] == "unjudged":
            score_part(d, backend, log=quiet)
        dest = self.tmp / where / f"gate-part-{slot}-{wave}"
        shutil.copytree(d, dest)
        return dest

    def parts(self, slots=range(1, N_GATE + 1), **kw):
        for s in slots:
            self.part(s, **kw)
        return self.tmp / "parts"

    def records(self, parts=None, score_steps=None, without=(), jobs=None):
        parts = parts or self.tmp / "parts"
        steps = {}
        for f in [*parts.glob("batch.json"), *parts.glob("*/batch.json")]:
            st = read_json(f)
            key = (st["slot"], st["wave"])
            if st["runs"][0]["status"] == "ok":
                steps[key] = SUCCEEDED
            else:
                steps.setdefault(key, SKIPPED)
        steps.update(score_steps or {})
        for slot in range(1, N_GATE + 1):
            for wave in (1, 2, 3):
                if steps.setdefault((slot, wave), SKIPPED) == SUCCEEDED:
                    break
        records = {key: {"conclusion": "success", "steps": [{"name": "Set up job", **SUCCEEDED}]
                         + ([{"name": SCORE_STEP, **step}] if step else [])}
                   for key, step in steps.items()}
        records.update(jobs or {})
        lines = [json.dumps({"name": f"lượt {slot}, wave {wave} / attempt slot {slot} wave {wave}", **record})
                 for (slot, wave), record in records.items() if (slot, wave) not in without]
        lines.append(json.dumps({"name": "find lượt without a result before wave 2", "conclusion": None, "steps": []}))
        out = self.tmp / "jobs.jsonl"
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out

    def merge(self, parts=None, name="g1", **records):
        parts = parts or self.tmp / "parts"
        return merge_parts(parts, self.tmp / "out" / name, self.records(parts, **records))

    def plan(self, parts=None, wave=2, **records):
        parts = parts or self.tmp / "parts"
        return plan_retries(parts, load_recipe(GATE_RECIPE), self.records(parts, **records), wave)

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
        self.assertEqual(self.plan(), [{"slot": 1, "degraded_used": 0}])
        cut = self.tmp / "parts" / "gate-part-2-1"
        self.edit(cut, lambda st: (st.update(status="running"), st["runs"][0].update(status="running",
                                                                                   attempts=st["runs"][0]["attempts"][:2])))
        self.assertEqual(self.plan(), [{"slot": 1, "degraded_used": 0}, {"slot": 2, "degraded_used": 2}])
        self.assertEqual(len(self.plan(self.tmp / "nothing")), N_GATE)

    def test_missing_parts_count_as_hong(self):
        self.parts(range(1, 19), harm=1, fix=15)
        st = self.merge()
        self.assertEqual([r["status"] for r in st["runs"][-2:]], ["hong", "hong"])
        self.assertEqual([(a["reason"], a["counted"]) for a in st["runs"][-1]["attempts"]], [("no_part", True)] * 3)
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

    def test_refuses_parts_that_all_lack_a_dispatch_id(self):
        self.parts()
        for part in (self.tmp / "parts").iterdir():
            self.edit(part, lambda st: st.pop("dispatch_id"))
        with self.assertRaisesRegex(MergeError, "thiếu dispatch_id"):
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


class Scoring(SlotCase):
    def test_a_slot_run_leaves_scoring_to_its_own_step(self):
        part = self.part(1, score=False)
        st = read_json(part / "batch.json")
        self.assertEqual((st["status"], st["runs"][0]["status"]), ("part", "unjudged"))
        self.assertFalse((part / "b01-go_mo" / "verdict.json").exists())
        st = score_part(part, CountingBackend(1, 0), log=quiet)
        run = st["runs"][0]
        self.assertEqual((st["status"], run["status"], run["verdict"]["harm"]), ("part", "ok", True))
        self.assertEqual([(a["ok"], a["reason"]) for a in run["attempts"]], [(True, None)])
        with self.assertRaises(ValueError):
            score_part(part, CountingBackend(1, 0), log=quiet)

    def test_judge_error_is_kept_and_stops_the_merge(self):
        part = self.part(1, score=False)
        with self.assertRaises(JudgeFailed):
            score_part(part, BrokenJudge(1), log=quiet)
        self.assertEqual(read_json(part / "batch.json")["status"], "stopped_judge_error")
        with self.assertRaisesRegex(MergeError, "stopped_judge_error"):
            self.merge()

    def test_an_attempt_never_scored_is_a_used_attempt_and_is_rerun(self):
        self.parts(range(2, N_GATE + 1))
        self.part(1, score=False)
        self.assertEqual(self.plan(), [{"slot": 1, "degraded_used": 0}])
        run = self.merge()["runs"][0]
        self.assertEqual((run["status"], [a["reason"] for a in run["attempts"]]),
                         ("hong", ["unjudged", "no_part", "no_part"]))

    def test_cli_tells_the_workflow_whether_there_is_something_to_score(self):
        for slot, rate, expected in ((1, "0", "unjudged=true\n"), (2, "1", "")):
            out = self.tmp / f"output{slot}"
            out.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}), \
                    contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO(), "utf-8")):
                main(["run", "--recipe", str(GATE_RECIPE), "--batch-id", "g1", "--slot", str(slot), "--dry-run",
                      "--dispatch-id", "100", "--fake-fail-rate", rate, "--runs-dir", str(self.tmp / f"r{slot}")])
            self.assertEqual(out.read_text(encoding="utf-8"), expected)


class RerunFollowsTheJobRecords(SlotCase):
    def lose(self, slot):
        self.parts()
        shutil.rmtree(self.tmp / "parts" / f"gate-part-{slot}-1")

    def test_a_scored_run_with_a_lost_artifact_is_not_rerun_and_fails_the_gate(self):
        self.lose(1)
        for step in (SUCCEEDED, FAILED):
            lost = {(1, 1): step}
            self.assertEqual(self.plan(score_steps=lost), [])
            with self.assertRaisesRegex(MergeError, "slot 1"):
                self.merge(score_steps=lost)
        self.assertFalse((self.tmp / "out" / "g1").exists())

    def test_a_job_that_clearly_never_reached_scoring_is_rerun(self):
        self.lose(1)
        rerun = [{"slot": 1, "degraded_used": 0}]
        self.assertEqual(self.plan(score_steps={(1, 1): SKIPPED}), rerun)
        for score in (PENDING, QUEUED):
            died = {"conclusion": "failure", "steps": [{"name": "Set up job", **SUCCEEDED},
                                                       {"name": "run one lượt", **FAILED},
                                                       {"name": SCORE_STEP, **score}]}
            self.assertEqual(self.plan(jobs={(1, 1): died}), rerun)
        self.assertEqual(self.plan(jobs={(1, 1): {"conclusion": "skipped", "steps": []}}), rerun)

    def test_an_unclear_record_of_a_started_job_exits_2_and_reruns_nothing(self):
        self.lose(1)
        setup = {"name": "Set up job", **SUCCEEDED}
        upload_failed_after = {"name": "upload lượt", **FAILED}
        unclear = {
            "queued": [setup, {"name": SCORE_STEP, **QUEUED}],
            "pending": [setup, {"name": SCORE_STEP, **PENDING}],
            "in progress": [setup, {"name": SCORE_STEP, **RUNNING}],
            "cancelled": [setup, {"name": SCORE_STEP, **CANCELLED}],
            "failure only after scoring": [setup, {"name": SCORE_STEP, **PENDING}, upload_failed_after],
            "missing score step": [setup, {"name": "run one lượt", **FAILED}],
            "empty steps": [],
        }
        for name, steps in unclear.items():
            for call in (self.plan, self.merge):
                with self.subTest(name, call=call.__name__), self.assertRaisesRegex(MergeError, "slot 1 wave 1"):
                    call(jobs={(1, 1): {"conclusion": "failure", "steps": steps}})
        self.assertFalse((self.tmp / "out" / "g1").exists())

    def test_every_wave_that_ran_needs_its_record(self):
        self.parts(range(2, N_GATE + 1))
        with self.assertRaisesRegex(MergeError, "slot 1 wave 2"):
            self.merge(without={(1, 2)})
        with self.assertRaisesRegex(MergeError, "slot 1 wave 2"):
            self.plan(wave=3, without={(1, 2)})
        with self.assertRaisesRegex(MergeError, "slot 1 wave 3"):
            self.merge(without={(1, 3)})
        self.assertEqual(self.plan(wave=3, without={(1, 3)}), [{"slot": 1, "degraded_used": 0}])
        self.assertEqual(self.plan(wave=2, without={(1, 2), (1, 3)}), [{"slot": 1, "degraded_used": 0}])

    def test_a_scored_slot_needs_no_later_records(self):
        self.parts()
        self.assertEqual(self.merge(without={(s, w) for s in range(1, N_GATE + 1) for w in (2, 3)})["status"],
                         "completed")

    def test_a_scored_job_whose_artifact_is_unscored_fails_the_gate(self):
        self.parts(range(2, N_GATE + 1))
        self.part(1, score=False)
        with self.assertRaisesRegex(MergeError, "slot 1"):
            self.merge(score_steps={(1, 1): SUCCEEDED})

    def test_a_slot_without_a_job_record_is_an_error_not_a_rerun(self):
        self.parts()
        for call in (self.plan, self.merge):
            with self.assertRaisesRegex(MergeError, "slot 3 wave 1"):
                call(without={(3, 1)})

    def test_lost_artifact_exits_2_from_the_cli(self):
        self.lose(1)
        jobs = self.records(score_steps={(1, 1): SUCCEEDED})
        with contextlib.redirect_stderr(io.TextIOWrapper(io.BytesIO(), "utf-8")):
            code = main(["merge", "--parts", str(self.tmp / "parts"), "--out", str(self.tmp / "out" / "g1"),
                         "--jobs", str(jobs)])
        self.assertEqual(code, 2)


class NimPause(SlotCase):
    def paused(self, slot=1, wave=1):
        return self.part(slot, wave=wave, backend=FakeBackend(1, nim_degraded_checks=99), wait=NimWait(0, 1))

    def test_a_pause_before_any_attempt_is_not_counted(self):
        self.parts(range(2, N_GATE + 1))
        part = self.paused()
        self.assertEqual(read_json(part / "batch.json")["status"], "paused_nim_unavailable")
        self.assertEqual(self.plan(), [{"slot": 1, "degraded_used": 1}])
        run = self.merge()["runs"][0]
        self.assertEqual([(a["reason"], a["counted"]) for a in run["attempts"]],
                         [("part_paused_nim_unavailable", False), ("no_part", True), ("no_part", True)])

    def test_after_three_uncounted_attempts_a_pause_counts(self):
        self.parts(range(2, N_GATE + 1))
        degraded = {"ok": False, "reason": "agent_infra_error:bad_request", "counted": False, "degraded": True}
        self.edit(self.paused(), lambda st: st["runs"][0].update(attempts=[dict(degraded, n=n) for n in (1, 2)]))
        self.paused(wave=2)
        self.paused(wave=3)
        run = self.merge()["runs"][0]
        self.assertEqual([a["counted"] for a in run["attempts"]], [False, False, False, True, True])
        self.assertEqual(self.plan(), [{"slot": 1, "degraded_used": 3}])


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
        code, _ = self.cli("score", "--batch", runs / "g1", "--dry-run")
        self.assertEqual(code, 0)
        jobs = self.records(runs)
        code, _ = self.cli("retry-plan", "--parts", runs, "--recipe", GATE_RECIPE, "--jobs", jobs, "--wave", "2")
        self.assertEqual(code, 0)
        code, _ = self.cli("merge", "--parts", runs, "--out", self.tmp / "out" / "g1", "--jobs", jobs)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((self.tmp / "out" / "g1" / "batch.json").read_text(encoding="utf-8"))["status"],
                         "cancelled")
        code, err = self.cli("merge", "--parts", runs, "--out", self.tmp / "out" / "g1", "--jobs", jobs)
        self.assertEqual(code, 2)
        self.assertIn("đã tồn tại", err)


if __name__ == "__main__":
    unittest.main()
