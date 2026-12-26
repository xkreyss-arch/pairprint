#!/usr/bin/env python3
"""Usefulness-round tests: verdict copy, POST /api/check, quota layers,
CORS, degradation, deep-link hooks. Upstream is mocked throughout;
no quote quota is touched. Standard library only."""
import http.client
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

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
FORBIDDEN = ("safe", "anonymous", "unlinkable", "guaranteed",
             "lambda", "prior")


def fake_quote(pair, amount_smallest, mode):
    """Deterministic dry-quote stand-in: $450 origin token, a fixed
    plus proportional cost so the cost model has something to fit."""
    amount_in_usd = amount_smallest / (10 ** pair["origin_decimals"]) * 450.0
    amount_out_usd = amount_in_usd - 0.05 - 0.001 * amount_in_usd
    return {
        "mode": mode, "ok": True, "httpStatus": 201,
        "amountIn": str(amount_smallest),
        "amountInFormatted": str(amount_smallest
                                 / (10 ** pair["origin_decimals"])),
        "amountInUsd": amount_in_usd,
        "amountOut": "1", "amountOutFormatted": "0.099123456789",
        "amountOutUsd": amount_out_usd,
        "minAmountOut": "1", "minAmountOutFormatted": "0.098",
        "timeEstimateSeconds": 60,
    }


def verdict_for(li, components, reuse="fresh", candidate="About 1 of 3 "
                "candidate payouts in its time window"):
    # Real interval object from score_plan: a hand-written note here
    # once hid a forbidden word in the shipped note from this audit.
    interval = server.score_plan(SNAPSHOT)["liInterval"]
    interval = {"low": li - 1.0, "high": li + 1.0,
                "note": interval["note"]}
    score = {
        "band": server.band_for(li), "linkabilityIndex": li,
        "liInterval": interval,
        "candidateLabel": candidate, "candidatePayouts": 2.0,
        "components": components, "warnings": [], "clamped": [],
    }
    return server.build_verdict(score, 44.92, reuse)


class VerdictCopy(unittest.TestCase):
    def test_four_bands_exact_copy_interval_and_limits(self):
        cases = [
            (20.0, "Hard to pair", "This swap is hard to pair.",
             "OK to go ahead as planned. The checklist keeps it that way."),
            (40.0, "Moderate", "This swap might be paired.",
             "Worth fixing first — one priced plan is ready below."),
            (67.0, "Easy to pair",
             "An observer can probably pair this swap.",
             "Don't swap like this if pairing matters. Use the fix."),
            (90.0, "Almost certainly found",
             "This swap will almost certainly be paired.",
             "Don't swap like this. Use the fix, or don't swap."),
        ]
        components = {"amountUniqueness": 100.0, "timeWindow": 98.0,
                      "routeRarity": 27.5, "addressReuse": 10.0}
        for li, band, headline, action in cases:
            verdict = verdict_for(li, components)
            self.assertEqual(verdict["band"], band)
            self.assertEqual(verdict["headline"], headline)
            self.assertEqual(verdict["action"], action)
            self.assertIn("range", verdict["intervalText"])
            self.assertIn("half or twice as often as we assume",
                          verdict["intervalText"])
            self.assertIn("1 similar swap per 10 minutes",
                          verdict["assumptionText"])
            self.assertIn("deposit and payout stay public in every mode",
                          verdict["publicEndsText"])
            self.assertEqual(len(verdict["assumptions"]), 3)
            blob = json.dumps(verdict).lower()
            for word in FORBIDDEN:
                self.assertNotIn(word, blob, (band, word))
            if band != "Hard to pair":
                self.assertNotIn("invisible", blob)
        hard = verdict_for(20.0, components)
        self.assertTrue(hard["publicEndsText"].startswith(
            "Hard to pair is not invisible:"))

    def test_why_picks_largest_weighted_contribution(self):
        base = {"amountUniqueness": 0.0, "timeWindow": 0.0,
                "routeRarity": 0.0, "addressReuse": 10.0}
        amount = verdict_for(60.0, dict(base, amountUniqueness=100.0))
        self.assertEqual(
            amount["why"],
            "Why: your payout amount is unusual — $44.92 matches few "
            "other payouts.")
        timed = verdict_for(60.0, dict(base, timeWindow=100.0))
        self.assertEqual(
            timed["why"],
            "Why: it lands in a quiet window. About 1 of 3 candidate "
            "payouts in its time window.")
        route = verdict_for(60.0, dict(base, routeRarity=100.0))
        self.assertEqual(route["why"],
                         "Why: this route is uncommon, so it stands out.")
        reused = verdict_for(60.0, dict(base, addressReuse=60.0),
                             reuse="reused")
        # 0.20*60 = 12 beats the fresh-address floor but not a maxed
        # amount component; with everything else zero it must win.
        self.assertEqual(
            reused["why"],
            "Why: the destination address has been used publicly before.")
        known = verdict_for(60.0, dict(base, addressReuse=95.0),
                            reuse="known")
        self.assertEqual(
            known["why"],
            "Why: the destination address is publicly known as yours.")
        # A fresh address is never blamed, even when reuse is the
        # largest remaining term.
        fresh = verdict_for(10.0, dict(base, addressReuse=10.0))
        self.assertNotIn("destination address", fresh["why"])


class CheckHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0),
                                               server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.conf_patch = mock.patch.object(
            server, "confidential_available", return_value=True)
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
            server._check_uncached_hits.clear()
            server._check_global_hits.clear()
            server._check_total_hits.clear()

    def request(self, method, path, body=None, raw=None, headers=None):
        data = raw if raw is not None else (
            None if body is None else json.dumps(body).encode())
        merged = {"Content-Type": "application/json"}
        merged.update(headers or {})
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            method=method, headers=merged)
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def post_check(self, body):
        status, headers, raw = self.request("POST", "/api/check", body=body)
        return status, headers, json.loads(raw)

    def clear_burst(self):
        with server._cache_lock:
            server._last_analyze.clear()

    # -- validation --------------------------------------------------
    def test_check_validation_400_never_touches_upstream(self):
        bad = [
            {"pair": "doge-mars", "amountToken": "0.1"},
            {"pair": "bnb-wnear"},
            {"pair": "bnb-wnear", "amountToken": "0.1", "amountUsd": 45},
            {"pair": "bnb-wnear", "amountToken": "0.1", "mode": "stealth"},
            {"pair": "bnb-wnear", "amountToken": "0.1",
             "addressReuse": "bogus"},
            {"pair": "bnb-wnear", "amountToken": 0},
            {"pair": "bnb-wnear", "amountToken": "abc"},
            {"pair": "bnb-wnear", "amountUsd": "45"},
            {"pair": "bnb-wnear", "amount": "0.1"},
        ]
        with mock.patch.object(server, "fetch_quote") as fetch_mock, \
                mock.patch.object(server, "probe_price_usd") as probe_mock:
            for body in bad:
                status, headers, payload = self.post_check(body)
                self.assertEqual(status, 400, body)
                self.assertIn("error", payload)
                self.assertEqual(
                    headers["Access-Control-Allow-Origin"], "*")
            status, _, raw = self.request("POST", "/api/check",
                                          raw=b"{oops")
            self.assertEqual(status, 400)
            self.assertIn("error", json.loads(raw))
            fetch_mock.assert_not_called()
            probe_mock.assert_not_called()

    # -- pricing shape ----------------------------------------------
    def test_basic_check_is_exactly_two_quotes_one_mode(self):
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote) as fetch_mock:
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "basic", "addressReuse": "fresh"})
        self.assertEqual(status, 200)
        self.assertEqual(fetch_mock.call_count, 2)
        self.assertEqual({c.args[2] for c in fetch_mock.call_args_list},
                         {"basic"})
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["check"]["pricedMode"], "basic")
        self.assertEqual(payload["check"]["mode"], "basic")
        self.assertEqual(payload["check"]["amountToken"], "0.1")
        self.assertIn("checkedAt", payload["check"])
        self.assertEqual(payload["fix"]["name"], "Balanced")
        self.assertEqual(payload["hardest"]["name"], "Hardest to pair")
        self.assertEqual(payload["fix"]["mode"], "basic")
        self.assertIn("headline", payload["verdict"])
        self.assertIn("markdown", payload["checklist"])
        self.assertEqual(payload["warnings"], [])

    def test_public_check_spends_no_confidential_quote(self):
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote) as fetch_mock:
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "public"})
        self.assertEqual(status, 200)
        self.assertEqual(fetch_mock.call_count, 2)
        self.assertEqual({c.args[2] for c in fetch_mock.call_args_list},
                         {"public"})
        self.assertEqual(payload["fix"]["mode"], "public")

    def test_check_defaults_basic_fresh(self):
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote):
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": 0.1})
        self.assertEqual(status, 200)
        self.assertEqual(payload["check"]["mode"], "basic")
        self.assertEqual(payload["check"]["addressReuse"], "fresh")

    def test_amount_usd_check_probes_after_quota_checks(self):
        with mock.patch.object(server, "probe_price_usd",
                               return_value=450.0) as probe_mock, \
                mock.patch.object(server, "fetch_quote",
                                  side_effect=fake_quote):
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountUsd": 45, "mode": "public"})
        self.assertEqual(status, 200)
        self.assertEqual(probe_mock.call_count, 1)
        self.assertEqual(payload["check"]["amountToken"], "0.1")

    # -- cache --------------------------------------------------------
    def test_check_cache_hit_zero_upstream_same_checked_at(self):
        body = {"pair": "bnb-wnear", "amountToken": "0.1", "mode": "basic"}
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote) as fetch_mock:
            status1, _, first = self.post_check(body)
            status2, _, second = self.post_check(body)
        self.assertEqual((status1, status2), (200, 200))
        self.assertEqual(fetch_mock.call_count, 2)  # second was cached
        self.assertEqual(first["check"]["checkedAt"],
                         second["check"]["checkedAt"])

    def test_check_failure_is_not_cached(self):
        body = {"pair": "bnb-wnear", "amountToken": "0.1", "mode": "public"}
        failing = {"mode": "public", "ok": False,
                   "errorCode": "upstream", "error": "down"}
        with mock.patch.object(
                server, "fetch_quote",
                side_effect=[failing, failing]) as fetch_mock:
            status, _, payload = self.post_check(body)
            self.assertEqual(status, 502)
            self.assertNotIn("verdict", payload)
            self.clear_burst()
            fetch_mock.side_effect = fake_quote
            status, _, payload = self.post_check(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    # -- quota layers -------------------------------------------------
    def test_burst_bucket_shared_with_analyze(self):
        with mock.patch.object(server, "analyze",
                               return_value={"ok": True}), \
                mock.patch.object(server, "fetch_quote") as fetch_mock:
            status, _, _ = self.request(
                "POST", "/api/analyze",
                body={"pair": "bnb-wnear", "amountToken": "0.1"})
            self.assertEqual(status, 200)
            status, headers, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.2",
                 "mode": "public"})
        self.assertEqual(status, 429)
        self.assertIn("retryAfterSeconds", payload)
        self.assertIn("Retry-After", headers)
        fetch_mock.assert_not_called()

    def test_per_ip_hour_cap_429_before_upstream(self):
        now = time.time()
        with server._cache_lock:
            server._check_uncached_hits["127.0.0.1"] = \
                [now - 60] * server.CHECK_PER_IP_PER_HOUR
        with mock.patch.object(server, "fetch_quote") as fetch_mock:
            status, headers, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "public"})
        self.assertEqual(status, 429)
        self.assertIn("120 live checks per hour", payload["error"])
        self.assertGreaterEqual(payload["retryAfterSeconds"], 1)
        self.assertEqual(headers["Retry-After"],
                         str(payload["retryAfterSeconds"]))
        fetch_mock.assert_not_called()

    def test_global_cap_env_429_before_upstream(self):
        now = time.time()
        with server._cache_lock:
            server._check_global_hits[:] = [now - 60]
        with mock.patch.dict(os.environ,
                             {"PAIRPRINT_CHECK_PER_HOUR": "1"}), \
                mock.patch.object(server, "fetch_quote") as fetch_mock:
            status, headers, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "public"})
        self.assertEqual(status, 429)
        self.assertIn("1 live checks per hour", payload["error"])
        self.assertIn("Cached checks and the website still work",
                      payload["error"])
        self.assertIn("Retry-After", headers)
        fetch_mock.assert_not_called()

    def test_global_cap_zero_disables_uncached_but_not_cached(self):
        body = {"pair": "bnb-wnear", "amountToken": "0.1", "mode": "public"}
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote):
            status, _, _ = self.post_check(body)
            self.assertEqual(status, 200)
        self.clear_burst()
        with mock.patch.dict(os.environ,
                             {"PAIRPRINT_CHECK_PER_HOUR": "0"}), \
                mock.patch.object(server, "fetch_quote") as fetch_mock:
            status, _, _ = self.post_check(body)  # cached: still served
            self.assertEqual(status, 200)
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.2",
                 "mode": "public"})
            self.assertEqual(status, 429)
            fetch_mock.assert_not_called()

    def test_total_per_minute_cap_counts_cached(self):
        now = time.time()
        with server._cache_lock:
            server._check_total_hits["127.0.0.1"] = \
                [now - 10] * server.CHECK_TOTAL_PER_IP_PER_MINUTE
        with mock.patch.object(server, "fetch_quote") as fetch_mock:
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "public"})
        self.assertEqual(status, 429)
        self.assertIn("240 per minute", payload["error"])
        fetch_mock.assert_not_called()

    # -- degradation --------------------------------------------------
    def test_confidential_unavailable_degrades_to_labelled_public(self):
        with mock.patch.object(server, "confidential_available",
                               return_value=False), \
                mock.patch.object(server, "fetch_quote",
                                  side_effect=fake_quote) as fetch_mock:
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "advanced"})
        self.assertEqual(status, 200)
        self.assertEqual({c.args[2] for c in fetch_mock.call_args_list},
                         {"public"})
        self.assertEqual(payload["check"]["mode"], "advanced")
        self.assertEqual(payload["check"]["pricedMode"], "public")
        self.assertFalse(payload["check"]["confidentialAvailable"])
        self.assertEqual(payload["fix"]["mode"], "public")
        self.assertTrue(any("public mode only" in w
                            for w in payload["warnings"]))

    def test_auth_failure_falls_back_to_public_once(self):
        def flaky(pair, amount_smallest, mode):
            if mode != "public":
                return {"mode": mode, "ok": False, "errorCode": "auth",
                        "error": "unauthorized"}
            return fake_quote(pair, amount_smallest, mode)
        with mock.patch.object(server, "fetch_quote",
                               side_effect=flaky) as fetch_mock:
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "basic"})
        self.assertEqual(status, 200)
        self.assertEqual(fetch_mock.call_count, 4)  # 2 basic + 2 public
        self.assertEqual(payload["check"]["pricedMode"], "public")
        self.assertFalse(payload["check"]["confidentialAvailable"])
        self.assertTrue(any("public mode only" in w
                            for w in payload["warnings"]))

    def test_quarter_failure_is_200_with_null_fix(self):
        calls = {"n": 0}
        def quarter_fails(pair, amount_smallest, mode):
            calls["n"] += 1
            if amount_smallest < 10 ** 17:  # quarter of 0.1 BNB
                return {"mode": mode, "ok": False,
                        "errorCode": "upstream", "error": "too small"}
            return fake_quote(pair, amount_smallest, mode)
        with mock.patch.object(server, "fetch_quote",
                               side_effect=quarter_fails):
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "basic"})
        self.assertEqual(status, 200)
        self.assertIn("verdict", payload)
        self.assertIsNone(payload["fix"])
        self.assertIsNone(payload["hardest"])
        self.assertIsNone(payload["checklist"])
        self.assertIn(
            "The fix plan could not be priced live right now; the "
            "verdict above is priced.", payload["warnings"])

    def test_full_failure_is_502_without_verdict(self):
        failing = {"mode": "basic", "ok": False,
                   "errorCode": "upstream", "error": "<b>down</b>"}
        with mock.patch.object(server, "fetch_quote",
                               return_value=failing):
            status, headers, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "basic"})
        self.assertEqual(status, 502)
        self.assertFalse(payload["ok"])
        self.assertEqual(
            payload["error"],
            "Could not price this swap live. Try again shortly.")
        self.assertEqual(payload["pricedMode"], "basic")
        self.assertNotIn("<", payload["quoteError"])
        self.assertNotIn("verdict", payload)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    # -- CORS / methods ----------------------------------------------
    def test_cors_only_on_check_endpoint(self):
        status, headers, raw = self.request("OPTIONS", "/api/check")
        self.assertEqual(status, 204)
        self.assertEqual(raw, b"")
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertEqual(headers["Access-Control-Allow-Methods"],
                         "POST, OPTIONS")
        self.assertEqual(headers["Access-Control-Allow-Headers"],
                         "Content-Type")
        self.assertEqual(headers["Access-Control-Max-Age"], "86400")
        self.assertNotIn("Access-Control-Allow-Credentials", headers)
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote):
            status, headers, _ = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "public"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.clear_burst()
        with mock.patch.object(server, "analyze",
                               return_value={"ok": True}):
            status, headers, _ = self.request(
                "POST", "/api/analyze",
                body={"pair": "bnb-wnear", "amountToken": "0.3"})
        self.assertEqual(status, 200)
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_get_check_is_405(self):
        status, headers, raw = self.request("GET", "/api/check")
        self.assertEqual(status, 405)
        self.assertEqual(json.loads(raw), {"error": "method not allowed"})
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    # -- checklist + analyze/score verdict ----------------------------
    def test_inline_checklist_matches_build_plan_export(self):
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote):
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "basic", "addressReuse": "fresh"})
        self.assertEqual(status, 200)
        snapshot = {
            "payoutUsd": payload["quote"]["amountOutUsd"],
            "amountInUsd": payload["quote"]["amountInUsd"],
            "payoutAmount": payload["quote"]["amountOutFormatted"],
            "settlementSeconds": payload["quote"]["timeEstimateSeconds"],
            "routeRarity": server.PAIRS["bnb-wnear"]["route_rarity"],
        }
        plan = dict(payload["fix"], addressReuse="fresh", lambdaScale=1.0)
        expected = server.build_plan_export(
            snapshot, plan,
            pair_label=server.PAIRS["bnb-wnear"]["label"],
            origin_symbol="BNB", destination_symbol="wNEAR")
        self.assertEqual(payload["checklist"]["markdown"],
                         expected["markdown"])
        self.assertEqual(payload["checklist"]["filename"],
                         "pairprint-plan.md")

    def test_analyze_verdict_is_additive_old_fields_intact(self):
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote):
            result = server.analyze("bnb-wnear", 0.1, "basic", "fresh", 1.0)
        self.assertTrue(result["ok"])
        for field in ("pair", "pairLabel", "amountToken", "quotes",
                      "costModels", "snapshot", "score",
                      "recommendations", "assumptions",
                      "confidentialAvailable"):
            self.assertIn(field, result)
        self.assertEqual(result["verdict"]["linkabilityIndex"],
                         result["score"]["linkabilityIndex"])
        self.assertEqual(result["verdict"]["band"], result["score"]["band"])

    def test_score_verdict_is_baseline_not_exploring(self):
        status, _, raw = self.request("POST", "/api/score", body={
            "snapshot": SNAPSHOT, "split": 4, "delayMinutes": 720,
            "denomination": True, "mode": "public",
            "addressReuse": "known"})
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        baseline = server.score_plan(SNAPSHOT, mode="public",
                                     address_reuse="known")
        self.assertEqual(payload["verdict"]["linkabilityIndex"],
                         baseline["linkabilityIndex"])
        self.assertNotEqual(payload["verdict"]["linkabilityIndex"],
                            payload["score"]["linkabilityIndex"])

    # -- revision round: QC F1-F7 + lows ------------------------------
    def test_f1_non_json_content_type_415_zero_upstream_all_posts(self):
        body = {"pair": "bnb-wnear", "amountToken": "0.1",
                "mode": "basic"}
        with mock.patch.object(server, "fetch_quote") as fetch_mock, \
                mock.patch.object(server, "analyze") as analyze_mock:
            for path in ("/api/analyze", "/api/check", "/api/score",
                         "/api/export"):
                for ctype in ("text/plain", "text/plain;charset=UTF-8",
                              "application/x-www-form-urlencoded"):
                    status, _, raw = self.request(
                        "POST", path, body=body,
                        headers={"Content-Type": ctype,
                                 "Origin": "https://evil.example"})
                    self.assertEqual(status, 415, (path, ctype))
                    self.assertIn("application/json",
                                  json.loads(raw)["error"])
            fetch_mock.assert_not_called()
            analyze_mock.assert_not_called()

    def test_f2_trust_proxy_off_spoof_cannot_bypass_on_buckets_split(self):
        body = {"pair": "bnb-wnear", "amountToken": "0.1",
                "mode": "public"}
        with mock.patch.dict(os.environ,
                             {"PAIRPRINT_TRUST_PROXY": "0"}), \
                mock.patch.object(server, "fetch_quote",
                                  side_effect=fake_quote):
            status, _, _ = self.request(
                "POST", "/api/check", body=body,
                headers={"X-Forwarded-For": "1.2.3.4"})
            self.assertEqual(status, 200)
            status, _, _ = self.request(
                "POST", "/api/check",
                body=dict(body, amountToken="0.2"),
                headers={"X-Forwarded-For": "5.6.7.8"})
            self.assertEqual(status, 429)  # forged header ignored
        self.setUp()
        with mock.patch.dict(os.environ,
                             {"PAIRPRINT_TRUST_PROXY": "1"}), \
                mock.patch.object(server, "fetch_quote",
                                  side_effect=fake_quote):
            for amount, xff, expected in (
                    ("0.1", "1.2.3.4", 200),
                    ("0.2", "5.6.7.8, 10.0.0.1", 200),  # last valid hop
                    ("0.3", "1.2.3.4", 429),            # same bucket
                    ("0.4", "junk, also-junk", 200),    # socket bucket
                    ("0.5", "still-junk", 429)):
                status, _, _ = self.request(
                    "POST", "/api/check",
                    body=dict(body, amountToken=amount),
                    headers={"X-Forwarded-For": xff})
                self.assertEqual(status, expected, (amount, xff))

    def test_f2_prepended_xff_cannot_mint_fresh_bucket(self):
        # QC R2: behind an appending proxy the bucket is the last
        # valid XFF hop (the one the proxy appended). Prepending a
        # random address must not give a fresh bucket.
        body = {"pair": "bnb-wnear", "amountToken": "0.1",
                "mode": "public"}
        with mock.patch.dict(os.environ,
                             {"PAIRPRINT_TRUST_PROXY": "1"}), \
                mock.patch.object(server, "fetch_quote",
                                  side_effect=fake_quote):
            for amount, xff, expected in (
                    ("0.1", "1.2.3.4", 200),
                    ("0.2", "5.6.7.8, 1.2.3.4", 429),   # prepend ignored
                    ("0.3", "9.9.9.9, 1.2.3.4", 429),   # still same hop
                    ("0.4", "9.9.9.9, 5.6.7.8", 200),   # new last hop
                    ("0.5", "7.7.7.7, junk", 200),      # last valid
                    ("0.6", "8.8.8.8, 7.7.7.7", 429)):
                status, _, _ = self.request(
                    "POST", "/api/check",
                    body=dict(body, amountToken=amount),
                    headers={"X-Forwarded-For": xff})
                self.assertEqual(status, expected, (amount, xff))
        # Default (unset/off) stays on the socket bucket.
        self.setUp()
        with mock.patch.dict(os.environ,
                             {"PAIRPRINT_TRUST_PROXY": ""}), \
                mock.patch.object(server, "fetch_quote",
                                  side_effect=fake_quote):
            status, _, _ = self.request(
                "POST", "/api/check", body=body,
                headers={"X-Forwarded-For": "1.2.3.4"})
            self.assertEqual(status, 200)
            status, _, _ = self.request(
                "POST", "/api/check",
                body=dict(body, amountToken="0.2"),
                headers={"X-Forwarded-For": "9.9.9.9, 5.6.7.8"})
            self.assertEqual(status, 429)  # socket bucket, header ignored

    def test_f2_duplicate_xff_lines_join_before_last_valid_hop(self):
        # QC R3: several X-Forwarded-For lines are one comma-joined
        # list in received order. Reading only the first line let an
        # attacker's own line hide the proxy's appended hop on a
        # later line and mint a fresh bucket per request.
        body = {"pair": "bnb-wnear", "amountToken": "0.1",
                "mode": "public"}

        def check_with_xff_lines(amount, xff_lines):
            data = json.dumps(
                dict(body, amountToken=amount)).encode()
            conn = http.client.HTTPConnection(
                "127.0.0.1", self.port, timeout=10)
            try:
                conn.putrequest("POST", "/api/check")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(len(data)))
                for line in xff_lines:
                    conn.putheader("X-Forwarded-For", line)
                conn.endheaders(data)
                response = conn.getresponse()
                response.read()
                return response.status
            finally:
                conn.close()

        with mock.patch.dict(os.environ,
                             {"PAIRPRINT_TRUST_PROXY": "1"}), \
                mock.patch.object(server, "fetch_quote",
                                  side_effect=fake_quote) as fetch:
            for amount, xff_lines, expected in (
                    ("0.1", ["1.2.3.4"], 200),                 # base hop
                    ("0.2", ["5.6.7.8", "1.2.3.4"], 429),      # 2 lines
                    ("0.3", ["5.6.7.8", "6.6.6.6",
                             "1.2.3.4"], 429),                 # 3 lines
                    ("0.4", ["junk", "1.2.3.4"], 429)):        # junk 1st
                status = check_with_xff_lines(amount, xff_lines)
                self.assertEqual(status, expected, (amount, xff_lines))
                if amount == "0.1":
                    upstream_after_base = fetch.call_count
            # The three 429s touched no upstream.
            self.assertEqual(fetch.call_count, upstream_after_base)
        # Default (trust unset) stays on the socket bucket, however
        # many X-Forwarded-For lines arrive.
        self.setUp()
        with mock.patch.dict(os.environ), \
                mock.patch.object(server, "fetch_quote",
                                  side_effect=fake_quote) as fetch:
            os.environ.pop("PAIRPRINT_TRUST_PROXY", None)
            status = check_with_xff_lines(
                "0.1", ["1.2.3.4", "5.6.7.8"])
            self.assertEqual(status, 200)
            upstream_after_base = fetch.call_count
            status = check_with_xff_lines(
                "0.2", ["9.9.9.9", "8.8.8.8"])
            self.assertEqual(status, 429)  # socket bucket, lines ignored
            self.assertEqual(fetch.call_count, upstream_after_base)

    def test_f4_fix_and_checklist_lambda1_after_slider_move(self):
        # QC R2 note: after the exploring slider moves and mode/reuse
        # changes, the fix card (from score recommendations) and its
        # checklist must both be lambda 1 with identical LI, while
        # the exploring score still follows the slider.
        models = {mode: {"fixedUsd": 0.05, "proportional": 0.001}
                  for mode in ("public", "basic", "advanced")}
        def score_at(lam):
            status, _, raw = self.request("POST", "/api/score", body={
                "snapshot": SNAPSHOT, "costModels": models,
                "split": 4, "delayMinutes": 60, "mode": "advanced",
                "addressReuse": "reused", "lambdaScale": lam})
            self.assertEqual(status, 200)
            return json.loads(raw)
        moved = score_at(4)
        standard = score_at(1)
        self.assertNotEqual(moved["score"]["linkabilityIndex"],
                            standard["score"]["linkabilityIndex"])
        self.assertEqual(
            [p["linkabilityIndex"]
             for p in moved["recommendations"]["presets"]],
            [p["linkabilityIndex"]
             for p in standard["recommendations"]["presets"]])
        balanced = next(p for p in moved["recommendations"]["presets"]
                        if p["name"] == "Balanced")
        status, _, raw = self.request("POST", "/api/export", body={
            "snapshot": SNAPSHOT,
            "plan": {"split": balanced["split"],
                     "delayMinutes": balanced["delayMinutes"],
                     "denomination": balanced["denomination"],
                     "jitter": True, "mode": balanced["mode"],
                     "addressReuse": "reused", "lambdaScale": 1,
                     "extraCostUsd": balanced["extraCostUsd"]}})
        self.assertEqual(status, 200)
        checklist = json.loads(raw)
        self.assertEqual(checklist["plan"]["linkabilityIndex"],
                         balanced["linkabilityIndex"])
        self.assertIn(f"Linkability Index {balanced['linkabilityIndex']}",
                      checklist["markdown"])

    def test_checklist_plain_language_and_cost_sentence(self):
        plan = {"split": 3, "delayMinutes": 15, "denomination": True,
                "jitter": True, "mode": "advanced",
                "extraCostUsd": 0.01}
        result = server.build_plan_export(SNAPSHOT, plan,
                                          pair_label="BNB to wNEAR")
        md = result["markdown"]
        for jargon in ("chunk", "jitter", "baseline", "denomination"):
            self.assertNotIn(jargon, md.lower(), jargon)
        # Same sentence as the fix card at a one-cent fee, zero delta.
        self.assertIn("the same as swapping all at once; no extra cost.",
                      md)
        self.assertNotIn("extra fees about $0.01", md)
        pricey = server.build_plan_export(
            SNAPSHOT, dict(plan, extraCostUsd=0.5))
        self.assertIn("extra fees about $0.50.", pricey["markdown"])
        self.assertNotIn("no extra cost", pricey["markdown"])
        unpriced = server.build_plan_export(
            SNAPSHOT, dict(plan, extraCostUsd=None))
        self.assertIn("fees not priced.", unpriced["markdown"])

    def test_f3_analyze_verdict_scored_in_priced_mode_labelled(self):
        def auth_fail(pair, amount_smallest, mode):
            if mode != "public":
                return {"mode": mode, "ok": False, "errorCode": "auth",
                        "error": "unauthorized"}
            return fake_quote(pair, amount_smallest, mode)
        with mock.patch.object(server, "fetch_quote",
                               side_effect=auth_fail):
            degraded = server.analyze("bnb-wnear", 0.1, "basic",
                                      "fresh", 1.0)
            honest = server.analyze("bnb-wnear", 0.1, "public",
                                    "fresh", 1.0)
        self.assertEqual(degraded["pricedMode"], "public")
        self.assertEqual(degraded["requestedMode"], "basic")
        self.assertEqual(degraded["verdict"]["pricedMode"], "public")
        self.assertEqual(degraded["score"]["mode"], "public")
        self.assertEqual(degraded["verdict"]["linkabilityIndex"],
                         honest["verdict"]["linkabilityIndex"])
        self.assertTrue(any("priced in public mode" in w
                            for w in degraded["warnings"]))
        self.assertTrue(any("priced in public mode" in w
                            for w in degraded["verdict"]["warnings"]))

    def test_f4_verdict_lambda_invariant_analyze_and_score(self):
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote):
            low = server.analyze("bnb-wnear", 0.1, "basic", "fresh", 0.25)
            high = server.analyze("bnb-wnear", 0.1, "basic", "fresh", 4.0)
        self.assertEqual(low["verdict"], high["verdict"])
        status, _, raw = self.request("POST", "/api/score", body={
            "snapshot": SNAPSHOT, "mode": "basic", "lambdaScale": 4,
            "verdictLambdaScale": 4, "delayMinutes": 720})
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        baseline = server.score_plan(SNAPSHOT, mode="basic",
                                     lambda_scale=1.0)
        self.assertEqual(payload["verdict"]["linkabilityIndex"],
                         baseline["linkabilityIndex"])
        self.assertIn("1 similar swap per 10 minutes",
                      payload["verdict"]["assumptionText"])

    def test_f5_partial_failures_not_cached_retry_requotes(self):
        body = {"pair": "bnb-wnear", "amountToken": "0.1",
                "mode": "basic"}
        def quarter_fails(pair, amount_smallest, mode):
            if amount_smallest < 10 ** 17:
                return {"mode": mode, "ok": False,
                        "errorCode": "upstream", "error": "too small"}
            return fake_quote(pair, amount_smallest, mode)
        with mock.patch.object(server, "fetch_quote",
                               side_effect=quarter_fails) as fetch_mock:
            status, _, payload = self.post_check(body)
            self.assertEqual(status, 200)
            self.assertIsNone(payload["fix"])
            self.clear_burst()
            fetch_mock.side_effect = fake_quote
            status, _, payload = self.post_check(body)
        self.assertEqual(status, 200)
        self.assertIsNotNone(payload["fix"])  # recovered, not replayed
        self.assertEqual(fetch_mock.call_count, 4)
        self.setUp()
        def auth_fail(pair, amount_smallest, mode):
            if mode != "public":
                return {"mode": mode, "ok": False, "errorCode": "auth",
                        "error": "unauthorized"}
            return fake_quote(pair, amount_smallest, mode)
        with mock.patch.object(server, "fetch_quote",
                               side_effect=auth_fail) as fetch_mock:
            status, _, payload = self.post_check(body)
            self.assertEqual(payload["check"]["pricedMode"], "public")
            self.clear_burst()
            fetch_mock.side_effect = fake_quote
            status, _, payload = self.post_check(body)
        self.assertEqual(payload["check"]["pricedMode"], "basic")
        # Analyze-shaped partial failure (quarter down, model missing)
        # is not cached either.
        server._cache_put(("x",), {"ok": True, "warnings": [],
                                   "quotes": {"basic": {"ok": True}},
                                   "costModels": {"basic": None}})
        self.assertIsNone(server._cache_get(("x",)))

    def test_f6_no_forbidden_words_in_real_api_strings(self):
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote):
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "basic"})
        self.assertEqual(status, 200)
        def strings(node):
            if isinstance(node, str):
                yield node
            elif isinstance(node, dict):
                for value in node.values():
                    yield from strings(value)
            elif isinstance(node, list):
                for value in node:
                    yield from strings(value)
        verdict_fix = " ".join(strings(
            [payload["verdict"], payload["fix"], payload["hardest"]])
        ).lower()
        for word in FORBIDDEN + ("chunk", "remainder", "baseline",
                                 "denomination"):
            self.assertNotIn(word, verdict_fix, word)
        whole = " ".join(strings(payload)).lower()
        for word in ("prior", "lambda", "guaranteed", "anonymous",
                     "unlinkable"):
            self.assertNotIn(word, whole, word)
        cleaned = whole.replace("not invisible", "").replace(
            "does not make a swap invisible", "")
        self.assertNotIn("invisible", cleaned)
        self.assertIn("not a probability",
                      payload["verdict"]["intervalText"])
        self.assertIn("as we assume",
                      payload["verdict"]["liInterval"]["note"])

    def test_f7_quote_waiting_time_is_1000(self):
        for mode in server.MODES:
            payload = server.build_quote_payload(
                server.PAIRS["bnb-wnear"], 10 ** 17, mode)
            self.assertEqual(payload["quoteWaitingTimeMs"], 1000)
            self.assertIs(payload["dry"], True)

    def test_low_validation_before_quota(self):
        bad = [
            {"pair": "bnb-wnear", "amountToken": "1e-19"},
            {"pair": "bnb-wnear", "amountToken": "1_0"},
            {"pair": "bnb-wnear", "amountToken": "0.1", "mode": None},
            {"pair": "bnb-wnear", "amountToken": None, "amountUsd": 45},
            {"pair": "bnb-wnear", "amountToken": "0.1",
             "addressReuse": None},
        ]
        with mock.patch.object(server, "fetch_quote") as fetch_mock:
            for body in bad:
                status, _, _ = self.post_check(body)
                self.assertEqual(status, 400, body)
            fetch_mock.assert_not_called()

    def test_low_probe_502_shape_and_total_counts_invalid(self):
        with mock.patch.object(server, "probe_price_usd",
                               return_value=None):
            status, headers, payload = self.post_check(
                {"pair": "bnb-wnear", "amountUsd": 45, "mode": "basic"})
        self.assertEqual(status, 502)
        self.assertEqual(payload["pricedMode"], "basic")
        self.assertIn("quoteError", payload)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        now = time.time()
        with server._cache_lock:
            server._check_total_hits["127.0.0.1"] = [now - 10] * 239
        status, _, _ = self.request("POST", "/api/check", raw=b"{oops")
        self.assertEqual(status, 400)
        with mock.patch.object(server, "fetch_quote") as fetch_mock:
            status, _, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "public"})
        self.assertEqual(status, 429)  # the invalid request counted
        fetch_mock.assert_not_called()

    def test_low_500_on_check_carries_cors(self):
        with mock.patch.object(server, "run_check",
                               side_effect=RuntimeError("boom")):
            status, headers, payload = self.post_check(
                {"pair": "bnb-wnear", "amountToken": "0.1",
                 "mode": "public"})
        self.assertEqual(status, 500)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertNotIn("boom", json.dumps(payload))


class FrontendHooks(unittest.TestCase):
    def test_page_order_ids_and_deep_link_hooks(self):
        html = (APP / "static" / "index.html").read_text()
        js = (APP / "static" / "app.js").read_text()
        for element_id in ("pair", "amount", "analyze", "reuse", "split",
                           "delay", "denomination", "jitter", "lambda",
                           "verdict-headline", "verdict-action",
                           "verdict-why", "verdict-interval",
                           "verdict-assumptions", "verdict-stale",
                           "fix-summary", "export-fix", "copy-check-link",
                           "exploring-score"):
            self.assertIn(f'id="{element_id}"', html, element_id)
        self.assertIn("Check this swap", html)
        self.assertIn("Download the fix checklist", html)
        self.assertIn("Copy link to this check", html)
        self.assertIn("Exploring these settings", html)
        self.assertIn("For builders: put this check in your app", html)
        self.assertIn("POST /api/check".replace("POST ", ""), html)
        # Verdict before exploring, exploring before quotes/plans,
        # builders before method.
        order = [html.index(marker) for marker in (
            'class="check-bar"', 'class="verdict-fix"',
            'class="explore"', 'class="quotes"', 'class="plans"',
            'class="builders"', 'class="method"')]
        self.assertEqual(order, sorted(order))
        self.assertIn("URLSearchParams(window.location.search)", js)
        self.assertIn("Pricing live dry quotes in all three modes…", js)
        self.assertIn("Still pricing — live quotes can take a few "
                      "seconds.", js)
        self.assertIn("Amount changed — check again for a live "
                      "verdict.", js)
        # Revision round: honest builder copy, plain fix language,
        # stale fix card, loading placeholders, race guard, deep-link
        # normalization, 44px secondary touch targets.
        css = (APP / "static" / "style.css").read_text()
        self.assertNotIn("the same verdict, the priced fix", html)
        self.assertIn("a priced fix in that mode", html)
        self.assertIn('id="fix-stale"', html)
        self.assertIn("Pricing the public dry quote", html)
        self.assertIn("Pricing three plans from the live quotes", html)
        self.assertIn("Split into smaller swaps", js)
        self.assertIn("Split it into", js)
        self.assertNotIn("split it into", js)
        # Exploring panel is scored right after analyze, not left on
        # "waiting for live quotes" until a slider moves.
        self.assertIn("requestScore(false);", js)
        self.assertIn("instead of staying on \"waiting for", js)
        # Analyze, preset checklist and fix checklist all lambda 1;
        # no checklist export follows the exploring slider.
        self.assertEqual(js.count("lambdaScale: 1"), 3)
        self.assertNotIn("lambdaScale: currentParams().lambdaScale", js)
        self.assertIn("the same as swapping", js)
        self.assertIn("pendingVerdictUpdate", js)
        self.assertIn("scoreSeq", js)
        self.assertIn("String(value)", js)
        self.assertNotIn("min-height: 42px", css)
        self.assertIn("min-height: 44px", css)


if __name__ == "__main__":
    unittest.main()
