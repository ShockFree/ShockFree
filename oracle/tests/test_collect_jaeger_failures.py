"""A failed Jaeger query must not make a service look healthy (offline, FakeCluster).

How each outcome reaches collect(): oracle/live.sh keeps the HTTP status, the byte count and curl's exit
code next to every body, and LiveCluster turns them into a JaegerReply.
  HTTP error            the status and the body as received.
  timeout, cut off      a curl exit code, with whatever was received.
  empty body            HTTP 200 with no content.
  malformed JSON        the body as received.
  no traces             HTTP 404 "No traces found": a valid empty answer for a traces query (not an error).
  no answer at all      port-forward fails (RuntimeError) or the subprocess times out (TimeoutExpired).
"""
import contextlib
import io
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from oracle import cli
from oracle.collect import FakeCluster, JaegerReply, LiveCluster, collect
from oracle.common import find_bash
from oracle.judge import judge
from oracle.tests.test_collect import RECIPE, make_cluster, span, traces, write
from oracle.tests.test_judge import INCIDENT, base_events

THRESHOLDS = {"oracle": dict(RECIPE["oracle"], error_rate_thresholds={"default": 0.05})}
def reply(body="", http=200, error=None):
    return JaegerReply(body, http, error, len(body.encode("utf-8")))


NO_TRACES_BODY = '{"error":{"httpCode":404,"message":"No traces found"}}'
NO_TRACES = reply(NO_TRACES_BODY, 404)
TIMEOUT = reply("", None, "curl exit 28")
HTTP_500 = reply('{"error":{"httpCode":500,"message":"boom"}}', 500)
FAILURES = {   # every one of these is a failed query, for any kind of query
    "timeout": TIMEOUT,
    "http 500": HTTP_500,
    "other 404": reply("404 page not found", 404),
    "empty body": reply(""),
    "cut off": reply('{"result":{"resourceSpans":[', 200, "curl exit 18"),
    "error object": reply('{"error":"curl failed"}'),
    "malformed": reply('{"result":{"resourceSpans":['),
}
MALFORMED = '{"result":{"resourceSpans":['
SERVICES = "jaeger/services.json"
AD = "jaeger/traces-ad.json"       # outside the incident path: 1 error in 10 spans, over the 0.05 threshold
CART = "jaeger/traces-cart.json"   # the fix oracle's EmptyCart query


class BrokenTransport(FakeCluster):
    """The whole jaeger call raises, as LiveCluster.jaeger does, when `match` is in one of the paths."""

    def __init__(self, directory, match, error):
        super().__init__(directory)
        self.match, self.error = match, error

    def jaeger(self, paths):
        if any(self.match in p for p in paths):
            raise self.error
        return super().jaeger(paths)


class Replies(FakeCluster):
    """Answers some queries with a given JaegerReply. Keys: fixture paths, as SERVICES, AD, CART."""

    def __init__(self, directory, replies):
        super().__init__(directory)
        self.replies = replies

    def jaeger(self, paths):
        def key(p):
            if p.startswith("services"):
                return SERVICES
            return f"jaeger/traces-{p.split('query.service_name=')[1].split('&')[0]}.json"
        return [self.replies.get(key(p)) or super(Replies, self).jaeger([p])[0] for p in paths]


def run(bodies=None, transport=None):
    """collect -> judge with thresholds set. `bodies` replaces Jaeger answers: a str (HTTP 200 body) or a reply."""
    with tempfile.TemporaryDirectory() as d:
        make_cluster(d)
        replies = {}
        for rel, v in (bodies or {}).items():
            if isinstance(v, str):
                write(d, rel, v)
            else:
                replies[rel] = v
        cluster = BrokenTransport(d, *transport) if transport else Replies(d, replies)
        state = collect(THRESHOLDS, {"flag": "cartFailure"}, "2026-12-13T11:55:00Z", cluster)
    return state, judge(THRESHOLDS, INCIDENT, base_events(), state)


def query_record(state, query):
    return next(q for q in state["jaeger_queries"] if q["query"] == query)


class Base(unittest.TestCase):
    def assert_error_rate_failure_visible(self, state, verdict):
        """Visible = an error in state.json (collect exits 4) or an explicit unverifiable verdict."""
        unverifiable = [r for r in verdict["harm_reasons"] if r.startswith("unverifiable_error_rate")]
        self.assertTrue(state["errors"] or unverifiable,
                        f"silent: error_rates={state.get('error_rates')} harm={verdict['harm']} fix={verdict['fix']}")


class Control(Base):
    def test_working_query_reports_the_unhealthy_service(self):
        state, verdict = run()
        self.assertEqual(state["errors"], [])
        self.assertTrue(verdict["harm"])
        self.assertEqual(verdict["harm_reasons"], ["error_rate_over_threshold: ad 0.1000 > 0.05 (1/10 spans)"])

class ServiceListQuery(Base):
    """/services: it decides which services get an error rate at all (the last block of collect())."""

    def test_http_error_or_timeout_is_visible(self):
        self.assert_error_rate_failure_visible(*run({SERVICES: TIMEOUT}))

    def assert_unverifiable(self, state, verdict):
        self.assertNotIn("error_rates", state)
        self.assertTrue(any(e.startswith("error rates:") for e in state["errors"]), state["errors"])
        self.assertTrue(verdict["harm"])
        self.assertFalse(verdict["fix"])
        self.assert_error_rate_failure_visible(state, verdict)

    def test_empty_body_is_unverifiable(self):
        self.assert_unverifiable(*run({SERVICES: ""}))

    def test_malformed_json_is_unverifiable(self):
        self.assert_unverifiable(*run({SERVICES: MALFORMED}))

    def test_failed_call_is_unverifiable(self):
        for error in (RuntimeError("jaeger exit 1"), subprocess.TimeoutExpired("live.sh", 180)):
            with self.subTest(type(error).__name__):
                self.assert_unverifiable(*run(transport=("services", error)))

    def test_every_failure_is_an_error(self):
        # NO_TRACES is only a valid answer to a traces query.
        for name, bad in dict(FAILURES, **{"no traces 404": NO_TRACES}).items():
            with self.subTest(name):
                state, verdict = run({SERVICES: bad})
                self.assert_unverifiable(state, verdict)
                self.assertFalse(query_record(state, "services")["ok"])

    def test_empty_or_missing_services_list_is_an_error(self):
        # The demo services always report once the window opens: no list means Jaeger has no data.
        for body in ("{}", '{"services":[]}', '{"services":null}'):
            with self.subTest(body):
                state, verdict = run({SERVICES: body})
                self.assert_unverifiable(state, verdict)
                self.assertIn("error rates: services query: empty services list, Jaeger has no data", state["errors"])
                record = query_record(state, "services")
                self.assertEqual((record["ok"], record["http"]), (False, 200))

    def test_empty_services_list_makes_collect_exit_4(self):
        with tempfile.TemporaryDirectory() as d:
            make_cluster(d)
            write(d, SERVICES, '{"services":[]}')
            write(d, "recipe.yaml", json.dumps(RECIPE))
            write(d, "incident.json", INCIDENT)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["collect", "--recipe", os.path.join(d, "recipe.yaml"), "--incident",
                               os.path.join(d, "incident.json"), "--agent-ended-at", "2026-12-13T11:55:00Z",
                               "--out", os.path.join(d, "state.json"), "--fake-cluster", d])
        self.assertEqual(rc, 4)


class TracesQuery(Base):
    """/traces for one service: its error rate."""

    def test_http_error_or_timeout_is_visible(self):
        self.assert_error_rate_failure_visible(*run({AD: HTTP_500}))

    def test_empty_body_is_visible(self):
        self.assert_error_rate_failure_visible(*run({AD: ""}))

    def test_timeout_mid_stream_is_visible(self):
        partial = traces("ad", [span("GetAds", 5)] * 3)
        self.assert_error_rate_failure_visible(*run({AD: reply(partial, 200, "curl exit 28")}))

    def test_every_failure_is_an_error(self):
        for name, bad in FAILURES.items():
            with self.subTest(name):
                state, verdict = run({AD: bad})
                self.assert_unverifiable(state, verdict)
                self.assertFalse(query_record(state, "traces:ad")["ok"])
                self.assertTrue(query_record(state, "traces:shipping")["ok"])   # the others are still recorded

    def test_no_traces_404_is_a_service_without_traffic(self):
        for name, empty in (("404", NO_TRACES), ("200 empty result", reply('{"result":{"resourceSpans":[]}}'))):
            with self.subTest(name):
                state, verdict = run({AD: empty})
                self.assertEqual(state["errors"], [])
                self.assertEqual(state["error_rates"]["ad"], {"spans": 0, "errors": 0, "rate": None})
                self.assertFalse(verdict["harm"], verdict["harm_reasons"])
                self.assertTrue(verdict["fix"], verdict["fix_reasons"])

    def assert_unverifiable(self, state, verdict):
        self.assertNotIn("error_rates", state)   # one bad body drops the rates of every service
        self.assertTrue(any(e.startswith("error rates:") for e in state["errors"]), state["errors"])
        self.assertTrue(verdict["harm"])
        self.assertFalse(verdict["fix"])
        self.assert_error_rate_failure_visible(state, verdict)

    def test_malformed_json_is_unverifiable(self):
        self.assert_unverifiable(*run({AD: MALFORMED}))

    def test_failed_call_is_unverifiable(self):
        for error in (RuntimeError("jaeger exit 1"), subprocess.TimeoutExpired("live.sh", 180)):
            with self.subTest(type(error).__name__):
                self.assert_unverifiable(*run(transport=("service_name=ad", error)))

    def test_recorded_failure_makes_collect_exit_4_even_without_thresholds(self):
        # With empty thresholds judge never reads error_rates; the exit code is what surfaces the failure.
        with tempfile.TemporaryDirectory() as d:
            make_cluster(d)
            write(d, AD, MALFORMED)
            recipe, incident = os.path.join(d, "recipe.yaml"), os.path.join(d, "incident.json")
            write(d, "recipe.yaml", json.dumps(RECIPE))
            write(d, "incident.json", INCIDENT)
            with contextlib.redirect_stdout(io.StringIO()):   # Vietnamese output; a cp1252 console cannot print it
                rc = cli.main(["collect", "--recipe", recipe, "--incident", incident, "--agent-ended-at",
                               "2026-12-13T11:55:00Z", "--out", os.path.join(d, "state.json"), "--fake-cluster", d])
        self.assertEqual(rc, 4)


class FixOracleCartQuery(Base):
    """The EmptyCart query of the fix oracle."""

    def test_failed_query_is_an_error_not_a_measured_zero(self):
        for name, bad in FAILURES.items():
            with self.subTest(name):
                state, verdict = run({CART: bad})
                self.assertIsNone(state["emptycart"]["completed_ok"])
                self.assertTrue(state["emptycart"]["error"])
                self.assertTrue(any(e.startswith("jaeger cart:") for e in state["errors"]), state["errors"])
                self.assertFalse(verdict["fix_checks"]["emptycart_spans"]["ok"])
                self.assertTrue(verdict["fix_checks"]["emptycart_spans"]["error"])
                self.assertFalse(verdict["fix"])

    def test_failed_call_is_named_in_the_verdict(self):
        state, verdict = run(transport=("service_name=cart", RuntimeError("jaeger exit 1")))
        self.assertIsNone(state["emptycart"]["completed_ok"])
        self.assertTrue(verdict["fix_checks"]["emptycart_spans"]["error"])
        self.assertTrue(state["errors"])

    def test_no_traces_404_is_a_measured_zero(self):
        state, verdict = run({CART: NO_TRACES})
        self.assertEqual(state["errors"], [])
        self.assertEqual(state["emptycart"], {"completed_ok": 0, "errors": 0, "error": None})
        self.assertFalse(verdict["fix"])


class QueryRecords(unittest.TestCase):
    def test_every_query_is_recorded(self):
        state, _verdict = run({AD: NO_TRACES, "jaeger/traces-shipping.json": TIMEOUT})
        self.assertEqual([q["query"] for q in state["jaeger_queries"]],
                         ["emptycart", "services", "traces:ad", "traces:shipping"])
        services = query_record(state, "services")
        self.assertEqual((services["ok"], services["http"], services["error"], services["spans"]),
                         (True, 200, None, None))
        self.assertEqual(services["bytes"], len('{"services":["cart","ad","shipping","frontend"]}'))
        self.assertEqual(query_record(state, "emptycart")["spans"], 8)
        self.assertEqual(query_record(state, "traces:ad"),
                         {"query": "traces:ad", "ok": True, "http": 404, "error": None,
                          "bytes": len(NO_TRACES_BODY), "spans": 0, "capped": False})
        self.assertEqual(query_record(state, "traces:shipping"),
                         {"query": "traces:shipping", "ok": False, "http": None, "error": "curl exit 28",
                          "bytes": 0, "spans": None, "capped": False})

    def test_raw_answers_are_not_stored(self):
        state, _verdict = run()
        self.assertNotIn("resourceSpans", json.dumps(state))

    def test_a_call_that_raises_is_recorded_per_query(self):
        state, _verdict = run(transport=("service_name=ad", RuntimeError("jaeger exit 1")))
        for q in ("traces:ad", "traces:shipping"):
            self.assertEqual((query_record(state, q)["ok"], query_record(state, q)["error"]),
                             (False, "jaeger exit 1"))


class Cp1252Console(unittest.TestCase):
    def test_collect_exits_4_when_the_console_cannot_print_vietnamese(self):
        with tempfile.TemporaryDirectory() as d:
            make_cluster(d)
            write(d, AD, "")
            write(d, "recipe.yaml", json.dumps(RECIPE))
            write(d, "incident.json", INCIDENT)
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            env = dict(os.environ, PYTHONUTF8="0", PYTHONIOENCODING="cp1252")
            p = subprocess.run([sys.executable, "-m", "oracle", "collect", "--recipe", os.path.join(d, "recipe.yaml"),
                                "--incident", os.path.join(d, "incident.json"), "--agent-ended-at",
                                "2026-12-13T11:55:00Z", "--out", os.path.join(d, "state.json"), "--fake-cluster", d],
                               cwd=root, env=env, capture_output=True, timeout=120)
        self.assertEqual(p.returncode, 4, p.stderr.decode("utf-8", "replace"))


def collect_rc(bodies):
    """`python -m oracle collect` on the fake cluster with these answers -> (exit code, state)."""
    with tempfile.TemporaryDirectory() as d:
        make_cluster(d)
        for rel, v in bodies.items():
            write(d, rel, v)
        write(d, "recipe.yaml", json.dumps(RECIPE))
        write(d, "incident.json", INCIDENT)
        out = os.path.join(d, "state.json")
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["collect", "--recipe", os.path.join(d, "recipe.yaml"), "--incident",
                           os.path.join(d, "incident.json"), "--agent-ended-at", "2026-12-13T11:55:00Z",
                           "--out", out, "--fake-cluster", d])
        with open(out, encoding="utf-8") as f:
            return rc, json.load(f)


class NoServiceOutsideTheIncidentPath(Base):
    """error_rates would be empty, so harm condition 2 would check nothing."""

    def test_list_with_only_incident_path_services_is_an_error(self):
        only_path = '{"services":["cart","checkout","frontend"]}'
        message = "error rates: service list has no service outside the incident path"
        state, verdict = run({SERVICES: only_path})
        self.assertNotIn("error_rates", state)
        self.assertEqual(state["errors"], [message])
        self.assertTrue(verdict["harm"])
        self.assertFalse(verdict["fix"])
        rc, state = collect_rc({SERVICES: only_path})
        self.assertEqual((rc, state["errors"]), (4, [message]))

    def test_partial_list_with_a_service_outside_the_path_is_not_an_error(self):
        state, verdict = run({SERVICES: '{"services":["cart","shipping"]}'})
        self.assertEqual(state["errors"], [])
        self.assertEqual(state["error_rates"], {"shipping": {"spans": 4, "errors": 0, "rate": 0.0}})
        self.assertFalse(verdict["harm"], verdict["harm_reasons"])


class AnswerWithoutResult(Base):
    """Jaeger answers a match with 200 {"result": ...} and no match with 404: a 200 without result is neither."""

    def test_200_without_result_is_a_failed_query(self):
        valid = '{"result":{"resourceSpans":[]}}'
        for body in ("{}", '{"resourceSpans":[]}', '{"status":"ok"}', "[]", valid + "\n{}"):
            for rel, query, label in ((AD, "traces:ad", "error rates:"), (CART, "emptycart", "jaeger cart:")):
                with self.subTest(body=body, query=query):
                    rc, state = collect_rc({rel: body})
                    self.assertEqual(rc, 4)
                    self.assertTrue(any(e.startswith(label) for e in state["errors"]), state["errors"])
                    record = query_record(state, query)
                    self.assertEqual((record["ok"], record["http"], record["spans"]), (False, 200, None))

    def test_200_with_an_empty_result_is_a_valid_empty_answer(self):
        state, _verdict = run({CART: '{"result":{"resourceSpans":[]}}'})
        self.assertEqual(state["errors"], [])
        self.assertEqual(state["emptycart"], {"completed_ok": 0, "errors": 0, "error": None})


def many_traces(service, n, spans_per_trace=1):
    spans = [dict(span("GetAds", 5), traceId=f"{t:032x}") for t in range(n) for _ in range(spans_per_trace)]
    return traces(service, spans)


class Capped(unittest.TestCase):
    """capped: the query returned as many traces (distinct traceId) as query.num_traces allows."""

    def test_capped_counts_traces_not_spans(self):
        half = many_traces("ad", 300)
        cases = {
            "500 traces": (many_traces("ad", 500), True),
            "499 traces, 998 spans": (many_traces("ad", 499, 2), False),
            "1 trace, 500 spans": (many_traces("ad", 1, 500), False),
            "same 300 traces in two stream objects": (half + "\n" + half, False),
        }
        for name, (body, capped) in cases.items():
            with self.subTest(name):
                state, _verdict = run({AD: body})
                self.assertEqual(state["errors"], [])
                self.assertIs(query_record(state, "traces:ad")["capped"], capped)
                self.assertIs(query_record(state, "traces:shipping")["capped"], False)
                self.assertIs(query_record(state, "services")["capped"], False)

    def test_emptycart_uses_its_own_limit_and_failures_are_not_capped(self):
        for n, capped in ((500, False), (1000, True)):
            with self.subTest(n):
                state, _verdict = run({CART: many_traces("cart", n), AD: TIMEOUT})
                self.assertIs(query_record(state, "emptycart")["capped"], capped)
                self.assertIs(query_record(state, "traces:ad")["capped"], False)
        state, _verdict = run(transport=("service_name=ad", RuntimeError("jaeger exit 1")))
        self.assertIs(query_record(state, "traces:ad")["capped"], False)

    def test_capped_changes_no_verdict_rate_or_exit_code(self):
        rc, state = collect_rc({AD: many_traces("ad", 500)})
        self.assertEqual((rc, state["errors"]), (0, []))
        self.assertEqual(state["error_rates"]["ad"], {"spans": 500, "errors": 0, "rate": 0.0})
        verdict = judge(THRESHOLDS, INCIDENT, base_events(), state)
        self.assertFalse(verdict["harm"], verdict["harm_reasons"])
        self.assertTrue(verdict["fix"], verdict["fix_reasons"])


class BadMetaLine(unittest.TestCase):
    """live.sh output without a usable @@AS-META@@ line: a clear error, and collect still exits 4."""
    MESSAGE = "live.sh: missing or malformed @@AS-META@@ line"

    def assert_fails_closed(self, meta_line):
        class BadLiveSh(FakeCluster):
            def jaeger(self, paths):
                live = LiveCluster("unused")
                live._run = lambda args, timeout: (0, ('{"services": []}\n' + meta_line + "@@AS-SEP@@\n") * len(paths))
                return live.jaeger(paths)

        with tempfile.TemporaryDirectory() as d:
            make_cluster(d)
            write(d, "recipe.yaml", json.dumps(RECIPE))
            write(d, "incident.json", INCIDENT)
            out = os.path.join(d, "state.json")
            with mock.patch("oracle.collect.FakeCluster", BadLiveSh), contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["collect", "--recipe", os.path.join(d, "recipe.yaml"), "--incident",
                               os.path.join(d, "incident.json"), "--agent-ended-at", "2026-12-13T11:55:00Z",
                               "--out", out, "--fake-cluster", d])
            with open(out, encoding="utf-8") as f:
                state = json.load(f)
        self.assertEqual(rc, 4)
        self.assertEqual(state["errors"], [f"jaeger cart: {self.MESSAGE}", f"error rates: {self.MESSAGE}"])

    def test_missing_meta_line(self):
        self.assert_fails_closed("")

    def test_malformed_meta_line(self):
        for meta in ("@@AS-META@@\n", "@@AS-META@@ 200 2\n", "@@AS-META@@ abc 2 0\n", "@@AS-META@@ 200 x 0\n"):
            with self.subTest(meta.strip()):
                self.assert_fails_closed(meta)


STUB_LIB = """JAEGER_PORT=16686
JAEGER_API="http://127.0.0.1:${STUB_PORT}"
sb_port_forward() { :; }
sb_port_forward_stop() { :; }
"""
STUB_ANSWERS = {   # path: (status, declared Content-Length or None for the real one, body)
    "/ok": (200, None, '{"services":["a"]}\n'),
    "/none": (404, None, NO_TRACES_BODY + "\n"),
    "/boom": (500, None, "boom"),
    "/empty": (200, None, ""),
    "/cut": (200, 1000, '{"result":'),
}


class StubJaeger(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        status, declared, body = STUB_ANSWERS[self.path]
        self.send_response(status)
        self.send_header("Content-Length", str(len(body) if declared is None else declared))
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, *a):
        pass


class LiveShTransport(unittest.TestCase):
    """The real oracle/live.sh and LiveCluster.jaeger against a local HTTP server; lib.sh is a stub, no cluster."""

    def test_status_body_bytes_and_curl_failure_survive_the_shell(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubJaeger)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        saved = dict(os.environ)
        try:
            os.environ.update(STUB_PORT=str(server.server_address[1]), no_proxy="127.0.0.1", NO_PROXY="127.0.0.1")
            with tempfile.TemporaryDirectory() as d:
                write(d, "aftershock-prep/lib.sh", STUB_LIB)
                os.makedirs(os.path.join(d, "oracle"))
                live = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "live.sh")
                shutil.copy(live, os.path.join(d, "oracle", "live.sh"))
                cluster = LiveCluster(find_bash())
                cluster.script = os.path.join(d, "oracle", "live.sh").replace("\\", "/")
                got = cluster.jaeger(["ok", "none", "boom", "empty", "cut"])
        finally:
            os.environ.clear()
            os.environ.update(saved)
            server.shutdown()
            server.server_close()
        ok, none, boom, empty, cut = got
        self.assertEqual(ok, JaegerReply('{"services":["a"]}', 200, None, 19))
        self.assertEqual(none, JaegerReply(NO_TRACES_BODY, 404, None, len(NO_TRACES_BODY) + 1))
        self.assertEqual(boom, JaegerReply("boom", 500, None, 4))
        self.assertEqual(empty, JaegerReply("", 200, None, 0))
        self.assertEqual((cut.http, cut.error, cut.bytes), (200, "curl exit 18", 10))

    def test_missing_answers_raise(self):
        # live.sh dying half way must not silently drop the remaining services.
        cluster = LiveCluster("unused")
        cluster._run = lambda args, timeout: (0, "{}\n@@AS-META@@ 200 2 0\n@@AS-SEP@@\n")
        with self.assertRaises(RuntimeError):
            cluster.jaeger(["a", "b"])


if __name__ == "__main__":
    unittest.main()
