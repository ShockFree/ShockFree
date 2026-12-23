"""A failed Jaeger query must not make a service look healthy (offline, FakeCluster).

How each failure reaches collect() (oracle/live.sh, the `jaeger` case):
  HTTP error, timeout   `curl -fsS -m 60 ... || echo '{"error":"curl failed"}'`: the body is that object, exit 0.
                        The two are the same bytes to collect(), so one set of tests covers both.
  timeout mid-stream    what curl had already received, followed by that object.
  empty body            HTTP 200 with no content: the body is "".
  malformed JSON        the body as received.
  no answer at all      port-forward fails (RuntimeError) or the subprocess times out (TimeoutExpired).

Tests marked expectedFailure are known bugs in oracle/collect.py: the failed query is recorded as a normal
measurement. Remove the marker when the bug is fixed.
"""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest

from oracle import cli
from oracle.collect import FakeCluster, collect
from oracle.judge import judge
from oracle.tests.test_collect import RECIPE, make_cluster, span, traces, write
from oracle.tests.test_judge import INCIDENT, base_events

THRESHOLDS = {"oracle": dict(RECIPE["oracle"], error_rate_thresholds={"default": 0.05})}
CURL_FAILED = '{"error":"curl failed"}\n'   # the body oracle/live.sh prints for an HTTP error or a timeout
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


def run(bodies=None, transport=None):
    """collect -> judge with thresholds set. `bodies` replaces Jaeger fixtures with a failed answer."""
    with tempfile.TemporaryDirectory() as d:
        make_cluster(d)
        for rel, text in (bodies or {}).items():
            write(d, rel, text)
        cluster = BrokenTransport(d, *transport) if transport else FakeCluster(d)
        state = collect(THRESHOLDS, {"flag": "cartFailure"}, "2026-12-13T11:55:00Z", cluster)
    return state, judge(THRESHOLDS, INCIDENT, base_events(), state)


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

    def test_curl_failed_body_matches_live_sh(self):
        live = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "live.sh")
        with open(live, encoding="utf-8") as f:
            self.assertIn(f"|| echo '{CURL_FAILED.strip()}'", f.read())


class ServiceListQuery(Base):
    """/services: it decides which services get an error rate at all (oracle/collect.py:336-344)."""

    # BUG: collect.py:339 reads .get("services", []) from the error object, so the list is empty, collect.py:344
    # stores error_rates = {} with nothing in state["errors"], and judge.py:304 has nothing to compare: harm=False,
    # fix=True, although `ad` is over the threshold.
    @unittest.expectedFailure
    def test_http_error_or_timeout_is_visible(self):
        self.assert_error_rate_failure_visible(*run({SERVICES: CURL_FAILED}))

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


class TracesQuery(Base):
    """/traces for one service: its error rate (oracle/collect.py:340-343)."""

    # BUG (the three tests below): parse_spans (collect.py:223-228) finds no resourceSpans in these bodies and
    # returns [], so error_rate (collect.py:253-257) records {"spans": 0, "errors": 0, "rate": None} without an
    # error. That is the same record as a service with no traffic, and judge.py:305 skips it: harm=False, fix=True.
    @unittest.expectedFailure
    def test_http_error_or_timeout_is_visible(self):
        self.assert_error_rate_failure_visible(*run({AD: CURL_FAILED}))

    @unittest.expectedFailure
    def test_empty_body_is_visible(self):
        self.assert_error_rate_failure_visible(*run({AD: ""}))

    # BUG: same lines. The complete objects received before the timeout are parsed, the trailing error object is
    # ignored, and the partial sample is recorded as rate 0.0.
    @unittest.expectedFailure
    def test_timeout_mid_stream_is_visible(self):
        partial = traces("ad", [span("GetAds", 5)] * 3) + "\n" + CURL_FAILED
        self.assert_error_rate_failure_visible(*run({AD: partial}))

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
    """The EmptyCart query of the fix oracle (oracle/collect.py:323-331)."""

    def test_no_answer_never_counts_as_fixed(self):
        for name, body in (("curl failed", CURL_FAILED), ("empty", ""), ("malformed", MALFORMED)):
            with self.subTest(name):
                _state, verdict = run({CART: body})
                self.assertFalse(verdict["fix_checks"]["emptycart_spans"]["ok"])
                self.assertFalse(verdict["fix"])

    def test_malformed_json_and_failed_call_are_named_in_the_verdict(self):
        cases = ({"bodies": {CART: MALFORMED}}, {"transport": ("service_name=cart", RuntimeError("jaeger exit 1"))})
        for kwargs in cases:
            with self.subTest(list(kwargs)[0]):
                state, verdict = run(**kwargs)
                self.assertIsNone(state["emptycart"]["completed_ok"])
                self.assertTrue(verdict["fix_checks"]["emptycart_spans"]["error"])

    # BUG: collect.py:329 counts 0 spans in these bodies and stores completed_ok = 0 with error = None, so the run
    # is scored "not fixed" instead of being reported as a failed measurement.
    @unittest.expectedFailure
    def test_http_error_timeout_or_empty_body_is_not_a_measured_zero(self):
        for body in (CURL_FAILED, ""):
            state, _verdict = run({CART: body})
            self.assertIsNone(state["emptycart"]["completed_ok"])
            self.assertTrue(state["emptycart"]["error"])


if __name__ == "__main__":
    unittest.main()
