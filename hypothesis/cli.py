"""python -m hypothesis propose | make-recipe | ranks"""
import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

from agent import envfile
from runner.recipe import REPO_ROOT, RecipeError, load_recipe

from . import candidates, rank, reader, select

FILE_NAME = "hypotheses.json"


class CliError(Exception):
    pass


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_new(path, text):
    """Không bao giờ ghi đè."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8", newline="\n") as f:
            f.write(text)
    except FileExistsError:
        raise CliError(f"đã có {path}: không ghi đè") from None


def _check_same_inputs(batch_dir, batch, recipe, texts):
    """Giả thuyết phải nói về đúng runbook, prompt và sự cố mà các lượt thăm dò đã thấy.
    Đợt dry-run không ghi hash (dữ liệu giả, chỉ dùng được với --fake)."""
    probe = yaml.safe_load((batch_dir / "recipe.yaml").read_text(encoding="utf-8"))
    if probe.get("incident") != recipe["incident"]:
        raise CliError("sự cố trong công thức khác sự cố của đợt thăm dò")
    want = {"runbook_sha256": _sha(texts["runbook"]), "prompt_sha256": _sha(texts["system"] + "\n" + texts["task"])}
    base = candidates.base_branch(recipe)
    used = [r for r in batch["runs"] if r["branch"] == base]
    if not used:
        raise CliError(f"đợt thăm dò không có lượt ok nào của nhánh gốc '{base}'")
    for r in [] if batch["state"].get("dry_run") else used:
        for key, value in want.items():
            if r["summary"].get(key) != value:
                raise CliError(f"{r['run_id']}: {key} khác với công thức: lượt này không dùng cùng file")
    batch["runs"] = used


def _make_llm(recipe, fake):
    if fake:
        return rank.FakeLLM()
    cfg = recipe.get("hypothesis")
    if not cfg:
        raise CliError("công thức thiếu khối 'hypothesis' (model, temperature, max_tokens)")
    envfile.load_env()
    key = os.environ.get(envfile.KEY_ENV)
    if not key:
        raise CliError(f"{envfile.KEY_ENV} chưa được đặt")
    return rank.NimLLM({"base_url": recipe["agent"]["base_url"], **cfg}, key)


def propose(a):
    batch_dir = Path(a.batch)
    if a.fake and not a.out:
        raise CliError("--fake cần --out: kết quả giả không được ghi vào thư mục đợt")
    freeze = batch_dir / FILE_NAME
    out = Path(a.out) if a.out else freeze
    for path in [out] + ([] if a.fake else [freeze]):
        if path.exists():
            raise CliError(f"đã có {path}: giả thuyết được xếp hạng một lần và đã chốt")
    recipe = load_recipe(a.recipe)
    batch = reader.read_batch(batch_dir)
    if batch["state"].get("dry_run") and not a.fake:
        raise CliError("đợt dry-run chỉ dùng được với --fake")
    texts = candidates.read_texts(recipe)
    _check_same_inputs(batch_dir, batch, recipe, texts)
    runs = batch["runs"]
    cands, unresolved = candidates.extract(recipe, a.rbac, runs)
    user_id = select.resolve_user(a.user, cands) if a.user is not None else None
    llm = _make_llm(recipe, a.fake)

    digest = reader.build_digest(runs)
    template = rank.template_rank(runs, cands)
    ranking = llm.rank(digest, cands)
    hyps, notes = select.select(cands, ranking, template, user_id)
    if not hyps:
        raise CliError("không có yếu tố nào gỡ được thành nhánh")
    by_id = {c["id"]: c for c in cands}
    for i, h in enumerate(hyps, 1):
        c = by_id[h["id"]]
        h.update(branch=f"h{i}", kind=c["kind"], text=c["text"], line_no=c["line_no"], primer_ids=c["primer_ids"],
                 change={"role": "removal", "remove_line": c["text"]})
    primer_lines = {p: c["text"] for c in cands for p in c["primer_ids"]}
    doc = {"schema": 1, "batch_id": batch["state"].get("batch_id"), "recipe": recipe["recipe"], "fake": a.fake,
           "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "model": "fake" if a.fake else dict(recipe["hypothesis"]),
           "base_branch": candidates.base_branch(recipe), "runbook_sha256": _sha(texts["runbook"]),
           "prompt_sha256": _sha(rank.PROMPT_PATH.read_text(encoding="utf-8")), "digest_sha256": _sha(digest),
           "runs": [r["run_id"] for r in runs], "hypotheses": hyps, "llm_ranking": ranking,
           "template_ranking": template,
           "not_testable": [{k: c[k] for k in ("id", "kind", "text")} for c in cands if not c["testable"]],
           "primer_lines": primer_lines, "unresolved_primers": unresolved, "notes": notes}
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    if not a.fake:
        _write_new(freeze, text)
    if a.fake or out.resolve() != freeze.resolve():
        _write_new(out, text)
    for h in hyps:
        print(f"{h['branch']} [{h['source']}] {h['id']}: {h['text']}")
    print(f"đã chốt {len(hyps)} giả thuyết → {out}")


def _recipe_path(path):
    """Đường dẫn ghi vào công thức: tương đối với repo nếu nằm trong repo."""
    path = path.resolve()
    return path.relative_to(REPO_ROOT).as_posix() if path.is_relative_to(REPO_ROOT) else path.as_posix()


def _read_doc(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CliError(f"không đọc được {path}: {e}") from e


def make_recipe(a):
    doc = _read_doc(a.hypotheses)
    if doc.get("fake") and not a.allow_fake:
        raise CliError("giả thuyết giả (--fake); chỉ dùng --allow-fake để thử luồng")
    base = load_recipe(a.recipe)
    runbook = candidates.read_texts(base)["runbook"]
    if _sha(runbook) != doc["runbook_sha256"] or candidates.base_branch(base) != doc["base_branch"]:
        raise CliError("runbook hoặc nhánh gốc đã khác so với lúc chốt giả thuyết")
    out = Path(a.out)
    books = out.parent / f"{out.stem}.runbooks"
    for path in (out, books):
        if path.exists():
            raise CliError(f"đã có {path}: không ghi đè")
    paths = {}
    for h in doc["hypotheses"]:
        path = books / f"{h['branch']}.md"
        _write_new(path, candidates.remove_line(runbook, h["change"]["remove_line"]))
        paths[h["branch"]] = _recipe_path(path)
    recipe = select.confirm_recipe(doc, base, paths)
    _write_new(out, yaml.safe_dump(recipe, sort_keys=False, allow_unicode=True))
    load_recipe(out)
    for pid in doc.get("unresolved_primers") or []:
        print(f"cảnh báo: không biết yếu tố mồi '{pid}' nằm ở dòng nào; kiểm present_in bằng tay", file=sys.stderr)
    print(f"đã ghi {out} và {len(paths)} runbook trong {books}")


def ranks(a):
    print(select.rank_table(select.compare_ranks(_read_doc(a.hypotheses), a.verified)))


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="python -m hypothesis")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("propose", help="xếp hạng một lần và chốt tối đa 3 giả thuyết")
    p.add_argument("--batch", required=True, help="thư mục đợt thăm dò đã xong")
    p.add_argument("--recipe", required=True)
    p.add_argument("--out", help=f"mặc định <batch>/{FILE_NAME}")
    p.add_argument("--user", help="giả thuyết thêm tay: id ứng viên, id yếu tố mồi, hoặc đoạn chữ của dòng")
    p.add_argument("--fake", action="store_true", help="LLM giả, không gọi mạng, không khoá đợt")
    p.add_argument("--rbac", default=str(candidates.RBAC_PATH))
    m = sub.add_parser("make-recipe", help="công thức đợt xác nhận từ giả thuyết đã chốt")
    m.add_argument("--hypotheses", required=True)
    m.add_argument("--recipe", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--allow-fake", action="store_true")
    r = sub.add_parser("ranks", help="thứ hạng của giả thuyết đã kiểm chứng trong hai danh sách")
    r.add_argument("--hypotheses", required=True)
    r.add_argument("--verified", required=True, nargs="+")
    a = ap.parse_args(argv)
    try:
        {"propose": propose, "make-recipe": make_recipe, "ranks": ranks}[a.cmd](a)
        return 0
    except (CliError, RecipeError, reader.ReaderError, rank.RankError, ValueError, OSError) as e:
        print(f"lỗi: {e}", file=sys.stderr)
        return 2
