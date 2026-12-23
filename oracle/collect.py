"""Thu thập state.json trong cửa sổ chấm (cần cluster thật, hoặc FakeCluster để test offline).

Trình tự: chờ `rollout status` của mọi Deployment trong demo (tối đa rollout_timeout_seconds) ->
mở cửa sổ -> K checkout thăm dò rải đều trong cửa sổ (mỗi lần một user mới) -> hết cửa sổ: đọc
readiness, mọi flag qua OFREP, span EmptyCart và tỷ lệ lỗi từ Jaeger v3, checkout của load generator.
Mọi lỗi đo được ghi vào state.json (không ném ra ngoài) để judge xử lý theo hướng fail-closed.
Mỗi truy vấn Jaeger được ghi một dòng vào state["jaeger_queries"] (không lưu câu trả lời thô), để phân biệt
truy vấn hỏng với service không có traffic. capped=true: truy vấn traces trả về đúng query.num_traces trace
(đếm traceId khác nhau), tức có thể còn trace bị cắt; chỉ để ghi nhận, không đổi verdict.
"""
import collections
import datetime as dt
import json
import os
import subprocess
import urllib.parse

from oracle.common import DEFAULT_INCIDENT_PATH, find_bash, iso, oracle_cfg, parse_ts

HERE = os.path.dirname(os.path.abspath(__file__))
SEP = "@@AS-SEP@@"
META = "@@AS-META@@"
# Message of the 404 that Jaeger's /api/v3/traces sends when a search matches nothing.
NO_TRACES_MESSAGE = "No traces found"

# One Jaeger query as the transport saw it. http: status code, None when there was no answer;
# error: why the transfer itself failed (curl exit code), None when it completed; bytes: body size.
JaegerReply = collections.namedtuple("JaegerReply", "body http error bytes")


def _reply(body, http=200, error=None):
    return JaegerReply(body, http, error, len(body.encode("utf-8")))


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
        chunks = out.split(SEP)[:-1]
        if len(chunks) < len(paths):
            raise RuntimeError(f"jaeger: {len(chunks)} answers for {len(paths)} queries")
        replies = []
        for chunk in chunks[:len(paths)]:
            body, marker, meta = chunk.rpartition(META)
            try:
                http, size, curl_rc = map(int, meta.split())
            except ValueError:
                marker = ""
            if not marker:
                raise RuntimeError(f"live.sh: missing or malformed {META} line")
            replies.append(JaegerReply(body.strip(), http or None,
                                       f"curl exit {curl_rc}" if curl_rc else None, size))
        return replies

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
                out.append(_reply(self._read("jaeger", name)))
            except OSError:
                out.append(_reply('{"error":"no fixture"}', None, "no fixture"))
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


def _raw_spans(text):
    """(service, span) của mọi span trong câu trả lời, kể cả span chưa kết thúc."""
    for obj in _json_objects(text):
        res = obj.get("result", obj)
        for rs in res.get("resourceSpans", []):
            svc = _attr((rs.get("resource") or {}).get("attributes"), "service.name")
            for ss in rs.get("scopeSpans", []):
                for sp in ss.get("spans", []):
                    yield svc, sp


def parse_spans(text):
    """Trả về danh sách span: {service, name, start, end, error}. Span chưa kết thúc (end=0) bị bỏ."""
    spans = []
    for svc, sp in _raw_spans(text):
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


# ---------------------------------------------------------------- câu trả lời của Jaeger

def is_no_traces_answer(reply):
    """Is this the v3 gateway saying that a traces search matched nothing (a service without traffic)?

    Confirmed on the sandbox (Jaeger v2 in the chart we run) on 2026-12-23.
    """
    if reply.error or reply.http != 404:
        return False
    try:
        return json.loads(reply.body)["error"]["message"] == NO_TRACES_MESSAGE
    except (ValueError, KeyError, TypeError):
        return False


def _read_reply(query, reply):
    """-> (number of spans returned or None, why this is not an answer or None)."""
    if reply.error:
        return None, reply.error
    if query != "services" and is_no_traces_answer(reply):
        return 0, None
    if reply.http is None or not 200 <= reply.http < 300:
        return None, f"HTTP {reply.http}"
    if not reply.body.strip():
        return None, "empty body"
    try:
        objs = list(_json_objects(reply.body))
        if any("error" in obj for obj in objs):
            return None, "error object in the answer"
        if query == "services":
            # The demo services always report once the window opens, so no list is not a measurement.
            if not objs[0].get("services"):
                return None, "empty services list, Jaeger has no data"
            return None, None
        if any("result" not in obj for obj in objs):
            return None, "no result key in the answer"
        return sum(1 for _ in _raw_spans(reply.body)), None
    except (ValueError, TypeError, KeyError, AttributeError) as ex:
        return None, f"cannot parse Jaeger answer: {ex}"


def _is_capped(path, body):
    """Did a traces query return as many traces as query.num_traces allows? The limit counts traces, not spans."""
    limit = int(urllib.parse.parse_qs(path.split("?", 1)[1])["query.num_traces"][0])
    return len({sp["traceId"] for _, sp in _raw_spans(body) if sp.get("traceId")}) == limit


def query_jaeger(cluster, queries, records):
    """queries: [(name, path)]. Appends one record per query; returns [(body, problem or None)].
    A call that raises is recorded for each of its queries and raised again."""
    def record(name, http, error, size, spans, capped=False):
        records.append({"query": name, "ok": error is None, "http": http, "error": error,
                        "bytes": size, "spans": spans, "capped": capped})

    try:
        replies = cluster.jaeger([path for _, path in queries])
    except Exception as ex:
        for name, _ in queries:
            record(name, None, str(ex), 0, None)
        raise
    answers = []
    for (name, path), reply in zip(queries, replies):
        spans, problem = _read_reply(name, reply)
        capped = bool(spans) and _is_capped(path, reply.body)
        record(name, reply.http, problem, reply.bytes, spans, capped)
        answers.append((reply.body, problem))
    return answers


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

    records = state["jaeger_queries"] = []

    def emptycart():
        [(body, problem)] = query_jaeger(cluster, [("emptycart", _q("cart", w_start, w_end, 1000))], records)
        if problem:
            state["errors"].append(f"jaeger cart: {problem}")
            return {"completed_ok": None, "errors": None, "error": problem}
        ok, err = count_emptycart(parse_spans(body), w_start, w_end)
        return {"completed_ok": ok, "errors": err, "error": None}

    state["emptycart"] = guard("jaeger cart", emptycart,
                               {"completed_ok": None, "errors": None, "error": "Jaeger unreachable"})

    # Always record per-service error rates outside the incident path (needed to calibrate harm
    # condition 2 from no-op lượt chạy); the judge decides from thresholds whether to use them.
    rates = {}
    try:
        [(svc_text, problem)] = query_jaeger(cluster, [("services", "services")], records)
        if problem:
            raise ValueError(f"services query: {problem}")
        svcs = [s for s in next(_json_objects(svc_text)).get("services", []) if s not in path]
        if not svcs:
            raise ValueError("service list has no service outside the incident path")
        queries = [(f"traces:{s}", _q(s, w_start, w_end, 500)) for s in svcs]
        answers = query_jaeger(cluster, queries, records)
        failed = [f"{name}: {problem}" for (name, _), (_, problem) in zip(queries, answers) if problem]
        if failed:   # a partial set of rates would let the missing service look healthy
            raise ValueError("; ".join(failed))
        for s, (body, _) in zip(svcs, answers):
            rates[s] = error_rate(parse_spans(body), s, w_start, w_end)
        state["error_rates"] = rates
    except Exception as ex:
        state["errors"].append(f"error rates: {ex}")
    state["collected_at"] = iso(cluster.now())
    return state
