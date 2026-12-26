#!/usr/bin/env python3
"""Pairprint — see your confidential swap the way an observer does.

Python standard library only. Every quote is a dry quote: the payload is
built in exactly one place with dry locked on, and any response carrying a
deposit address anywhere in it is refused. No funds can move through this
server, and the plan export is a checklist for manual use, not execution.

Run:  python3 server.py            (http://127.0.0.1:8765)
Env:  PORT, HOST (default 127.0.0.1), NEAR_INTENTS_JWT (optional,
      server-side only, never logged, never sent to the browser),
      PAIRPRINT_CHECK_PER_HOUR (global uncached builder-check cap,
      default 300, 0 disables uncached checks),
      PAIRPRINT_TRUST_PROXY (default off; set to 1 only behind your own
      reverse proxy, then the last valid X-Forwarded-For address — the
      hop your proxy appended — is the rate-limit bucket)

Pre-deploy hardening: one total deadline covers reading the request
line, headers and body (dripping bytes cannot extend it), request
line/header/body sizes and header count are capped, and at most
MAX_CONCURRENT_CONNECTIONS connections are handled at once (the rest
get an immediate 503, no thread is spawned for them). The read
deadline ends once the body is in, so upstream quote latency (a few
seconds, after the body) never eats into it; the response write gets
its own timeout.
"""
import http.client
import io
import ipaddress
import json
import math
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
API_URL = "https://1click.chaindefuser.com/v0/quote"
API_HOST = "1click.chaindefuser.com"
USER_AGENT = "pairprint/0.2 (linkability lab; dry quotes only)"
MAX_BODY_BYTES = 65536
# Slowloris / connection bounds. Real requests here are tiny (a JSON
# body under 64 KiB, a handful of headers), so these caps sit far
# above legitimate traffic and far below stdlib defaults (64 KiB per
# header line, 100 headers, no read timeout, unbounded threads).
MAX_REQUEST_LINE_BYTES = 8192
MAX_HEADER_BYTES = 16384        # whole header block, CRLFs included
MAX_HEADER_LINES = 64
REQUEST_READ_TIMEOUT_SECONDS = 10.0   # total: request line+headers+body
RESPONSE_WRITE_TIMEOUT_SECONDS = 30.0
MAX_CONCURRENT_CONNECTIONS = 32
MIN_CHUNK_USD = 5.0  # below this a chunk is marked not reasonably quotable

# Curated pairs. Every pair here passed a live dry-quote smoke test in
# basic mode (201, dry, no deposit address). Asset ids are copied from the
# 1Click token list and that test record; see README for the test dates.
PAIRS = {
    "bnb-wnear": {
        "label": "BNB (BSC) to wNEAR (NEAR)",
        "origin_asset": "nep141:bnb.omdep.near",
        "destination_asset": "nep141:wrap.near",
        "origin_symbol": "BNB", "destination_symbol": "wNEAR",
        "origin_decimals": 18, "destination_decimals": 24,
        "default_amount": "0.1",
        "refund_to": "0x1111111111111111111111111111111111111111",
        "recipient": "example.near",
        "route_rarity": 55,  # one major asset, one smaller: prior, not live volume
    },
    "bnb-usdc-base": {
        "label": "BNB (BSC) to USDC (Base)",
        "origin_asset": "nep141:bnb.omdep.near",
        "destination_asset": "nep141:base-0x833589fcd6edb6e08f4c7c32d4f71b54bda02913.omft.near",
        "origin_symbol": "BNB", "destination_symbol": "USDC",
        "origin_decimals": 18, "destination_decimals": 6,
        "default_amount": "0.1",
        "refund_to": "0x1111111111111111111111111111111111111111",
        "recipient": "0x1111111111111111111111111111111111111111",
        "route_rarity": 20,  # both major
    },
    "usdt-bsc-wnear": {
        "label": "USDT (BSC) to wNEAR (NEAR)",
        "origin_asset": "nep141:bnb-0x55d398326f99059ff775485246999027b3197955.omdep.near",
        "destination_asset": "nep141:wrap.near",
        "origin_symbol": "USDT", "destination_symbol": "wNEAR",
        "origin_decimals": 18, "destination_decimals": 24,
        "default_amount": "100",
        "refund_to": "0x1111111111111111111111111111111111111111",
        "recipient": "example.near",
        "route_rarity": 55,
    },
    "usdc-bsc-wnear": {
        "label": "USDC (BSC) to wNEAR (NEAR)",
        "origin_asset": "nep141:bnb-0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d.omdep.near",
        "destination_asset": "nep141:wrap.near",
        "origin_symbol": "USDC", "destination_symbol": "wNEAR",
        "origin_decimals": 18, "destination_decimals": 24,
        "default_amount": "100",
        "refund_to": "0x1111111111111111111111111111111111111111",
        "recipient": "example.near",
        "route_rarity": 55,
    },
    # Added 23 Dec 2026 after live basic-mode dry-quote smoke tests
    # (all 201, dry, no deposit address): BNB to ETH (Base) 0.1 BNB,
    # BNB to USDC (NEAR) 0.1 BNB, USDT (BSC) to USDC (Base) 100 USDT,
    # ASTER (BSC) to wNEAR 250 ASTER. BNB to SOL was tried and failed
    # (400, dummy recipient rejected) and NEAR (BSC) to wNEAR passed
    # but was left out as redundant; neither is in this list on the
    # strength of anything but a passed test.
    "bnb-eth-base": {
        "label": "BNB (BSC) to ETH (Base)",
        "origin_asset": "nep141:bnb.omdep.near",
        "destination_asset": "nep141:base.omft.near",
        "origin_symbol": "BNB", "destination_symbol": "ETH",
        "origin_decimals": 18, "destination_decimals": 18,
        "default_amount": "0.1",
        "refund_to": "0x1111111111111111111111111111111111111111",
        "recipient": "0x1111111111111111111111111111111111111111",
        "route_rarity": 20,  # both major
    },
    "bnb-usdc-near": {
        "label": "BNB (BSC) to USDC (NEAR)",
        "origin_asset": "nep141:bnb.omdep.near",
        "destination_asset": "nep141:17208628f84f5d6ad33f0da3bbbeb27ffcb398eac501a31bd6ad2011e36133a1",
        "origin_symbol": "BNB", "destination_symbol": "USDC",
        "origin_decimals": 18, "destination_decimals": 6,
        "default_amount": "0.1",
        "refund_to": "0x1111111111111111111111111111111111111111",
        "recipient": "example.near",
        "route_rarity": 20,
    },
    "usdt-bsc-usdc-base": {
        "label": "USDT (BSC) to USDC (Base)",
        "origin_asset": "nep141:bnb-0x55d398326f99059ff775485246999027b3197955.omdep.near",
        "destination_asset": "nep141:base-0x833589fcd6edb6e08f4c7c32d4f71b54bda02913.omft.near",
        "origin_symbol": "USDT", "destination_symbol": "USDC",
        "origin_decimals": 18, "destination_decimals": 6,
        "default_amount": "100",
        "refund_to": "0x1111111111111111111111111111111111111111",
        "recipient": "0x1111111111111111111111111111111111111111",
        "route_rarity": 20,
    },
    "aster-bsc-wnear": {
        "label": "ASTER (BSC) to wNEAR (NEAR)",
        "origin_asset": "nep141:bnb-0x000ae314e2a2172a039b26378814c252734f556a.omdep.near",
        "destination_asset": "nep141:wrap.near",
        "origin_symbol": "ASTER", "destination_symbol": "wNEAR",
        "origin_decimals": 18, "destination_decimals": 24,
        "default_amount": "250",
        "refund_to": "0x1111111111111111111111111111111111111111",
        "recipient": "example.near",
        "route_rarity": 85,  # both smaller assets: prior, not live volume
    },
}

MODES = ("public", "basic", "advanced")
# Pairprint modelling assumption for how much route signal each mode hides.
# NEAR's public docs do not define the basic/advanced difference, so this
# factor is ours, labelled as an assumption everywhere it is shown.
MODE_ROUTE_FACTOR = {"public": 1.0, "basic": 0.5, "advanced": 0.25}
DENOMINATIONS_USD = [10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000,
                     25000, 50000, 100000]
REUSE_SCORES = {"fresh": 10.0, "reused": 60.0, "known": 95.0}
PATTERN_PENALTY = 12.0
# Pairprint modelling assumptions for split plans, labelled in UI/README:
# smaller chunks blend into a busier crowd (arrival rate scaled by
# 1 + SPLIT_CROWD_PER_CHUNK * (split - 1)) and chunks are spaced by
# spacing_minutes(). Neither is a NEAR claim or live volume.
SPLIT_CROWD_PER_CHUNK = 0.35
SPLIT_MIN, SPLIT_MAX = 1, 8
DELAY_MIN, DELAY_MAX = 0.0, 10080.0       # 0 to 7 days, clamped with a marker
LAMBDA_MIN, LAMBDA_MAX = 0.1, 10.0        # clamped with a marker


class BadRequest(Exception):
    """Client input problem; answered as a tidy JSON body (400, or 415
    for a non-JSON Content-Type on POST)."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- scoring
def _nearest_denomination(value):
    return min(DENOMINATIONS_USD, key=lambda d: abs(value - d) / d)


def _tail_digits(formatted):
    """Significant decimal-tail digits of a formatted token amount."""
    if not formatted or "." not in str(formatted):
        return 0
    tail = str(formatted).split(".", 1)[1].rstrip("0")
    return len(tail)


def amount_uniqueness(payout_usd, payout_formatted=None, rounded=False):
    """Component A (0-100): how unique the payout amount looks."""
    if payout_usd <= 0:
        return 100.0
    nearest = _nearest_denomination(payout_usd)
    rel_distance = abs(payout_usd - nearest) / nearest
    roundness = math.exp(-((rel_distance / 0.02) ** 2))
    distance_score = 100.0 * (1.0 - roundness)
    if rounded:
        digits = 2
    elif payout_formatted:
        digits = _tail_digits(payout_formatted)
    else:
        digits = _tail_digits(f"{payout_usd:.10f}")
    if digits <= 2:
        fingerprint = 0.0
    elif digits >= 8:
        fingerprint = 100.0
    else:
        fingerprint = (digits - 2) / 6.0 * 100.0
    return (distance_score + fingerprint) / 2.0


def lambda_per_minute(route_rarity, lambda_scale=1.0):
    """Prior arrival rate of similar swaps. Major pair: 1 per 10 minutes,
    scaled down for rarer routes. A prior, not live volume."""
    base = 0.1 * (20.0 / max(route_rarity, 1.0))
    return base * max(lambda_scale, 0.01)


def denomination_chunks(payout_usd, split):
    """Denomination plan that does not resize the swap.

    For split >= 2 the plan is (split - 1) chunks of one standard
    denomination plus ONE remainder chunk, so the chunks sum to the
    baseline payout exactly. The denomination chosen is the one whose
    worst chunk looks least unique. Returns None when no standard
    denomination fits (for example 8 chunks of a $45 payout: even the
    smallest $10 denomination overflows the total).
    For split == 1 there is no room for a remainder chunk, so the single
    chunk is the nearest denomination and the swap IS resized; callers
    must surface that delta instead of hiding it.
    """
    if split <= 1:
        standard = float(_nearest_denomination(payout_usd))
        return {"chunks": [standard], "standardUsd": standard,
                "standardCount": 1, "remainderUsd": None, "resized": True}
    best = None
    for denom in DENOMINATIONS_USD:
        remainder = payout_usd - (split - 1) * denom
        if remainder < MIN_CHUNK_USD:
            continue
        # Worst-chunk uniqueness decides; the standard chunks score ~0,
        # so this is really about how denomination-like the remainder is.
        worst = amount_uniqueness(remainder, f"{remainder:.10f}")
        candidate = (worst, abs(remainder - denom), denom, remainder)
        if best is None or candidate < best:
            best = candidate
    if best is None:
        return None
    _, _, denom, remainder = best
    return {"chunks": [float(denom)] * (split - 1) + [remainder],
            "standardUsd": float(denom), "standardCount": split - 1,
            "remainderUsd": remainder, "resized": False}


def spacing_minutes(split, delay_minutes):
    """Assumed spacing between split chunks, capped so a 12 h delay plan
    does not silently become a two-day plan. A Pairprint assumption."""
    if split <= 1:
        return 0.0
    return min(max(5.0, delay_minutes / 4.0), 30.0)


def _clamp(value, low, high):
    return max(low, min(high, value))


def _score_core(snapshot, split, delay_minutes, denomination, jitter,
                address_reuse, mode, lambda_scale):
    payout_usd = float(snapshot["payoutUsd"])
    settlement_min = float(snapshot.get("settlementSeconds") or 60) / 60.0
    rarity = float(snapshot.get("routeRarity") or 55)

    warnings = []
    denom_plan = denomination_chunks(payout_usd, split) if denomination else None
    denomination_applied = bool(denomination and denom_plan)
    if denomination and not denom_plan:
        warnings.append(
            "Standard sizes do not fit this split: even the smallest "
            "$10 standard size is more than the payout, so the smaller "
            "swaps stay equal-sized and unrounded.")
    if denomination_applied:
        chunks = denom_plan["chunks"]
    else:
        chunks = [payout_usd / split] * split
    total_payout = sum(chunks)
    delta_usd = total_payout - payout_usd
    delta_pct = (delta_usd / payout_usd * 100.0) if payout_usd else 0.0
    if abs(delta_pct) > 2.0:
        warnings.append(
            f"Rounding to a standard size resizes this swap by "
            f"{delta_pct:+.1f}% (total payout ${total_payout:,.2f} vs "
            f"${payout_usd:,.2f} swapping all at once, difference "
            f"${delta_usd:+,.2f}). That difference is part of the "
            "plan's cost, not a rounding detail.")
    below_minimum = min(chunks) < MIN_CHUNK_USD
    if below_minimum:
        warnings.append(
            f"The smallest of these swaps is ${min(chunks):,.2f}, "
            f"below the "
            f"${MIN_CHUNK_USD:,.0f} minimum we treat as reasonably "
            "quotable. Expect minimum-amount failures or poor pricing "
            "at that size.")

    # Weakest chunk decides component A: an observer only needs one chunk.
    payout_amount = snapshot.get("payoutAmount")
    a_values = []
    for chunk in chunks:
        is_standard = (denomination_applied
                       and chunk == denom_plan["standardUsd"])
        formatted = None
        if payout_amount and not is_standard:
            try:
                formatted = f"{float(payout_amount) * chunk / payout_usd:.12f}"
            except (TypeError, ValueError, ZeroDivisionError):
                formatted = None
        a_values.append(amount_uniqueness(chunk, formatted,
                                          rounded=is_standard))
    a = max(a_values)

    spacing_min = spacing_minutes(split, delay_minutes)
    window_min = settlement_min + delay_minutes + (split - 1) * spacing_min
    lam = lambda_per_minute(rarity, lambda_scale) * (
        1.0 + SPLIT_CROWD_PER_CHUNK * (split - 1))
    candidates = lam * window_min
    b = 100.0 / (1.0 + candidates)

    mode_factor = MODE_ROUTE_FACTOR[mode]
    d = REUSE_SCORES[address_reuse]
    li = 0.35 * a + 0.25 * b + 0.20 * rarity * mode_factor + 0.20 * d
    penalty = PATTERN_PENALTY if (split > 1 and not jitter) else 0.0
    li = max(0.0, min(100.0, li + penalty))
    return {
        "li": li, "a": a, "b": b, "c": rarity * mode_factor, "d": d,
        "candidates": candidates, "window_min": window_min,
        "spacing_min": spacing_min, "chunks": chunks,
        "total_payout": total_payout, "delta_usd": delta_usd,
        "delta_pct": delta_pct, "denom_plan": denom_plan,
        "denomination_applied": denomination_applied,
        "below_minimum": below_minimum, "warnings": warnings,
        "penalty": penalty, "mode_factor": mode_factor,
    }


def score_plan(snapshot, split=1, delay_minutes=0, denomination=False,
               jitter=True, address_reuse="fresh", mode="basic",
               lambda_scale=1.0):
    """Linkability Index for one plan. Deterministic, no network.

    LI = 0.35*A + 0.25*B + 0.20*C*mode_factor + 0.20*D, weakest chunk
    plus a pattern penalty for equal, evenly spaced chunks. Split, delay
    and lambda are clamped to sane ranges; every clamp is reported in
    the "clamped" list instead of happening silently. The result also
    carries an uncertainty interval: the same plan scored with the
    arrival-rate prior halved and doubled.
    """
    clamped = []
    raw_split = int(split)
    split = int(_clamp(raw_split, SPLIT_MIN, SPLIT_MAX))
    if split != raw_split:
        clamped.append(f"split {raw_split} clamped to {split}")
    raw_delay = float(delay_minutes)
    delay_minutes = _clamp(raw_delay, DELAY_MIN, DELAY_MAX)
    if delay_minutes != raw_delay:
        clamped.append(f"delayMinutes {raw_delay:g} clamped to {delay_minutes:g}")
    raw_lambda = float(lambda_scale)
    lambda_scale = _clamp(raw_lambda, LAMBDA_MIN, LAMBDA_MAX)
    if lambda_scale != raw_lambda:
        clamped.append(f"arrival-rate scale {raw_lambda:g} clamped "
                       f"to {lambda_scale:g}")

    core = _score_core(snapshot, split, delay_minutes, denomination,
                       jitter, address_reuse, mode, lambda_scale)
    low_core = _score_core(snapshot, split, delay_minutes, denomination,
                           jitter, address_reuse, mode, lambda_scale * 2.0)
    high_core = _score_core(snapshot, split, delay_minutes, denomination,
                            jitter, address_reuse, mode, lambda_scale * 0.5)
    li = core["li"]
    interval_low = round(min(low_core["li"], li), 1)
    interval_high = round(max(high_core["li"], li), 1)
    payout_usd = float(snapshot["payoutUsd"])
    denom_plan = core["denom_plan"]
    return {
        "linkabilityIndex": round(li, 1),
        "liInterval": {
            "low": interval_low, "high": interval_high,
            "note": ("Same plan if similar swaps arrive twice as often "
                     "(low) or half as often (high) as we assume. That "
                     "arrival rate is an assumption, so the score is "
                     "shown as a range, not a point."),
        },
        "band": band_for(li),
        "components": {
            "amountUniqueness": round(core["a"], 1),
            "timeWindow": round(core["b"], 1),
            "routeRarity": round(core["c"], 1),
            "addressReuse": round(core["d"], 1),
        },
        "weights": {"amountUniqueness": 0.35, "timeWindow": 0.25,
                    "routeRarity": 0.20, "addressReuse": 0.20},
        "candidatePayouts": round(core["candidates"], 2),
        "candidateLabel": candidate_label(core["candidates"]),
        "windowMinutes": round(core["window_min"], 1),
        "spacingMinutes": round(core["spacing_min"], 1),
        "chunkPayoutUsd": round(core["total_payout"] / split, 2),
        "chunkPayoutsUsd": [round(c, 2) for c in core["chunks"]],
        "totalPayoutUsd": round(core["total_payout"], 2),
        "baselinePayoutUsd": round(payout_usd, 2),
        "payoutDeltaUsd": round(core["delta_usd"], 2),
        "payoutDeltaPct": round(core["delta_pct"], 2),
        "denominationApplied": core["denomination_applied"],
        "denominationPlan": (None if not core["denomination_applied"] else {
            "standardUsd": denom_plan["standardUsd"],
            "standardCount": denom_plan["standardCount"],
            "remainderUsd": (None if denom_plan["remainderUsd"] is None
                             else round(denom_plan["remainderUsd"], 2)),
            "resized": denom_plan["resized"],
        }),
        "belowMinimum": core["below_minimum"],
        "minChunkUsd": MIN_CHUNK_USD,
        "warnings": core["warnings"],
        "clamped": clamped,
        "patternPenalty": core["penalty"],
        "mode": mode,
        "modeRouteFactor": core["mode_factor"],
        "split": split,
        "delayMinutes": delay_minutes,
        "denomination": bool(denomination),
        "jitter": bool(jitter),
        "addressReuse": address_reuse,
        "lambdaScale": lambda_scale,
    }


def band_for(li):
    if li <= 25:
        return "Hard to pair"
    if li <= 50:
        return "Moderate"
    if li <= 75:
        return "Easy to pair"
    return "Almost certainly found"


def candidate_label(candidates):
    n = int(round(candidates)) + 1
    if n <= 1:
        return "Your payout stands alone in its time window"
    return f"About 1 of {n} candidate payouts in its time window"


VERDICT_COPY = {
    "Hard to pair": (
        "This swap is hard to pair.",
        "OK to go ahead as planned. The checklist keeps it that way."),
    "Moderate": (
        "This swap might be paired.",
        "Worth fixing first — one priced plan is ready below."),
    "Easy to pair": (
        "An observer can probably pair this swap.",
        "Don't swap like this if pairing matters. Use the fix."),
    "Almost certainly found": (
        "This swap will almost certainly be paired.",
        "Don't swap like this. Use the fix, or don't swap."),
}
VERDICT_ASSUMPTION = (
    "We assume about 1 similar swap per 10 minutes on a major pair, and "
    "that confidential mode hides route signal only, not amount or "
    "timing — our assumptions, not measured volume or a NEAR claim.")


def _trim_number(value):
    return f"{float(value):g}"


def build_verdict(score, payout_usd, address_reuse):
    """Plain-language verdict for the swap exactly as entered.

    Pure function of a baseline score (one chunk, no delay, no
    denomination, the user's mode and address status). The copy lives
    here, server-side, so the page and the check API can never diverge.
    The interval, the key assumption and the both-ends-public limit are
    part of the verdict itself, not footnotes: the headline must never
    be readable as a guarantee.
    """
    band = score["band"]
    headline, action = VERDICT_COPY[band]
    components = score["components"]
    # Why: the component with the largest weighted contribution.
    # A fresh address is not a reason, so reuse only competes when the
    # address has actually been used or is known.
    contributions = [
        ("amount", 0.35 * components["amountUniqueness"]),
        ("time", 0.25 * components["timeWindow"]),
        ("route", 0.20 * components["routeRarity"]),
    ]
    if address_reuse in ("reused", "known"):
        contributions.append(("reuse", 0.20 * components["addressReuse"]))
    driver = max(contributions, key=lambda item: item[1])[0]
    if driver == "amount":
        why = (f"Why: your payout amount is unusual — "
               f"${float(payout_usd):,.2f} matches few other payouts.")
    elif driver == "time":
        why = f"Why: it lands in a quiet window. {score['candidateLabel']}."
    elif driver == "route":
        why = "Why: this route is uncommon, so it stands out."
    elif address_reuse == "known":
        why = ("Why: the destination address is publicly known as yours.")
    else:
        why = ("Why: the destination address has been used publicly before.")
    interval = score["liInterval"]
    interval_text = (
        f"Linkability Index {_trim_number(score['linkabilityIndex'])} "
        f"(0–100, higher means easier to pair; an index, not a "
        f"probability), range "
        f"{_trim_number(interval['low'])}–{_trim_number(interval['high'])} "
        "if similar swaps arrive half or twice as often as we assume.")
    if band == "Hard to pair":
        public_ends = ("Hard to pair is not invisible: your deposit and "
                       "payout stay public in every mode.")
    else:
        public_ends = "Your deposit and payout stay public in every mode."
    return {
        "band": band,
        "headline": headline,
        "action": action,
        "why": why,
        "linkabilityIndex": score["linkabilityIndex"],
        "liInterval": interval,
        "intervalText": interval_text,
        "assumptionText": VERDICT_ASSUMPTION,
        "publicEndsText": public_ends,
        "candidateLabel": score["candidateLabel"],
        "candidatePayouts": score["candidatePayouts"],
        "components": components,
        "assumptions": [interval_text, VERDICT_ASSUMPTION, public_ends],
        "warnings": list(score.get("warnings") or []),
        "clamped": list(score.get("clamped") or []),
    }


# ------------------------------------------------------- recommendation
def cost_model(full, quarter):
    """Linear cost model cost(x) = fixed + proportional*x from two quotes.
    Cost is input USD minus output USD at each size."""
    if not full or not quarter:
        return None
    x1, c1 = full["amountInUsd"], full["amountInUsd"] - full["amountOutUsd"]
    xq, cq = quarter["amountInUsd"], quarter["amountInUsd"] - quarter["amountOutUsd"]
    if None in (x1, xq) or x1 <= 0 or xq <= 0 or x1 == xq:
        return None
    proportional = (c1 - cq) / (x1 - xq)
    fixed = c1 - proportional * x1
    if fixed < 0 or proportional < 0:
        fixed, proportional = 0.0, max(c1, 0.0) / x1
    return {"fixedUsd": fixed, "proportional": proportional}


def plan_cost_usd(model, total_input_usd, split):
    if model is None:
        return None
    return split * model["fixedUsd"] + model["proportional"] * total_input_usd


def recommend(snapshot, models, address_reuse="fresh", lambda_scale=1.0):
    """Three Pareto presets from a small local grid. No new quotes.

    Only modes with a live cost model are ever recommended: when
    confidential modes are not configured (their models are None) the
    presets are public-mode plans, labelled as such, never basic or
    advanced plans the deployment cannot price. Fastest is locked to
    the honest baseline (one chunk, no delay, no denomination, baseline
    mode). Denomination plans in the grid are standard-denomination
    chunks plus one remainder chunk, so their total payout equals the
    baseline payout; the delta is still reported on every preset.
    """
    payout_usd = float(snapshot["payoutUsd"])
    input_usd = float(snapshot.get("amountInUsd") or payout_usd)
    settlement_min = float(snapshot.get("settlementSeconds") or 60) / 60.0
    models = models or {}
    confidential_modes = [m for m in ("basic", "advanced") if models.get(m)]
    grid_modes = confidential_modes or ["public"]
    baseline_mode = ("basic" if models.get("basic")
                     else "advanced" if models.get("advanced") else "public")
    baseline_cost = plan_cost_usd(models.get(baseline_mode), input_usd, 1)
    baseline = score_plan(snapshot, mode=baseline_mode,
                          address_reuse=address_reuse, lambda_scale=lambda_scale)

    plans = []
    for split in (1, 2, 3, 4, 6, 8):
        for denomination in (False, True):
            if denomination and split < 2:
                continue  # one chunk cannot hold standard + remainder
            for delay in (0, 15, 60, 240, 720):
                for mode in grid_modes:
                    scored = score_plan(
                        snapshot, split=split, delay_minutes=delay,
                        denomination=denomination, jitter=True,
                        address_reuse=address_reuse, mode=mode,
                        lambda_scale=lambda_scale)
                    if denomination and not scored["denominationApplied"]:
                        continue  # denominations do not fit this split
                    total_payout = scored["totalPayoutUsd"]
                    scaled_input = (input_usd * total_payout / payout_usd
                                    if payout_usd else input_usd)
                    cost = plan_cost_usd(models.get(mode), scaled_input, split)
                    extra = (None if cost is None or baseline_cost is None
                             else round(cost - baseline_cost, 4) + 0.0)
                    if extra == 0:
                        extra = 0.0  # never show a negative zero fee
                    spacing = spacing_minutes(split, delay)
                    total_min = settlement_min + delay + (split - 1) * spacing
                    plans.append({
                        "split": split, "delayMinutes": delay,
                        "denomination": denomination, "jitter": True,
                        "mode": mode,
                        "linkabilityIndex": scored["linkabilityIndex"],
                        "liInterval": scored["liInterval"],
                        "band": scored["band"],
                        "extraCostUsd": extra,
                        "extraCostPct": (None if extra is None or not input_usd
                                         else round(extra / input_usd * 100, 3)),
                        "totalMinutes": round(total_min, 1),
                        "spacingMinutes": round(spacing, 1),
                        "chunkPayoutUsd": scored["chunkPayoutUsd"],
                        "chunkPayoutsUsd": scored["chunkPayoutsUsd"],
                        "totalPayoutUsd": total_payout,
                        "baselinePayoutUsd": scored["baselinePayoutUsd"],
                        "payoutDeltaUsd": scored["payoutDeltaUsd"],
                        "denominationPlan": scored["denominationPlan"],
                        "belowMinimum": scored["belowMinimum"],
                        "warnings": scored["warnings"],
                        "candidateLabel": scored["candidateLabel"],
                    })
    # Chunks below the reasonable minimum are not recommended when any
    # quotable plan exists; they stay visible in manual scoring, marked.
    quotable = [p for p in plans if not p["belowMinimum"]]
    if quotable:
        plans = quotable

    def dominates(p, q):
        pc, qc = p["extraCostUsd"] or 0.0, q["extraCostUsd"] or 0.0
        better = (p["linkabilityIndex"] <= q["linkabilityIndex"]
                  and pc <= qc and p["totalMinutes"] <= q["totalMinutes"])
        strictly = (p["linkabilityIndex"] < q["linkabilityIndex"]
                    or pc < qc or p["totalMinutes"] < q["totalMinutes"])
        return better and strictly

    frontier = [p for p in plans
                if not any(dominates(o, p) for o in plans if o is not p)]
    pool = frontier or plans

    def plan_key(p):
        return (p["split"], p["delayMinutes"], p["denomination"], p["mode"])

    fastest = next(p for p in plans
                   if p["split"] == 1 and p["delayMinutes"] == 0
                   and not p["denomination"] and p["mode"] == baseline_mode)
    hardest = min(pool, key=lambda p: (p["linkabilityIndex"],
                                       p["extraCostUsd"] or 0.0,
                                       p["totalMinutes"]))

    def efficiency(p):
        drop = baseline["linkabilityIndex"] - p["linkabilityIndex"]
        price = (max(p["extraCostUsd"] or 0.0, 0.0)
                 + abs(p["payoutDeltaUsd"]) + 0.02
                 + 0.01 * (p["totalMinutes"] / 60.0))
        return drop / price

    balanced_candidates = [p for p in pool
                           if plan_key(p) != plan_key(fastest)
                           and plan_key(p) != plan_key(hardest)
                           and p["linkabilityIndex"] < baseline["linkabilityIndex"]]
    if not balanced_candidates:
        balanced_candidates = [p for p in plans
                               if plan_key(p) != plan_key(fastest)
                               and plan_key(p) != plan_key(hardest)]
    balanced = (max(balanced_candidates, key=efficiency)
                if balanced_candidates else hardest)

    public_only = grid_modes == ["public"]
    notes = {
        "Fastest": ("No extra steps. This is the honest baseline"
                    + (" (public mode only on this deployment)."
                       if public_only else ".")),
        "Balanced": "Biggest drop in linkability per dollar and hour spent.",
        "Hardest to pair": "Lowest linkability in the grid, cost shown as-is.",
    }
    presets = []
    for name, plan in (("Fastest", fastest), ("Balanced", balanced),
                       ("Hardest to pair", hardest)):
        entry = dict(plan)
        entry["name"] = name
        entry["note"] = notes[name]
        entry["liDrop"] = round(
            baseline["linkabilityIndex"] - plan["linkabilityIndex"], 1)
        presets.append(entry)
    presets.sort(key=lambda p: -p["linkabilityIndex"])
    return {"baseline": baseline, "presets": presets,
            "baselineMode": baseline_mode, "publicOnly": public_only}


# ------------------------------------------------------------ plan export
CHECKLIST_SCHEMA = "pairprint.checklist/1"


def build_plan_export(snapshot, plan, pair_label=None,
                      origin_symbol=None, destination_symbol=None,
                      pair_id=None):
    """Checklist for one plan. Text + JSON, no execution, no funds.

    The plan dict carries split/delayMinutes/denomination/jitter/mode
    (a preset or the manual settings); scoring is recomputed here so
    the exported numbers always match the model, not client claims.
    """
    scored = score_plan(
        snapshot, split=plan["split"], delay_minutes=plan["delayMinutes"],
        denomination=plan["denomination"], jitter=plan["jitter"],
        address_reuse=plan.get("addressReuse", "fresh"), mode=plan["mode"],
        lambda_scale=plan.get("lambdaScale", 1.0))
    extra = plan.get("extraCostUsd")
    steps = []
    chunks = scored["chunkPayoutsUsd"]
    denom = scored["denominationPlan"]
    spacing = scored["spacingMinutes"]
    for index, chunk in enumerate(chunks, start=1):
        kind = "smaller swap"
        if denom and scored["denominationApplied"]:
            kind = ("standard-size smaller swap"
                    if index <= denom["standardCount"]
                    else "last smaller swap, sized so the total stays "
                         "the same as swapping all at once")
        wait = scored["delayMinutes"] if index == 1 else spacing
        offset = scored["delayMinutes"] + (index - 1) * spacing
        steps.append({
            "step": index, "chunkPayoutUsd": chunk,
            "targetPayoutUsd": chunk, "kind": kind,
            "mode": scored["mode"],
            "waitBeforeMinutes": round(wait, 1),
            # Relative schedule: minutes after the user decides to
            # start (t0). No absolute timestamp is frozen into the
            # plan, because prices and the start time both move.
            "scheduledOffsetMinutes": round(offset, 1),
            "jitter": scored["jitter"],
            "manualAction": (
                "Manually place this smaller swap yourself, in the "
                "mode above, only after the re-quote below. "
                "Pairprint executes nothing."),
            # Machine-readable re-quote instruction. amountUsd is
            # the chunk's target payout as an approximation of the
            # input size; the live quote at action time decides.
            "requote": {
                "instruction": (
                    "Re-quote this chunk right before acting; "
                    "prices move and this plan ages immediately."),
                "endpoint": "POST /api/check",
                "body": {
                    "pair": pair_id,
                    "amountUsd": chunk,
                    "mode": scored["mode"],
                    "addressReuse": scored["addressReuse"],
                },
            },
        })
    warnings = list(scored["warnings"]) + [
        "Dry quotes only: Pairprint priced this plan with dry quotes and "
        "moved no funds. This checklist does not execute anything.",
        "Re-quote every smaller swap right before you act: prices, "
        "settlement times move, and the numbers here age immediately.",
        "Deposit and payout stay public in every mode. This plan makes "
        "pairing harder in our model; it does not make a swap invisible.",
        "Use a fresh destination address if you can; address reuse is "
        "scored separately and can undo the rest of the plan.",
    ]
    export = {
        "schema": CHECKLIST_SCHEMA,
        "tool": "Pairprint plan checklist",
        "dryOnly": True,
        "executes": False,
        "requoteBeforeEachStep": True,
        "scheduleNote": (
            "scheduledOffsetMinutes is relative to whenever the "
            "user starts (t0); it is not an absolute timestamp."),
        "pair": pair_label,
        "pairId": pair_id,
        "originSymbol": origin_symbol,
        "destinationSymbol": destination_symbol,
        "mode": scored["mode"],
        "split": scored["split"],
        "delayMinutes": scored["delayMinutes"],
        "spacingMinutes": spacing,
        "denomination": scored["denomination"],
        "denominationPlan": denom,
        "jitter": scored["jitter"],
        "addressReuse": scored["addressReuse"],
        "linkabilityIndex": scored["linkabilityIndex"],
        "liInterval": scored["liInterval"],
        "band": scored["band"],
        "baselinePayoutUsd": scored["baselinePayoutUsd"],
        "totalPayoutUsd": scored["totalPayoutUsd"],
        "payoutDeltaUsd": scored["payoutDeltaUsd"],
        "extraCostUsd": extra,
        "steps": steps,
        "warnings": warnings,
    }
    lines = [
        "# Pairprint plan checklist",
        "",
        f"Pair: {pair_label or 'not specified'}",
        f"Mode: {scored['mode']} · "
        + (f"{scored['split']} smaller swaps · "
           if scored['split'] > 1 else "one swap · ")
        + f"wait {scored['delayMinutes']:g} min before the first"
        + (f" · about {spacing:g} min between swaps"
           if scored['split'] > 1 else "")
        + f" · standard sizes "
          f"{'on' if scored['denomination'] else 'off'}"
        + f" · vary the sizes and timing a little "
          f"{'on' if scored['jitter'] else 'off'}",
        f"Linkability Index {scored['linkabilityIndex']} "
        f"(range {scored['liInterval']['low']}–{scored['liInterval']['high']} "
        "if similar swaps arrive half or twice as often as we assume) — "
        f"{scored['band']}. An index, not a probability.",
        # Same cost sentence as the fix card: "no extra cost" only
        # when neither the fees nor the payout total move by more
        # than a cent, so the card and this file never disagree.
        (f"Total payout ${scored['totalPayoutUsd']:,.2f}, the same as "
         "swapping all at once"
         if abs(scored['payoutDeltaUsd']) <= 0.01
         else f"Total payout ${scored['totalPayoutUsd']:,.2f} vs "
              f"${scored['baselinePayoutUsd']:,.2f} swapping all at "
              f"once (difference ${scored['payoutDeltaUsd']:+,.2f})")
        + ("; fees not priced." if extra is None
           else "; no extra cost."
           if extra <= 0.01 and abs(scored['payoutDeltaUsd']) <= 0.01
           else f"; extra fees about ${extra:,.2f}."),
        "",
        "## Steps (manual, in order)",
        "",
    ]
    for step in steps:
        if step["jitter"] and scored["split"] > 1 and scored["denominationApplied"]:
            jitter_note = ("; keep this amount exact and vary only "
                           "the timing a little.")
        elif step["jitter"] and scored["split"] > 1:
            jitter_note = "; vary the size ±3% and the timing a little."
        else:
            jitter_note = "."
        kind_note = (f" ({step['kind']})"
                     if scored["denominationApplied"] else "")
        lines.append(
            f"- [ ] Step {step['step']}: wait "
            f"{step['waitBeforeMinutes']:g} min, then swap about "
            f"${step['chunkPayoutUsd']:,.2f} payout in "
            f"{step['mode']} mode{kind_note}" + jitter_note)
    lines += ["", "## Warnings", ""]
    lines += [f"- {warning}" for warning in warnings]
    lines.append("")
    return {"plan": export, "markdown": "\n".join(lines),
            "filename": "pairprint-plan.md"}


# ---------------------------------------------------------------- quotes
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("redirect refused, verify the endpoint")


def confidential_available():
    """Honest availability: only a non-empty server-side env JWT counts."""
    return bool(os.environ.get("NEAR_INTENTS_JWT", "").strip())


def build_quote_payload(pair, amount_smallest, mode):
    """The only place a quote payload is built. Dry is locked on here."""
    payload = {
        "dry": True,
        "swapType": "EXACT_INPUT",
        "slippageTolerance": 100,
        "originAsset": pair["origin_asset"],
        "depositType": "ORIGIN_CHAIN",
        "destinationAsset": pair["destination_asset"],
        "amount": str(amount_smallest),
        "refundTo": pair["refund_to"],
        "refundType": "ORIGIN_CHAIN",
        "recipient": pair["recipient"],
        "recipientType": "DESTINATION_CHAIN",
        "deadline": (datetime.now(timezone.utc) + timedelta(minutes=10)
                     ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "quoteWaitingTimeMs": 1000,
    }
    if mode in ("basic", "advanced"):
        payload["confidentiality"] = mode
    assert payload["dry"] is True
    return payload


def _contains_deposit_address(node):
    """True if any nested key names a deposit address and carries a
    value. Keys are normalised (lowercase, every non-alphanumeric
    dropped) before matching, so DepositAddress, DEPOSITADDRESS,
    deposit-address and deposit_address all refuse the quote exactly
    like depositAddress; an upstream casing change cannot slip a
    deposit address past the dry-quote abort. Empty/null values do
    not abort (nothing to deposit to)."""
    if isinstance(node, dict):
        for key, value in node.items():
            normalised = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if normalised in ("depositaddress", "depositaddresses") \
                    and value:
                return True
            if _contains_deposit_address(value):
                return True
    elif isinstance(node, (list, tuple)):
        return any(_contains_deposit_address(item) for item in node)
    return False


def _sanitize_upstream_text(value):
    """Upstream error text is shown to users; strip markup and controls."""
    text = re.sub(r"<[^>]*>", " ", str(value))
    text = "".join(ch for ch in text if ch >= " " or ch in "\t")
    return re.sub(r"\s+", " ", text).strip()[:200] or "Quote unavailable."


def fetch_quote(pair, amount_smallest, mode):
    """One dry quote. Returns a summary dict; errors stay per-mode."""
    payload = build_quote_payload(pair, amount_smallest, mode)
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    env_jwt = os.environ.get("NEAR_INTENTS_JWT", "").strip()
    if mode in ("basic", "advanced") and env_jwt:
        headers["X-API-Key"] = env_jwt
    if mode in ("basic", "advanced") and not env_jwt:
        return {"mode": mode, "ok": False, "errorCode": "not_configured",
                "error": "Confidential mode is not configured on this deployment."}
    request = urllib.request.Request(
        API_URL, data=json.dumps(payload).encode(), headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=30) as response:
            status = response.status
            raw = response.read().decode(errors="replace")
    except urllib.error.HTTPError as error:
        status = error.code
        raw = error.read().decode(errors="replace")
    except Exception as error:  # network, timeout, redirect refusal
        return {"mode": mode, "ok": False, "errorCode": "network",
                "error": "Quote request failed: "
                         + _sanitize_upstream_text(type(error).__name__)}
    try:
        body = json.loads(raw)
    except Exception:
        return {"mode": mode, "ok": False, "httpStatus": status,
                "errorCode": "upstream",
                "error": "Quote API returned a non-JSON response."}
    if not isinstance(body, dict):
        return {"mode": mode, "ok": False, "httpStatus": status,
                "errorCode": "upstream",
                "error": "Quote API returned an unexpected response."}
    if _contains_deposit_address(body):
        # A dry quote must never carry a deposit address. Refuse it whole.
        return {"mode": mode, "ok": False, "httpStatus": status,
                "errorCode": "deposit_address_refused",
                "error": "Refused: dry quote unexpectedly carried a deposit address."}
    quote = body.get("quote") or {}
    if status not in (200, 201) or not isinstance(quote, dict) or not quote:
        message = body.get("message") or body.get("error") or "Quote unavailable."
        code = "auth" if status in (401, 403) else "upstream"
        return {"mode": mode, "ok": False, "httpStatus": status,
                "errorCode": code,
                "error": _sanitize_upstream_text(message)}
    return {
        "mode": mode, "ok": True, "httpStatus": status,
        "amountIn": quote.get("amountIn"),
        "amountInFormatted": quote.get("amountInFormatted"),
        "amountInUsd": _as_float(quote.get("amountInUsd")),
        "amountOut": quote.get("amountOut"),
        "amountOutFormatted": quote.get("amountOutFormatted"),
        "amountOutUsd": _as_float(quote.get("amountOutUsd")),
        "minAmountOut": quote.get("minAmountOut"),
        "minAmountOutFormatted": _format_smallest(
            quote.get("minAmountOut"), pair["destination_decimals"]),
        "timeEstimateSeconds": quote.get("timeEstimate"),
    }


def _format_smallest(value, decimals):
    try:
        return f"{int(value) / (10 ** decimals):.{min(decimals, 8)}f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return None


def _as_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def to_smallest(amount_token, decimals):
    return int(round(float(amount_token) * (10 ** decimals)))


ASSUMPTIONS = {
    "modeRouteFactor": MODE_ROUTE_FACTOR,
    "modeFactorNote": ("Pairprint modelling assumption. NEAR's public "
                       "docs do not define the basic/advanced "
                       "difference, so treat the factor as ours, "
                       "not a NEAR claim."),
    "routeRarityNote": "Rarity tier we assume, not live pair volume.",
    "lambdaNote": "Arrival rate we assume for similar swaps, not live volume.",
    "splitNote": ("Pairprint assumption: smaller chunks blend into "
                  "a busier crowd (arrival rate scaled by "
                  "1 + 0.35 per extra chunk) and chunks are spaced "
                  "5-30 minutes apart on top of your delay."),
    "intervalNote": ("LI is shown with a range from halving and "
                     "doubling the arrival rate we assume."),
    "denominationNote": ("Denomination plans are standard-"
                         "denomination chunks plus one remainder "
                         "chunk, so the total payout equals the "
                         "baseline; any delta is shown explicitly."),
}

# ------------------------------------------------------------ analyze
_cache = {}
_cache_lock = threading.Lock()
_last_analyze = {}
_score_hits = {}
CACHE_TTL = 60.0
CACHE_MAX_ENTRIES = 64
RATE_LIMIT_SECONDS = 5.0
SCORE_RATE_LIMIT = 240          # score calls per IP per minute
SCORE_RATE_WINDOW = 60.0
# Check API quota containment (see README "Check API for builders").
# The burst bucket above (_last_analyze) is shared with analyze so the
# two endpoints cannot be alternated to double the pricing rate.
CHECK_PER_IP_PER_HOUR = 120     # uncached checks per IP per hour
CHECK_TOTAL_PER_IP_PER_MINUTE = 240   # cached + uncached, per IP
_check_uncached_hits = {}       # ip -> [timestamps], rolling hour
_check_global_hits = []         # [timestamps], rolling hour, all IPs
_check_total_hits = {}          # ip -> [timestamps], rolling minute


def check_per_hour_cap():
    """Global uncached-check cap, operator-tunable. 0 disables uncached
    checks (cached ones still serve); a broken value falls back to the
    default rather than silently opening the quota."""
    raw = os.environ.get("PAIRPRINT_CHECK_PER_HOUR", "").strip()
    if not raw:
        return 300
    try:
        return max(0, int(raw))
    except ValueError:
        return 300


def _cache_get(key):
    now = time.time()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and now - cached[0] < CACHE_TTL:
            return cached[1]
        if cached:
            del _cache[key]
    return None


def _cache_put(key, result):
    """Bounded cache. Only complete successes are stored: a partial
    failure (fix could not be priced, confidential degradation, any
    quote mode down) is never replayed for 60 s after upstream recovers,
    so a retry always re-quotes."""
    if not result.get("ok"):
        return
    if "fix" in result and result["fix"] is None:
        return
    check = result.get("check") or {}
    if check.get("pricedMode") and check["pricedMode"] != check.get("mode"):
        return
    if result.get("warnings"):
        return
    quotes = result.get("quotes") or {}
    if any(not q.get("ok") for q in quotes.values()):
        return
    models = result.get("costModels") or {}
    if models and any(model is None for model in models.values()):
        return  # a quarter quote failed; the fix could not be priced
    if result.get("pricedMode") and result.get("requestedMode") \
            and result["pricedMode"] != result["requestedMode"]:
        return
    now = time.time()
    with _cache_lock:
        expired = [k for k, (when, _) in _cache.items()
                   if now - when >= CACHE_TTL]
        for stale in expired:
            del _cache[stale]
        _cache[key] = (now, result)
        while len(_cache) > CACHE_MAX_ENTRIES:
            oldest = min(_cache, key=lambda k: _cache[k][0])
            del _cache[oldest]


def analyze(pair_id, amount_token, strategy_mode="basic",
            address_reuse="fresh", lambda_scale=1.0):
    pair = PAIRS[pair_id]
    amount_smallest = to_smallest(amount_token, pair["origin_decimals"])
    quarter_smallest = max(amount_smallest // 4, 1)
    jobs = [(mode, amount_smallest, "full") for mode in MODES]
    jobs += [(mode, quarter_smallest, "quarter") for mode in MODES]
    results = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch_quote, pair, amount, mode): (mode, size)
                   for mode, amount, size in jobs}
        for future, key in futures.items():
            try:
                results[key] = future.result()
            except Exception:
                results[key] = {"mode": key[0], "ok": False,
                                "errorCode": "network",
                                "error": "Quote request failed."}

    quotes = {mode: results[(mode, "full")] for mode in MODES}
    models = {}
    for mode in MODES:
        full, quarter = results[(mode, "full")], results[(mode, "quarter")]
        models[mode] = (cost_model(full, quarter)
                        if full.get("ok") and quarter.get("ok") else None)

    # Availability is derived from what actually happened: a confidential
    # quote that succeeded proves it; not-configured/auth failures prove
    # the opposite, whatever the pre-check believed.
    confidential_ok = any(quotes[m].get("ok") for m in ("basic", "advanced"))
    confidential_blocked = any(
        quotes[m].get("errorCode") in ("not_configured", "auth")
        for m in ("basic", "advanced"))
    available = confidential_ok or (confidential_available()
                                    and not confidential_blocked)

    reference = None
    for mode in (strategy_mode, "basic", "advanced", "public"):
        if quotes[mode].get("ok") and quotes[mode].get("amountOutUsd"):
            reference = quotes[mode]
            break
    if reference is None:
        return {"ok": False, "pair": pair_id, "quotes": quotes,
                "confidentialAvailable": available,
                "requestedMode": strategy_mode, "pricedMode": None,
                "quoteError": "No quote mode succeeded for this pair "
                              "and amount.",
                "error": "No quote mode succeeded for this pair and amount."}

    snapshot = {
        "pair": pair_id,
        "payoutUsd": reference["amountOutUsd"],
        "amountInUsd": reference["amountInUsd"],
        "payoutAmount": reference.get("amountOutFormatted"),
        "settlementSeconds": reference.get("timeEstimateSeconds") or 60,
        "routeRarity": pair["route_rarity"],
        "referenceMode": reference["mode"],
    }
    # The verdict is scored in the mode that was actually priced live,
    # never the requested mode when that quote failed, and always at
    # the standard arrival-rate assumption (scale 1): the exploring
    # slider must not move the verdict or its stated assumption.
    priced_mode = reference["mode"]
    warnings = []
    if priced_mode != strategy_mode:
        warnings.append(
            f"{strategy_mode.capitalize()} mode could not be priced "
            f"live, so this verdict is priced in {priced_mode} mode.")
    scored = score_plan(snapshot, mode=priced_mode,
                        address_reuse=address_reuse, lambda_scale=1.0)
    recs = recommend(snapshot, models, address_reuse=address_reuse,
                     lambda_scale=1.0)
    verdict = build_verdict(scored, snapshot["payoutUsd"], address_reuse)
    verdict["pricedMode"] = priced_mode
    verdict["requestedMode"] = strategy_mode
    verdict["warnings"] = warnings + verdict["warnings"]
    return {
        "ok": True,
        "pair": pair_id,
        "pairLabel": pair["label"],
        "amountToken": str(amount_token),
        "originSymbol": pair["origin_symbol"],
        "destinationSymbol": pair["destination_symbol"],
        "confidentialAvailable": available,
        "requestedMode": strategy_mode,
        "pricedMode": priced_mode,
        "warnings": warnings,
        "quotes": quotes,
        "costModels": {m: (None if models[m] is None else {
            "fixedUsd": round(models[m]["fixedUsd"], 6),
            "proportional": round(models[m]["proportional"], 8)})
            for m in MODES},
        "snapshot": snapshot,
        "score": scored,
        "verdict": verdict,
        "recommendations": recs,
        "assumptions": ASSUMPTIONS,
    }


def probe_price_usd(pair):
    """USD price of one origin token from a 1-token public dry quote.
    Only called after validation, cache and rate-limit checks."""
    quote = fetch_quote(pair, 10 ** pair["origin_decimals"], "public")
    if quote.get("ok") and quote.get("amountInUsd"):
        return quote["amountInUsd"]
    return None


def _fetch_full_and_quarter(pair, amount_smallest, mode):
    quarter_smallest = max(amount_smallest // 4, 1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        full_future = pool.submit(fetch_quote, pair, amount_smallest, mode)
        quarter_future = pool.submit(fetch_quote, pair, quarter_smallest,
                                     mode)
        try:
            full = full_future.result()
        except Exception:
            full = {"mode": mode, "ok": False, "errorCode": "network",
                    "error": "Quote request failed."}
        try:
            quarter = quarter_future.result()
        except Exception:
            quarter = {"mode": mode, "ok": False, "errorCode": "network",
                       "error": "Quote request failed."}
    return full, quarter


def run_check(pair_id, amount_token, mode="basic", address_reuse="fresh"):
    """One builder check: price only the requested mode (full + quarter).

    Two upstream quotes instead of analyze's six, so a public check
    spends no partner quota at all and a confidential check spends
    half of analyze's. Confidential unavailability degrades to a
    labelled public check, never to a claim that basic/advanced was
    priced. Returns (http_status, result_dict).
    """
    pair = PAIRS[pair_id]
    amount_smallest = to_smallest(amount_token, pair["origin_decimals"])
    warnings = []
    available = confidential_available()
    priced_mode = mode
    if mode != "public" and not available:
        priced_mode = "public"
        warnings.append(
            "Confidential modes are not configured on this deployment, "
            "so this check was priced in public mode only. The verdict "
            "and the fix below are public-mode results.")
    full, quarter = _fetch_full_and_quarter(pair, amount_smallest,
                                            priced_mode)
    if (priced_mode != "public" and not full.get("ok")
            and full.get("errorCode") in ("auth", "not_configured")):
        # Pre-check believed confidential was available; the quote
        # itself proved otherwise. Fall back once, labelled.
        available = False
        priced_mode = "public"
        warnings.append(
            "The confidential quote was refused (auth or configuration), "
            "so this check was priced in public mode only. The verdict "
            "and the fix below are public-mode results.")
        full, quarter = _fetch_full_and_quarter(pair, amount_smallest,
                                                "public")
    if not full.get("ok") or not full.get("amountOutUsd"):
        return 502, {
            "ok": False,
            "error": "Could not price this swap live. Try again shortly.",
            "pricedMode": priced_mode,
            "quoteError": _sanitize_upstream_text(
                full.get("error") or "Quote did not include a USD payout."),
        }
    if priced_mode != "public":
        available = True
    snapshot = {
        "pair": pair_id,
        "payoutUsd": full["amountOutUsd"],
        "amountInUsd": full["amountInUsd"],
        "payoutAmount": full.get("amountOutFormatted"),
        "settlementSeconds": full.get("timeEstimateSeconds") or 60,
        "routeRarity": pair["route_rarity"],
        "referenceMode": priced_mode,
    }
    scored = score_plan(snapshot, mode=priced_mode,
                        address_reuse=address_reuse, lambda_scale=1.0)
    verdict = build_verdict(scored, snapshot["payoutUsd"], address_reuse)
    model = (cost_model(full, quarter) if quarter.get("ok") else None)
    fix = hardest = checklist = checklist_hardest = None
    if model is None:
        warnings.append(
            "The fix plan could not be priced live right now; the "
            "verdict above is priced.")
    else:
        recs = recommend(snapshot, {priced_mode: model},
                         address_reuse=address_reuse, lambda_scale=1.0)
        fix = next(p for p in recs["presets"] if p["name"] == "Balanced")
        hardest = next(p for p in recs["presets"]
                       if p["name"] == "Hardest to pair")
        for preset, slot in ((fix, "checklist"),
                             (hardest, "checklistHardest")):
            plan = dict(preset)
            plan["addressReuse"] = address_reuse
            plan["lambdaScale"] = 1.0
            exported = build_plan_export(
                snapshot, plan, pair_label=pair["label"],
                origin_symbol=pair["origin_symbol"],
                destination_symbol=pair["destination_symbol"],
                pair_id=pair_id)
            if slot == "checklist":
                checklist = exported
            else:
                checklist_hardest = exported
    return 200, {
        "ok": True,
        "check": {
            "pair": pair_id,
            "pairLabel": pair["label"],
            "amountToken": format(float(amount_token), ".12g"),
            "mode": mode,
            "pricedMode": priced_mode,
            "addressReuse": address_reuse,
            "confidentialAvailable": available,
            "checkedAt": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
        },
        "verdict": verdict,
        "quote": {
            "mode": priced_mode,
            "amountInUsd": full.get("amountInUsd"),
            "amountOutUsd": full.get("amountOutUsd"),
            "amountInFormatted": full.get("amountInFormatted"),
            "amountOutFormatted": full.get("amountOutFormatted"),
            "minAmountOutFormatted": full.get("minAmountOutFormatted"),
            "timeEstimateSeconds": full.get("timeEstimateSeconds"),
            "originSymbol": pair["origin_symbol"],
            "destinationSymbol": pair["destination_symbol"],
        },
        "fix": fix,
        "hardest": hardest,
        "checklist": checklist,
        "checklistHardest": checklist_hardest,
        "assumptions": ASSUMPTIONS,
        "warnings": warnings,
    }


# ------------------------------------------------------------ validation
def _is_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _number_field(data, field, default=None, low=None, high=None,
                  required=False, allow_string=False):
    """A finite JSON number in range, or BadRequest. Booleans, text,
    lists, NaN and infinities are all rejected, never coerced quietly.
    (amountToken additionally accepts a numeric string, because the UI
    amount field sends one.)"""
    if field not in data or data[field] is None:
        if required:
            if field in ("amountToken", "amountUsd", "amount"):
                raise BadRequest("Enter an amount, like 0.1")
            raise BadRequest(f"{field} is required")
        return default
    value = data[field]
    if allow_string and isinstance(value, str):
        text = value.strip()
        # Strict decimal only: float() would also accept "1_0", "inf"
        # and hex-like forms the contract never promised.
        if len(text) > 40 or not re.fullmatch(
                r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?", text):
            if field in ("amountToken", "amountUsd", "amount"):
                raise BadRequest("Enter an amount, like 0.1")
            raise BadRequest("Enter an amount, like 0.1")
        value = float(text)
    if not _is_number(value):
        if field in ("amountToken", "amountUsd", "amount"):
            raise BadRequest("Enter an amount, like 0.1")
        raise BadRequest(f"{field} must be a finite number")
    value = float(value)
    if low is not None and value < low:
        if field in ("amountToken", "amountUsd", "amount"):
            raise BadRequest(
                "That amount is out of range — enter an amount, like 0.1")
        raise BadRequest(f"{field} is out of range")
    if high is not None and value > high:
        if field in ("amountToken", "amountUsd", "amount"):
            raise BadRequest(
                "That amount is out of range — enter an amount, like 0.1")
        raise BadRequest(f"{field} is out of range")
    return value


def _bool_field(data, field, default=False):
    if field not in data:
        return default
    if not isinstance(data[field], bool):
        raise BadRequest(f"{field} must be true or false")
    return data[field]


def _enum_field(data, field, allowed, default):
    if field not in data:
        return default
    value = data[field]
    if value not in allowed:
        raise BadRequest(f"{field} must be one of: {', '.join(allowed)}")
    return value


def _plan_params(data):
    """split/delay/lambda are clamped later with markers; here we only
    insist they are finite numbers (split a whole number), and that the
    enums and booleans are exactly what they claim to be."""
    split_raw = _number_field(data, "split", default=1)
    if split_raw != int(split_raw):
        raise BadRequest("split must be a whole number")
    return {
        "split": int(split_raw),
        "delayMinutes": _number_field(data, "delayMinutes", default=0.0),
        "denomination": _bool_field(data, "denomination", False),
        "jitter": _bool_field(data, "jitter", True),
        "addressReuse": _enum_field(data, "addressReuse",
                                    tuple(REUSE_SCORES), "fresh"),
        "mode": _enum_field(data, "mode", MODES, "basic"),
        "lambdaScale": _number_field(data, "lambdaScale", default=1.0),
    }


def _validate_snapshot(data):
    raw = data.get("snapshot")
    if raw is None:
        raw = data.get("quoteSnapshot")
    if raw is None:
        # Flat fields, handy for curl.
        raw = {key: data.get(key) for key in
               ("payoutUsd", "amountInUsd", "payoutAmount",
                "settlementSeconds", "routeRarity")}
    if not isinstance(raw, dict):
        raise BadRequest("snapshot must be an object")
    payout = _number_field(raw, "payoutUsd", required=True,
                           low=0.0, high=1e9)
    if payout <= 0:
        raise BadRequest("snapshot.payoutUsd must be greater than zero")
    amount_in = _number_field(raw, "amountInUsd", low=0.0, high=1e9)
    if amount_in is not None and amount_in <= 0:
        raise BadRequest("snapshot.amountInUsd must be greater than zero")
    settlement = _number_field(raw, "settlementSeconds", default=60.0,
                               low=0.0, high=86400.0)
    rarity = _number_field(raw, "routeRarity", default=55.0,
                           low=1.0, high=100.0)
    payout_amount = raw.get("payoutAmount")
    if payout_amount is not None:
        if isinstance(payout_amount, bool) or not isinstance(
                payout_amount, (str, int, float)):
            raise BadRequest("snapshot.payoutAmount must be a number or string")
        if isinstance(payout_amount, str) and len(payout_amount) > 80:
            raise BadRequest("snapshot.payoutAmount is too long")
        if _is_number(payout_amount) and payout_amount < 0:
            raise BadRequest("snapshot.payoutAmount is out of range")
        if isinstance(payout_amount, float) and not math.isfinite(payout_amount):
            raise BadRequest("snapshot.payoutAmount must be finite")
    return {"payoutUsd": payout, "amountInUsd": amount_in,
            "payoutAmount": payout_amount,
            "settlementSeconds": settlement, "routeRarity": rarity}


def _validate_cost_models(data):
    raw = data.get("costModels")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise BadRequest("costModels must be an object")
    models = {}
    for mode, model in raw.items():
        if mode not in MODES:
            raise BadRequest(f"costModels has unknown mode: {mode}")
        if model is None:
            models[mode] = None
            continue
        if not isinstance(model, dict):
            raise BadRequest(f"costModels.{mode} must be an object or null")
        models[mode] = {
            "fixedUsd": _number_field(model, "fixedUsd", required=True,
                                      low=0.0, high=1e6),
            "proportional": _number_field(model, "proportional", required=True,
                                          low=0.0, high=1.0),
        }
    return models


def _reject_constant(value):
    raise BadRequest("request body must be valid JSON with finite numbers")


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise BadRequest("request body numbers must be finite")
    return value


# ---------------------------------------------------------------- http
SECURITY_HEADERS = (
    ("Content-Security-Policy",
     "default-src 'self'; script-src 'self'; style-src 'self'; "
     "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
     "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
)


def trust_proxy():
    """Explicit opt-in only. Default off: the socket address is the
    rate-limit bucket and X-Forwarded-For is ignored, so a forged
    header cannot bypass limits on a direct deployment. Turn it on
    (PAIRPRINT_TRUST_PROXY=1) only behind your own reverse proxy;
    then the last valid X-Forwarded-For address is the bucket, so
    visitors behind the proxy do not share one bucket. The last hop
    is the address your proxy itself appended; earlier entries are
    client-supplied, so prepending a random address in front of the
    proxy's append cannot mint a fresh bucket."""
    return os.environ.get("PAIRPRINT_TRUST_PROXY", "").strip().lower() \
        in ("1", "true", "yes")


class _RequestLineTooLong(http.client.LineTooLong):
    """Request line over MAX_REQUEST_LINE_BYTES (answered 414)."""


class _DeadlineRaw(io.RawIOBase):
    """Raw socket reads under one absolute deadline. Every recv gets
    only the time left until the deadline, so a client dripping one
    byte at a time cannot stretch the read past it (a plain socket
    timeout would restart on every dripped byte)."""

    def __init__(self, sock, deadline):
        super().__init__()
        self._sock = sock
        self._deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request read deadline exceeded")
        self._sock.settimeout(remaining)
        return self._sock.recv_into(buffer)

    def close(self):
        # The socket itself is closed by the server's shutdown_request;
        # closing the buffered reader must not close it early.
        super().close()


class _BoundedRequestReader:
    """Logical size caps over the buffered request stream, counted on
    the lines/bytes the parser actually consumes (a body coalesced
    into the same packet as the headers is not charged to the header
    budget). Phases: request line, then header lines until the blank
    line, then body reads."""

    def __init__(self, buffered):
        self._buffered = buffered
        self._phase = "request_line"
        self.early_reject = False
        self._header_bytes = 0
        self._header_lines = 0
        self._body_bytes = 0

    def readline(self, size=-1):
        if self._phase == "request_line":
            cap = MAX_REQUEST_LINE_BYTES + 1
            line = self._buffered.readline(
                cap if size < 0 else min(size, cap))
            if len(line) > MAX_REQUEST_LINE_BYTES:
                self.early_reject = True
                raise _RequestLineTooLong("request line too long")
            self._phase = "headers"
            return line
        if self._phase == "headers":
            remaining = MAX_HEADER_BYTES - self._header_bytes
            cap = remaining + 1
            line = self._buffered.readline(
                cap if size < 0 else min(size, cap))
            self._header_bytes += len(line)
            self._header_lines += 1
            if len(line) > remaining \
                    or self._header_lines > MAX_HEADER_LINES:
                # parse_headers turns LineTooLong into a 431.
                self.early_reject = True
                raise http.client.LineTooLong("headers too large")
            if line in (b"\r\n", b"\n", b""):
                self._phase = "body"
            return line
        return self._buffered.readline(size)

    def read(self, size=-1):
        if size is not None and size >= 0 \
                and self._body_bytes + size > MAX_BODY_BYTES:
            raise BadRequest("request body is too large")
        data = self._buffered.read(size)
        self._body_bytes += len(data)
        if self._body_bytes > MAX_BODY_BYTES:
            raise BadRequest("request body is too large")
        return data

    def close(self):
        self._buffered.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "Pairprint"
    sys_version = ""

    def setup(self):
        # Replaces StreamRequestHandler.setup: same streams, but the
        # read side runs under one total deadline with size caps.
        # The deadline covers request line + headers + body only;
        # _send swaps in the write timeout, so time spent waiting on
        # upstream quotes after the body is in cannot trip it.
        self.connection = self.request
        # Defaults so error responses/logging work even when the
        # request line itself never parsed (e.g. 414 below).
        self.requestline = ""
        self.command = ""
        self.path = ""
        self.request_version = "HTTP/1.1"
        deadline = time.monotonic() + REQUEST_READ_TIMEOUT_SECONDS
        self.connection.settimeout(REQUEST_READ_TIMEOUT_SECONDS)
        self.rfile = _BoundedRequestReader(io.BufferedReader(
            _DeadlineRaw(self.connection, deadline), buffer_size=8192))
        self.wfile = self.connection.makefile("wb", 0)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except _RequestLineTooLong:
            self.close_connection = True
            try:
                self._send_json(414, {"error": "request line too long"})
            except OSError:
                pass
        except (ConnectionError, OSError):
            # Client vanished mid-request (reset, broken pipe while
            # answering a parse error): close quietly, no traceback.
            self.close_connection = True
        if getattr(self.rfile, "early_reject", False):
            self._drain_unread()

    def _drain_unread(self):
        """After an early size rejection (414/431) the client may still
        have request bytes in flight; closing with unread data makes
        the kernel answer RST and can destroy the error response
        before the client reads it. Half-close, then briefly drain
        (bounded bytes and time, so this cannot be held open)."""
        try:
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            return
        try:
            self.connection.settimeout(0.5)
            drained = 0
            while drained < 262144:
                chunk = self.connection.recv(8192)
                if not chunk:
                    break
                drained += len(chunk)
        except OSError:
            pass

    def log_message(self, fmt, *args):  # keep logs free of anything sensitive
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def version_string(self):
        return "Pairprint"

    def send_error(self, code, message=None, explain=None):
        # self.path may not exist yet when the request line itself is
        # malformed; never crash answering a parse error.
        path = getattr(self, "path", "") or ""
        headers = (self.CHECK_CORS_HEADERS
                   if path.split("?", 1)[0] == "/api/check" else ())
        self._send_json(code, {"error": "request could not be handled"},
                        headers)

    def _client_ip(self):
        socket_ip = self.client_address[0]
        if not trust_proxy():
            return socket_ip
        # Several X-Forwarded-For lines are one comma-joined list in
        # received order, so join every line before picking a hop;
        # reading only the first line would let an attacker's own
        # line hide the proxy's appended hop on a later line.
        forwarded = ",".join(
            self.headers.get_all("X-Forwarded-For", []))
        # Last valid entry wins: that is the hop our own proxy
        # appended. Anything before it arrived from the client and
        # can be forged by prepending, so it must not pick the bucket.
        for part in reversed(forwarded.split(",")):
            candidate = part.strip()
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
        return socket_ip

    # CORS is opened for the builder check endpoint only, without
    # credentials, so other sites can call the quota-contained check
    # from a browser but can never drive the six-quote analyze path
    # from a visitor's IP.
    CHECK_CORS_HEADERS = (
        ("Access-Control-Allow-Origin", "*"),
        ("Access-Control-Allow-Methods", "POST, OPTIONS"),
        ("Access-Control-Allow-Headers", "Content-Type"),
        ("Access-Control-Max-Age", "86400"),
    )

    def _send(self, status, body, content_type, extra_headers=()):
        # Reading is over by the time anything is sent: swap the read
        # deadline for a plain write timeout, so a slow-reading client
        # cannot hold the thread either, and quote latency before this
        # point never counts against the write.
        try:
            self.connection.settimeout(RESPONSE_WRITE_TIMEOUT_SECONDS)
        except OSError:
            pass
        self.send_response(status)
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        for name, value in extra_headers:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(self, status, obj, extra_headers=()):
        self._send(status, json.dumps(obj).encode(), "application/json",
                   extra_headers)

    def _read_json(self):
        """Strict body parsing: bad length, oversize, broken JSON,
        non-object JSON and non-finite numbers are all a 400. Nothing
        falls back to defaults, so a broken body can never trigger a
        default analysis or burn quote quota. Content-Type must be
        application/json on every POST: that forces a CORS preflight
        for cross-origin browser calls, so a third-party page cannot
        drive the six-quote analyze path with a simple text/plain
        request from a visitor's IP and burn partner quota."""
        content_type = (self.headers.get("Content-Type") or "") \
            .split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise BadRequest(
                "Content-Type must be application/json", status=415)
        # One unambiguous length or nothing: duplicate Content-Length
        # lines and Transfer-Encoding (chunked bodies are not read
        # here) are rejected instead of guessed at, so what this
        # server reads can never disagree with a proxy in front of it.
        if self.headers.get("Transfer-Encoding") is not None:
            raise BadRequest("Transfer-Encoding is not supported")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1:
            raise BadRequest("duplicate Content-Length")
        raw_length = lengths[0] if lengths else None
        if raw_length is None:
            raise BadRequest("request body is required")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            raise BadRequest("Content-Length must be a number")
        if length <= 0:
            raise BadRequest("request body is required")
        if length > MAX_BODY_BYTES:
            raise BadRequest("request body is too large")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise BadRequest("request body was incomplete")
        try:
            data = json.loads(raw.decode("utf-8"),
                              parse_constant=_reject_constant,
                              parse_float=_finite_float)
        except BadRequest:
            raise
        except Exception:
            raise BadRequest("request body must be valid JSON")
        if not isinstance(data, dict):
            raise BadRequest("request body must be a JSON object")
        return data

    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_OPTIONS(self):
        self._dispatch()

    def do_PUT(self):
        self._dispatch()

    def do_PATCH(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()

    def _dispatch(self):
        path = self.path.split("?", 1)[0]
        check_headers = (self.CHECK_CORS_HEADERS
                         if path == "/api/check" else ())
        try:
            if path == "/api/check" and self.command != "OPTIONS":
                # Total layer counts every check request, valid or not,
                # cached or not: a flood of broken JSON is still load.
                if self._count_check_total():
                    return  # 429 already sent
            if path == "/api/check" and self.command == "OPTIONS":
                return self._send(204, b"", "text/plain",
                                  self.CHECK_CORS_HEADERS)
            if self.command in ("GET", "HEAD"):
                if path == "/api/check":
                    return self._send_json(
                        405, {"error": "method not allowed"},
                        self.CHECK_CORS_HEADERS)
                if path == "/api/pairs":
                    return self._send_json(200, {"pairs": [
                        {"id": pid, "label": p["label"],
                         "originSymbol": p["origin_symbol"],
                         "destinationSymbol": p["destination_symbol"],
                         "defaultAmount": p["default_amount"]}
                        for pid, p in PAIRS.items()],
                        "confidentialAvailable": confidential_available()})
                return self._serve_static(path)
            if self.command == "POST":
                data = self._read_json()
                if path == "/api/score":
                    return self._handle_score(data)
                if path == "/api/analyze":
                    return self._handle_analyze(data)
                if path == "/api/check":
                    return self._handle_check(data)
                if path == "/api/export":
                    return self._handle_export(data)
                return self._send_json(404, {"error": "not found"})
            return self._send_json(405, {"error": "method not allowed"},
                                   check_headers)
        except BadRequest as error:
            return self._send_json(error.status, {"error": str(error)},
                                   check_headers)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # Client vanished, or the read deadline cut a slow body:
            # close quietly instead of answering 500 to nobody.
            self.close_connection = True
            return None
        except Exception as error:  # never leak a traceback or drop silently
            sys.stderr.write("handler error: %s\n" % type(error).__name__)
            try:
                return self._send_json(500, {"error": "internal error"},
                                       check_headers)
            except Exception:
                return None

    def _serve_static(self, path):
        if path == "/":
            path = "/index.html"
        target = (STATIC / path.lstrip("/")).resolve()
        if STATIC.resolve() not in target.parents or not target.is_file():
            # A person following a broken link gets a page, not raw
            # JSON. API paths never reach static serving.
            return self._send(
                404,
                ("<!DOCTYPE html><html lang=\"en\"><head><meta charset="
                 "\"utf-8\"><title>Pairprint — page not found</title>"
                 "</head><body><h1>Page not found</h1><p>That link "
                 "does not lead anywhere here. <a href=\"/\">Check a "
                 "swap instead</a>.</p></body></html>").encode(),
                "text/html; charset=utf-8")
        types = {".html": "text/html; charset=utf-8", ".css": "text/css",
                 ".js": "text/javascript", ".svg": "image/svg+xml"}
        return self._send(200, target.read_bytes(),
                          types.get(target.suffix, "application/octet-stream"))

    def _count_check_total(self):
        """240 check requests/minute/IP, all of them. Sends the 429
        and returns True when over, else False."""
        now = time.time()
        ip = self._client_ip()
        with _cache_lock:
            total = [t for t in _check_total_hits.get(ip, [])
                     if now - t < 60.0]
            if len(total) >= CHECK_TOTAL_PER_IP_PER_MINUTE:
                _check_total_hits[ip] = total
                self._check_429(
                    "Too many check requests from this address "
                    "(240 per minute). Slow down briefly.",
                    60.0 - (now - total[0]))
                return True
            total.append(now)
            _check_total_hits[ip] = total
            if len(_check_total_hits) > 1024:
                for stale in [k for k, v in _check_total_hits.items()
                              if not v or now - v[-1] >= 60.0]:
                    del _check_total_hits[stale]
        return False

    def _check_score_rate(self):
        now = time.time()
        ip = self._client_ip()
        with _cache_lock:
            hits = [t for t in _score_hits.get(ip, [])
                    if now - t < SCORE_RATE_WINDOW]
            if len(hits) >= SCORE_RATE_LIMIT:
                _score_hits[ip] = hits
                return False
            hits.append(now)
            _score_hits[ip] = hits
            if len(_score_hits) > 1024:
                for stale in [k for k, v in _score_hits.items()
                              if not v or now - v[-1] >= SCORE_RATE_WINDOW]:
                    del _score_hits[stale]
        return True

    def _handle_score(self, data):
        snapshot = _validate_snapshot(data)
        models = _validate_cost_models(data)
        params = _plan_params(data)
        # Accepted for compatibility, deliberately not used: the
        # verdict always uses the standard arrival-rate assumption
        # (scale 1), whatever the exploring slider says.
        _number_field(data, "verdictLambdaScale", default=1.0)
        if not self._check_score_rate():
            return self._send_json(429, {
                "error": "Too many score recomputations; slow down briefly."})
        scored = score_plan(
            snapshot, split=params["split"],
            delay_minutes=params["delayMinutes"],
            denomination=params["denomination"], jitter=params["jitter"],
            address_reuse=params["addressReuse"], mode=params["mode"],
            lambda_scale=params["lambdaScale"])
        # Recommendations (and the fix card rendered from them after a
        # mode/address change) always use the standard arrival-rate
        # assumption, like the verdict and the downloaded checklist.
        # Only the exploring score above follows the slider, so the
        # fix LI on screen and in its checklist are the same number.
        recs = recommend(snapshot, models,
                         address_reuse=params["addressReuse"],
                         lambda_scale=1.0)
        # The verdict is always the swap as entered (one chunk, no
        # delay, no denomination, the check bar's mode and address
        # status), never the exploring settings, so dragging sliders
        # cannot move it. Changing mode/reuse in the check bar
        # recomputes it here from the live snapshot, no new quotes.
        baseline = score_plan(
            snapshot, mode=params["mode"],
            address_reuse=params["addressReuse"], lambda_scale=1.0)
        verdict = build_verdict(baseline, snapshot["payoutUsd"],
                                params["addressReuse"])
        verdict["pricedMode"] = params["mode"]
        verdict["requestedMode"] = params["mode"]
        return self._send_json(200, {"ok": True, "score": scored,
                                     "verdict": verdict,
                                     "recommendations": recs})

    def _handle_export(self, data):
        snapshot = _validate_snapshot(data)
        raw_plan = data.get("plan")
        if not isinstance(raw_plan, dict):
            raise BadRequest("plan must be an object")
        params = _plan_params(raw_plan)
        extra = _number_field(raw_plan, "extraCostUsd",
                              low=-1e6, high=1e6)
        pair_label = data.get("pairLabel")
        if pair_label is not None and (not isinstance(pair_label, str)
                                       or len(pair_label) > 120):
            raise BadRequest("pairLabel must be a short string")
        symbols = {}
        for field in ("originSymbol", "destinationSymbol"):
            value = data.get(field)
            if value is not None and (not isinstance(value, str)
                                      or len(value) > 20):
                raise BadRequest(f"{field} must be a short string")
            symbols[field] = value
        pair_id = data.get("pairId")
        if pair_id is not None and pair_id not in PAIRS:
            raise BadRequest("pairId must be one of the curated pair ids")
        plan = dict(params)
        plan["extraCostUsd"] = extra
        result = build_plan_export(
            snapshot, plan, pair_label=pair_label,
            origin_symbol=symbols["originSymbol"],
            destination_symbol=symbols["destinationSymbol"],
            pair_id=pair_id)
        return self._send_json(200, {"ok": True, **result})

    @staticmethod
    def _validate_pair_amount(data, allow_amount_alias):
        """Shared pair/amount/mode/reuse validation for analyze and
        check. Raises BadRequest before anything else is touched; no
        silent defaults for pair or amount."""
        pair_id = data.get("pair")
        if not isinstance(pair_id, str) or pair_id not in PAIRS:
            raise BadRequest("pair must be one of the curated pair ids")
        for field in ("amountToken", "amountUsd", "amount"):
            if field in data and data[field] is None:
                raise BadRequest("Enter an amount, like 0.1")
        has_token = data.get("amountToken") is not None or (
            allow_amount_alias and data.get("amount") is not None)
        has_usd = data.get("amountUsd") is not None
        if has_token and has_usd:
            raise BadRequest("send amountToken or amountUsd, not both")
        if not has_token and not has_usd:
            raise BadRequest("amountToken or amountUsd is required")
        amount_token = None
        amount_usd = None
        if has_token:
            field = ("amountToken" if data.get("amountToken") is not None
                     else "amount")
            amount_token = _number_field(data, field, required=True,
                                         allow_string=True)
            if amount_token <= 0 or amount_token > 1e9:
                raise BadRequest(
                    "That amount is out of range — "
                    "enter an amount, like 0.1")
            # Below one smallest unit the amount rounds to zero and
            # would burn quota on an unquotable upstream call.
            if to_smallest(amount_token,
                           PAIRS[pair_id]["origin_decimals"]) < 1:
                raise BadRequest(
                    "That amount is out of range — "
                    "enter an amount, like 0.1")
        else:
            amount_usd = _number_field(data, "amountUsd", required=True)
            if amount_usd <= 0 or amount_usd > 1e9:
                raise BadRequest(
                    "That amount is out of range — "
                    "enter an amount, like 0.1")
        mode = _enum_field(data, "mode", MODES, "basic")
        address_reuse = _enum_field(data, "addressReuse",
                                    tuple(REUSE_SCORES), "fresh")
        return pair_id, has_token, has_usd, amount_token, amount_usd, \
            mode, address_reuse

    def _handle_analyze(self, data):
        # 1. Validate everything first. A broken request must never
        #    reach the cache, the rate limiter, a pricing probe or a
        #    quote; there are no silent defaults for pair or amount.
        (pair_id, has_token, has_usd, amount_token, amount_usd,
         strategy_mode,
         address_reuse) = self._validate_pair_amount(
             data, allow_amount_alias=True)
        pair = PAIRS[pair_id]
        # Accepted and validated, but the verdict is always scored at
        # the standard assumption, so it is not part of the cache key.
        _number_field(data, "lambdaScale", default=1.0)
        lambda_scale = 1.0

        # 2. Cache before rate limit, and both before any upstream call
        #    (including the amountUsd pricing probe), so quota cannot
        #    be burned by cache hits or rejected requests.
        amount_key = (("token", amount_token) if has_token
                      else ("usd", amount_usd))
        cache_key = (pair_id, amount_key, strategy_mode, address_reuse)
        cached = _cache_get(cache_key)
        if cached is not None:
            return self._send_json(200, cached)
        now = time.time()
        ip = self._client_ip()
        with _cache_lock:
            last = _last_analyze.get(ip, 0)
            if now - last < RATE_LIMIT_SECONDS:
                return self._send_json(429, {
                    "error": "One live analysis every 5 seconds. "
                             "Sliders recompute instantly without new quotes."})
            _last_analyze[ip] = now
            if len(_last_analyze) > 1024:
                for stale in [k for k, v in _last_analyze.items()
                              if now - v >= RATE_LIMIT_SECONDS]:
                    del _last_analyze[stale]

        # 3. Only now may upstream be touched.
        if has_usd:
            price = probe_price_usd(pair)
            if not price:
                return self._send_json(502, {
                    "ok": False, "pricedMode": strategy_mode,
                    "quoteError": "Could not price the origin token "
                                  "from a live quote.",
                    "error": "Could not price the origin token from a live quote."})
            amount_token = amount_usd / price
            if not math.isfinite(amount_token) or amount_token <= 0 \
                    or amount_token > 1e9 or to_smallest(
                        amount_token, pair["origin_decimals"]) < 1:
                return self._send_json(400, {"error": "That amount is out of range — "
                              "enter an amount, like 0.1"})
        result = analyze(pair_id, amount_token, strategy_mode,
                         address_reuse, lambda_scale)
        _cache_put(cache_key, result)  # failures are not cached
        return self._send_json(200 if result.get("ok") else 502, result)

    def _check_429(self, message, retry_after):
        retry_after = max(1, int(math.ceil(retry_after)))
        return self._send_json(
            429, {"error": message, "retryAfterSeconds": retry_after},
            self.CHECK_CORS_HEADERS
            + (("Retry-After", str(retry_after)),))

    def _handle_check(self, data):
        # 1. Validate everything first, before cache, rate limits or
        #    upstream. Unknown fields are ignored; there is no address
        #    field and no lambda/split/delay in the check contract.
        (pair_id, has_token, has_usd, amount_token, amount_usd, mode,
         address_reuse) = self._validate_pair_amount(
             data, allow_amount_alias=False)
        pair = PAIRS[pair_id]
        ip = self._client_ip()
        now = time.time()

        # 2. Total requests per IP per minute were already counted in
        #    dispatch, before validation, so invalid floods count too.

        # 3. Cache: a hit serves the stored response as-is, including
        #    its original checkedAt, and consumes no pricing quota.
        amount_key = (("token", amount_token) if has_token
                      else ("usd", amount_usd))
        cache_key = ("check", pair_id, amount_key, mode, address_reuse)
        cached = _cache_get(cache_key)
        if cached is not None:
            return self._send_json(200, cached, self.CHECK_CORS_HEADERS)

        # 4. Uncached pricing quota, all layers checked before any is
        #    consumed: shared burst bucket with analyze, per-IP hour,
        #    global hour (operator cap). Rejection touches no upstream.
        cap = check_per_hour_cap()
        with _cache_lock:
            global_hits = [t for t in _check_global_hits
                           if now - t < 3600.0]
            ip_hits = [t for t in _check_uncached_hits.get(ip, [])
                       if now - t < 3600.0]
            last = _last_analyze.get(ip, 0)
            if now - last < RATE_LIMIT_SECONDS:
                _check_global_hits[:] = global_hits
                _check_uncached_hits[ip] = ip_hits
                return self._check_429(
                    "One live pricing operation every 5 seconds. "
                    "Cached checks still work; try again in a few "
                    "seconds.",
                    RATE_LIMIT_SECONDS - (now - last))
            if len(ip_hits) >= CHECK_PER_IP_PER_HOUR:
                _check_global_hits[:] = global_hits
                _check_uncached_hits[ip] = ip_hits
                return self._check_429(
                    "Check limit reached for this address "
                    "(120 live checks per hour). Cached checks still "
                    "work; try again later or self-host for higher "
                    "volume.",
                    3600.0 - (now - ip_hits[0]))
            if len(global_hits) >= cap:
                _check_global_hits[:] = global_hits
                _check_uncached_hits[ip] = ip_hits
                retry = (3600.0 - (now - global_hits[0])
                         if global_hits else 3600.0)
                return self._check_429(
                    f"Check limit reached for this deployment "
                    f"({cap} live checks per hour). Cached checks and "
                    "the website still work; self-host for higher "
                    "volume.",
                    retry)
            _last_analyze[ip] = now
            ip_hits.append(now)
            _check_uncached_hits[ip] = ip_hits
            global_hits.append(now)
            _check_global_hits[:] = global_hits
            if len(_check_uncached_hits) > 1024:
                for stale in [k for k, v in _check_uncached_hits.items()
                              if not v or now - v[-1] >= 3600.0]:
                    del _check_uncached_hits[stale]

        # 5. Only now may upstream be touched, probe included.
        if not has_token:
            price = probe_price_usd(pair)
            if not price:
                return self._send_json(502, {
                    "ok": False, "pricedMode": mode,
                    "quoteError": "Could not price the origin token "
                                  "from a live quote.",
                    "error": "Could not price the origin token from a "
                             "live quote."}, self.CHECK_CORS_HEADERS)
            amount_token = amount_usd / price
            if not math.isfinite(amount_token) or amount_token <= 0 \
                    or amount_token > 1e9 or to_smallest(
                        amount_token, pair["origin_decimals"]) < 1:
                return self._send_json(
                    400, {"error": "That amount is out of range — "
                              "enter an amount, like 0.1"},
                    self.CHECK_CORS_HEADERS)
        status, result = run_check(pair_id, amount_token, mode,
                                   address_reuse)
        _cache_put(cache_key, result)  # failures are not cached
        return self._send_json(status, result, self.CHECK_CORS_HEADERS)


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a hard cap on concurrent connections.
    The semaphore is taken before any thread is spawned; over the cap
    the connection gets an immediate 503 and is closed, so a flood of
    slow connections can hold at most max_connections threads (each
    also bounded by the handler's read deadline)."""

    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def __init__(self, server_address, handler_class, max_connections=None):
        if max_connections is None:
            max_connections = MAX_CONCURRENT_CONNECTIONS
        self._connection_slots = threading.BoundedSemaphore(max_connections)
        super().__init__(server_address, handler_class)

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            body = b'{"error": "server busy, retry shortly"}'
            try:
                request.settimeout(5.0)
                request.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Retry-After: 5\r\n"
                    b"Connection: close\r\n"
                    b"Content-Length: " + str(len(body)).encode()
                    + b"\r\n\r\n" + body)
                # Drain whatever already arrived so the close does not
                # RST the 503 away; nonblocking, this is the accept
                # loop and must never wait on a rejected client.
                request.shutdown(socket.SHUT_WR)
                request.setblocking(False)
                try:
                    drained = 0
                    while drained < 262144:
                        chunk = request.recv(8192)
                        if not chunk:
                            break
                        drained += len(chunk)
                except OSError:
                    pass
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()


def make_server(host, port, max_connections=None):
    return BoundedThreadingHTTPServer((host, port), Handler,
                                      max_connections=max_connections)


def main():
    port = int(os.environ.get("PORT", "8765"))
    host = os.environ.get("HOST", "127.0.0.1")
    server = make_server(host, port)
    print(f"Pairprint on http://{host}:{port} "
          f"(confidential {'available' if confidential_available() else 'not configured'})")
    server.serve_forever()


if __name__ == "__main__":
    main()
