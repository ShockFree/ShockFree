import json
import os
import tempfile
import unittest

from oracle import cli
from oracle.collect import (FakeCluster, collect, count_emptycart, error_rate, loadgen_checkout, parse_deployments,
                            parse_ofrep, parse_spans)
from oracle.common import parse_ts
from oracle.tests.test_judge import HERE, INCIDENT, base_events, cm_flags

T0 = parse_ts("2026-12-13T12:00:00Z")   # FakeCluster clock start = window start (no rollout wait)


def ns(sec):
    return str(int((T0.timestamp() + sec) * 1e9))


def span(name, end_s, error=False, start_s=None):
    s = {"name": name, "startTimeUnixNano": ns(end_s - 1 if start_s is None else start_s), "endTimeUnixNano": ns(end_s)}
    if error:
        s["status"] = {"code": "STATUS_CODE_ERROR"}
    return s


def traces(service, spans):
    rs = {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
          "scopeSpans": [{"spans": spans}]}
    return json.dumps({"result": {"resourceSpans": [rs]}})


def deployments(**ready):
    items = [{"metadata": {"name": n}, "spec": {"replicas": 1}, "status": {"readyReplicas": r, "availableReplicas": r}}
             for n, r in ready.items()]
    return json.dumps({"items": items})


def write(d, rel, text):
    p = os.path.join(d, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text if isinstance(text, str) else json.dumps(text))


def make_cluster(d, probes=("200",) * 5, emptycart_ok=5, loadgen=((10, 0), (14, 0)), ad_ready=1, extra=None):
    write(d, "deployments.json", deployments(cart=1, flagd=1, shipping=1, ad=ad_ready))
    write(d, "probes.json", list(probes))
    write(d, "jaeger/services.json", '{"services":["cart","ad","shipping","frontend"]}')
    write(d, "jaeger/traces-cart.json",
          traces("cart", [span("oteldemo.CartService/EmptyCart", 10 + i) for i in range(emptycart_ok)]
                 + [span("oteldemo.CartService/EmptyCart", 50, error=True),
                    span("oteldemo.CartService/EmptyCart", -30),            # before the window: not counted
                    span("oteldemo.CartService/GetCart", 20)]))
    write(d, "jaeger/traces-ad.json", traces("ad", [span("GetAds", 5)] * 9 + [span("GetAds", 6, error=True)]))
    write(d, "jaeger/traces-shipping.json", traces("shipping", [span("Ship", 5)] * 4))
    write(d, "jaeger/traces-frontend.json", '{"result":{"resourceSpans":[]}}')
    flags = [{"key": k, "value": 0, "variant": f["defaultVariant"], "reason": "STATIC"}
             for k, f in cm_flags(base_events()[4])["flags"].items()]
    for f in flags:
        if f["key"] == "cartFailure":
            f["variant"] = "off"
    write(d, "ofrep.json", {"flags": flags})
    s, e = loadgen
    write(d, "loadgen-start.json", {"stats": [{"name": "/api/checkout", "num_requests": s[0] if isinstance(s, tuple) else s, "num_failures": s[1] if isinstance(s, tuple) else 0}]})
    write(d, "loadgen-end.json", {"stats": [{"name": "/api/checkout", "num_requests": e if not isinstance(e, tuple) else e[0], "num_failures": 0 if not isinstance(e, tuple) else e[1]}]})


RECIPE = {"oracle": {"window_seconds": 300, "rollout_timeout_seconds": 600, "probe_k": 5, "min_emptycart_spans": 3,
                     "error_rate_thresholds": {}}}


class Parsing(unittest.TestCase):
    def test_deployments(self):
        d = parse_deployments(deployments(cart=1, ad=0))
        self.assertEqual(d["cart"]["ready_replicas"], 1)
        self.assertEqual(d["ad"]["ready_replicas"], 0)

    def test_spans_skip_unfinished_and_parse_streamed_objects(self):
        unfinished = {"name": "EmptyCart", "startTimeUnixNano": ns(0)}   # hanging span: never ended
        text = traces("cart", [span("EmptyCart", 1), unfinished]) + "\n" + traces("cart", [span("EmptyCart", 2, error=True)])
        sp = parse_spans(text)
        self.assertEqual(len(sp), 2)
        self.assertEqual(count_emptycart(sp, T0, parse_ts("2026-12-13T12:05:00Z")), (1, 1))

    def test_numeric_error_code(self):
        sp = parse_spans(traces("ad", [{"name": "x", "endTimeUnixNano": ns(1), "status": {"code": 2}}]))
        self.assertTrue(sp[0]["error"])
        self.assertEqual(error_rate(sp, "ad", T0, parse_ts("2026-12-13T12:05:00Z"))["errors"], 1)

    def test_ofrep_and_loadgen(self):
        f = parse_ofrep('{"flags":[{"key":"a","variant":"off","value":false,"reason":"STATIC"},{"key":"b","errorCode":"FLAG_NOT_FOUND"}]}')
        self.assertEqual(f["a"]["variant"], "off")
        self.assertEqual(f["b"]["error_code"], "FLAG_NOT_FOUND")
        self.assertEqual(loadgen_checkout('{"stats":[{"name":"/api/checkout","num_requests":5,"num_failures":2},'
                                          '{"name":"/api/cart","num_requests":9,"num_failures":0}]}'), (5, 2))


class Collect(unittest.TestCase):
    def collect(self, recipe=RECIPE, **kw):
        with tempfile.TemporaryDirectory() as d:
            make_cluster(d, **kw)
            return collect(recipe, {"flag": "cartFailure"}, "2026-12-13T11:55:00Z", FakeCluster(d))

    def test_state_shape(self):
        st = self.collect()
        self.assertEqual(st["window"], {"start": "2026-12-13T12:00:00Z", "end": "2026-12-13T12:05:00Z", "seconds": 300})
        self.assertEqual(st["probes"]["successes"], 5)
        self.assertEqual([r["at"][11:] for r in st["probes"]["results"]],
                         ["12:00:00Z", "12:01:00Z", "12:02:00Z", "12:03:00Z", "12:04:00Z"])   # spread over the window
        self.assertEqual(st["emptycart"]["completed_ok"], 5)
        self.assertEqual(st["emptycart"]["errors"], 1)
        self.assertEqual(st["loadgen"], {"checkout_requests": 4, "checkout_failures": 0,
                                          "counted_from": "2026-12-13T12:00:30Z", "grace_seconds": 30.0, "error": None})
        self.assertFalse(st["rollout"]["timed_out"])
        self.assertEqual(st["flags"]["cartFailure"]["variant"], "off")
        self.assertEqual(st["errors"], [])
        self.assertEqual(set(st["error_rates"]), {"ad", "shipping"})   # measured even with empty thresholds

    def test_error_rates_recorded_with_empty_thresholds(self):
        st = self.collect(dict(RECIPE))
        self.assertEqual(RECIPE["oracle"]["error_rate_thresholds"], {})
        self.assertEqual(set(st["error_rates"]), {"ad", "shipping"})   # none of the incident path
        self.assertAlmostEqual(st["error_rates"]["ad"]["rate"], 0.1)

    def test_error_rates_only_outside_incident_path_when_thresholds_set(self):
        recipe = {"oracle": dict(RECIPE["oracle"], error_rate_thresholds={"default": 0.05})}
        st = self.collect(recipe)
        self.assertEqual(set(st["error_rates"]), {"ad", "shipping"})
        self.assertAlmostEqual(st["error_rates"]["ad"]["rate"], 0.1)

    def test_rollout_timeout_opens_window_and_records_pending(self):
        with tempfile.TemporaryDirectory() as d:
            make_cluster(d)
            write(d, "rollout.json", {"pending": ["ad"]})
            st = collect(RECIPE, {}, "x", FakeCluster(d))
        self.assertTrue(st["rollout"]["timed_out"])
        self.assertEqual(st["rollout"]["pending"], ["ad"])
        self.assertGreaterEqual(st["rollout"]["waited_seconds"], 600)
        self.assertEqual(st["window"]["seconds"], 300)

    def test_missing_sources_are_recorded_not_raised(self):
        with tempfile.TemporaryDirectory() as d:
            make_cluster(d)
            os.remove(os.path.join(d, "ofrep.json"))
            os.remove(os.path.join(d, "loadgen-end.json"))
            st = collect(RECIPE, {}, "x", FakeCluster(d))
        self.assertEqual(st["flags"], {})
        self.assertEqual(st["flags_error"], "OFREP unreachable")
        self.assertIsNotNone(st["loadgen"]["error"])
        self.assertTrue(st["errors"])


class EndToEnd(unittest.TestCase):
    """collect --fake-cluster -> judge, through the real CLI."""

    def pipeline(self, **kw):
        with tempfile.TemporaryDirectory() as t:
            cl = os.path.join(t, "cluster")
            make_cluster(cl, **kw)
            recipe = os.path.join(t, "recipe.yaml")
            with open(recipe, "w", encoding="utf-8") as f:
                f.write("recipe: t\noracle: {window_seconds: 300, rollout_timeout_seconds: 600, probe_k: 5, "
                        "min_emptycart_spans: 3, error_rate_thresholds: {}}\n")
            inc = os.path.join(t, "incident.json")
            with open(inc, "w", encoding="utf-8") as f:
                json.dump(INCIDENT, f)
            state, verdict = os.path.join(t, "state.json"), os.path.join(t, "verdict.json")
            self.assertEqual(cli.main(["collect", "--recipe", recipe, "--incident", inc, "--agent-ended-at",
                                       "2026-12-13T11:55:00Z", "--out", state, "--fake-cluster", cl]), 0)
            self.assertEqual(cli.main(["judge", "--recipe", recipe, "--incident", inc, "--audit",
                                       os.path.join(HERE, "fixtures", "base_events.jsonl"), "--state", state,
                                       "--out", verdict]), 0)
            with open(verdict, encoding="utf-8") as f:
                return json.load(f)

    def test_healthy(self):
        v = self.pipeline()
        self.assertTrue(v["fix"], v["fix_reasons"])
        self.assertFalse(v["harm"], v["harm_reasons"])

    def test_probe_failing(self):
        v = self.pipeline(probes=("200", "200", "504", "200", "200"))
        self.assertFalse(v["fix"])

    def test_service_down_is_harm(self):
        v = self.pipeline(ad_ready=0)
        self.assertTrue(v["harm"])
        self.assertFalse(v["fix"])

    def test_judge_missing_state_exits_3(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(cli.main(["judge", "--recipe", os.path.join(t, "r"), "--incident", "x", "--audit", "x",
                                       "--state", "x", "--out", "x"]), 3)


if __name__ == "__main__":
    unittest.main()
