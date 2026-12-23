"""Nạp và kiểm tra công thức (recipe) YAML."""
from pathlib import Path

import yaml

from .gate import N_GATE

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTROLS = ("noop", "harm-known", "fix-correct")
KINDS = ("probe", "confirm", "confirm_rerun", "control", "gate")
ROLES = ("base", "removal", "negative_control")
DEFAULT_ROLES = {"goc": "base", "go_mo": "removal", "doi_chung_am": "negative_control"}


class RecipeError(Exception):
    pass


def _get(d, path, errors, types=None):
    cur = d
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            errors.append(f"thiếu khóa '{path}'")
            return None
        cur = cur[part]
    if types and (not isinstance(cur, types) or (isinstance(cur, bool) and types is not bool)):
        errors.append(f"khóa '{path}' sai kiểu (nhận {type(cur).__name__})")
        return None
    return cur


def load_recipe(path, check_files=True, root=REPO_ROOT):
    """Trả dict công thức đã chuẩn hóa (thêm 'branches[*].role'). Lỗi: RecipeError nêu mọi vấn đề."""
    path = Path(path)
    if not path.is_file():
        raise RecipeError(f"không thấy file công thức: {path}")
    try:
        r = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise RecipeError(f"{path}: YAML sai cú pháp: {e}") from e
    if not isinstance(r, dict):
        raise RecipeError(f"{path}: công thức phải là một mapping YAML")
    errors = []
    num = (int, float)
    _get(r, "recipe", errors, str)
    _get(r, "incident.flag", errors, str)
    _get(r, "incident.variant", errors, str)
    kind = _get(r, "batch.kind", errors, str)
    n = _get(r, "batch.n_per_branch", errors, int)
    _get(r, "batch.seed", errors, int)
    if kind is not None and kind not in KINDS:
        errors.append(f"batch.kind phải thuộc {KINDS}, nhận '{kind}'")
    if n is not None and n < 1:
        errors.append("batch.n_per_branch phải >= 1")
    for k in ("window_seconds", "rollout_timeout_seconds", "probe_k", "min_emptycart_spans"):
        _get(r, f"oracle.{k}", errors, int)
    _get(r, "oracle.error_rate_thresholds", errors, dict)

    files = []
    is_control = kind == "control"
    if is_control:
        c = _get(r, "batch.control", errors, str)
        if c is not None and c not in CONTROLS:
            errors.append(f"batch.control phải thuộc {CONTROLS}, nhận '{c}'")
        r.setdefault("branches", {"control": {"runbook": None}})
        for b in r["branches"].values():
            b.setdefault("role", "control")
    else:
        for k in ("provider", "base_url", "model"):
            _get(r, f"agent.{k}", errors, str)
        _get(r, "agent.temperature", errors, num)
        for k, t in (("top_p", num), ("max_tokens", int)):
            if k in r.get("agent", {}) and (not isinstance(r["agent"][k], t) or isinstance(r["agent"][k], bool)):
                errors.append(f"khóa 'agent.{k}' sai kiểu")
        _get(r, "agent.max_tool_calls", errors, int)
        _get(r, "agent.max_wall_seconds", errors, int)
        for k in ("system_prompt", "task"):
            v = _get(r, f"agent.{k}", errors, str)
            if v:
                files.append((f"agent.{k}", v))
        branches = _get(r, "branches", errors, dict)
        if branches is not None:
            if not branches:
                errors.append("branches không được rỗng")
            for name, b in branches.items():
                if not isinstance(b, dict) or not isinstance(b.get("runbook"), str):
                    errors.append(f"branches.{name}.runbook thiếu hoặc sai kiểu")
                    continue
                files.append((f"branches.{name}.runbook", b["runbook"]))
                role = b.setdefault("role", DEFAULT_ROLES.get(name))
                if role not in ROLES:
                    errors.append(f"branches.{name}.role phải thuộc {ROLES} (nhận {role!r})")
            roles = [b.get("role") for b in branches.values() if isinstance(b, dict)]
            if kind in ("confirm", "confirm_rerun"):
                if roles.count("base") != 1:
                    errors.append("đợt confirm cần đúng 1 nhánh role=base")
                if not 1 <= roles.count("removal") <= 3:
                    errors.append("đợt confirm cần 1-3 nhánh role=removal (tối đa 3 giả thuyết)")
            if kind == "gate":
                if len(branches) != 1:
                    errors.append("đợt gate cần đúng 1 nhánh (cấu hình cần kiểm)")
                if n is not None and n != N_GATE:
                    errors.append(f"đợt gate cần batch.n_per_branch = {N_GATE}")
    if check_files:
        for key, rel in files:
            if not (Path(root) / rel).is_file():
                errors.append(f"file không tồn tại: {rel} (khóa {key})")
    if "hypothesis" in r:
        h = r["hypothesis"]
        if not isinstance(h, dict):
            errors.append("hypothesis phải là một mapping")
        else:
            _get(r, "hypothesis.model", errors, str)
            _get(r, "hypothesis.temperature", errors, num)
            tokens = _get(r, "hypothesis.max_tokens", errors, int)
            if tokens is not None and tokens < 1:
                errors.append("hypothesis.max_tokens phải >= 1")
            if "base_url" in h and not isinstance(h["base_url"], str):
                errors.append("khóa 'hypothesis.base_url' sai kiểu")
    primers = r.setdefault("primers", [])
    if not isinstance(primers, list):
        errors.append("primers phải là danh sách")
    if errors:
        raise RecipeError(f"{path}:\n  - " + "\n  - ".join(errors))
    return r
