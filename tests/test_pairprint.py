#!/usr/bin/env python3
"""Pairprint tests. Standard library only: python3 -m unittest discover tests"""
import ast
import http.client
import json
import os
import re
import socket
import sys
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
import server  # noqa: E402

SNAPSHOT = {
    "payoutUsd": 44.78,
    "amountInUsd": 44.90,
    "payoutAmount": "12.345678901234",
    "settlementSeconds": 60,
    "routeRarity": 55,
}
MODELS = {
    "public": {"fixedUsd": 0.05, "proportional": 0.001},
    "basic": {"fixedUsd": 0.05, "proportional": 0.001},
    "advanced": {"fixedUsd": 0.05, "proportional": 0.001},
}


def li(**kwargs):
    return server.score_plan(SNAPSHOT, **kwargs)["linkabilityIndex"]


class Monotonicity(unittest.TestCase):
    def test_more_delay_lowers_li(self):
        scores = [li(delay_minutes=d) for d in (0, 15, 60, 240, 720)]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertLess(scores[-1], scores[0])

    def test_round_denomination_lowers_li(self):
        self.assertLess(li(denomination=True), li(denomination=False))

    def test_split_with_jitter_lowers_li(self):
        self.assertLess(li(split=4, jitter=True), li(split=1))
        self.assertLess(li(split=4, jitter=True, delay_minutes=240),
                        li(split=1, delay_minutes=240))

    def test_unjittered_split_pays_pattern_penalty(self):
        plain = server.score_plan(SNAPSHOT, split=4, jitter=False)
        jittered = server.score_plan(SNAPSHOT, split=4, jitter=True)
        self.assertGreater(plain["patternPenalty"], 0)
        self.assertEqual(jittered["patternPenalty"], 0)
        self.assertGreater(plain["linkabilityIndex"],
                           jittered["linkabilityIndex"])

    def test_address_reuse_raises_li(self):
        self.assertLess(li(address_reuse="fresh"), li(address_reuse="reused"))
        self.assertLess(li(address_reuse="reused"), li(address_reuse="known"))

    def test_mode_lowers_li_a_little(self):
        public, basic, advanced = (li(mode=m) for m in
                                   ("public", "basic", "advanced"))
        self.assertGreater(public, basic)
        self.assertGreater(basic, advanced)
        # The product's honest finding: mode alone moves LI only a few points,
        # far less than denomination plus delay.
        self.assertLess(public - advanced, 15)
        self.assertGreater(li(mode="advanced")
                           - li(mode="advanced", denomination=True,
                                delay_minutes=240),
                           public - advanced)

    def test_busier_pair_lowers_li(self):
        self.assertLess(li(lambda_scale=4.0, delay_minutes=240),
                        li(lambda_scale=0.25, delay_minutes=240))


class ScoreBounds(unittest.TestCase):
    def test_li_always_within_0_100(self):
        for split in (1, 2, 4, 8, 16):
            for delay in (0, 720, 100000):
                for reuse in ("fresh", "reused", "known"):
                    for mode in ("public", "basic", "advanced"):
                        value = li(split=split, delay_minutes=delay,
                                   address_reuse=reuse, mode=mode)
                        self.assertGreaterEqual(value, 0)
                        self.assertLessEqual(value, 100)

    def test_weights_sum_to_one(self):
        weights = server.score_plan(SNAPSHOT)["weights"]
        self.assertAlmostEqual(sum(weights.values()), 1.0)
        self.assertEqual(weights, {"amountUniqueness": 0.35,
                                   "timeWindow": 0.25,
                                   "routeRarity": 0.20,
                                   "addressReuse": 0.20})

    def test_candidate_label_mentions_n(self):
        scored = server.score_plan(SNAPSHOT, delay_minutes=240)
        self.assertRegex(scored["candidateLabel"], r"1 of \d+ candidate")


class Recommendations(unittest.TestCase):
    def test_three_presets_pareto_ordered(self):
        recs = server.recommend(SNAPSHOT, MODELS)
        presets = recs["presets"]
        self.assertEqual(len(presets), 3)
        self.assertEqual({p["name"] for p in presets},
                         {"Fastest", "Balanced", "Hardest to pair"})
        lis = [p["linkabilityIndex"] for p in presets]
        self.assertEqual(lis, sorted(lis, reverse=True))
        # No preset dominates another on LI, cost and time together.
        for a in presets:
            for b in presets:
                if a is b:
                    continue
                dominates = (
                    a["linkabilityIndex"] <= b["linkabilityIndex"]
                    and (a["extraCostUsd"] or 0) <= (b["extraCostUsd"] or 0)
                    and a["totalMinutes"] <= b["totalMinutes"]
                    and (a["linkabilityIndex"] < b["linkabilityIndex"]
                         or (a["extraCostUsd"] or 0) < (b["extraCostUsd"] or 0)
                         or a["totalMinutes"] < b["totalMinutes"]))
                self.assertFalse(dominates, f"{a['name']} dominates {b['name']}")

    def test_public_mode_never_recommended(self):
        recs = server.recommend(SNAPSHOT, MODELS)
        for preset in recs["presets"]:
            self.assertIn(preset["mode"], ("basic", "advanced"))

    def test_cost_model_from_two_quotes(self):
        full = {"amountInUsd": 100.0, "amountOutUsd": 99.0}
        quarter = {"amountInUsd": 25.0, "amountOutUsd": 24.6}
        model = server.cost_model(full, quarter)
        self.assertAlmostEqual(
            server.plan_cost_usd(model, 100.0, 1), 1.0, places=6)
        self.assertAlmostEqual(
            server.plan_cost_usd(model, 25.0, 1), 0.4, places=6)
        # Splitting pays the fixed part per chunk.
        self.assertGreater(server.plan_cost_usd(model, 100.0, 4),
                           server.plan_cost_usd(model, 100.0, 1))


class SafetyLocks(unittest.TestCase):
    def app_sources(self):
        for path in APP.rglob("*"):
            if path.is_file() and path.suffix in (".py", ".js", ".html",
                                                  ".css", ".md", ".example",
                                                  ".gitignore"):
                if path.resolve() == Path(__file__).resolve():
                    continue
                yield path

    def test_dry_locked_on_in_payload_builder(self):
        pair = server.PAIRS["bnb-wnear"]
        for mode in ("public", "basic", "advanced"):
            payload = server.build_quote_payload(pair, 10 ** 17, mode)
            self.assertIs(payload["dry"], True)
        self.assertNotIn("confidentiality",
                         server.build_quote_payload(pair, 10 ** 17, "public"))

    def test_no_dry_off_anywhere_in_app(self):
        pattern = re.compile(r"""["']?dry["']?\s*[:=]\s*(?:false|False|0)\b""")
        for path in self.app_sources():
            text = path.read_text(errors="replace")
            self.assertIsNone(pattern.search(text),
                              f"dry-off pattern found in {path}")

    def test_server_ast_has_no_dry_false_constant(self):
        tree = ast.parse((APP / "server.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "dry":
                        self.assertIsInstance(value, ast.Constant)
                        self.assertIs(value.value, True)

    def test_no_credential_material_in_app(self):
        jwt_pattern = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
        key_pattern = re.compile(r"(?i)(api[_-]?key|secret|password)\s*[:=]\s*"
                                 r"""["'][A-Za-z0-9_\-.]{16,}["']""")
        for path in self.app_sources():
            text = path.read_text(errors="replace")
            self.assertIsNone(jwt_pattern.search(text),
                              f"JWT-looking string in {path}")
            self.assertIsNone(key_pattern.search(text),
                              f"key-looking assignment in {path}")



class DenominationHonesty(unittest.TestCase):
    def test_standard_plus_remainder_sums_to_baseline(self):
        for payout in (44.94, 99.81, 100.0, 250.5, 1000.0):
            for split in (2, 3, 4, 6, 8):
                plan = server.denomination_chunks(payout, split)
                if plan is None:
                    continue
                self.assertAlmostEqual(sum(plan["chunks"]), payout, places=6)
                self.assertEqual(plan["standardCount"], split - 1)
                self.assertIn(plan["standardUsd"],
                              [float(d) for d in server.DENOMINATIONS_USD])
                self.assertFalse(plan["resized"])

    def test_preset_total_payout_matches_baseline(self):
        recs = server.recommend(SNAPSHOT, MODELS)
        for preset in recs["presets"]:
            self.assertLessEqual(abs(preset["payoutDeltaUsd"]), 0.01,
                                 preset["name"])
            self.assertAlmostEqual(preset["totalPayoutUsd"],
                                   preset["baselinePayoutUsd"], places=2)
            self.assertAlmostEqual(sum(preset["chunkPayoutsUsd"]),
                                   preset["totalPayoutUsd"], places=2)

    def test_manual_single_chunk_resize_warns(self):
        scored = server.score_plan(SNAPSHOT, split=1, denomination=True)
        self.assertGreater(abs(scored["payoutDeltaPct"]), 2.0)
        self.assertTrue(any("resizes" in w for w in scored["warnings"]))

    def test_denomination_that_does_not_fit_is_marked(self):
        scored = server.score_plan(SNAPSHOT, split=8, denomination=True)
        self.assertFalse(scored["denominationApplied"])
        self.assertTrue(any("do not fit" in w for w in scored["warnings"]))
        self.assertAlmostEqual(scored["totalPayoutUsd"],
                               scored["baselinePayoutUsd"], places=2)

    def test_chunk_below_minimum_is_marked(self):
        small = dict(SNAPSHOT, payoutUsd=20.0, amountInUsd=20.1)
        scored = server.score_plan(small, split=8)
        self.assertTrue(scored["belowMinimum"])
        self.assertTrue(any("below" in w for w in scored["warnings"]))
        recs = server.recommend(small, MODELS)
        for preset in recs["presets"]:
            self.assertFalse(preset["belowMinimum"], preset["name"])


class IntervalAndDegradation(unittest.TestCase):
    def test_li_interval_brackets_point_and_widens_with_delay(self):
        widths = []
        for delay in (0, 60, 240, 720):
            scored = server.score_plan(SNAPSHOT, delay_minutes=delay)
            interval = scored["liInterval"]
            self.assertLessEqual(interval["low"], scored["linkabilityIndex"])
            self.assertLessEqual(scored["linkabilityIndex"], interval["high"])
            widths.append(interval["high"] - interval["low"])
        self.assertGreater(widths[-1], 0)
        # Halving the arrival prior can only raise LI, doubling only lower it.
        self.assertGreaterEqual(
            li(lambda_scale=0.5, delay_minutes=240),
            li(lambda_scale=1.0, delay_minutes=240))
        self.assertGreaterEqual(
            li(lambda_scale=1.0, delay_minutes=240),
            li(lambda_scale=2.0, delay_minutes=240))

    def test_presets_carry_interval(self):
        for preset in server.recommend(SNAPSHOT, MODELS)["presets"]:
            self.assertLessEqual(preset["liInterval"]["low"],
                                 preset["linkabilityIndex"])
            self.assertLessEqual(preset["linkabilityIndex"],
                                 preset["liInterval"]["high"])

    def test_public_only_degradation_recommends_only_public(self):
        models = {"public": MODELS["public"], "basic": None, "advanced": None}
        recs = server.recommend(SNAPSHOT, models)
        self.assertTrue(recs["publicOnly"])
        self.assertEqual(recs["baselineMode"], "public")
        for preset in recs["presets"]:
            self.assertEqual(preset["mode"], "public", preset["name"])

    def test_fastest_is_locked_baseline(self):
        cheaper_advanced = dict(MODELS, advanced={"fixedUsd": 0.0,
                                                  "proportional": 0.0})
        recs = server.recommend(SNAPSHOT, cheaper_advanced)
        fastest = next(p for p in recs["presets"] if p["name"] == "Fastest")
        self.assertEqual((fastest["split"], fastest["delayMinutes"],
                          fastest["denomination"], fastest["mode"]),
                         (1, 0, False, "basic"))
        self.assertEqual(fastest["linkabilityIndex"],
                         recs["baseline"]["linkabilityIndex"])

    def test_confidential_available_is_not_a_guess(self):
        with mock.patch.dict(os.environ, {"NEAR_INTENTS_JWT": "x"}):
            self.assertTrue(server.confidential_available())
        with mock.patch.dict(os.environ, {"NEAR_INTENTS_JWT": ""}):
            self.assertFalse(server.confidential_available())
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(server.confidential_available())

    def test_eight_curated_pairs(self):
        self.assertEqual(len(server.PAIRS), 8)


class PlanExport(unittest.TestCase):
    def test_export_checklist_contents(self):
        recs = server.recommend(SNAPSHOT, MODELS)
        balanced = next(p for p in recs["presets"] if p["name"] == "Balanced")
        result = server.build_plan_export(
            SNAPSHOT, balanced, pair_label="BNB (BSC) to wNEAR (NEAR)")
        markdown = result["markdown"]
        self.assertIn("Step 1", markdown)
        self.assertIn("Dry quotes only", markdown)
        self.assertIn("does not execute", markdown)
        self.assertIn("the same as swapping all at once", markdown)
        self.assertIn(
            f"Linkability Index {balanced['linkabilityIndex']}", markdown)
        self.assertEqual(len(result["plan"]["steps"]), balanced["split"])
        self.assertAlmostEqual(
            sum(s["chunkPayoutUsd"] for s in result["plan"]["steps"]),
            result["plan"]["totalPayoutUsd"], places=2)


class UpstreamHygiene(unittest.TestCase):
    def test_deposit_address_anywhere_is_detected(self):
        self.assertTrue(server._contains_deposit_address(
            {"quote": {"nested": [{"depositAddress": "x"}]}}))
        self.assertTrue(server._contains_deposit_address(
            {"deposit_address": "x"}))
        self.assertFalse(server._contains_deposit_address(
            {"quote": {"amountOut": "1"}}))

    def test_upstream_text_is_sanitized(self):
        cleaned = server._sanitize_upstream_text(
            "<script>alert(1)</script> bad\x00 request")
        self.assertNotIn("<", cleaned)
        self.assertNotIn("\x00", cleaned)


class HttpBehaviour(unittest.TestCase):
    """Live handler tests on an ephemeral port. Upstream is mocked;
    no quote quota is touched."""

    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.conf_patch = mock.patch.object(
            server, "confidential_available", return_value=False)
        cls.conf_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.conf_patch.stop()
        cls.httpd.shutdown()

    def setUp(self):
        with server._cache_lock:
            server._cache.clear()
            server._last_analyze.clear()
            server._score_hits.clear()

    def request(self, method, path, body=None, raw=None):
        data = raw if raw is not None else (
            None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def post_json(self, path, body):
        status, _, raw = self.request("POST", path, body=body)
        return status, json.loads(raw)

    def test_security_headers_and_no_python_version(self):
        status, headers, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertNotIn("Python", headers["Server"])

    def test_broken_score_inputs_are_400_json(self):
        bad_bodies = [
            {"snapshot": {"payoutUsd": "x"}},
            {"snapshot": {"payoutUsd": 1e308}},
            {"snapshot": {"payoutUsd": -50}},
            {"snapshot": {"payoutUsd": 0}},
            {"snapshot": [1, 2]},
            {"snapshot": SNAPSHOT, "split": "x"},
            {"snapshot": SNAPSHOT, "split": 2.5},
            {"snapshot": SNAPSHOT, "split": True},
            {"snapshot": SNAPSHOT, "delayMinutes": "x"},
            {"snapshot": SNAPSHOT, "lambdaScale": "x"},
            {"snapshot": SNAPSHOT, "mode": "stealth"},
            {"snapshot": SNAPSHOT, "addressReuse": "bogus"},
            {"snapshot": SNAPSHOT, "denomination": "yes"},
            {"snapshot": SNAPSHOT, "costModels": "x"},
            {"snapshot": SNAPSHOT, "costModels": {"basic": {"fixedUsd": "x",
                                                            "proportional": 0}}},
            {"snapshot": dict(SNAPSHOT, routeRarity=1e9)},
        ]
        for body in bad_bodies:
            status, payload = self.post_json("/api/score", body)
            self.assertEqual(status, 400, body)
            self.assertIn("error", payload)
        for raw in (b"[1,2]", b"{oops", b'{"snapshot":{"payoutUsd":NaN}}',
                    b'{"snapshot":{"payoutUsd":Infinity}}',
                    b"x" * 70000, b""):
            status, _, payload = self.request("POST", "/api/score", raw=raw)
            self.assertEqual(status, 400, raw[:40])
            self.assertIn("error", json.loads(payload))
        # The server is still answering normally afterwards.
        status, payload = self.post_json(
            "/api/score", {"snapshot": SNAPSHOT, "costModels": MODELS})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    def test_broken_analyze_inputs_are_400_and_never_quote(self):
        bad_bodies = [
            {"pair": "bnb-wnear", "amountToken": 0},
            {"pair": "bnb-wnear", "amountToken": -5},
            {"pair": "bnb-wnear", "amountToken": True},
            {"pair": "bnb-wnear", "amountToken": "abc"},
            {"pair": "bnb-wnear", "amountToken": [1]},
            {"pair": "bnb-wnear", "amountToken": 1e12},
            {"pair": "bnb-wnear"},
            {"amountToken": 0.1},
            {"pair": "doge-mars", "amountToken": 0.1},
            {"pair": "bnb-wnear", "amountToken": 0.1, "amountUsd": 45},
            {"pair": "bnb-wnear", "amountUsd": "x"},
            {"pair": "bnb-wnear", "amountToken": 0.1, "lambdaScale": "x"},
            {"pair": "bnb-wnear", "amountToken": 0.1, "mode": "stealth"},
            {"pair": "bnb-wnear", "amountToken": 0.1, "addressReuse": "bogus"},
        ]
        with mock.patch.object(server, "analyze") as analyze_mock, \
                mock.patch.object(server, "probe_price_usd") as probe_mock:
            for body in bad_bodies:
                status, payload = self.post_json("/api/analyze", body)
                self.assertEqual(status, 400, body)
                self.assertIn("error", payload)
            status, _, payload = self.request(
                "POST", "/api/analyze", raw=b"{oops")
            self.assertEqual(status, 400)
            self.assertIn("error", json.loads(payload))
            analyze_mock.assert_not_called()
            probe_mock.assert_not_called()

    def test_bad_content_length_is_400_not_a_disconnect(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(b"POST /api/score HTTP/1.1\r\nHost: x\r\n"
                         b"Content-Type: application/json\r\n"
                         b"Content-Length: abc\r\nConnection: close\r\n\r\n{}")
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            response = b"".join(chunks).decode(errors="replace")
        self.assertIn("400", response.splitlines()[0])
        self.assertIn("error", response)

    def test_clamping_is_reported_not_silent(self):
        status, payload = self.post_json("/api/score", {
            "snapshot": SNAPSHOT, "costModels": MODELS, "split": 999,
            "delayMinutes": -5, "lambdaScale": -1})
        self.assertEqual(status, 200)
        score = payload["score"]
        self.assertEqual((score["split"], score["delayMinutes"],
                          score["lambdaScale"]), (8, 0, 0.1))
        self.assertEqual(len(score["clamped"]), 3)
        status, payload = self.post_json("/api/score", {
            "snapshot": SNAPSHOT, "delayMinutes": 1e9, "lambdaScale": 1e9})
        self.assertEqual(payload["score"]["delayMinutes"], 10080)
        self.assertEqual(payload["score"]["lambdaScale"], 10)

    def test_quota_checks_run_before_amount_usd_probe(self):
        ok_result = {"ok": True, "pair": "bnb-wnear"}
        with mock.patch.object(server, "probe_price_usd",
                               return_value=450.0) as probe_mock, \
                mock.patch.object(server, "analyze",
                                  return_value=ok_result) as analyze_mock:
            status, _ = self.post_json(
                "/api/analyze", {"pair": "bnb-wnear", "amountUsd": 45})
            self.assertEqual(status, 200)
            self.assertEqual(probe_mock.call_count, 1)
            # Cache hit: no probe, no analyze, despite the rate limit.
            status, _ = self.post_json(
                "/api/analyze", {"pair": "bnb-wnear", "amountUsd": 45})
            self.assertEqual(status, 200)
            self.assertEqual(probe_mock.call_count, 1)
            self.assertEqual(analyze_mock.call_count, 1)
            # Rate-limited: rejected before any probe can burn quota.
            status, payload = self.post_json(
                "/api/analyze", {"pair": "bnb-wnear", "amountUsd": 90})
            self.assertEqual(status, 429)
            self.assertEqual(probe_mock.call_count, 1)
            self.assertEqual(analyze_mock.call_count, 1)

    def test_upstream_failure_is_not_cached_as_success(self):
        with mock.patch.object(
                server, "analyze",
                side_effect=[{"ok": False, "error": "down"},
                             {"ok": True, "pair": "bnb-wnear"}]) as analyze_mock:
            status, _ = self.post_json(
                "/api/analyze", {"pair": "bnb-wnear", "amountToken": 0.1})
            self.assertEqual(status, 502)
            with server._cache_lock:
                server._last_analyze.clear()  # let the retry through
            status, payload = self.post_json(
                "/api/analyze", {"pair": "bnb-wnear", "amountToken": 0.1})
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"])
            self.assertEqual(analyze_mock.call_count, 2)

    def test_cache_is_bounded(self):
        for index in range(server.CACHE_MAX_ENTRIES + 40):
            server._cache_put(("k", index), {"ok": True})
        self.assertLessEqual(len(server._cache), server.CACHE_MAX_ENTRIES)
        server._cache_put(("failure",), {"ok": False})
        self.assertNotIn(("failure",), server._cache)

    def test_export_endpoint(self):
        status, payload = self.post_json("/api/export", {
            "snapshot": SNAPSHOT, "pairLabel": "BNB (BSC) to wNEAR (NEAR)",
            "plan": {"split": 3, "delayMinutes": 15, "denomination": True,
                     "jitter": True, "mode": "advanced",
                     "extraCostUsd": 0.01}})
        self.assertEqual(status, 200)
        self.assertIn("last smaller swap", payload["markdown"])
        self.assertNotIn("chunk", payload["markdown"].lower())
        self.assertEqual(len(payload["plan"]["steps"]), 3)
        status, payload = self.post_json("/api/export", {
            "snapshot": SNAPSHOT, "plan": {"split": "x"}})
        self.assertEqual(status, 400)



if __name__ == "__main__":
    unittest.main()
