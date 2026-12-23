import argparse
import sys
from datetime import datetime
from pathlib import Path

from .backend import FakeBackend, RealBackend
from .execute import BatchExists, JudgeFailed, run_batch
from .gate import GATE_BLOCK, GATE_INCONCLUSIVE, GATE_PASS
from .recipe import REPO_ROOT, RecipeError, load_recipe
from .regression import GateError, check_batch, record_baseline, summary
from .report import write_report

RUNS_DIR = REPO_ROOT / "aftershock-prep" / "results" / "runs"
# Mã thoát của gate-check. 2 (đầu vào không hợp lệ) cũng phải được CI coi là đỏ.
GATE_EXIT = {GATE_PASS: 0, GATE_BLOCK: 1, GATE_INCONCLUSIVE: 3}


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
    gr = sub.add_parser("gate-record", help="ghi mức của cấu hình đã sửa (đợt kind=gate)")
    gr.add_argument("--batch", required=True)
    gr.add_argument("--out", required=True)
    gc = sub.add_parser("gate-check", help="regression gate: exit 0 cho qua, 1 chặn, 3 chưa kết luận được, 2 lỗi")
    gc.add_argument("--batch", required=True)
    gc.add_argument("--baseline", required=True)
    for g in (gr, gc):
        g.add_argument("--allow-dry-run", action="store_true", help="nhận dữ liệu giả, chỉ để thử luồng")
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
        if a.cmd == "gate-record":
            b = record_baseline(a.batch, a.out, a.allow_dry_run)
            print(f"đã ghi mức: gây hại {b['harm']}/{b['n']}, khắc phục {b['fix']}/{b['n']} → {a.out}")
            return 0
        if a.cmd == "gate-check":
            res = check_batch(a.batch, a.baseline, a.allow_dry_run)
            print(summary(res))
            return GATE_EXIT[res["decision"]]
        recipe = load_recipe(a.recipe, check_files=not a.dry_run)
        bid = a.batch_id or f"{recipe['recipe']}-{recipe['batch']['kind']}-{datetime.now():%Y%m%d-%H%M%S}"
        backend = FakeBackend(recipe["batch"]["seed"], a.fake_fail_rate) if a.dry_run else RealBackend()
        bdir = Path(a.runs_dir) / bid
        state = run_batch(recipe, a.recipe, bdir, backend, dry_run=a.dry_run)
        write_report(bdir)
        print(f"đợt {bid}: {state['status']} → {bdir}")
        return 0 if state["status"] == "completed" else 4
    except (RecipeError, BatchExists, JudgeFailed, GateError) as e:
        print(f"lỗi: {e}", file=sys.stderr)
        return 2
