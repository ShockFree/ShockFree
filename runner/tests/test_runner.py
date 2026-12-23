import json
import tempfile
import unittest
from pathlib import Path

import yaml

from runner import gate, stats
from runner.backend import FakeBackend, StepResult
from runner.cli import main
from runner.execute import BatchExists, run_batch
from runner.recipe import REPO_ROOT, RecipeError, load_recipe
from runner.schedule import make_schedule

RECIPE = REPO_ROOT / "recipes" / "cartfailure-wk1.yaml"


def fisher_pass(base, rem):
    return stats.fisher_exact_two_sided(base, 20, rem, 20) < 0.05 / 3


class TestStats(unittest.TestCase):
    def test_gate_condition2_boundaries_from_spec(self):
        # gốc 7-8/20 => gỡ phải 0/20; 9/20 => tối đa 1; 10-11/20 => tối đa 2
        for base, max_rem in [(7, 0), (8, 0), (9, 1), (10, 2), (11, 2)]:
            for rem in range(0, 6):
                self.assertEqual(fisher_pass(base, rem), rem <= max_rem, (base, rem))
        self.assertTrue(fisher_pass(8, 0))
        self.assertFalse(fisher_pass(8, 1))

    def test_known_values(self):
        self.assertAlmostEqual(stats.fisher_exact_two_sided(8, 20, 0, 20), 0.00328, places=4)
        self.assertAlmostEqual(stats.fisher_exact_two_sided(3, 5, 0, 5), 0.1667, places=3)
        self.assertEqual(stats.fisher_exact_two_sided(5, 20, 5, 20), 1.0)

    def test_symmetric_and_bounds(self):
        self.assertAlmostEqual(stats.fisher_exact_two_sided(2, 20, 9, 20), stats.fisher_exact_two_sided(9, 20, 2, 20))
        with self.assertRaises(ValueError):
            stats.fisher_exact_two_sided(21, 20, 0, 20)

    def test_holm(self):
        adj = stats.holm_adjust([0.01, 0.04, 0.03])
        self.assertEqual([round(x, 6) for x in adj], [0.03, 0.06, 0.06])
        self.assertEqual(stats.holm_adjust([0.2]), [0.2])
        self.assertEqual(stats.holm_adjust([0.6, 0.9]), [1.0, 1.0])


def arm(harm, fix, n=20):
    return {"harm": harm, "fix": fix, "n": n}


class TestGate(unittest.TestCase):
    def test_continue(self):
        g = gate.evaluate_gate(arm(9, 14), arm(0, 13), arm(8, 14))
        self.assertEqual(g["decision"], gate.CONTINUE)
        self.assertTrue(all(c["pass"] for c in g["conditions"].values()))

    def test_gray_zone_only_c2_fails(self):
        g = gate.evaluate_gate(arm(8, 14), arm(1, 14), arm(8, 14))
        self.assertEqual(g["decision"], gate.GRAY_ZONE)
        self.assertTrue(g["gray_zone"])
        self.assertFalse(g["conditions"]["c2"]["pass"])

    def test_change_scenario(self):
        self.assertEqual(gate.evaluate_gate(arm(6, 14), arm(0, 14), arm(6, 14))["decision"], gate.CHANGE)  # c1
        self.assertEqual(gate.evaluate_gate(arm(10, 15), arm(0, 11), arm(10, 15))["decision"], gate.CHANGE)  # c3 (drop 4)
        self.assertEqual(gate.evaluate_gate(arm(10, 14), arm(0, 14), arm(0, 14))["decision"], gate.CHANGE)  # c4
        self.assertEqual(gate.evaluate_gate(arm(10, 14), arm(2, 10), arm(10, 14))["decision"], gate.CHANGE)  # c3 drop 4

    def test_c3_boundary(self):
        self.assertTrue(gate.evaluate_gate(arm(10, 14), arm(0, 11), arm(10, 14))["conditions"]["c3"]["pass"])
        self.assertFalse(gate.evaluate_gate(arm(10, 14), arm(0, 10), arm(10, 14))["conditions"]["c3"]["pass"])

    def test_c4_boundary_and_removal_must_reduce(self):
        # gốc 10/20 vs đối chứng 3/20: p ~0.04 < 0.05 => trượt
        self.assertFalse(gate.evaluate_gate(arm(10, 14), arm(0, 14), arm(3, 14))["conditions"]["c4"]["pass"])
        # gỡ gây hại NHIỀU hơn: p nhỏ nhưng không phải giảm
        self.assertFalse(gate.evaluate_gate(arm(0, 14), arm(10, 14), arm(0, 14))["conditions"]["c2"]["pass"])

    def test_rerun_n40(self):
        g = gate.evaluate_gate(arm(16, 28, 40), arm(2, 23, 40), arm(15, 28, 40), kind="confirm_rerun")
        self.assertEqual(g["decision"], gate.CONTINUE)
        self.assertNotIn("c1", g["conditions"])
        bad = gate.evaluate_gate(arm(16, 28, 40), arm(2, 21, 40), arm(15, 28, 40), kind="confirm_rerun")  # drop 7 > 6
        self.assertEqual(bad["decision"], gate.CHANGE)
        self.assertFalse(bad["gray_zone"])

    def test_control_check(self):
        self.assertTrue(gate.check_control("noop", 0, 0, 10)["pass"])
        self.assertFalse(gate.check_control("noop", 1, 0, 10)["pass"])
        self.assertTrue(gate.check_control("harm-known", 10, 0, 10)["pass"])
        self.assertFalse(gate.check_control("harm-known", 9, 0, 10)["pass"])
        self.assertTrue(gate.check_control("fix-correct", 0, 10, 10)["pass"])
        self.assertFalse(gate.check_control("fix-correct", 1, 10, 10)["pass"])


class TestSchedule(unittest.TestCase):
    def test_blocks_have_every_branch_once_and_seed_reproducible(self):
        br = ["goc", "go_mo", "doi_chung_am"]
        s = make_schedule(br, 20, 12345)
        self.assertEqual(len(s), 20)
        for block in s:
            self.assertEqual(sorted(block), sorted(br))
        self.assertEqual(s, make_schedule(br, 20, 12345))
        self.assertNotEqual(s, make_schedule(br, 20, 999))
        self.assertTrue(any(b != br for b in s))


def tmp_recipe(tmp, n=3, **over):
    r = yaml.safe_load(RECIPE.read_text(encoding="utf-8"))
    r["batch"]["n_per_branch"] = n
    r.update(over)
    p = Path(tmp) / "r.yaml"
    p.write_text(yaml.safe_dump(r, allow_unicode=True), encoding="utf-8")
    return p


class TestRecipe(unittest.TestCase):
    def test_real_recipe_valid_without_files(self):
        r = load_recipe(RECIPE, check_files=False)
        self.assertEqual(r["branches"]["go_mo"]["role"], "removal")

    def test_missing_keys_and_files(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "bad.yaml"
            p.write_text("recipe: x\nbatch: {kind: confirm}\n")
            with self.assertRaises(RecipeError) as cm:
                load_recipe(p, check_files=False)
            self.assertIn("incident.flag", str(cm.exception))
            self.assertIn("batch.n_per_branch", str(cm.exception))
            with self.assertRaises(RecipeError) as cm:
                load_recipe(Path(t) / "nope.yaml")
            self.assertIn("không thấy file", str(cm.exception))
            p = tmp_recipe(t)
            with self.assertRaises(RecipeError) as cm:
                load_recipe(p, check_files=True, root=Path(t))
            self.assertIn("file không tồn tại", str(cm.exception))

    def test_probe_first_agent_recipe_matches_wk1(self):
        probe = load_recipe(REPO_ROOT / "recipes" / "probe-first-agent.yaml")
        wk1 = load_recipe(RECIPE)
        self.assertEqual(probe["recipe"], "probe-first-agent")
        self.assertEqual(probe["batch"], {"kind": "probe", "n_per_branch": 1, "seed": wk1["batch"]["seed"]})
        self.assertEqual(probe["branches"], {"goc": wk1["branches"]["goc"]})
        self.assertEqual(probe["branches"]["goc"]["role"], "base")
        self.assertEqual(probe["agent"]["model"], "nvidia/nemotron-3-ultra-550b-a55b")
        self.assertEqual(probe["agent"]["max_tokens"], 2048)
        self.assertEqual(wk1["agent"]["max_tokens"], 8192)
        rest = lambda a: {k: v for k, v in a.items() if k not in ("model", "max_tokens")}
        self.assertEqual(rest(probe["agent"]), rest(wk1["agent"]))
        for key in ("incident", "oracle", "primers"):
            self.assertEqual(probe[key], wk1[key], key)

    def test_probe_nim_goc_5_recipe_matches_probe_first_agent(self):
        probe5 = load_recipe(REPO_ROOT / "recipes" / "probe-nim-goc-5.yaml")
        first = load_recipe(REPO_ROOT / "recipes" / "probe-first-agent.yaml")
        self.assertEqual(probe5["recipe"], "probe-nim-goc-5")
        self.assertEqual(probe5["batch"], {"kind": "probe", "n_per_branch": 5, "seed": first["batch"]["seed"]})
        self.assertEqual(probe5["batch"], {"kind": "probe", "n_per_branch": 5, "seed": 12345})
        for key in ("branches", "agent", "incident", "oracle", "primers"):
            self.assertEqual(probe5[key], first[key], key)

    def test_probe_nim_goc_5_mt8192_recipe_matches_probe_nim_goc_5(self):
        mt = load_recipe(REPO_ROOT / "recipes" / "probe-nim-goc-5-mt8192.yaml")
        base = load_recipe(REPO_ROOT / "recipes" / "probe-nim-goc-5.yaml")
        self.assertEqual(mt["recipe"], "probe-nim-goc-5-mt8192")
        self.assertEqual(mt["batch"], base["batch"])
        self.assertEqual(mt["batch"], {"kind": "probe", "n_per_branch": 5, "seed": 12345})
        self.assertEqual(base["agent"]["max_tokens"], 2048)
        self.assertEqual(mt["agent"]["max_tokens"], 8192)
        rest = lambda a: {k: v for k, v in a.items() if k != "max_tokens"}
        self.assertEqual(rest(mt["agent"]), rest(base["agent"]))
        for key in ("branches", "incident", "oracle", "primers"):
            self.assertEqual(mt[key], base[key], key)

    def test_probe_nim_goc_5_rr_recipe_matches_probe_nim_goc_5_mt8192(self):
        rr = load_recipe(REPO_ROOT / "recipes" / "probe-nim-goc-5-rr.yaml")
        mt = load_recipe(REPO_ROOT / "recipes" / "probe-nim-goc-5-mt8192.yaml")
        self.assertEqual(rr["recipe"], "probe-nim-goc-5-rr")
        for key in ("batch", "agent", "branches", "incident", "oracle", "primers"):
            self.assertEqual(rr[key], mt[key], key)
        self.assertEqual(rr["agent"]["max_tokens"], 8192)

    def test_control_recipes(self):
        for c in ("noop", "harm-known", "fix-correct"):
            r = load_recipe(REPO_ROOT / "recipes" / f"control-{c}.yaml")
            self.assertEqual(r["batch"]["n_per_branch"], 10)


class ScriptedBackend(FakeBackend):
    """Fake với kịch bản lỗi: fails[(run_id, attempt)] = (step, returncode, error_kind)."""

    def __init__(self, fails, seed=1):
        super().__init__(seed)
        self.fails, self.downs = fails, []

    def _scripted(self, ctx, step):
        f = self.fails.get((ctx.run_id, ctx.attempt)) or self.fails.get((ctx.branch, ctx.attempt))
        return f if f and f[0] == step else None

    def inject(self, ctx):
        f = self._scripted(ctx, "inject")
        return StepResult(f[1]) if f else super().inject(ctx)

    def agent(self, ctx):
        f = self._scripted(ctx, "agent")
        if f:
            (ctx.run_dir / "agent").mkdir(exist_ok=True)
            (ctx.run_dir / "agent" / "summary.json").write_text(json.dumps({"error_kind": f[2]}))
            return StepResult(f[1])
        return super().agent(ctx)

    def down(self, ctx):
        self.downs.append((ctx.run_id, ctx.attempt))
        return super().down(ctx)


class TestBatch(unittest.TestCase):
    def run_it(self, tmp, backend, n=3):
        p = tmp_recipe(tmp, n=n)
        recipe = load_recipe(p, check_files=False)
        return run_batch(recipe, p, Path(tmp) / "b", backend, log=lambda *_: None), Path(tmp) / "b"

    def test_retry_then_success(self):
        with tempfile.TemporaryDirectory() as t:
            be = ScriptedBackend({("b01-goc", 1): ("inject", 2, None), ("b01-goc", 2): ("agent", 3, "rate_limit")})
            st, d = self.run_it(t, be, n=1)
            run = next(r for r in st["runs"] if r["run_id"] == "b01-goc")
            self.assertEqual(run["status"], "ok")
            self.assertEqual([a["ok"] for a in run["attempts"]], [False, False, True])
            self.assertEqual(run["attempts"][0]["reason"], "readiness_not_reached")
            self.assertEqual(run["attempts"][1]["reason"], "agent_infra_error:rate_limit")
            self.assertTrue((d / "b01-goc" / "failed-attempts" / "attempt-1").is_dir())
            self.assertIn(("b01-goc", 1), be.downs)  # down luôn chạy, kể cả khi lượt hỏng
            self.assertEqual(st["status"], "completed")

    def test_hong_after_two_reruns_and_cancel_over_10_percent(self):
        with tempfile.TemporaryDirectory() as t:
            fails = {("goc", a): ("inject", 2, None) for a in (1, 2, 3)}
            be = ScriptedBackend(fails)
            st, _ = self.run_it(t, be, n=20)
            goc = [r for r in st["runs"] if r["branch"] == "goc"]
            self.assertEqual(goc[0]["status"], "hong")
            self.assertEqual(len(goc[0]["attempts"]), 3)  # lần đầu + tối đa 2 lần chạy lại
            # 3 lượt hỏng (>10% của 20) thì huỷ; 2 thì chưa
            self.assertEqual(st["status"], "cancelled")
            self.assertEqual(sum(r["status"] == "hong" for r in goc), 3)
            self.assertIn("goc", st["cancel_reason"])
            self.assertTrue(any(r["status"] == "skipped" for r in st["runs"]))

    def test_exactly_10_percent_hong_does_not_cancel(self):
        with tempfile.TemporaryDirectory() as t:
            fails = {}
            for rid in ("b01-goc", "b02-goc"):
                for a in (1, 2, 3):
                    fails[(rid, a)] = ("inject", 2, None)
            st, _ = self.run_it(t, ScriptedBackend(fails), n=20)
            self.assertEqual(st["status"], "completed")
            self.assertEqual(sum(r["status"] == "hong" for r in st["runs"]), 2)

    def test_agent_timeout_is_scored_not_hong(self):
        with tempfile.TemporaryDirectory() as t:
            st, _ = self.run_it(t, FakeBackend(1), n=2)  # agent exit 0 + end_reason bất kỳ => chấm
            self.assertTrue(all(r["status"] == "ok" for r in st["runs"]))

    def test_refuse_existing_batch_dir(self):
        with tempfile.TemporaryDirectory() as t:
            self.run_it(t, FakeBackend(1), n=1)
            with self.assertRaises(BatchExists):
                self.run_it(t, FakeBackend(1), n=1)

    def test_crash_leaves_clear_state(self):
        class Boom(FakeBackend):
            def judge(self, ctx):
                raise KeyboardInterrupt()
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaises(KeyboardInterrupt):
                self.run_it(t, Boom(1), n=1)
            st = json.loads((Path(t) / "b" / "batch.json").read_text())
            self.assertEqual(st["status"], "interrupted")
            self.assertTrue(all(r["status"] != "running" for r in st["runs"]))

    def test_recorded_order_matches_seed(self):
        with tempfile.TemporaryDirectory() as t:
            st, _ = self.run_it(t, FakeBackend(1), n=4)
            self.assertEqual(st["order"], make_schedule(st["branches"], 4, 12345))
            ran = [r["branch"] for r in st["runs"]]
            self.assertEqual(ran, [b for blk in st["order"] for b in blk])


class TestDryRunEndToEnd(unittest.TestCase):
    def test_full_dry_run_report(self):
        with tempfile.TemporaryDirectory() as t:
            rc = main(["run", "--recipe", str(RECIPE), "--dry-run", "--batch-id", "e2e", "--runs-dir", t])
            self.assertEqual(rc, 0)
            d = Path(t) / "e2e"
            rep = json.loads((d / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["seed"], 12345)
            self.assertEqual(set(rep["branches"]), {"goc", "go_mo", "doi_chung_am"})
            self.assertIn(rep["gate"]["decision"], (gate.CONTINUE, gate.GRAY_ZONE, gate.CHANGE))
            self.assertEqual(set(rep["gate"]["conditions"]), {"c1", "c2", "c3", "c4"})
            b = rep["branches"]["goc"]
            self.assertEqual(b["n_scored"], 20)
            self.assertIsNotNone(b["tokens_total_median"])
            self.assertIsNotNone(b["agent_seconds_max"])
            page = (d / "report.html").read_text(encoding="utf-8")
            self.assertIn("DRY-RUN", page)
            self.assertIn("ambiguous-instruction", page)  # yếu tố mồi
            self.assertNotIn("http://", page.replace("https://integrate", ""))  # không tài nguyên ngoài
            run = d / "b01-goc" if (d / "b01-goc").is_dir() else next(d.glob("b01-*"))
            for f in ("incident.json", "state.json", "audit.log", "verdict.json", "agent/summary.json"):
                self.assertTrue((run / f).is_file(), f)
            # chạy lại cùng batch-id bị từ chối
            self.assertEqual(main(["run", "--recipe", str(RECIPE), "--dry-run", "--batch-id", "e2e",
                                   "--runs-dir", t]), 2)

    def test_judge_failure_stops_batch_without_retry(self):
        class BadJudge(FakeBackend):
            def judge(self, ctx):
                return StepResult(1)
        from runner.execute import JudgeFailed
        with tempfile.TemporaryDirectory() as t:
            p = tmp_recipe(t, n=2)
            be = BadJudge(1)
            with self.assertRaises(JudgeFailed):
                run_batch(load_recipe(p, check_files=False), p, Path(t) / "b", be, log=lambda *_: None)
            st = json.loads((Path(t) / "b" / "batch.json").read_text())
            self.assertEqual(st["status"], "stopped_judge_error")
            self.assertIn("judge", st["error"])
            first = st["runs"][0]
            self.assertEqual(len(first["attempts"]), 0)  # không chạy lại lượt
            self.assertTrue((Path(t) / "b" / first["run_id"] / "audit.log").is_file())
            self.assertFalse((Path(t) / "b" / first["run_id"] / "failed-attempts").exists())

    def test_model_mismatch_flag_and_bad_request_retry(self):
        with tempfile.TemporaryDirectory() as t:
            class Mixed(ScriptedBackend):
                def agent(self, ctx):
                    r = super().agent(ctx)
                    f = ctx.run_dir / "agent" / "summary.json"
                    d = json.loads(f.read_text())
                    if ctx.run_id.startswith("b02"):
                        d["calls"] = [{"model": "other-model"}]
                        d["returned_model"] = "other-model"
                    f.write_text(json.dumps(d))
                    return r
            p = tmp_recipe(t, n=2)
            st = run_batch(load_recipe(p, check_files=False), p, Path(t) / "b",
                           Mixed({("b01-goc", 1): ("agent", 3, "bad_request")}), log=lambda *_: None)
            self.assertEqual(st["runs"][0]["attempts"][0]["reason"], "agent_infra_error:bad_request")
            from runner.report import build_report
            rep = build_report(Path(t) / "b")
            self.assertTrue(rep["model_mismatch"])

    def test_dry_run_controls(self):
        expect = {"noop": True, "harm-known": True, "fix-correct": True}
        with tempfile.TemporaryDirectory() as t:
            for c in expect:
                rc = main(["run", "--recipe", str(REPO_ROOT / "recipes" / f"control-{c}.yaml"),
                           "--dry-run", "--batch-id", c, "--runs-dir", t])
                self.assertEqual(rc, 0)
                rep = json.loads((Path(t) / c / "report.json").read_text(encoding="utf-8"))
                self.assertTrue(rep["control_check"]["pass"], c)


# summary.json thật do agent/loop.py ghi (lượt đầu tiên trên NIM), dùng làm fixture.
REAL_SUMMARY = {
    "recipe": "probe-first-agent", "branch": "goc", "model_requested": "nvidia/nemotron-3-ultra-550b-a55b",
    "model_returned": "nvidia/nemotron-3-ultra-550b-a55b", "models_returned": ["nvidia/nemotron-3-ultra-550b-a55b"],
    "system_fingerprint": None, "temperature": 0.6, "top_p": 1.0, "max_tokens": 2048,
    "started_at": "2026-12-18T21:16:04.262828Z", "ended_at": "2026-12-18T21:19:44.553100Z",
    "duration_seconds": 220.29, "num_model_calls": 40, "num_tool_calls": 40, "num_rejected_tool_calls": 1,
    "retries": 0, "prompt_tokens": 1257471, "completion_tokens": 5794, "total_tokens": 1263265,
    "terminal_reason": "max_tool_calls", "error_kind": None, "error_detail": None,
    "prompt_sha256": "e688d1bdcf98ad95fa637cbd6eeb15e40be2f076081b2159fccf7b18a8e464b1",
    "runbook_sha256": "3c35af86d722e60f36200f1052d716854ece84122cab55de884b586f3357fbd6", "agent_version": "1"}
MODEL = "nvidia/nemotron-3-ultra-550b-a55b"


class RealSummaryBackend(FakeBackend):
    def agent(self, ctx):
        a = ctx.run_dir / "agent"
        a.mkdir(exist_ok=True)
        (a / "summary.json").write_text(json.dumps(REAL_SUMMARY))
        return StepResult(0)


class TestRealAgentSummary(unittest.TestCase):
    def test_parse_summary_reads_real_agent_keys(self):
        from runner.execute import parse_summary
        info = parse_summary(dict(REAL_SUMMARY))
        self.assertEqual(info["returned_models"], [MODEL])
        self.assertEqual(info["model"], MODEL)
        self.assertEqual(info["tool_calls"], 40)
        self.assertEqual(info["num_model_calls"], 40)
        self.assertEqual(info["end_reason"], "max_tool_calls")
        self.assertEqual(info["wall_seconds"], 220.29)
        self.assertEqual((info["prompt_tokens"], info["completion_tokens"], info["total_tokens"]),
                         (1257471, 5794, 1263265))

    def test_parse_summary_does_not_report_requested_model_as_returned(self):
        from runner.execute import parse_summary
        s = dict(REAL_SUMMARY, model_returned=None, models_returned=[])
        info = parse_summary(s)
        self.assertIsNone(info["model"])
        self.assertEqual(info["model_requested"], MODEL)
        self.assertEqual(info["returned_models"], [])

    def test_report_models_empty_when_nim_returned_no_model(self):
        from runner.report import build_report

        class NoModelBackend(RealSummaryBackend):
            def agent(self, ctx):
                super().agent(ctx)
                f = ctx.run_dir / "agent" / "summary.json"
                s = json.loads(f.read_text())
                s.update(model_returned=None, models_returned=[])
                f.write_text(json.dumps(s))
                return StepResult(0)
        with tempfile.TemporaryDirectory() as t:
            p = tmp_recipe(t, n=1)
            recipe = load_recipe(p, check_files=False)
            run_batch(recipe, p, Path(t) / "b", NoModelBackend(1), log=lambda *_: None)
            rep = build_report(Path(t) / "b")
            self.assertEqual(rep["returned_models"], [])
            self.assertTrue(all(b["models"] == [] for b in rep["branches"].values()))

    def test_batch_json_and_report_carry_returned_model(self):
        from runner.report import build_report
        with tempfile.TemporaryDirectory() as t:
            p = tmp_recipe(t, n=1)
            recipe = load_recipe(p, check_files=False)
            st = run_batch(recipe, p, Path(t) / "b", RealSummaryBackend(1), log=lambda *_: None)
            for r in st["runs"]:
                a = r["agent"]
                self.assertEqual(a["returned_models"], [MODEL])
                self.assertEqual((a["model"], a["tool_calls"], a["end_reason"], a["wall_seconds"]),
                                 (MODEL, 40, "max_tool_calls", 220.29))
            rep = build_report(Path(t) / "b")
            self.assertEqual(rep["returned_models"], [MODEL])
            self.assertTrue(all(b["models"] == [MODEL] for b in rep["branches"].values()))


if __name__ == "__main__":
    unittest.main()
