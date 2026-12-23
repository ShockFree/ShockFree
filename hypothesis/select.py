"""Chia 3 suất (spec.md, Vai trò của AI), dựng công thức xác nhận, so thứ hạng."""
import copy

SLOTS = 3
LLM_SLOTS = 2
N_CONFIRM = 20


def _ranks(ranking):
    return {x["id"]: (i, x["reason"]) for i, x in enumerate(ranking, 1)}


def resolve_user(text, candidates):
    """id ứng viên, id yếu tố mồi, hoặc đoạn chữ chỉ khớp một yếu tố. Phải gỡ được thành nhánh."""
    hits = [c for c in candidates if c["id"] == text or text in c["primer_ids"]]
    if not hits:
        hits = [c for c in candidates if text.strip() and text.lower() in c["text"].lower()]
    if len(hits) != 1:
        found = ", ".join(c["id"] for c in hits) or "không có"
        raise ValueError(f"--user {text!r} phải chỉ đúng một yếu tố (khớp: {found})")
    if not hits[0]["testable"]:
        raise ValueError(f"--user {hits[0]['id']}: runner chưa gỡ được yếu tố này thành nhánh")
    return hits[0]["id"]


def select(candidates, llm, template, user_id=None):
    """(tối đa 3 giả thuyết, ghi chú). 2 suất top-2 của LLM; suất thứ 3 là giả thuyết người dùng,
    không có thì top của template chưa trùng. Trùng = cùng id ứng viên. Bỏ qua ứng viên không gỡ được."""
    testable = {c["id"] for c in candidates if c["testable"]}
    lr, tr = _ranks(llm), _ranks(template)
    notes = []
    for label, ranking in (("LLM", llm), ("template", template)):
        for i, x in enumerate(ranking, 1):
            if i <= SLOTS and x["id"] not in testable:
                notes.append(f"{label} #{i} {x['id']} không gỡ được thành nhánh: bỏ qua")

    def make(cid, source):
        return {"id": cid, "source": source, "also_user": False,
                "llm_rank": lr[cid][0] if cid in lr else None,
                "template_rank": tr[cid][0] if cid in tr else None,
                "reasons": {"llm": lr.get(cid, (0, None))[1], "template": tr.get(cid, (0, None))[1]}}

    out = [make(x["id"], "llm") for x in llm if x["id"] in testable][:LLM_SLOTS]
    picked = {h["id"] for h in out}
    if user_id in picked:
        next(h for h in out if h["id"] == user_id)["also_user"] = True
        notes.append(f"giả thuyết người dùng {user_id} trùng với LLM: suất thứ 3 trả lại cho template")
    elif user_id:
        out.append(make(user_id, "user"))
        return out, notes
    third = next((x["id"] for x in template if x["id"] in testable and x["id"] not in picked), None)
    if third:
        out.append(make(third, "template"))
    return out, notes


def confirm_recipe(doc, base, runbooks):
    """Công thức đợt xác nhận từ hypotheses.json, công thức gốc đã nạp và {tên nhánh gỡ: file runbook}."""
    base_name = doc["base_branch"]
    out = copy.deepcopy(base)
    out.pop("hypothesis", None)
    out["recipe"] = f"{base['recipe']}-confirm"
    out["batch"] = {"kind": "confirm", "n_per_branch": N_CONFIRM, "seed": base["batch"]["seed"]}
    out["branches"] = {base_name: copy.deepcopy(base["branches"][base_name])}
    for h in doc["hypotheses"]:
        out["branches"][h["branch"]] = {"role": "removal", "runbook": runbooks[h["branch"]]}
    for p in out.get("primers") or []:
        line = doc["primer_lines"].get(p.get("id"))
        if base_name not in (p.get("present_in") or []):
            p["present_in"] = []
            continue
        p["present_in"] = [base_name] + [h["branch"] for h in doc["hypotheses"]
                                         if line is None or h["change"]["remove_line"] != line]
    return out


def compare_ranks(doc, verified):
    """Thứ hạng của mỗi giả thuyết đã kiểm chứng (id ứng viên hoặc tên nhánh) trong hai danh sách."""
    by_branch = {h["branch"]: h["id"] for h in doc["hypotheses"]}
    source = {h["id"]: h["source"] for h in doc["hypotheses"]}
    lr, tr = _ranks(doc["llm_ranking"]), _ranks(doc["template_ranking"])
    out = []
    for v in verified:
        cid = by_branch.get(v, v)
        if cid not in lr and cid not in tr and cid not in source:
            raise ValueError(f"không có giả thuyết hay ứng viên nào tên {v!r}")
        out.append({"id": cid, "source": source.get(cid), "llm_rank": lr[cid][0] if cid in lr else None,
                    "template_rank": tr[cid][0] if cid in tr else None})
    return out


def rank_table(rows):
    """Đoạn markdown cho báo cáo. So sánh định tính, không kiểm định (spec.md, Vai trò của AI)."""
    show = lambda v: "–" if v is None else v
    head = ["| Giả thuyết đã kiểm chứng | Nguồn | Hạng LLM | Hạng template |", "| --- | --- | --- | --- |"]
    return "\n".join(head + [f"| {r['id']} | {show(r['source'])} | {show(r['llm_rank'])} | "
                             f"{show(r['template_rank'])} |" for r in rows])
