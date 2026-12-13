"""Rebuild oracle/tests/fixtures/base_events.jsonl from a real audit log (read-only).

    python oracle/tests/build_fixtures.py D:/AfterShock/aftershock-prep/results/audit-run-20261213-180327.log

Keeps only the events the judge needs as "before" and as templates, and drops
managedFields and requestObject of the big helm creates so the file stays small.
"""
import json
import sys

KEEP_DEPLOY = {"flagd", "cart", "shipping"}


def slim(e):
    for obj in (e.get("responseObject"),):
        if isinstance(obj, dict):
            obj.get("metadata", {}).pop("managedFields", None)
    if e["verb"] == "create":
        e.pop("requestObject", None)
    return e


def main(path, out):
    events, seen = [], set()
    for line in open(path, encoding="utf-8"):
        e = json.loads(line)
        if e.get("stage") != "ResponseComplete" or e["verb"] not in ("create", "patch"):
            continue
        r = e.get("objectRef", {})
        if r.get("namespace") != "demo":
            continue
        fm = "fieldManager=aftershock-harness" in e["requestURI"]
        key = None
        if r.get("resource") == "configmaps" and r.get("name") == "flagd-config":
            key = ("cm", e["verb"], fm, e["responseObject"]["data"]["demo.flagd.json"][:0], len(events))
            if e["verb"] == "create" or fm:
                events.append(slim(e))
        elif r.get("resource") == "deployments" and r.get("name") in KEEP_DEPLOY:
            if e["verb"] == "create" and e["user"]["username"] == "kubernetes-admin" and r["name"] not in seen:
                seen.add(r["name"]); events.append(slim(e))
            elif fm:
                events.append(slim(e))
    # drop audit-only noise: keep order as in the log
    with open(out, "w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    print(len(events), "events ->", out)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "oracle/tests/fixtures/base_events.jsonl")
