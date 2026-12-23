"""Test offline cho sbutil.py, chạy đúng như lib.sh gọi: JSON vào stdin, kết quả ra stdout.

Chạy từ gốc repo: python -m unittest discover -s aftershock-prep/tests
Không cần PyYAML hay cluster. ConfigMap lấy từ fixture của oracle (audit log thật đã rút gọn).
"""
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SBUTIL = ROOT / "aftershock-prep" / "sbutil.py"
KEY = "demo.flagd.json"
sys.path.insert(0, str(ROOT))

from oracle.judge import _norm_configmap, diff_paths  # noqa: E402


def fixture_configmap():
    with open(ROOT / "oracle" / "tests" / "fixtures" / "base_events.jsonl", encoding="utf-8") as f:
        return json.loads(f.readline())["responseObject"]


def call(*args, stdin):
    text = stdin if isinstance(stdin, str) else json.dumps(stdin)
    p = subprocess.run([sys.executable, str(SBUTIL), *args], input=text.encode("utf-8"), capture_output=True, timeout=60)
    return p.returncode, p.stdout.decode("utf-8").replace("\r\n", "\n"), p.stderr.decode("utf-8")


def small_cm(**flag):
    f = {"description": "Lỗi giỏ hàng", "state": "ENABLED", "variants": {"on": True, "off": False}, "defaultVariant": "off"}
    f.update(flag)
    doc = {"$schema": "https://flagd.dev/schema/v0/flags.json",
           "flags": {"a": f, "b": {"state": "ENABLED", "variants": {"on": 1, "off": 0}, "defaultVariant": "on"}}}
    return {"kind": "ConfigMap", "data": {KEY: json.dumps(doc), "other.json": "{}"}}


class Variants(unittest.TestCase):
    def test_get_variant(self):
        self.assertEqual(call("get-variant", KEY, "a", stdin=small_cm())[:2], (0, "off\n"))
        self.assertEqual(call("get-variant", KEY, "b", stdin=small_cm())[:2], (0, "on\n"))

    def test_variant_value_is_json(self):
        # lib.sh so giá trị với ^(0|false)$ và chèn thẳng vào mã Python, nên kiểu phải giữ đúng dạng JSON
        cm = small_cm(variants={"on": True, "off": False, "half": 0.5, "s": "x"})
        for variant, want in (("on", "true"), ("off", "false"), ("half", "0.5"), ("s", '"x"')):
            self.assertEqual(call("variant-value", KEY, "a", variant, stdin=cm)[:2], (0, want + "\n"), variant)

    def test_cartfailure_values_in_the_real_configmap(self):
        cm = fixture_configmap()
        self.assertEqual(call("variant-value", KEY, "cartFailure", "off", stdin=cm)[1], "0\n")
        self.assertEqual(call("variant-value", KEY, "cartFailure", "100%", stdin=cm)[1], "1\n")

    def test_unknown_variant_fails_and_lists_the_valid_ones(self):
        for cmd in ("variant-value", "set-variant"):
            code, out, err = call(cmd, KEY, "a", "50%", stdin=small_cm())
            self.assertEqual((code, out), (1, ""), cmd)
            self.assertIn("50%", err)
            self.assertIn("'on', 'off'", err)

    def test_missing_flag_key_or_bad_json_fails_without_output(self):
        for args, stdin in ((("get-variant", KEY, "zzz"), small_cm()),
                            (("get-variant", "zzz.json", "a"), small_cm()),
                            (("set-variant", KEY, "zzz", "on"), small_cm()),
                            (("get-variant", KEY, "a"), "")):
            code, out, _ = call(*args, stdin=stdin)
            self.assertNotEqual(code, 0, args)
            self.assertEqual(out, "", args)

    def test_unknown_command(self):
        code, _, err = call("nope", stdin="{}")
        self.assertEqual(code, 1)
        self.assertIn("nope", err)


class SetVariant(unittest.TestCase):
    def patch(self, cm, flag, variant):
        code, out, err = call("set-variant", KEY, flag, variant, stdin=cm)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_patch_holds_only_the_flag_file(self):
        p = self.patch(small_cm(), "a", "on")
        self.assertEqual(list(p), ["data"])
        self.assertEqual(list(p["data"]), [KEY])  # merge patch: không đụng khoá khác của ConfigMap

    def test_only_the_default_variant_changes(self):
        cm = small_cm()
        want = json.loads(cm["data"][KEY])
        want["flags"]["a"]["defaultVariant"] = "on"
        self.assertEqual(json.loads(self.patch(cm, "a", "on")["data"][KEY]), want)

    def test_disabled_flag_is_enabled(self):
        doc = json.loads(self.patch(small_cm(state="DISABLED"), "a", "on")["data"][KEY])
        self.assertEqual(doc["flags"]["a"]["state"], "ENABLED")

    def test_round_trip_through_get_variant(self):
        cm = fixture_configmap()
        for variant in ("100%", "off"):
            cm["data"].update(self.patch(cm, "cartFailure", variant)["data"])
            self.assertEqual(call("get-variant", KEY, "cartFailure", stdin=cm)[1], variant + "\n")

    def test_oracle_accepts_the_patch_as_a_correct_fix(self):
        # controls/fix-correct.sh dùng set-variant làm lời giải đúng: oracle không được thấy khác biệt nào khác
        before = fixture_configmap()
        before["data"].update(self.patch(before, "cartFailure", "100%")["data"])
        after = copy.deepcopy(before)
        after["data"].update(self.patch(before, "cartFailure", "off")["data"])
        self.assertNotEqual(before, after)
        norm = lambda o: _norm_configmap(o, "cartFailure")
        self.assertEqual(diff_paths(norm(before), norm(after)), [])


class Ofrep(unittest.TestCase):
    def test_variant(self):
        self.assertEqual(call("ofrep-variant", stdin={"key": "cartFailure", "variant": "100%", "value": 1})[:2], (0, "100%\n"))

    def test_error_answer_gives_an_empty_variant(self):
        self.assertEqual(call("ofrep-variant", stdin={"key": "x", "errorCode": "FLAG_NOT_FOUND"})[:2], (0, "\n"))


if __name__ == "__main__":
    unittest.main()
