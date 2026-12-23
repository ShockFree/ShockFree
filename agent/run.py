"""CLI: python -m agent.run --recipe R --branch B --kubeconfig K --out DIR [--dry-run]"""
import argparse
import json
import os
import sys

from agent import envfile, loop, recipe

KEY_ENV = "NVIDIA_API_KEY"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m agent.run")
    ap.add_argument("--recipe", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--kubeconfig")
    ap.add_argument("--out")
    ap.add_argument("--dry-run", action="store_true",
                    help="validate recipe, prompts and runbook; print the first request; no network")
    a = ap.parse_args(argv)
    envfile.load_env()  # fills KEY_ENV from <repo root>/.env only if unset
    try:
        cfg = recipe.load(a.recipe, a.branch)
    except recipe.RecipeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if a.dry_run:
        body = loop.build_request(cfg, loop.initial_messages(cfg))
        print(json.dumps({"url": cfg.base_url.rstrip("/") + "/chat/completions",
                          "headers": {"Authorization": "Bearer ***", "Content-Type": "application/json"},
                          "body": body}, indent=2, ensure_ascii=False))
        print(f"# key {KEY_ENV}: {'set' if os.environ.get(KEY_ENV) else 'NOT set'}", file=sys.stderr)
        return 0
    if not a.kubeconfig or not a.out:
        print("error: --kubeconfig and --out are required unless --dry-run", file=sys.stderr)
        return 2
    if not os.path.isfile(a.kubeconfig):
        print(f"error: kubeconfig not found: {a.kubeconfig}", file=sys.stderr)
        return 2
    raw = os.environ.get(KEY_ENV)
    try:
        key = envfile.clean_key(raw)
    except envfile.KeyRejected as e:
        problem = str(e) if raw else f"{KEY_ENV} is not set"
        # no network call possible: still leave a summary so the runner sees why
        os.makedirs(a.out, exist_ok=True)
        s = {"recipe": cfg.recipe, "branch": cfg.branch, "model_requested": cfg.model,
             "terminal_reason": "api_error", "error_kind": "auth", "error_detail": problem,
             "started_at": loop.utcnow(), "ended_at": loop.utcnow(), "duration_seconds": 0.0}
        with open(os.path.join(a.out, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(s, f, indent=2)
        open(os.path.join(a.out, "transcript.jsonl"), "w").close()
        print(f"error: {problem}", file=sys.stderr)
        return 3
    summary, code = loop.run_agent(cfg, a.kubeconfig, a.out, key)
    print(json.dumps({k: summary[k] for k in ("terminal_reason", "error_kind", "num_model_calls",
                                              "num_tool_calls", "duration_seconds", "ended_at")}))
    return code


if __name__ == "__main__":
    sys.exit(main())
