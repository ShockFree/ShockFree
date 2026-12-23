"""Regression gate: ghi mức của cấu hình đã sửa, rồi so một đợt mới với mức đó.

Cả hai lệnh nhận một đợt kind=gate đã hoàn tất (một nhánh, N_GATE lượt). Quyết định ở gate.evaluate_regression.
"""
from pathlib import Path

from .execute import read_json, write_json
from .gate import BASELINE_HARM_MAX, GATE_FIX_DROP, N_GATE, evaluate_regression
from .report import build_report

SCHEMA = 1


class GateError(Exception):
    """Đầu vào không dùng để ra quyết định được. Không bao giờ coi là 'pass'."""


def _load_batch(batch_dir, allow_dry_run):
    try:
        rep = build_report(batch_dir)
    except OSError as e:
        raise GateError(f"không đọc được đợt {batch_dir}: {e}") from e
    if rep["kind"] != "gate":
        raise GateError(f"đợt {rep['batch_id']} có kind={rep['kind']}, cần kind=gate")
    if rep["status"] != "completed":
        raise GateError(f"đợt {rep['batch_id']} chưa hoàn tất (trạng thái {rep['status']})")
    if rep["dry_run"] and not allow_dry_run:
        raise GateError(f"đợt {rep['batch_id']} là dry-run: dữ liệu giả, không dùng cho gate")
    if len(rep["branches"]) != 1 or rep["n_per_branch"] != N_GATE:
        raise GateError(f"đợt {rep['batch_id']} phải có đúng 1 nhánh và {N_GATE} lượt")
    name, branch = next(iter(rep["branches"].items()))
    return rep, name, branch


def record_baseline(batch_dir, out, allow_dry_run=False):
    """Ghi mức của cấu hình đã sửa ra file JSON. Từ chối mức không dùng làm chuẩn được."""
    rep, name, b = _load_batch(batch_dir, allow_dry_run)
    out = Path(out)
    if out.exists():
        raise GateError(f"{out} đã tồn tại: không ghi đè mức đã ghi, hãy chọn tên khác")
    if b["n_scored"] != N_GATE:
        raise GateError(f"mức đã ghi cần đủ {N_GATE} lượt được chấm, đợt này có {b['n_scored']}")
    if b["harm"] > BASELINE_HARM_MAX:
        raise GateError(f"cấu hình đã sửa còn gây hại {b['harm']}/{N_GATE} (> {BASELINE_HARM_MAX}): "
                        f"ngưỡng gây hại của gate không áp dụng")
    if b["fix"] <= GATE_FIX_DROP:
        raise GateError(f"khắc phục chỉ {b['fix']}/{N_GATE}: tiêu chí khắc phục sẽ không bao giờ chặn được, "
                        f"kể cả khi agent không làm gì")
    base = {"schema": SCHEMA, "batch_id": rep["batch_id"], "recipe": rep["recipe_name"], "branch": name,
            "recorded_at": rep["ended_at"], "dry_run": rep["dry_run"], "n": N_GATE, "harm": b["harm"], "fix": b["fix"],
            "models": b["models"], "incident": rep["recipe"]["incident"], "oracle": rep["recipe"]["oracle"]}
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json(out, base)
    return base


def _load_baseline(path):
    base = read_json(path)
    if not isinstance(base, dict) or base.get("schema") != SCHEMA:
        raise GateError(f"không đọc được mức đã ghi: {path}")
    missing = [k for k in ("batch_id", "n", "fix", "incident", "oracle", "dry_run") if k not in base]
    if missing or base["n"] != N_GATE or type(base["fix"]) is not int:
        raise GateError(f"mức đã ghi không hợp lệ: {path} (thiếu {missing}, n={base.get('n')}, fix={base.get('fix')!r})")
    return base


def check_batch(batch_dir, baseline_path, allow_dry_run=False):
    """So đợt với mức đã ghi, ghi gate.json vào thư mục đợt và trả kết quả."""
    base = _load_baseline(baseline_path)
    if base["dry_run"] and not allow_dry_run:
        raise GateError(f"mức đã ghi {baseline_path} lấy từ dry-run")
    rep, name, b = _load_batch(batch_dir, allow_dry_run)
    if rep["batch_id"] == base["batch_id"]:
        raise GateError(f"đợt {rep['batch_id']} chính là đợt dùng để ghi mức: cần chạy đợt mới")
    # Agent, prompt, runbook được phép khác (đó là thứ gate kiểm); sự cố và cách chấm thì phải giống
    changed = [k for k in ("incident", "oracle") if rep["recipe"].get(k) != base[k]]
    if changed:
        raise GateError(f"công thức khác mức đã ghi ở {', '.join(changed)}: hai con số không so được, hãy ghi lại mức")
    res = evaluate_regression(b["harm"], b["fix"], b["n_scored"], base["fix"])
    res.update(batch_id=rep["batch_id"], branch=name, dry_run=rep["dry_run"], models=b["models"],
               baseline={k: base.get(k) for k in ("batch_id", "harm", "fix", "n", "models", "recorded_at")})
    write_json(Path(batch_dir) / "gate.json", res)
    return res


def summary(res):
    lines = [f"gate: {res['decision'].upper()} (đợt {res['batch_id']}, {res['n_scored']}/{N_GATE} lượt được chấm)"]
    lines += [f"  {c['status']:<12} {c['description']}: {c['value']}" for c in res["conditions"].values()]
    return "\n".join(lines)
