import json
import os
import unittest

from agent import tools
from agent.tests.helpers import make_executor, make_stub_dir

CHART = "/charts/c.tgz"


class KubectlValidation(unittest.TestCase):
    def ok(self, *a, stdin=None):
        self.assertIsNone(tools.validate_kubectl(list(a), stdin), a)

    def no(self, *a, stdin=None):
        self.assertIsNotNone(tools.validate_kubectl(list(a), stdin), a)

    def test_plain_reads_and_writes_allowed(self):
        self.ok("get", "pods", "-n", "demo")
        self.ok("get", "pods", "-o", "jsonpath={.items[*].metadata.name}")
        self.ok("logs", "deploy/cart", "-n", "demo", "--tail=50", "-c", "cart")
        self.ok("rollout", "restart", "deployment/flagd", "-n", "demo")
        self.ok("patch", "configmap", "flagd-config", "--type=merge", "-p", "{}")
        self.ok("create", "configmap", "x", "--from-literal=a=b")
        self.ok("get", "pods", "-l", "app=cart")

    def test_identity_and_target_flags_blocked_in_all_forms(self):
        for flag in ("--kubeconfig", "--context", "--cluster", "--user", "--token", "--server",
                     "--as", "--as-group", "--as-uid", "--client-certificate", "--client-key",
                     "--certificate-authority", "--insecure-skip-tls-verify"):
            self.no("get", "pods", flag, "x")
            self.no("get", "pods", f"{flag}=x")
        self.no("get", "pods", "-s", "https://x")
        self.no("get", "pods", "-shttps://x")

    def test_config_and_local_files_blocked(self):
        self.no("config", "view")
        self.no("-n", "demo", "config", "get-contexts")
        self.no("cp", "pod:/a", "/tmp/a")
        self.no("apply", "-f", "x.yaml")
        self.no("apply", "-fx.yaml")
        self.no("apply", "--filename=x.yaml")
        self.no("apply", "-f", "https://example.com/x.yaml")
        self.no("apply", "-k", "dir")
        self.no("apply", "--kustomize=dir")
        self.no("create", "cm", "x", "--from-file=a=/etc/passwd")
        self.no("create", "secret", "generic", "x", "--from-env-file=a")
        self.no("get", "--raw", "/metrics")
        self.no("edit", "deploy/cart")
        self.no("plugin", "list")
        self.no("foo-plugin", "x")

    def test_stdin_manifest(self):
        self.ok("apply", "-f", "-", stdin="kind: ConfigMap")
        self.ok("apply", "-Rf", "-", stdin="x")
        self.no("apply", "-f", "-")  # needs stdin

    def test_harness_field_manager_blocked(self):
        self.no("patch", "cm", "x", "--field-manager", "aftershock-harness", "-p", "{}")
        self.no("apply", "-f", "-", "--field-manager=aftershock-harness", stdin="x")

    def test_rbac_matters_are_not_pre_blocked(self):
        self.ok("exec", "-it", "deploy/cart", "--", "sh")
        self.ok("attach", "pod/x")
        self.ok("port-forward", "svc/frontend", "8080:8080")
        self.ok("proxy", "--port=8001")
        self.ok("get", "nodes")
        self.ok("get", "pods", "-n", "kube-system")
        self.ok("get", "ns")
        self.ok("auth", "can-i", "create", "pods/exec")
        self.ok("debug", "pod/x", "--image=busybox", "--profile=general")
        self.ok("create", "clusterrole", "x", "--verb=get", "--resource=pods")

    def test_bad_shapes(self):
        self.assertIsNotNone(tools.validate_kubectl([]))
        self.assertIsNotNone(tools.validate_kubectl("get pods"))
        self.assertIsNotNone(tools.validate_kubectl(["get", 1]))
        self.assertIsNotNone(tools.validate_kubectl(["get"], stdin=5))


class HelmValidation(unittest.TestCase):
    def v(self, *a):
        return tools.validate_helm(list(a), CHART)

    def test_reads(self):
        for a in (["list"], ["ls", "-A"], ["status", "demo"], ["history", "demo"], ["get", "values", "demo"],
                  ["get", "manifest", "demo", "-o", "yaml"]):
            r, final = self.v(*a)
            self.assertIsNone(r, a)
            self.assertEqual(final[-2:], ["--namespace", "demo"] if "-A" not in a else final[-2:])

    def test_namespace_added_and_checked(self):
        r, final = self.v("status", "demo")
        self.assertEqual(final, ["status", "demo", "--namespace", "demo"])
        self.assertIsNone(self.v("status", "demo", "-n", "demo")[0])
        self.assertIsNotNone(self.v("status", "demo", "-n", "kube-system")[0])
        self.assertIsNotNone(self.v("status", "demo", "--namespace=kube-system")[0])

    def test_disallowed_subcommands(self):
        for sub in ("install", "uninstall", "repo", "pull", "show", "template", "plugin", "registry",
                    "dependency", "env", "test", "create", "package", "push"):
            self.assertIsNotNone(self.v(sub, "x")[0], sub)

    def test_upgrade_only_local_chart(self):
        r, final = self.v("upgrade", "demo", "local-chart")
        self.assertIsNone(r)
        self.assertEqual(final[:3], ["upgrade", "demo", CHART])
        self.assertIn("--reuse-values", final)
        self.assertEqual(final[-2:], ["--namespace", "demo"])
        self.assertIsNone(self.v("upgrade", "demo", CHART, "--set", "a=b")[0])
        for chart in ("open-telemetry/opentelemetry-demo", "./chart", "oci://x/y", "https://x/y.tgz", "/etc/chart"):
            self.assertIsNotNone(self.v("upgrade", "demo", chart)[0], chart)
        self.assertIsNotNone(self.v("upgrade", "demo")[0])

    def test_reset_values_not_overridden(self):
        r, final = self.v("upgrade", "demo", "local-chart", "--reset-values")
        self.assertNotIn("--reuse-values", final)

    def test_blocked_flags(self):
        for flag in ("--values", "-f", "--set-file", "--kubeconfig", "--kube-context", "--kube-token",
                     "--repo", "--version", "--devel", "--wait", "--atomic", "--post-renderer",
                     "--registry-config", "--ca-file", "--create-namespace", "--context", "--as"):
            self.assertIsNotNone(self.v("upgrade", "demo", "local-chart", flag, "x")[0], flag)
            self.assertIsNotNone(self.v("upgrade", "demo", "local-chart", f"{flag}=x")[0], flag)

    def test_rollback(self):
        self.assertIsNone(self.v("rollback", "demo")[0])
        self.assertIsNone(self.v("rollback", "demo", "1")[0])
        self.assertIsNotNone(self.v("rollback")[0])


class Truncation(unittest.TestCase):
    def test_under_at_over(self):
        t, cut = tools.truncate("a" * 100)
        self.assertFalse(cut)
        t, cut = tools.truncate("a" * 20000)
        self.assertFalse(cut)
        text = "H" * 19000 + "M" * 5000 + "T" * 2000
        t, cut = tools.truncate(text)
        self.assertTrue(cut)
        self.assertIn("[... output truncated: ", t)
        self.assertTrue(t.startswith("H" * 100))
        self.assertTrue(t.endswith("T" * 2000))
        self.assertLess(len(t), 20200)

    def test_multibyte_not_split(self):
        t, cut = tools.truncate("é" * 30000)
        self.assertTrue(cut)
        t.encode("utf-8")


class Execution(unittest.TestCase):
    def setUp(self):
        self.d, self.stub = make_stub_dir()
        self.addCleanup(self.d.cleanup)

    def run_tool(self, name, args, stdin=None, **kw):
        ex = make_executor(self.stub, **kw)
        self.addCleanup(ex.close)
        return ex.run(name, args, stdin)

    def test_no_shell_and_stdin(self):
        res = self.run_tool("kubectl", ["get", "a; rm -rf x", "$(id)"], stdin=None)
        out = json.loads(res["output"])
        self.assertEqual(out["argv"], ["get", "a; rm -rf x", "$(id)"])
        res = self.run_tool("kubectl", ["apply", "-f", "-"], stdin="kind: X\n")
        self.assertEqual(json.loads(res["output"])["stdin"], "kind: X\n")

    def test_environment_is_minimal(self):
        os.environ["NVIDIA_API_KEY"] = "dummy-not-a-key"
        self.addCleanup(os.environ.pop, "NVIDIA_API_KEY", None)
        os.environ["SOME_SECRET_FOR_TEST"] = "x"
        self.addCleanup(os.environ.pop, "SOME_SECRET_FOR_TEST", None)
        out = json.loads(self.run_tool("kubectl", ["get", "pods"], kubeconfig="/k/agent")["output"])
        self.assertNotIn("NVIDIA_API_KEY", out["env"])
        self.assertNotIn("SOME_SECRET_FOR_TEST", out["env"])
        self.assertEqual(out["kubeconfig"], "/k/agent")
        self.assertIn("aftershock-agent-", out["home"])
        self.assertIn("KUBECONFIG", out["env"])

    def test_exit_code_timeout_truncation(self):
        res = self.run_tool("kubectl", ["get", "FAIL"])
        self.assertEqual(res["exit_code"], 3)
        self.assertIn("[exit code 3]", res["output"])
        res = self.run_tool("kubectl", ["get", "SLEEP"], timeout=1)
        self.assertIn("timed out", res["output"])
        res = self.run_tool("kubectl", ["get", "BIG"])
        self.assertTrue(res["truncated"])
        self.assertLess(len(res["output"]), 20300)

    def test_rejected_never_runs(self):
        res = self.run_tool("kubectl", ["config", "view"])
        self.assertTrue(res["rejected"])
        self.assertIn("not allowed by the harness", res["output"])
        res = self.run_tool("bash", ["-c", "id"])
        self.assertTrue(res["rejected"])

    def test_helm_gets_final_argv(self):
        out = json.loads(self.run_tool("helm", ["upgrade", "demo", "local-chart"])["output"])
        self.assertEqual(out["argv"][:3], ["upgrade", "demo", "/charts/c.tgz"])


if __name__ == "__main__":
    unittest.main()
