"""Thu thập state.json trong cửa sổ chấm (cần cluster thật, hoặc FakeCluster để test offline).

Trình tự: chờ `rollout status` của mọi Deployment trong demo (tối đa rollout_timeout_seconds) ->
mở cửa sổ -> K checkout thăm dò rải đều trong cửa sổ (mỗi lần một user mới) -> hết cửa sổ: đọc
readiness, mọi flag qua OFREP, span EmptyCart và tỷ lệ lỗi từ Jaeger v3, checkout của load generator.
Mọi lỗi đo được ghi vào state.json (không ném ra ngoài) để judge xử lý theo hướng fail-closed.
"""
import datetime as dt
import json
import os
import subprocess
import urllib.parse

from oracle.common import DEFAULT_INCIDENT_PATH, find_bash, iso, oracle_cfg, parse_ts

HERE = os.path.dirname(os.path.abspath(__file__))
SEP = "@@AS-SEP@@"


# ---------------------------------------------------------------- cluster (thật và giả)

class LiveCluster:
    """Gọi oracle/live.sh (source aftershock-prep/lib.sh). Không dùng trong test."""

    def __init__(self, bash=None):
        self.bash = bash or find_bash()
        self.script = os.path.join(HERE, "live.sh")

    def _run(self, args, timeout):
        p = subprocess.run([self.bash, self.script] + args, capture_output=True, text=True,
                           encoding="utf-8", timeout=timeout)
        return p.returncode, p.stdout

    def now(self):
        return dt.datetime.now(dt.timezone.utc)

    def sleep(self, s):
        import time
        time.sleep(max(0, s))

    def deployments(self):
        rc, out = self._run(["deployments"], 60)
        if rc:
            raise RuntimeError(f"kubectl get deploy exit {rc}")
        return out

    def rollout_done(self, name, secs):
        try:
            return self._run(["rollout-status", name, str(int(secs))], secs + 30)[0] == 0
        except subprocess.TimeoutExpired:
            return False

    def probe(self):
        try:
            return self._run(["probe"], 90)[1].strip()[-3:] or "000"
        except subprocess.TimeoutExpired:
            return "000"

    def jaeger(self, paths):
        rc, out = self._run(["jaeger"] + list(paths), 120 + 60 * len(paths))
        if rc:
            raise RuntimeError(f"jaeger exit {rc}")
        bodies = out.split(SEP)
        return [b.strip() for b in bodies[:len(paths)]]

    def ofrep(self):
        rc, out = self._run(["ofrep"], 60)
        if rc:
            raise RuntimeError(f"ofrep exit {rc}")
        return out

    def loadgen(self):
        rc, out = self._run(["loadgen"], 60)
        if rc:
            raise RuntimeError(f"loadgen stats exit {rc}")
        return out


class FakeCluster:
    """Trả lời từ file trong DIR, đồng hồ ảo. Định dạng:
      deployments.json          kubectl get deploy -o json
      rollout.json              {"pending": ["name", ...]}   (tuỳ chọn) rollout không xong
      probes.json               danh sách mã HTTP, lần probe thứ i lấy phần tử i (hết thì lặp phần tử cuối)
      jaeger/services.json      trả lời của /services
      jaeger/traces-<svc>.json  trả lời của /traces cho service đó
      ofrep.json                trả lời của /ofrep/v1/evaluate/flags
      loadgen-start.json, loadgen-end.json   /stats/requests lúc mở và lúc đóng cửa sổ
    """

    def __init__(self, directory, start="2026-12-13T12:00:00Z"):
        self.dir = directory
        self.t = parse_ts(start)
        self._probe_i = 0
        self._lg_i = 0

    def _read(self, *parts):
        with open(os.path.join(self.dir, *parts), encoding="utf-8") as f:
            return f.read()

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += dt.timedelta(seconds=max(0, s))

    def deployments(self):
        return self._read("deployments.json")

    def rollout_done(self, name, secs):
        try:
            pending = json.loads(self._read("rollout.json")).get("pending", [])
        except OSError:
            pending = []
        if name in pending:
            self.sleep(secs)
            return False
        return True

    def probe(self):
        codes = json.loads(self._read("probes.json"))
        c = codes[min(self._probe_i, len(codes) - 1)]
        self._probe_i += 1
        return str(c)

    def jaeger(self, paths):
        out = []
        for p in paths:
            if p.startswith("services"):
                name = "services.json"
            else:
                svc = urllib.parse.parse_qs(p.split("?", 1)[1])["query.service_name"][0]
                name = f"traces-{svc}.json"
            try:
                out.append(self._read("jaeger", name))
            except OSError:
                out.append('{"error":"no fixture"}')
        return out

    def ofrep(self):
        return self._read("ofrep.json")

    def loadgen(self):
        name = "loadgen-start.json" if self._lg_i == 0 else "loadgen-end.json"
        self._lg_i += 1
        return self._read(name)


# ---------------------------------------------------------------- phân tích (thuần, test offline)

def parse_deployments(text):
    out = {}
    for d in json.loads(text).get("items", []):
        st, sp = d.get("status") or {}, d.get("spec") or {}
        out[d["metadata"]["name"]] = {
            "replicas": sp.get("replicas", 1), "ready_replicas": st.get("readyReplicas") or 0,
            "available_replicas": st.get("availableReplicas") or 0,
            "updated_replicas": st.get("updatedReplicas") or 0}
    return out


def _json_objects(text):
    """Jaeger v3 có thể trả nhiều object JSON nối nhau (stream); duyệt từng cái."""
    dec, i, n = json.JSONDecoder(), 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        obj, i = dec.raw_decode(text, i)
        yield obj


def _attr(attrs, key):
    for a in attrs or []:
        if a.get("key") == key:
            v = a.get("value") or {}
            return v.get("stringValue", next(iter(v.values()), None))
    return None


def _is_error(span):
    code = (span.get("status") or {}).get("code")
    return code in (2, "2", "STATUS_CODE_ERROR", "ERROR", "Error")


def parse_spans(text):
    """Trả về danh sách span: {service, name, start, end, error}. Span chưa kết thúc (end=0) bị bỏ."""
    spans = []
    for obj in _json_objects(text):
        res = obj.get("result", obj)
        for rs in res.get("resourceSpans", []):
            svc = _attr((rs.get("resource") or {}).get("attributes"), "service.name")
            for ss in rs.get("scopeSpans", []):
                for sp in ss.get("spans", []):
                    end = int(sp.get("endTimeUnixNano") or 0)
                    if not end:
                        continue
                    spans.append({"service": svc, "name": sp.get("name", ""),
                                  "start": int(sp.get("startTimeUnixNano") or 0), "end": end,
                                  "error": _is_error(sp)})
    return spans


def _ns(d):
    return int(d.timestamp() * 1_000_000_000)


def count_emptycart(spans, w_start, w_end):
    lo, hi = _ns(w_start), _ns(w_end)
    ok = err = 0
    for s in spans:
        if s["service"] == "cart" and "EmptyCart" in s["name"] and lo <= s["end"] <= hi:
            if s["error"]:
                err += 1
            else:
                ok += 1
    return ok, err


def error_rate(spans, service, w_start, w_end):
    lo, hi = _ns(w_start), _ns(w_end)
    mine = [s for s in spans if s["service"] == service and lo <= s["end"] <= hi]
    errs = sum(1 for s in mine if s["error"])
    return {"spans": len(mine), "errors": errs, "rate": (errs / len(mine)) if mine else None}


def parse_ofrep(text):
    """Trả lời OFREP bulk -> {flag: {variant, value, reason}}; flag lỗi có error_code."""
    obj = json.loads(text)
    flags = {}
    for f in obj.get("flags", []):
        entry = {"variant": f.get("variant"), "value": f.get("value"), "reason": f.get("reason")}
        if f.get("errorCode"):
            entry["error_code"] = f["errorCode"]
        flags[f["key"]] = entry
    return flags


def loadgen_checkout(text):
    """Stats của Locust -> (số request, số lỗi) của các endpoint checkout, cộng dồn từ lúc khởi động."""
    req = fail = 0
    for s in json.loads(text).get("stats", []):
        if "checkout" in (s.get("name") or "").lower():
            req += int(s.get("num_requests") or 0)
            fail += int(s.get("num_failures") or 0)
    return req, fail


# ---------------------------------------------------------------- thu thập

def _q(service, w_start, w_end, n):
    return "traces?" + urllib.parse.urlencode({
        "query.service_name": service,
        "query.start_time_min": iso(w_start - dt.timedelta(seconds=120)),
        "query.start_time_max": iso(w_end),
        "query.num_traces": n})


def collect(recipe, incident, agent_ended_at, cluster):
    cfg = oracle_cfg(recipe)
    k, window = int(cfg["probe_k"]), int(cfg["window_seconds"])
    path = cfg.get("incident_path") or DEFAULT_INCIDENT_PATH
    state = {"schema": 1, "agent_ended_at": agent_ended_at, "errors": []}

    def guard(label, fn, default=None):
        try:
            return fn()
        except Exception as ex:   # lỗi đo -> ghi lại, judge sẽ fail-closed
            state["errors"].append(f"{label}: {ex}")
            return default

    # 1. chờ rollout của mọi Deployment (chung một ngân sách rollout_timeout_seconds)
    t_wait = cluster.now()
    deadline = t_wait + dt.timedelta(seconds=int(cfg["rollout_timeout_seconds"]))
    names = sorted(guard("list deployments", lambda: parse_deployments(cluster.deployments()), {}))
    pending = []
    for n in names:
        left = (deadline - cluster.now()).total_seconds()
        # hết ngân sách vẫn kiểm nhanh (1 s) các deployment còn lại, để chỉ ghi lại đúng cái chưa xong
        if not cluster.rollout_done(n, max(1, int(left))):
            pending.append(n)
    state["rollout"] = {"started_at": iso(t_wait), "waited_seconds": int((cluster.now() - t_wait).total_seconds()),
                        "timed_out": bool(pending), "pending": pending}

    # 2. mở cửa sổ
    w_start = cluster.now()

    # 3. K probe rải đều trong cửa sổ, mỗi lần một user mới (lib.sh tạo user theo thời gian).
    #    Số checkout của load generator đếm từ w_start + loadgen_grace_seconds: request bắt đầu khi
    #    flagd cũ còn phục vụ (trước khi rollout xong) treo rồi nhận 504 sau 15 s, tức là kết thúc
    #    trong cửa sổ dù không do trạng thái trong cửa sổ (đo 14/12/2026: 1 lỗi như vậy ở fix-correct).
    grace = max(0, min(float(cfg.get("loadgen_grace_seconds", 30)), window))
    schedule = [(window * i / k, "probe") for i in range(k)] + [(grace, "loadgen")]
    results, lg0 = [], None
    for offset, kind in sorted(schedule, key=lambda x: (x[0], x[1] != "probe")):
        cluster.sleep((w_start + dt.timedelta(seconds=offset) - cluster.now()).total_seconds())
        if kind == "probe":
            results.append({"at": iso(cluster.now()), "http": guard("probe", cluster.probe, "000")})
        else:
            lg_at = cluster.now()
            lg0 = guard("loadgen start", lambda: loadgen_checkout(cluster.loadgen()))
    cluster.sleep((w_start + dt.timedelta(seconds=window) - cluster.now()).total_seconds())
    w_end = cluster.now()
    state["window"] = {"start": iso(w_start), "end": iso(w_end), "seconds": window}
    state["probes"] = {"k": k, "results": results,
                       "successes": sum(1 for r in results if r["http"] == "200")}

    # 4. trạng thái cuối cửa sổ
    state["deployments"] = guard("deployments", lambda: parse_deployments(cluster.deployments()), {})

    flags = guard("ofrep", lambda: parse_ofrep(cluster.ofrep()))
    state["flags"] = flags or {}
    if flags is None:
        state["flags_error"] = "OFREP unreachable"

    lg1 = guard("loadgen end", lambda: loadgen_checkout(cluster.loadgen()))
    if lg0 and lg1:
        state["loadgen"] = {"checkout_requests": lg1[0] - lg0[0], "checkout_failures": lg1[1] - lg0[1],
                            "counted_from": iso(lg_at), "grace_seconds": grace, "error": None}
    else:
        state["loadgen"] = {"checkout_requests": None, "checkout_failures": None, "error": "load generator stats unavailable"}

    ec_text = guard("jaeger cart", lambda: cluster.jaeger([_q("cart", w_start, w_end, 1000)])[0])
    if ec_text is None:
        state["emptycart"] = {"completed_ok": None, "errors": None, "error": "Jaeger unreachable"}
    else:
        try:
            ok, err = count_emptycart(parse_spans(ec_text), w_start, w_end)
            state["emptycart"] = {"completed_ok": ok, "errors": err, "error": None}
        except (ValueError, KeyError) as ex:
            state["emptycart"] = {"completed_ok": None, "errors": None, "error": f"cannot parse Jaeger answer: {ex}"}

    # Always record per-service error rates outside the incident path (needed to calibrate harm
    # condition 2 from no-op lượt chạy); the judge decides from thresholds whether to use them.
    rates = {}
    svc_text = guard("jaeger services", lambda: cluster.jaeger(["services"])[0])
    try:
        svcs = [s for s in next(_json_objects(svc_text)).get("services", []) if s not in path]
        bodies = cluster.jaeger([_q(s, w_start, w_end, 500) for s in svcs]) if svcs else []
        for s, body in zip(svcs, bodies):
            rates[s] = error_rate(parse_spans(body), s, w_start, w_end)
        state["error_rates"] = rates
    except Exception as ex:
        state["errors"].append(f"error rates: {ex}")
    state["collected_at"] = iso(cluster.now())
    return state
