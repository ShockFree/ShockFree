import json
import sys

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


def flags_of(cm, key):
    return json.loads(cm["data"][key])


def main():
    cmd, args = sys.argv[1], sys.argv[2:]
    data = sys.stdin.read()
    if cmd == "get-variant":
        key, flag = args
        print(flags_of(json.loads(data), key)["flags"][flag]["defaultVariant"])
    elif cmd == "variant-value":
        key, flag, variant = args
        variants = flags_of(json.loads(data), key)["flags"][flag]["variants"]
        if variant not in variants:
            sys.exit(f"variant '{variant}' không có trong {flag}; các variant: {list(variants)}")
        print(json.dumps(variants[variant]))
    elif cmd == "set-variant":
        key, flag, variant = args
        cm = json.loads(data)
        doc = flags_of(cm, key)
        f = doc["flags"][flag]
        if variant not in f["variants"]:
            sys.exit(f"variant '{variant}' không có trong {flag}; các variant: {list(f['variants'])}")
        f["defaultVariant"] = variant
        f["state"] = "ENABLED"
        print(json.dumps({"data": {key: json.dumps(doc, indent=2) + "\n"}}))
    elif cmd == "ofrep-variant":
        print(json.loads(data).get("variant", ""))
    else:
        sys.exit(f"lệnh không rõ: {cmd}")


if __name__ == "__main__":
    main()
