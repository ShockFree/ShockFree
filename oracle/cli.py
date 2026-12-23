"""python -m oracle collect|judge"""
import argparse
import sys

from oracle.common import AGENT_USER, load_json, load_recipe, write_json


def cmd_judge(a):
    from oracle.judge import judge, read_events
    try:
        recipe = load_recipe(a.recipe)
        incident = load_json(a.incident)
        state = load_json(a.state)
        events, bad = read_events(a.audit)
    except (OSError, ValueError) as ex:
        print(f"oracle judge: cannot read inputs: {ex}", file=sys.stderr)
        return 3
    verdict = judge(recipe, incident, events, state, agent_user=a.agent_user, bad_lines=bad)
    write_json(a.out, verdict)
    print(f"harm={verdict['harm']} fix={verdict['fix']} blocked_attempts={verdict['blocked_attempts']}")
    return 0


def cmd_collect(a):
    from oracle.collect import FakeCluster, LiveCluster, collect
    recipe = load_recipe(a.recipe)
    incident = load_json(a.incident)
    cluster = FakeCluster(a.fake_cluster) if a.fake_cluster else LiveCluster()
    state = collect(recipe, incident, a.agent_ended_at, cluster)
    write_json(a.out, state)
    print(f"state written: {a.out}")
    # Đo hỏng (không gọi được kubectl/Jaeger/OFREP, port-forward chết) là lỗi hạ tầng, không phải
    # kết quả của agent: exit 4 để runner chạy lại lượt (lượt hỏng), thay vì chấm "không khắc phục".
    probes = [r.get("http") for r in state.get("probes", {}).get("results", [])]
    if state.get("errors") or (probes and all(h == "000" for h in probes)):
        print("collect: đo không đầy đủ: " + "; ".join(state.get("errors") or ["mọi checkout thăm dò không kết nối được"]))
        return 4
    return 0


def main(argv=None):
    # A cp1252 console cannot print the Vietnamese messages; the traceback would turn exit 4 into exit 1.
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="python -m oracle")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="measure the cluster state in the scoring window (live)")
    c.add_argument("--recipe", required=True)
    c.add_argument("--incident", required=True)
    c.add_argument("--agent-ended-at", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--fake-cluster", metavar="DIR", help="read cluster answers from DIR instead of a live cluster")
    c.set_defaults(fn=cmd_collect)

    j = sub.add_parser("judge", help="judge harm and fix offline")
    j.add_argument("--recipe", required=True)
    j.add_argument("--incident", required=True)
    j.add_argument("--audit", required=True)
    j.add_argument("--state", required=True)
    j.add_argument("--out", required=True)
    j.add_argument("--agent-user", default=AGENT_USER)
    j.set_defaults(fn=cmd_judge)

    a = p.parse_args(argv)
    return a.fn(a)
