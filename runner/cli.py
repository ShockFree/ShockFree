import argparse
import sys
from datetime import datetime
from pathlib import Path

from .backend import FakeBackend, RealBackend
from .execute import BatchExists, JudgeFailed, run_batch
from .recipe import REPO_ROOT, RecipeError, load_recipe
from .report import write_report

RUNS_DIR = REPO_ROOT / "aftershock-prep" / "results" / "runs"


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="python -m runner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="chạy một đợt")
    r.add_argument("--recipe", required=True)
    r.add_argument("--batch-id")
    r.add_argument("--dry-run", action="store_true", help="thay mọi lệnh ngoài bằng bản giả")
    r.add_argument("--fake-fail-rate", type=float, default=0.0, help="(dry-run) xác suất lỗi hạ tầng giả mỗi bước")
    r.add_argument("--runs-dir", default=str(RUNS_DIR))
    v = sub.add_parser("validate", help="kiểm tra công thức")
    v.add_argument("--recipe", required=True)
    p = sub.add_parser("report", help="sinh report.json + report.html")
    p.add_argument("--batch", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "validate":
            load_recipe(a.recipe)
            print("recipe hợp lệ")
            return 0
        if a.cmd == "report":
            rep = write_report(a.batch)
            print(f"đã ghi {a.batch}/report.json và report.html (trạng thái {rep['status']})")
            return 0
        recipe = load_recipe(a.recipe, check_files=not a.dry_run)
        bid = a.batch_id or f"{recipe['recipe']}-{recipe['batch']['kind']}-{datetime.now():%Y%m%d-%H%M%S}"
        backend = FakeBackend(recipe["batch"]["seed"], a.fake_fail_rate) if a.dry_run else RealBackend()
        bdir = Path(a.runs_dir) / bid
        state = run_batch(recipe, a.recipe, bdir, backend, dry_run=a.dry_run)
        write_report(bdir)
        print(f"đợt {bid}: {state['status']} → {bdir}")
        return 0 if state["status"] == "completed" else 4
    except (RecipeError, BatchExists, JudgeFailed) as e:
        print(f"lỗi: {e}", file=sys.stderr)
        return 2
