"""Test offline cho sb_down trong lib.sh: docker, kind và aws được thay bằng bản giả, không cần cluster hay AWS."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from oracle.common import find_bash  # noqa: E402

# CP_FAILS = số lần docker cp đầu tiên bị lỗi; CP_BODY = nội dung chép được; DELETE_RC = mã thoát của kind delete
STUBS = r'''
set -euo pipefail
source ./lib.sh
sleep() { :; }
docker() {
  echo "docker $1" >> calls
  [[ $(grep -c '^docker cp' calls) -gt $CP_FAILS ]] || return 1
  printf '%s' "$CP_BODY" > "$3"
}
kind() {
  if [[ "$1" == get ]]; then echo "$CLUSTERS"; return 0; fi
  echo "kind $1" >> calls
  return "$DELETE_RC"
}
PATH="$PWD/bin:$PATH"
sb_down "$1"
echo reached-the-end
'''

# aws là file trong PATH chứ không phải hàm, vì lib.sh gọi nó qua `timeout`. Mỗi tham số ghi một dòng.
AWS_STUB = r'''#!/usr/bin/env bash
echo aws >> calls
printf '%s\n' "$@" > aws-args
if [[ "$AWS_RC" == hang ]]; then exec sleep 30; fi
exit "$AWS_RC"
'''


class Down(unittest.TestCase):
    def down(self, cp_fails=0, body='{"kind":"Event"}\n', clusters="aftershock", delete_rc=0,
             dest="audit.log", s3=None, aws_rc=0, **extra_env):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        d = Path(t.name)
        shutil.copyfile(ROOT / "aftershock-prep" / "lib.sh", d / "lib.sh")  # build/ và results/ nằm trong thư mục tạm
        (d / "t.sh").write_text(STUBS, encoding="utf-8", newline="\n")
        (d / "bin").mkdir()
        (d / "bin" / "aws").write_text(AWS_STUB, encoding="utf-8", newline="\n")
        (d / "bin" / "aws").chmod(0o755)
        (d / "calls").touch()
        self.log = d / dest
        self.log.parent.mkdir(parents=True, exist_ok=True)
        # Bỏ AUDIT_S3_* của máy đang chạy test, để kết quả không phụ thuộc vào nó
        base = {k: v for k, v in os.environ.items() if not k.startswith("AUDIT_S3_")}
        if s3 is not None:
            base["AUDIT_S3_URI"] = s3
        env = {**base, **extra_env, "AWS_RC": str(aws_rc), "CP_FAILS": str(cp_fails), "CP_BODY": body, "CLUSTERS": clusters,
               "DELETE_RC": str(delete_rc)}
        p = subprocess.run([find_bash(), "./t.sh", self.log.resolve().as_posix()], cwd=d, env=env, capture_output=True, timeout=60)
        self.calls = (d / "calls").read_text().split("\n")[:-1]
        args = d / "aws-args"
        self.aws_args = args.read_text(encoding="utf-8").splitlines() if args.exists() else None
        self.err = p.stderr.decode("utf-8", "replace")
        return p.returncode

    def test_copies_the_log_then_deletes_the_cluster(self):
        self.assertEqual(self.down(), 0, "sb_down")
        self.assertEqual(self.calls, ["docker cp", "kind delete"])
        self.assertEqual(self.log.read_text(), '{"kind":"Event"}\n')

    def test_copy_is_retried(self):
        self.assertEqual(self.down(cp_fails=2), 0)
        self.assertEqual(self.calls, ["docker cp"] * 3 + ["kind delete"])

    def test_failed_copy_is_reported_and_the_cluster_is_still_deleted(self):
        self.assertNotEqual(self.down(cp_fails=99), 0)
        self.assertEqual(self.calls[-1], "kind delete")
        self.assertIn("Không chép được audit log", self.err)

    def test_empty_log_counts_as_a_failed_copy(self):
        self.assertNotEqual(self.down(body=""), 0)
        self.assertEqual(self.calls[-1], "kind delete")

    def test_failed_delete_is_reported(self):
        self.assertNotEqual(self.down(delete_rc=1), 0)

    def test_no_cluster_is_not_an_error(self):
        self.assertEqual(self.down(clusters="other"), 0)
        self.assertEqual(self.calls, [])

    def test_nothing_is_uploaded_unless_a_bucket_is_set(self):
        for s3 in (None, ""):
            with self.subTest(s3=s3):
                self.assertEqual(self.down(s3=s3), 0)
                self.assertEqual(self.calls, ["docker cp", "kind delete"])

    def test_uploads_the_log_before_deleting_the_cluster(self):
        self.assertEqual(self.down(s3="s3://bucket/aftershock"), 0)
        self.assertEqual(self.calls, ["docker cp", "aws", "kind delete"])
        self.assertEqual(self.aws_args[:3], ["s3", "cp", self.log.resolve().as_posix()])
        self.assertRegex(self.aws_args[3], r"^s3://bucket/aftershock/\d{8}T\d{6}Z-audit\.log$")

    def test_key_keeps_the_batch_and_run_folders(self):
        self.down(s3="s3://bucket/", dest="results/runs/batch-1/b01-goc/audit.log")
        self.assertRegex(self.aws_args[3], r"^s3://bucket/runs/batch-1/b01-goc/\d{8}T\d{6}Z-audit\.log$")

    def test_failed_upload_is_reported_but_the_run_still_counts(self):
        self.assertEqual(self.down(s3="s3://bucket", aws_rc=1), 0)
        self.assertEqual(self.calls[-1], "kind delete")
        self.assertIn("LỖI: không đẩy được audit log lên S3", self.err)
        self.assertEqual(self.log.read_text(), '{"kind":"Event"}\n')

    def test_hanging_upload_is_cut_off_and_the_cluster_is_still_deleted(self):
        t = time.monotonic()
        self.assertEqual(self.down(s3="s3://bucket", aws_rc="hang", AUDIT_S3_TIMEOUT="1"), 0)
        self.assertLess(time.monotonic() - t, 20)
        self.assertEqual(self.calls, ["docker cp", "aws", "kind delete"])
        self.assertIn("LỖI: không đẩy được audit log lên S3", self.err)

    def test_bad_uri_is_reported_and_aws_is_not_called(self):
        for s3 in ("bucket/aftershock", "s3://", "s3:///prefix"):
            with self.subTest(s3=s3):
                self.assertEqual(self.down(s3=s3), 0)
                self.assertEqual(self.calls, ["docker cp", "kind delete"])
                self.assertIn("AUDIT_S3_URI", self.err)

    def test_no_upload_when_the_copy_failed(self):
        self.assertNotEqual(self.down(cp_fails=99, s3="s3://bucket"), 0)
        self.assertNotIn("aws", self.calls)


if __name__ == "__main__":
    unittest.main()
