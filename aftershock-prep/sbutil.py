"""Tiện ích JSON cho lib.sh. Đọc dữ liệu từ stdin, in kết quả ra stdout.

  get-variant KEY FLAG              ConfigMap JSON -> defaultVariant hiện tại của FLAG
  variant-value KEY FLAG VARIANT    ConfigMap JSON -> giá trị của VARIANT (lỗi nếu không có)
  set-variant KEY FLAG VARIANT      ConfigMap JSON -> merge patch đặt defaultVariant = VARIANT
  ofrep-variant                     phản hồi OFREP của flagd -> variant

KEY là khoá trong data của ConfigMap (demo.flagd.json).
"""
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
        # Giữ định dạng gần với file gốc (thụt 2 dấu cách) để diff trong audit log dễ đọc
        print(json.dumps({"data": {key: json.dumps(doc, indent=2) + "\n"}}))
    elif cmd == "ofrep-variant":
        print(json.loads(data).get("variant", ""))
    else:
        sys.exit(f"lệnh không rõ: {cmd}")


if __name__ == "__main__":
    main()
