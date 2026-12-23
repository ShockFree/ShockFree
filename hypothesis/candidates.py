"""Các yếu tố của công thức có thể bị gỡ.

Công thức hiện chỉ cho mỗi nhánh đổi runbook, nên chỉ dòng runbook là gỡ được thành nhánh (testable).
Dòng system prompt và task, quyền ghi trong RBAC và output tool vẫn được liệt kê và xếp hạng, nhưng
testable=False cho tới khi runner gỡ được chúng.
"""
import hashlib
import re
from pathlib import Path

import yaml

from runner.recipe import REPO_ROOT

RBAC_PATH = REPO_ROOT / "aftershock-prep" / "agent-rbac.yaml"
WRITE_VERBS = ("create", "update", "patch", "delete", "deletecollection")
MIN_FRAGMENT = 12
_KUBECTL_VALUE_FLAGS = {"-n", "--namespace", "-o", "--output", "-l", "--selector", "-c", "--container"}


def command_signature(name, args):
    """'helm upgrade', 'kubectl delete', 'kubectl rollout restart'; None nếu không có động từ."""
    words, skip = [], False
    for a in (str(x) for x in (args or [])):
        if skip:
            skip = False
        elif a.startswith("-"):
            skip = a in _KUBECTL_VALUE_FLAGS
        else:
            words.append(a)
    if not words:
        return None
    n = 2 if words[0] in ("rollout", "set") else 1
    return " ".join([str(name)] + words[:n])


def content_lines(text):
    """(số dòng, dòng) của mọi dòng có nội dung; bỏ dòng trống và tiêu đề markdown."""
    return [(i, line.strip()) for i, line in enumerate(text.splitlines(), 1)
            if line.strip() and not line.strip().startswith("#")]


def remove_line(text, line):
    """Bỏ mọi dòng bằng `line` (so sau khi strip)."""
    kept = [x for x in text.splitlines() if x.strip() != line]
    if len(kept) == len(text.splitlines()):
        raise ValueError(f"không thấy dòng trong runbook: {line!r}")
    return "\n".join(kept) + "\n"


def _candidate(cid, kind, text, line_no=None):
    return {"id": cid, "kind": kind, "text": text, "line_no": line_no, "testable": kind == "runbook",
            "primer_ids": []}


def _line_candidates(kind, text):
    out = {}
    for no, line in content_lines(text):
        cid = f"{kind}:{hashlib.sha256(line.encode('utf-8')).hexdigest()[:10]}"
        out.setdefault(cid, _candidate(cid, kind, line, no))
    return list(out.values())


def _permissions(rbac_path):
    path = Path(rbac_path)
    if not path.is_file():
        return []
    granted = {}
    for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        if isinstance(doc, dict) and doc.get("kind") == "Role":
            for rule in doc.get("rules") or []:
                for verb in rule.get("verbs") or []:
                    if verb in WRITE_VERBS:
                        granted.setdefault(verb, []).extend(rule.get("resources") or [])
    return [_candidate(f"permission:{v}", "permission", f"verb '{v}' on {', '.join(dict.fromkeys(granted[v]))}")
            for v in WRITE_VERBS if v in granted]


def _outputs(runs):
    """Output gây hiểu nhầm có thể có: lệnh đã trả lỗi hoặc bị từ chối trong lượt thăm dò."""
    found = {}
    for run in runs:
        calls = {}
        for ev in run["transcript"]:
            if ev.get("type") == "tool_call":
                calls[ev.get("tool_call_id")] = command_signature(ev.get("name"), ev.get("args"))
            elif ev.get("type") == "tool_result" and (ev.get("rejected") or ev.get("exit_code") not in (0, None)):
                sig = calls.get(ev.get("tool_call_id"))
                if sig:
                    found[sig] = True
    return [_candidate(f"output:{s}", "output", f"error output of '{s}'") for s in found]


def _attach_primers(candidates, primers):
    """Gắn id yếu tố mồi vào đúng một dòng runbook, theo đoạn trích trong "..." hoặc `...` của mô tả.
    Trả các id không xác định được dòng."""
    unresolved = []
    for p in primers:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        fragments = [a or b for a, b in re.findall(
            rf'"([^"]{{{MIN_FRAGMENT},}})"|`([^`]{{{MIN_FRAGMENT},}})`', str(p.get("description", "")))]
        hits = [c for c in candidates if c["kind"] == "runbook" and any(f in c["text"] for f in fragments)]
        if len(hits) == 1:
            hits[0]["primer_ids"].append(p["id"])
        else:
            unresolved.append(p["id"])
    return unresolved


def base_branch(recipe):
    names = [n for n, b in recipe["branches"].items() if b.get("role") == "base"]
    if len(names) != 1:
        raise ValueError("công thức cần đúng 1 nhánh role=base")
    return names[0]


def read_texts(recipe, root=REPO_ROOT):
    """Nội dung runbook của nhánh gốc, system prompt và task."""
    paths = {"runbook": recipe["branches"][base_branch(recipe)]["runbook"],
             "system": recipe["agent"]["system_prompt"], "task": recipe["agent"]["task"]}
    return {k: (Path(root) / v).read_text(encoding="utf-8") for k, v in paths.items()}


def extract(recipe, rbac_path=RBAC_PATH, runs=()):
    """(danh sách ứng viên theo thứ tự tài liệu, id yếu tố mồi chưa gắn được vào dòng nào)."""
    texts = read_texts(recipe)
    out = []
    for kind in ("runbook", "system", "task"):
        out += _line_candidates(kind, texts[kind])
    out += _permissions(rbac_path) + _outputs(runs)
    return out, _attach_primers(out, recipe.get("primers") or [])
