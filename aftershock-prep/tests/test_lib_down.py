"""Test offline cho sb_down trong lib.sh: docker và kind được thay bằng hàm giả, không cần cluster."""
import os
import shutil
import subprocess
import sys
import tempfile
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
sb_down "$1"
echo reached-the-end
'''


class Down(unittest.TestCase):
    def down(self, cp_fails=0, body='{"kind":"Event"}\n', clusters="aftershock", delete_rc=0):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        d = Path(t.name)
        shutil.copyfile(ROOT / "aftershock-prep" / "lib.sh", d / "lib.sh")  # build/ và results/ nằm trong thư mục tạm
        (d / "t.sh").write_text(STUBS, encoding="utf-8", newline="\n")
        (d / "calls").touch()
        env = {**os.environ, "CP_FAILS": str(cp_fails), "CP_BODY": body, "CLUSTERS": clusters,
               "DELETE_RC": str(delete_rc)}
        p = subprocess.run([find_bash(), "./t.sh", "audit.log"], cwd=d, env=env, capture_output=True, timeout=60)
        self.calls = (d / "calls").read_text().split("\n")[:-1]
        self.log = d / "audit.log"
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


if __name__ == "__main__":
    unittest.main()
