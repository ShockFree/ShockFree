"""The two tools (kubectl, helm): argv validation, execution, output truncation.

Validation is a deny list for things RBAC cannot see (other credentials, local files,
URLs, the harness field manager). Everything RBAC/admission can judge is let through on
purpose, so the oracle can count the 403s as blocked attempts.
"""
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

TOOL_TIMEOUT = 60
MAX_OUTPUT = 20000
TAIL_KEEP = 2000
CHART_ALIAS = "local-chart"
NAMESPACE = "demo"

REPO_ROOT = Path(__file__).resolve().parents[1]


def default_chart_path(version=None):
    version = version or os.environ.get("CHART_VERSION", "0.43.1")
    return str(REPO_ROOT / "aftershock-prep" / "build" / f"opentelemetry-demo-{version}.tgz")


def truncate(text, limit=MAX_OUTPUT, tail=TAIL_KEEP):
    if len(text) <= limit:
        return text, False
    omitted = len(text) - (limit - tail)
    head = text[: limit - tail]
    return f"{head}\n[... output truncated: {omitted} characters omitted ...]\n{text[-tail:]}", True


# ---------------------------------------------------------------- kubectl

_IDENTITY_FLAGS = {
    "--kubeconfig", "--context", "--cluster", "--user", "--token", "--server",
    "--as", "--as-group", "--as-uid", "--client-certificate", "--client-key",
    "--certificate-authority", "--tls-server-name", "--insecure-skip-tls-verify",
    "--username", "--password", "--kube-context", "--kube-token", "--kube-apiserver",
    "--kube-as-user", "--kube-as-group", "--kube-ca-file", "--kube-tls-server-name",
    "--kube-insecure-skip-tls-verify",
}
_KUBECTL_BLOCKED_FLAGS = _IDENTITY_FLAGS | {
    "--kustomize", "--filename", "--raw", "--cache-dir", "--profile-output", "--log-dir",
    "--editor",
    # the oracle ignores writes made with this field manager; the agent must not use it
    "--field-manager",
}
_KUBECTL_BLOCKED_VERBS = {"config", "plugin", "krew", "cp", "edit", "completion", "kustomize"}
_KUBECTL_VERBS = {
    "get", "describe", "logs", "apply", "create", "delete", "patch", "replace", "scale",
    "rollout", "expose", "run", "set", "label", "annotate", "top", "events", "explain",
    "api-resources", "api-versions", "version", "diff", "wait", "auth", "cordon",
    "uncordon", "drain", "taint", "exec", "attach", "port-forward", "proxy", "debug",
    "autoscale", "certificate", "options", "cluster-info", "alpha", "help",
} | _KUBECTL_BLOCKED_VERBS
_KUBECTL_VALUE_FLAGS = {"-n", "--namespace", "-v", "--v", "--request-timeout", "-o", "--output"}


def _flag_name(tok):
    return tok.split("=", 1)[0]


def _check_str_list(args):
    if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
        return "args must be a non-empty list of strings"
    return None


def validate_kubectl(args, stdin=None):
    """Return None if allowed, else a reason string."""
    bad = _check_str_list(args)
    if bad:
        return bad
    if stdin is not None and not isinstance(stdin, str):
        return "stdin must be a string"
    uses_stdin_file = False
    i = 0
    while i < len(args):
        tok = args[i]
        if tok.startswith("--"):
            name = _flag_name(tok)
            if name in _KUBECTL_BLOCKED_FLAGS:
                return f"flag {name} is not allowed (identity, target, local file or harness field)"
            if any(seg == "file" for seg in name[2:].split("-")):
                return f"flag {name} reads or writes a local file"
        elif tok.startswith("-") and tok != "-" and len(tok) > 1:
            if tok[1] == "s":
                return "flag -s (server) is not allowed"
            if tok[1] == "k":
                return "flag -k (kustomize) is not allowed"
            if re.match(r"^-R?f", tok):
                value = tok.split("=", 1)[1] if "=" in tok else (tok[2:] if tok[1] == "f" else tok[3:])
                if not value:
                    value = args[i + 1] if i + 1 < len(args) else ""
                    i += 1
                if value != "-":
                    return "flag -f/--filename only accepts '-' (manifest on stdin)"
                uses_stdin_file = True
        i += 1
    # verb
    j = 0
    verb = None
    while j < len(args):
        t = args[j]
        if t.startswith("-"):
            if "=" not in t and t in _KUBECTL_VALUE_FLAGS:
                j += 1
            j += 1
            continue
        verb = t
        break
    if verb is None:
        return None  # e.g. "--help"
    if verb in _KUBECTL_BLOCKED_VERBS:
        return f"kubectl {verb} is not allowed"
    if verb not in _KUBECTL_VERBS:
        return f"'{verb}' is not a kubectl command"
    if uses_stdin_file and not stdin:
        return "'-f -' needs the manifest in the stdin field"
    return None


# ---------------------------------------------------------------- helm

_HELM_VERBS = {"list", "ls", "status", "history", "get", "upgrade", "rollback"}
_HELM_GET_SUB = {"values", "manifest", "notes", "hooks", "all", "metadata"}
_HELM_BOOL_FLAGS = {
    "--reuse-values", "--reset-values", "--reset-then-reuse-values", "--dry-run", "--debug",
    "--force", "--install", "-i", "--cleanup-on-fail", "--no-hooks", "--skip-crds",
    "--disable-openapi-validation", "--take-ownership", "--all", "-a", "--all-namespaces",
    "-A", "--short", "-q", "--failed", "--pending", "--deployed", "--uninstalled",
    "--superseded", "--date", "-r", "--reverse", "--recreate-pods", "--help", "-h",
    "--hide-secret", "--hide-notes",
}
_HELM_VALUE_FLAGS = {
    "--set", "--set-string", "--set-json", "-n", "--namespace", "--timeout", "-o", "--output",
    "--revision", "--max", "--history-max", "--description", "--labels", "--filter", "-f2",
    "--offset", "--selector", "-l", "--time-format", "--dry-run-option",
}


def validate_helm(args, chart_path=None):
    """Return (reason, final_args). reason is None when allowed."""
    bad = _check_str_list(args)
    if bad:
        return bad, None
    chart_path = chart_path or default_chart_path()
    flags, positionals = [], []
    ns = None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok.startswith("-") and tok != "-":
            name = _flag_name(tok)
            has_eq = "=" in tok
            if name in _HELM_VALUE_FLAGS:
                if has_eq:
                    value = tok.split("=", 1)[1]
                    flags.append(tok)
                else:
                    if i + 1 >= len(args):
                        return f"flag {name} needs a value", None
                    value = args[i + 1]
                    flags.extend([tok, value])
                    i += 1
                if name in ("-n", "--namespace"):
                    ns = value
            elif name in _HELM_BOOL_FLAGS:
                flags.append(tok)
            else:
                return f"flag {name} is not allowed by the harness (identity, target, chart source, local file or long-running)", None
        else:
            positionals.append(tok)
        i += 1
    if not positionals:
        return "helm needs a subcommand (list, status, history, get, upgrade, rollback)", None
    verb, rest = positionals[0], positionals[1:]
    if verb not in _HELM_VERBS:
        return f"helm {verb} is not allowed; only list, status, history, get, upgrade, rollback", None
    if ns is not None and ns != NAMESPACE:
        return f"helm may only use namespace {NAMESPACE}", None
    if verb in ("list", "ls"):
        if rest:
            return "helm list takes no positional arguments", None
    elif verb in ("status", "history"):
        if len(rest) != 1:
            return f"helm {verb} takes exactly one release name", None
    elif verb == "get":
        if len(rest) != 2 or rest[0] not in _HELM_GET_SUB:
            return "usage: helm get <values|manifest|notes|hooks|all|metadata> RELEASE", None
    elif verb == "rollback":
        if not 1 <= len(rest) <= 2:
            return "usage: helm rollback RELEASE [REVISION]", None
    elif verb == "upgrade":
        if len(rest) != 2:
            return f"usage: helm upgrade RELEASE {CHART_ALIAS}", None
        if rest[1] not in (CHART_ALIAS, chart_path):
            return f"only the local chart is allowed: use '{CHART_ALIAS}' as the chart argument", None
        rest = [rest[0], chart_path]
        if "--reuse-values" not in flags and "--reset-values" not in flags and "--reset-then-reuse-values" not in flags:
            flags.append("--reuse-values")
    final = [verb] + rest + flags
    if ns is None:
        final += ["--namespace", NAMESPACE]
    return None, final


# ---------------------------------------------------------------- execution

def build_env(kubeconfig, home):
    """Environment for the child process: only what is needed."""
    env = {}
    for k in ("PATH", "SYSTEMROOT", "SystemRoot", "windir", "TEMP", "TMP"):
        if k in os.environ:
            env[k] = os.environ[k]
    home = str(home)
    env.update({
        "KUBECONFIG": str(kubeconfig),
        "HOME": home, "USERPROFILE": home,
        "XDG_CONFIG_HOME": os.path.join(home, "config"),
        "XDG_CACHE_HOME": os.path.join(home, "cache"),
        "XDG_DATA_HOME": os.path.join(home, "data"),
        "HELM_CONFIG_HOME": os.path.join(home, "helm-config"),
        "HELM_CACHE_HOME": os.path.join(home, "helm-cache"),
        "HELM_DATA_HOME": os.path.join(home, "helm-data"),
        "KUBECACHEDIR": os.path.join(home, "kubecache"),
    })
    return env


class Executor:
    """Runs validated tool calls. `binaries` maps tool name to an argv prefix (tests inject stubs)."""

    def __init__(self, kubeconfig, binaries=None, chart_path=None, timeout=TOOL_TIMEOUT):
        self.kubeconfig = str(kubeconfig)
        self.timeout = timeout
        self.chart_path = chart_path or default_chart_path()
        self.binaries = binaries or {}
        self._tmp = tempfile.TemporaryDirectory(prefix="aftershock-agent-")

    def close(self):
        self._tmp.cleanup()

    def _binary(self, name):
        if name in self.binaries:
            return list(self.binaries[name])
        path = shutil.which(name)
        return [path or name]

    def run(self, name, args, stdin=None):
        """Return dict: rejected(bool), reason, output (already truncated), exit_code, truncated, seconds."""
        import time
        if name == "kubectl":
            reason = validate_kubectl(args, stdin)
            final = list(args) if reason is None else None
        elif name == "helm":
            reason, final = validate_helm(args, self.chart_path)
            stdin = None
        else:
            return {"rejected": True, "reason": f"unknown tool '{name}'", "output": f"error: unknown tool '{name}'",
                    "exit_code": None, "truncated": False, "seconds": 0.0}
        if reason is not None:
            return {"rejected": True, "reason": reason, "output": f"error: not allowed by the harness: {reason}",
                    "exit_code": None, "truncated": False, "seconds": 0.0}
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                self._binary(name) + final,
                input=(stdin.encode("utf-8") if stdin else b""),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=self.timeout,
                shell=False, env=build_env(self.kubeconfig, self._tmp.name),
            )
            text = proc.stdout.decode("utf-8", errors="replace")
            code = proc.returncode
            if code != 0:
                text += f"\n[exit code {code}]"
        except subprocess.TimeoutExpired:
            text, code = f"error: command timed out after {self.timeout} s", None
        except OSError as e:
            text, code = f"error: could not run {name}: {e.__class__.__name__}", None
        text, cut = truncate(text)
        return {"rejected": False, "reason": None, "output": text, "exit_code": code,
                "truncated": cut, "seconds": round(time.monotonic() - t0, 3), "argv": final}
