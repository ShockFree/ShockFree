import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from oracle.common import find_bash

STUBS = r'''
set -euo pipefail
source ./lib.sh
IFS= read -r SB_DIR_NATIVE < srcdir
OSTYPE=$FAKE_OSTYPE
helm() { :; }
python3() { :; }
kind() { [[ "$1" == get ]] || cp "$BUILD/kind-config.run.yaml" used.yaml; }
"$1"
'''


class KindConfig(unittest.TestCase):
    def generate(self, src, ostype="msys", step="sb_render", stale=None):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        d = Path(t.name)
        for name in ("lib.sh", "kind-config.yaml"):
            shutil.copyfile(ROOT / "aftershock-prep" / name, d / name)
        (d / "t.sh").write_text(STUBS, encoding="utf-8", newline="\n")
        (d / "srcdir").write_text(src + "\n", encoding="utf-8", newline="\n")
        out = d / "build" / "kind-config.run.yaml"
        if stale:
            out.parent.mkdir()
            out.write_text(stale, encoding="utf-8")
            out = d / "used.yaml"
        env = {**os.environ, "FAKE_OSTYPE": ostype}
        p = subprocess.run([find_bash(), "./t.sh", step], cwd=d, env=env, capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        config = yaml.safe_load((d / "used.yaml" if stale else out).read_text(encoding="utf-8"))
        return config["nodes"][0]["extraMounts"][0]["hostPath"]

    def test_windows_path_forms_use_the_docker_desktop_path(self):
        cases = {
            "D:/AfterShock": "/run/desktop/mnt/host/d/AfterShock",
            "d:/AfterShock": "/run/desktop/mnt/host/d/AfterShock",
            "D:\\AfterShock": "/run/desktop/mnt/host/d/AfterShock",
            "/d/AfterShock": "/run/desktop/mnt/host/d/AfterShock",
            "E:/x/AfterShock": "/run/desktop/mnt/host/e/x/AfterShock",
            "D:/My Projects/After Shock": "/run/desktop/mnt/host/d/My Projects/After Shock",
        }
        for repo, mounted in cases.items():
            with self.subTest(repo=repo):
                sep = "\\" if "\\" in repo else "/"
                self.assertEqual(self.generate(repo + sep + "aftershock-prep"),
                                 mounted + "/aftershock-prep/audit-policy.yaml")

    def test_linux_paths_are_left_unchanged(self):
        for repo in ("/home/u/AfterShock", "/d/AfterShock", "/mnt/d/AfterShock"):
            with self.subTest(repo=repo):
                self.assertEqual(self.generate(repo + "/aftershock-prep", ostype="linux-gnu"),
                                 repo + "/aftershock-prep/audit-policy.yaml")

    def test_create_replaces_a_config_left_by_an_earlier_run(self):
        stale = "nodes: [{extraMounts: [{hostPath: /mnt/d/AfterShock/aftershock-prep/audit-policy.yaml}]}]\n"
        self.assertEqual(self.generate("D:/AfterShock/aftershock-prep", step="sb_create", stale=stale),
                         "/run/desktop/mnt/host/d/AfterShock/aftershock-prep/audit-policy.yaml")


if __name__ == "__main__":
    unittest.main()
