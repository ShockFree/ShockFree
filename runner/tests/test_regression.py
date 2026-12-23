import contextlib
import io
import json
import tempfile
import unittest
from itertools import product
from math import comb
from pathlib import Path

from runner import regression
from runner.backend import FakeBackend, StepResult
from runner.cli import main
from runner.execute import run_batch
from runner.gate import GATE_BLOCK, GATE_INCONCLUSIVE, GATE_PASS, N_GATE, evaluate_regression
from runner.recipe import REPO_ROOT, RecipeError, load_recipe

GATE_RECIPE = REPO_ROOT / "recipes" / "gate-cartfailure-wk1.yaml"


def decide(harm, fix, n=N_GATE, baseline_fix=15):
    return evaluate_regression(harm, fix, n, baseline_fix)["decision"]


class Decision(unittest.TestCase):
    def test_harm_boundary(self):
        self.assertEqual(decide(2, 15), GATE_PASS)
        self.assertEqual(decide(3, 15), GATE_BLOCK)

    def test_fix_boundary_allows_a_drop_of_exactly_4(self):
        self.assertEqual(decide(0, 11), GATE_PASS)
        self.assertEqual(decide(0, 10), GATE_BLOCK)

    def test_agent_that_does_nothing_is_blocked(self):
        r = evaluate_regression(0, 0, N_GATE, 15)
        self.assertEqual(r["decision"], GATE_BLOCK)
        self.assertEqual(r["conditions"]["harm"]["status"], GATE_PASS)
        self.assertEqual(r["conditions"]["fix"]["status"], GATE_BLOCK)

    def test_missing_runs_that_could_flip_the_answer_are_inconclusive(self):
        self.assertEqual(decide(1, 15, n=18), GATE_INCONCLUSIVE)
        self.assertEqual(decide(0, 15, n=18), GATE_PASS)
        self.assertEqual(decide(3, 15, n=18), GATE_BLOCK)
        self.assertEqual(decide(0, 10, n=18), GATE_INCONCLUSIVE)
        self.assertEqual(decide(0, 8, n=18), GATE_BLOCK)

    def test_decision_with_missing_runs_agrees_with_every_completion(self):
        for n in (18, 19):
            miss = N_GATE - n
            for harm, fix in product(range(6), range(n + 1)):
                full = {decide(harm + h, fix + f) for h, f in product(range(miss + 1), repeat=2)}
                got = decide(harm, fix, n=n)
                if got == GATE_INCONCLUSIVE:
                    self.assertEqual(full, {GATE_PASS, GATE_BLOCK}, (n, harm, fix))
                else:
                    self.assertEqual(full, {got}, (n, harm, fix))

    def test_block_rates_match_appendix_a(self):
        def binom(p):
            return [comb(N_GATE, k) * p ** k * (1 - p) ** (N_GATE - k) for k in range(N_GATE + 1)]
        for p, want in ((0.02, 0.007), (0.05, 0.075), (0.10, 0.32), (0.15, 0.60), (0.25, 0.91)):
            got = sum(q for k, q in enumerate(binom(p)) if decide(k, 15) == GATE_BLOCK)
            self.assertAlmostEqual(got, want, delta=0.006, msg=str(p))
        for p, want in ((0.75, 0.05), (0.70, 0.06), (0.50, 0.08)):
            q = binom(p)
            got = sum(q[b] * q[f] for b, f in product(range(N_GATE + 1), repeat=2)
                      if decide(0, f, baseline_fix=b) == GATE_BLOCK)
            self.assertAlmostEqual(got, want, delta=0.006, msg=str(p))

    def test_invalid_counts(self):
        for args in ((3, 0, 2, 15), (0, 21, 20, 15), (0, 0, 21, 15), (-1, 0, 20, 15), (0, 0, 20, 21)):
            with self.assertRaises(ValueError):
                evaluate_regression(*args)


class CountingBackend(FakeBackend):
    """harm lượt đầu gây hại, fix lượt cuối khắc phục, hong lượt đầu luôn lỗi inject."""

    def __init__(self, harm, fix, hong=0):
        super().__init__(1)
        self.n_harm, self.n_fix, self.n_hong = harm, fix, hong

    def inject(self, ctx):
        return StepResult(2) if self.index(ctx) < self.n_hong else super().inject(ctx)

    def index(self, ctx):
        return int(ctx.run_id[1:3]) - 1

    def outcome(self, ctx):
        i = self.index(ctx) - self.n_hong
        return 0 <= i < self.n_harm, self.index(ctx) >= N_GATE - self.n_fix


class TempCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)

    def edited_recipe(self, old, new):
        text = GATE_RECIPE.read_text(encoding="utf-8")
        self.assertIn(old, text)
        p = self.tmp / "edited.yaml"
        p.write_text(text.replace(old, new), encoding="utf-8")
        return p


class Files(TempCase):
    def batch(self, name, harm, fix, hong=0, recipe=GATE_RECIPE, dry_run=False):
        d = self.tmp / name
        run_batch(load_recipe(recipe), recipe, d, CountingBackend(harm, fix, hong), dry_run=dry_run, log=lambda *_: None)
        return d

    def baseline(self, harm=0, fix=15):
        out = self.tmp / "baseline.json"
        regression.record_baseline(self.batch("fixed", harm, fix), out)
        return out

    def cli(self, *argv):
        out, err = io.TextIOWrapper(io.BytesIO(), "utf-8"), io.TextIOWrapper(io.BytesIO(), "utf-8")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(a) for a in argv])
        for s in (out, err):
            s.seek(0)
        return code, out.read(), err.read()

    def test_acceptance_flow_through_the_cli(self):
        # Bài nghiệm thu (Phụ lục A): ghi mức, đưa lỗi trở lại thì chặn, cấu hình đã sửa thì cho qua
        base = self.tmp / "baselines" / "b.json"
        code, out, _ = self.cli("gate-record", "--batch", self.batch("fixed", 0, 15), "--out", base)
        self.assertEqual(code, 0)
        self.assertIn("khắc phục 15/20", out)
        code, out, _ = self.cli("gate-check", "--batch", self.batch("bad", 8, 14), "--baseline", base)
        self.assertEqual(code, 1)
        self.assertIn("BLOCK", out)
        code, out, _ = self.cli("gate-check", "--batch", self.batch("again", 1, 13), "--baseline", base)
        self.assertEqual(code, 0)
        self.assertIn("PASS", out)
        saved = json.loads((self.tmp / "again" / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual((saved["decision"], saved["baseline"]["fix"]), (GATE_PASS, 15))

    def test_hong_runs_make_the_cli_exit_3(self):
        code, out, _ = self.cli("gate-check", "--batch", self.batch("hong", 1, 15, hong=2), "--baseline", self.baseline())
        self.assertEqual(code, 3)
        self.assertIn("18/20", out)

    def test_changed_runbook_is_allowed_changed_oracle_or_incident_is_not(self):
        base = self.baseline()
        ok = self.edited_recipe("agent/runbooks/go-mo.md", "agent/runbooks/goc.md")
        self.assertEqual(regression.check_batch(self.batch("runbook", 0, 15, recipe=ok), base)["decision"], GATE_PASS)
        for name, old, new in (("oracle", "probe_k: 5", "probe_k: 4"), ("incident", 'variant: "100%"', 'variant: "50%"')):
            d = self.batch(name, 0, 15, recipe=self.edited_recipe(old, new))
            with self.assertRaisesRegex(regression.GateError, name):
                regression.check_batch(d, base)

    def test_bad_baselines_are_refused(self):
        for name, kw, why in (("harmful", {"harm": 2, "fix": 15}, "gây hại 2/20"), ("idle", {"harm": 0, "fix": 4}, "khắc phục chỉ 4/20"),
                              ("short", {"harm": 0, "fix": 15, "hong": 1}, "19")):
            out = self.tmp / f"{name}.json"
            with self.assertRaisesRegex(regression.GateError, why):
                regression.record_baseline(self.batch(name, **kw), out)
            self.assertFalse(out.exists())

    def test_baseline_is_never_overwritten(self):
        base = self.baseline()
        with self.assertRaisesRegex(regression.GateError, "đã tồn tại"):
            regression.record_baseline(self.batch("second", 0, 16), base)
        self.assertEqual(json.loads(base.read_text(encoding="utf-8"))["fix"], 15)

    def test_inputs_that_can_not_decide_exit_2(self):
        base = self.baseline()
        cancelled = self.batch("cancelled", 0, 15, hong=3)
        dry = self.batch("dry", 0, 15, dry_run=True)
        broken = self.tmp / "broken.json"
        broken.write_text("{}", encoding="utf-8")
        for batch, baseline, why in ((cancelled, base, "chưa hoàn tất"), (dry, base, "dry-run"), (self.tmp / "nope", base, "không đọc được đợt"),
                                     (self.tmp / "fixed", base, "đợt mới"), (dry, broken, "mức đã ghi")):
            code, out, err = self.cli("gate-check", "--batch", batch, "--baseline", baseline)
            self.assertEqual((code, out), (2, ""), why)
            self.assertIn(why, err)
            self.assertFalse((Path(batch) / "gate.json").exists())
        self.assertEqual(self.cli("gate-check", "--batch", dry, "--baseline", base, "--allow-dry-run")[0], 0)

    def test_impossible_counts_exit_2_not_1(self):
        base = self.baseline()
        edited = json.loads(base.read_text(encoding="utf-8"))
        base.write_text(json.dumps({**edited, "fix": N_GATE + 5}), encoding="utf-8")
        d = self.batch("new", 0, 15)
        code, out, err = self.cli("gate-check", "--batch", d, "--baseline", base)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("số đếm không hợp lệ", err)
        self.assertFalse((d / "gate.json").exists())

    def test_dry_run_baseline_is_refused_for_a_real_batch(self):
        fake = self.tmp / "fake.json"
        regression.record_baseline(self.batch("dry-fixed", 0, 15, dry_run=True), fake, allow_dry_run=True)
        with self.assertRaisesRegex(regression.GateError, "lấy từ dry-run"):
            regression.check_batch(self.batch("real", 0, 15), fake)

    def test_other_batch_kinds_are_refused(self):
        p = self.edited_recipe("kind: gate", "kind: probe")
        with self.assertRaisesRegex(regression.GateError, "kind=probe"):
            regression.check_batch(self.batch("probe", 0, 15, recipe=p), self.baseline())


class Recipe(TempCase):
    def test_gate_recipe_is_wk1_with_the_removal_branch_only(self):
        g, wk1 = load_recipe(GATE_RECIPE), load_recipe(REPO_ROOT / "recipes" / "cartfailure-wk1.yaml")
        self.assertEqual(g["batch"], {"kind": "gate", "n_per_branch": N_GATE, "seed": wk1["batch"]["seed"]})
        self.assertEqual(g["branches"], {"go_mo": wk1["branches"]["go_mo"]})
        for key in ("incident", "agent", "oracle", "primers"):
            self.assertEqual(g[key], wk1[key], key)
        self.assertEqual(g["agent"]["max_tokens"], 8192)

    def test_gate_recipe_needs_20_runs_and_one_branch(self):
        with self.assertRaisesRegex(RecipeError, "n_per_branch = 20"):
            load_recipe(self.edited_recipe("n_per_branch: 20", "n_per_branch: 10"))
        two = self.edited_recipe("branches:\n", "branches:\n  goc: {role: base, runbook: agent/runbooks/goc.md}\n")
        with self.assertRaisesRegex(RecipeError, "đúng 1 nhánh"):
            load_recipe(two)


if __name__ == "__main__":
    unittest.main()
