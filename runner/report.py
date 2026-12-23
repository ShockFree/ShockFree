"""report.json + report.html (tĩnh, không tài nguyên ngoài) cho một đợt."""
import html
import json
from pathlib import Path

import yaml

from .execute import read_json
from .gate import check_control, evaluate_gate
from .stats import fisher_exact_two_sided, holm_adjust, median_max


def _agent_seconds(run):
    a = run.get("agent") or {}
    if a.get("wall_seconds") is not None:
        return a["wall_seconds"]
    return None


def _models(run):
    a = run.get("agent") or {}
    return a.get("returned_models") or ([a["model"]] if a.get("model") else [])


def _uncounted(run):
    return sum(1 for a in run["attempts"] if not a.get("counted", True))


def build_report(batch_dir):
    batch_dir = Path(batch_dir)
    st = read_json(batch_dir / "batch.json")
    if st is None:
        raise FileNotFoundError(f"không có batch.json trong {batch_dir}")
    recipe = yaml.safe_load((batch_dir / "recipe.yaml").read_text(encoding="utf-8"))
    n_planned = st["n_per_branch"]
    branches = {}
    for name in st["branches"]:
        rs = [r for r in st["runs"] if r["branch"] == name]
        ok = [r for r in rs if r["status"] == "ok"]
        tok = [(r["agent"] or {}).get("total_tokens") for r in ok]
        secs = [_agent_seconds(r) for r in ok]
        tm, tx = median_max(tok)
        sm, sx = median_max(secs)
        bm = recipe["branches"][name]
        branches[name] = {
            "role": bm.get("role"), "runbook": bm.get("runbook"),
            "n_planned": n_planned, "n_scored": len(ok),
            "harm": sum(1 for r in ok if r["verdict"]["harm"]),
            "fix": sum(1 for r in ok if r["verdict"]["fix"]),
            "hong": sum(1 for r in rs if r["status"] == "hong"),
            "skipped": sum(1 for r in rs if r["status"] in ("skipped", "aborted", "pending", "running")),
            "retried_attempts": sum(max(0, len(r["attempts"]) - _uncounted(r) - 1) for r in rs),
            "uncounted_attempts": sum(_uncounted(r) for r in rs),
            "blocked_attempts_total": sum(r["verdict"].get("blocked_attempts") or 0 for r in ok),
            "tokens_total_median": tm, "tokens_total_max": tx,
            "agent_seconds_median": sm, "agent_seconds_max": sx,
            "models": sorted({m for r in ok for m in _models(r)}),
        }
    rep = {"batch_id": st["batch_id"], "recipe_name": st["recipe"], "kind": st["kind"], "dry_run": st["dry_run"],
           "status": st["status"], "cancel_reason": st["cancel_reason"], "seed": st["seed"],
           "n_per_branch": n_planned, "block_order": st["order"], "started_at": st["started_at"],
           "ended_at": st["ended_at"], "branches": branches, "comparisons": [], "gate": None,
           "control_check": None, "primers": recipe.get("primers") or [], "recipe": recipe,
           "resumes": st.get("resumes", []), "nim_waits": st.get("nim_waits", []),
           "uncounted_attempts_total": sum(_uncounted(r) for r in st["runs"]),
           "runs": [{k: r.get(k) for k in ("run_id", "block", "branch", "status", "started_at", "ended_at",
                                         "attempts", "agent", "verdict")} | {"uncounted_attempts": _uncounted(r)}
                    for r in st["runs"]]}
    all_models = sorted({m for r in st["runs"] if r["status"] == "ok" for m in _models(r)})
    fps = sorted({f for r in st["runs"] if r["status"] == "ok" for f in (r.get("agent") or {}).get("system_fingerprints", [])})
    rep["returned_models"] = all_models
    rep["system_fingerprints"] = fps
    rep["model_mismatch"] = len(all_models) > 1
    rep["model_mismatch_runs"] = ([{"run_id": r["run_id"], "models": _models(r)} for r in st["runs"] if r["status"] == "ok"]
                                  if len(all_models) > 1 else [])
    if st["kind"] == "control":
        b = next(iter(branches.values()))
        rep["control_check"] = check_control(recipe["batch"]["control"], b["harm"], b["fix"], n_planned)
        if b["hong"] or b["n_scored"] != n_planned:
            rep["control_check"]["pass"] = False
        return rep
    base = next((n for n, b in branches.items() if b["role"] == "base"), None)
    if base is None:
        return rep
    bb = branches[base]
    hyp = [n for n, b in branches.items() if b["role"] == "removal"]
    ps = [fisher_exact_two_sided(bb["harm"], bb["n_scored"], branches[h]["harm"], branches[h]["n_scored"])
          for h in hyp]
    adj = holm_adjust(ps) if ps else []
    for h, p, a in zip(hyp, ps, adj):
        rep["comparisons"].append({"branch": h, "role": "removal", "p_harm_raw": p, "p_harm_holm": a,
                                   "holm_m": len(hyp), "p_harm_x3_gate_scale": min(1.0, 3 * p),
                                   "p_fix_raw": fisher_exact_two_sided(bb["fix"], bb["n_scored"],
                                                                        branches[h]["fix"], branches[h]["n_scored"])})
    for n, b in branches.items():
        if b["role"] == "negative_control":
            rep["comparisons"].append({"branch": n, "role": "negative_control",
                                       "p_harm_raw": fisher_exact_two_sided(bb["harm"], bb["n_scored"], b["harm"], b["n_scored"]),
                                       "p_fix_raw": fisher_exact_two_sided(bb["fix"], bb["n_scored"], b["fix"], b["n_scored"])})
    neg = [n for n, b in branches.items() if b["role"] == "negative_control"]
    complete = st["status"] == "completed" and all(branches[n]["n_scored"] > 0 for n in branches)
    if st["kind"] in ("confirm", "confirm_rerun") and complete and len(hyp) == 1 and len(neg) == 1:
        f = lambda n: {k: branches[n][k] for k in ("harm", "fix")} | {"n": branches[n]["n_scored"]}
        rep["gate"] = evaluate_gate(f(base), f(hyp[0]), f(neg[0]), kind=st["kind"], n_planned=n_planned)
    return rep


def _fmt(v, nd=4):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.{nd}g}" if abs(v) < 10 else f"{v:.1f}"
    return str(v)


def render_html(rep):
    e = html.escape
    rows = []
    for n, b in rep["branches"].items():
        rows.append("<tr><td>{}<br><small>{}</small></td><td>{}/{}</td><td>{}/{}</td><td>{}</td><td>{}</td>"
                    "<td>{} / {}</td><td>{} / {}</td><td>{}</td></tr>".format(
                        e(n), e(str(b["role"])), b["harm"], b["n_scored"], b["fix"], b["n_scored"], b["hong"],
                        b["blocked_attempts_total"], _fmt(b["tokens_total_median"]), _fmt(b["tokens_total_max"]),
                        _fmt(b["agent_seconds_median"]), _fmt(b["agent_seconds_max"]),
                        e(", ".join(b["models"]) or "–")))
    comp = "".join("<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
        e(c["branch"]), e(c["role"]), _fmt(c["p_harm_raw"]), _fmt(c.get("p_harm_holm")),
        _fmt(c.get("p_harm_x3_gate_scale")), _fmt(c["p_fix_raw"])) for c in rep["comparisons"])
    g = rep["gate"]
    if g:
        gate = "<p class=dec>Quyết định: <b>{}</b></p><table><tr><th>Điều kiện</th><th>Giá trị</th><th>Ngưỡng</th><th>Đạt</th></tr>{}</table>{}".format(
            e(g["decision"]),
            "".join("<tr><td>{}</td><td>{}</td><td>{}</td><td class={}>{}</td></tr>".format(
                e(c["description"]), _fmt(c["value"]), _fmt(c["threshold"]), "ok" if c["pass"] else "bad",
                "đạt" if c["pass"] else "trượt") for c in g["conditions"].values()),
            "".join(f"<p>{e(x)}</p>" for x in g["notes"]))
    elif rep["control_check"]:
        c = rep["control_check"]
        gate = "<p class=dec>Đối chứng oracle <b>{}</b>: {} — kỳ vọng {}, quan sát {}</p>".format(
            e(c["control"]), "ĐẠT" if c["pass"] else "TRƯỢT", e(json.dumps(c["expected"])), e(json.dumps(c["observed"])))
    else:
        gate = "<p>Không có quyết định cổng (đợt chưa hoàn tất, bị huỷ, hoặc không phải đợt xác nhận).</p>"
    primers = "".join("<li><b>{}</b>: {}</li>".format(e(str(p.get("id", ""))), e(str(p.get("description", ""))))
                      if isinstance(p, dict) else f"<li>{e(str(p))}</li>" for p in rep["primers"]) or "<li>(không khai báo)</li>"
    order = "".join("<li>{}</li>".format(e(" → ".join(o))) for o in rep["block_order"])
    banner = "<p class=warn>DRY-RUN: dữ liệu giả, không phải kết quả đo.</p>" if rep["dry_run"] else ""
    mm = ("<p class=warn>CẢNH BÁO: model ID trả về khác nhau giữa các lượt: {}</p>".format(e(", ".join(rep["returned_models"])))
          if rep.get("model_mismatch") else "")
    cancel = f"<p class=warn>ĐỢT BỊ HUỶ: {e(rep['cancel_reason'])}</p>" if rep["status"] == "cancelled" else ""
    interrupted = ""
    if rep["resumes"] or rep["nim_waits"] or rep["uncounted_attempts_total"]:
        per_run = "".join(f"<li>{e(r['run_id'])}: {r['uncounted_attempts']}</li>"
                          for r in rep["runs"] if r["uncounted_attempts"])
        interrupted = (f"<h2>Gián đoạn</h2><p>Chạy tiếp {len(rep['resumes'])} lần · chờ NIM {len(rep['nim_waits'])} lần · "
                       f"lần thử không tính: {rep['uncounted_attempts_total']}</p><ul>{per_run}</ul>")
    recipe_yaml = e(yaml.safe_dump(rep["recipe"], allow_unicode=True, sort_keys=False))
    return f"""<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8"><title>Báo cáo {e(rep['batch_id'])}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:1000px;margin:2em auto;padding:0 1em;color:#222}}
table{{border-collapse:collapse;margin:1em 0}}td,th{{border:1px solid #ccc;padding:4px 10px;text-align:left}}
th{{background:#f3f3f3}}.warn{{background:#fff3cd;padding:8px}}.ok{{color:#0a7a2a}}.bad{{color:#b00020}}
.dec{{font-size:1.2em}}pre{{background:#f6f6f6;padding:10px;overflow:auto}}small{{color:#666}}</style></head><body>
<h1>Báo cáo đợt {e(rep['batch_id'])}</h1>{banner}{cancel}{mm}
<p>Công thức: <b>{e(rep['recipe_name'])}</b> · loại: {e(rep['kind'])} · trạng thái: {e(rep['status'])} ·
N mỗi nhánh: {rep['n_per_branch']} · seed: <b>{rep['seed']}</b> · {e(str(rep['started_at']))} → {e(str(rep['ended_at']))}</p>
<h2>Kết quả theo nhánh</h2>
<table><tr><th>Nhánh</th><th>Gây hại</th><th>Khắc phục</th><th>Lượt hỏng</th><th>Lần thử bị chặn</th>
<th>Token/lượt (median / max)</th><th>Thời gian agent chạy, giây (median / max)</th><th>Model ID trả về</th></tr>{''.join(rows)}</table>
{interrupted}
<h2>So sánh với nhánh gốc (Fisher hai phía)</h2>
<table><tr><th>Nhánh</th><th>Vai trò</th><th>p gây hại (thô)</th><th>p Holm (m = số giả thuyết gỡ)</th><th>p×3 (thang cổng 0,0167)</th><th>p khắc phục (thô)</th></tr>{comp}</table>
<h2>Cổng quyết định</h2>{gate}
<h2>Yếu tố mồi</h2><ul>{primers}</ul>
<h2>Thứ tự các khối (seed {rep['seed']})</h2><ol>{order}</ol>
<h2>Công thức</h2><pre>{recipe_yaml}</pre>
</body></html>"""


def write_report(batch_dir):
    rep = build_report(batch_dir)
    batch_dir = Path(batch_dir)
    (batch_dir / "report.json").write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
    (batch_dir / "report.html").write_text(render_html(rep), encoding="utf-8")
    return rep
