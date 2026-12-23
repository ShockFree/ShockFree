import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from .backend import FakeBackend, RealBackend
from .execute import BatchExists, JudgeFailed, ResumeRefused, read_json, resume_batch, run_batch, score_part
from .gate import GATE_BLOCK, GATE_INCONCLUSIVE, GATE_PASS
from .merge import MergeError, merge_parts, plan_retries
from .nim import NimWait
from .recipe import REPO_ROOT, RecipeError, load_recipe
from .regression import GateError, check_batch, record_baseline, summary
from .report import write_report

RUNS_DIR = REPO_ROOT / "aftershock-prep" / "results" / "runs"
GATE_EXIT = {GATE_PASS: 0, GATE_BLOCK: 1, GATE_INCONCLUSIVE: 3}


def parse_duration(text):
    m = re.fullmatch(r"(\d+)([hms]?)", text)
    if not m:
        raise ValueError(f"thời lượng không hợp lệ: {text!r}")
    return int(m[1]) * {"h": 3600, "m": 60, "s": 1, "": 1}[m[2]]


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
    r.add_argument("--slot", type=int, help="(đợt gate) chỉ chạy lượt thứ K của lịch, từ 1; ghép bằng merge")
    r.add_argument("--dispatch-id", help="(--slot) id của lần dispatch; merge không ghép hai id khác nhau")
    r.add_argument("--wave", type=int, default=1, help="(--slot) lần thử thứ mấy của lượt, 1 đến 3")
    r.add_argument("--degraded-used", type=int, default=0, help="(--slot) số lần DEGRADED không tính ở wave trước")
    rp = sub.add_parser("retry-plan", help="in JSON các slot chưa có kết quả, cho wave chạy lại")
    rp.add_argument("--parts", required=True)
    rp.add_argument("--recipe", required=True)
    rp.add_argument("--wave", type=int, required=True, choices=(2, 3), help="wave sắp chạy lại")
    sc = sub.add_parser("score", help="chấm phần --slot đã chạy xong agent")
    sc.add_argument("--batch", required=True, help="thư mục của phần")
    sc.add_argument("--dry-run", action="store_true", help="chỉ cho phần đã chạy bằng --dry-run")
    m = sub.add_parser("merge", help="ghép các phần --slot thành một đợt gate")
    m.add_argument("--parts", required=True, help="thư mục chứa các phần (mỗi phần một thư mục con)")
    m.add_argument("--out", required=True, help="thư mục đợt sẽ tạo; tên phải bằng batch id của các phần")
    rs = sub.add_parser("resume", help="chạy tiếp một đợt bị ngắt")
    rs.add_argument("--batch", required=True, help="batch id trong --runs-dir, hoặc đường dẫn thư mục đợt")
    rs.add_argument("--dry-run", action="store_true", help="chỉ cho đợt đã bắt đầu bằng --dry-run")
    rs.add_argument("--fake-fail-rate", type=float, default=0.0)
    rs.add_argument("--runs-dir", default=str(RUNS_DIR))
    for c in (r, rs):
        c.add_argument("--nim-wait-max", type=parse_duration, default=7200,
                       help="chờ NIM tối đa bao lâu mỗi lần gián đoạn, ví dụ 2h (mặc định)")
        c.add_argument("--nim-wait-every", type=parse_duration, default=300, help="hỏi lại mỗi bao lâu (5m)")
    v = sub.add_parser("validate", help="kiểm tra công thức")
    v.add_argument("--recipe", required=True)
    p = sub.add_parser("report", help="sinh report.json + report.html")
    p.add_argument("--batch", required=True)
    for c in (rp, m):
        c.add_argument("--jobs", required=True, help="bản ghi job của GitHub Actions, mỗi dòng một job JSON")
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
        if a.cmd == "retry-plan":
            print(json.dumps(plan_retries(a.parts, load_recipe(a.recipe), a.jobs, a.wave), separators=(",", ":")))
            return 0
        if a.cmd == "merge":
            state = merge_parts(a.parts, a.out, a.jobs)
            print(f"đợt {state['batch_id']}: {state['status']} → {a.out}")
            return 0
        if a.cmd == "score":
            seed = (read_json(Path(a.batch) / "batch.json") or {}).get("seed", 0)
            score_part(a.batch, FakeBackend(seed) if a.dry_run else RealBackend())
            write_report(a.batch)
            return 0
        wait = NimWait(a.nim_wait_max, a.nim_wait_every)
        if a.cmd == "resume":
            bdir = Path(a.batch)
            if not (bdir / "batch.json").is_file():
                bdir = Path(a.runs_dir) / a.batch
            seed = (read_json(bdir / "batch.json") or {}).get("seed", 0)
            backend = FakeBackend(seed, a.fake_fail_rate) if a.dry_run else RealBackend()
            state = resume_batch(bdir, backend, dry_run=a.dry_run, wait=wait)
        else:
            recipe = load_recipe(a.recipe, check_files=not a.dry_run)
            bid = a.batch_id or f"{recipe['recipe']}-{recipe['batch']['kind']}-{datetime.now():%Y%m%d-%H%M%S}"
            backend = FakeBackend(recipe["batch"]["seed"], a.fake_fail_rate) if a.dry_run else RealBackend()
            bdir = Path(a.runs_dir) / bid
            state = run_batch(recipe, a.recipe, bdir, backend, dry_run=a.dry_run, wait=wait, slot=a.slot,
                              dispatch_id=a.dispatch_id, wave=a.wave, degraded_used=a.degraded_used)
        write_report(bdir)
        if "slot" in state and state["runs"][0]["status"] == "unjudged" and os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                f.write("unjudged=true\n")
        print(f"đợt {state['batch_id']}: {state['status']} → {bdir}")
        return 0 if state["status"] in ("completed", "part") else 4
    except (RecipeError, BatchExists, ResumeRefused, JudgeFailed, GateError, MergeError, ValueError) as e:
        print(f"lỗi: {e}", file=sys.stderr)
        return 2
