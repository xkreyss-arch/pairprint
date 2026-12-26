#!/usr/bin/env python3
"""Observer-matching validation of the Linkability Index (synthetic).

Question: does LI rank swaps by how likely an explicit observer is to
pair deposit with payout? This is discriminative validity under a
stated observer and a stated synthetic population. It is NOT a
real-world accuracy measurement: no ground-truth confidential-swap
dataset exists publicly, and several observer rules below mirror the
model's own assumptions (labelled where they do). Read
docs/validation.md for the honest bounds.

Population (seed fixed, N=10,000 ground-truth swaps):
  deposit times   Poisson process, 0.25 swaps/min overall
  pair            the 8 curated pairs, weights 3 / 1.5 / 0.5 for
                  route-rarity tiers 20 / 55 / 85 (actual per-pair
                  arrival is therefore slower than LI's prior:
                  ~0.044 / 0.022 / 0.007 per min vs prior
                  0.10 / 0.036 / 0.024 -- the mismatch is deliberate,
                  so the test does not just replay the prior)
  mode            public 30%, basic 45%, advanced 25%
  address reuse   fresh 60%, reused 30%, known 10%
  payout USD      30% exactly a standard denomination ($10..$10,000),
                  70% lognormal (median $120, sigma 1.1, clip
                  $5..$100,000) with a long decimal tail
  delay           0/15/60/240/720 min with p .40/.25/.20/.10/.05
  settlement      lognormal, median 1.5 min, sigma 0.5
  fee             deposit = payout / (1 - fee), fee ~ N(0.3%, 0.15%)

LI is computed by server.score_plan itself (imported, same code path
as the live site), split=1, the swap's own delay/mode/reuse.

Observer matcher (explicit; passive, public ends only):
  - known address: paired with p=0.95; reused address: the observer
    has a cluster label linking destination to depositor with
    p=0.55. These two probabilities mirror LI component D's scores
    (95/60) -- that part of the test is circular by construction, so
    fresh-only AUC is reported alongside the headline.
  - otherwise the observer lists candidate payouts in
    [deposit, deposit + 24h] with the same origin and destination
    symbols (both ends are public in every mode, so mode gives the
    observer no filter here -- LI's mode factor is tested, not
    assumed) and amount within +-2% of deposit x 0.997, then ranks by
        |log(candidate / expected)| / 0.005
        + |minutes after deposit - 2| / 120
    (amount closeness dominates; timing breaks denomination ties
    toward the expected settlement). Success = true payout ranked
    first, ties credited fractionally.

Metrics: AUC of LI vs observer success (fractional labels, weighted
Mann-Whitney), success rate per LI band (monotonicity), subgroup
AUCs, and a sensitivity sweep (lambda 0.1x-10x, each weight +-50%
renormalised) with Spearman rank correlation of plan rankings.

Usage:  python3 validation/validate_li.py [--seed 20261227] [--n 10000]
Stdlib only, deterministic, no network.
"""
import argparse
import bisect
import json
import math
import random
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402  (the live scoring code, not a copy)


def weighted_choice(rng, items, weights):
    return rng.choices(items, weights=weights, k=1)[0]


def generate_population(rng, n):
    pair_ids = list(server.PAIRS)
    pair_weights = [{20: 3.0, 55: 1.5, 85: 0.5}[
        server.PAIRS[p]["route_rarity"]] for p in pair_ids]
    denoms = [d for d in server.DENOMINATIONS_USD if d <= 10000]
    denom_weights = [1.0 / (1.0 + abs(math.log10(d / 100))) for d in denoms]
    swaps = []
    clock = 0.0
    for _ in range(n):
        clock += rng.expovariate(0.25)  # deposits per minute, overall
        pair_id = weighted_choice(rng, pair_ids, pair_weights)
        pair = server.PAIRS[pair_id]
        mode = weighted_choice(rng, server.MODES, [0.30, 0.45, 0.25])
        reuse = weighted_choice(rng, ["fresh", "reused", "known"],
                                [0.60, 0.30, 0.10])
        if rng.random() < 0.30:
            payout = float(weighted_choice(rng, denoms, denom_weights))
            formatted = f"{payout:.2f}"
        else:
            payout = min(100000.0, max(5.0, rng.lognormvariate(
                math.log(120.0), 1.1)))
            formatted = f"{payout:.10f}"
        delay = weighted_choice(rng, [0, 15, 60, 240, 720],
                                [0.40, 0.25, 0.20, 0.10, 0.05])
        settlement_min = min(15.0, max(0.2, rng.lognormvariate(
            math.log(1.5), 0.5)))
        fee = min(0.01, max(0.0, rng.gauss(0.003, 0.0015)))
        snapshot = {
            "payoutUsd": payout,
            "payoutAmount": formatted,
            "settlementSeconds": settlement_min * 60.0,
            "routeRarity": pair["route_rarity"],
        }
        scored = server.score_plan(
            snapshot, split=1, delay_minutes=delay, denomination=False,
            jitter=True, address_reuse=reuse, mode=mode)
        swaps.append({
            "pair": pair_id,
            "origin": pair["origin_symbol"],
            "destination": pair["destination_symbol"],
            "mode": mode, "reuse": reuse, "payout": payout,
            "deposit_usd": payout / (1.0 - fee),
            "deposit_time": clock,
            "payout_time": clock + delay + settlement_min,
            "li": scored["linkabilityIndex"],
            "components": scored["components"],
        })
    return swaps


def observer_success(rng, swaps, tolerance=0.02, horizon_min=1440.0,
                     time_divisor=120.0):
    """Fractional success per swap under the stated observer."""
    order = sorted(range(len(swaps)),
                   key=lambda i: swaps[i]["payout_time"])
    payout_times = [swaps[i]["payout_time"] for i in order]
    success = [0.0] * len(swaps)
    for i, swap in enumerate(swaps):
        if swap["reuse"] == "known" and rng.random() < 0.95:
            success[i] = 1.0
            continue
        if swap["reuse"] == "reused" and rng.random() < 0.55:
            success[i] = 1.0
            continue
        expected = swap["deposit_usd"] * 0.997
        lo = bisect.bisect_left(payout_times, swap["deposit_time"])
        hi = bisect.bisect_right(payout_times,
                                 swap["deposit_time"] + horizon_min)
        best = None
        ties = 0
        true_score = None
        for pos in range(lo, hi):
            j = order[pos]
            cand = swaps[j]
            if (cand["origin"] != swap["origin"]
                    or cand["destination"] != swap["destination"]):
                continue
            if abs(cand["payout"] - expected) > tolerance * expected:
                continue
            score = (abs(math.log(cand["payout"] / expected)) / 0.005
                     + abs(cand["payout_time"] - swap["deposit_time"]
                           - 2.0) / time_divisor)
            if j == i:
                true_score = score
            if best is None or score < best - 1e-12:
                best, ties = score, 1
            elif score <= best + 1e-12:
                ties += 1
        if true_score is not None and true_score <= best + 1e-12:
            success[i] = 1.0 / ties
    return success


def weighted_auc(scores, labels):
    """AUC with fractional labels in [0,1] (weighted Mann-Whitney)."""
    pairs = sorted(zip(scores, labels))
    pos = sum(labels)
    neg = len(labels) - pos
    if pos == 0 or neg == 0:
        return None
    rank_sum_pos = 0.0
    neg_below = 0.0
    index = 0
    while index < len(pairs):
        end = index
        while (end < len(pairs)
               and pairs[end][0] == pairs[index][0]):
            end += 1
        group = pairs[index:end]
        group_pos = sum(y for _, y in group)
        group_neg = len(group) - group_pos
        rank_sum_pos += group_pos * (neg_below + 0.5 * group_neg)
        neg_below += group_neg
        index = end
    return rank_sum_pos / (pos * neg)


def spearman(xs, ys):
    def ranks(values):
        order = sorted(range(len(values)), key=lambda i: values[i])
        out = [0.0] * len(values)
        index = 0
        while index < len(order):
            end = index
            while (end < len(order)
                   and values[order[end]] == values[order[index]]):
                end += 1
            mean_rank = (index + end - 1) / 2.0
            for pos in range(index, end):
                out[order[pos]] = mean_rank
            index = end
        return out
    rx, ry = ranks(xs), ranks(ys)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx)
                    * sum((b - my) ** 2 for b in ry))
    return num / den if den else None


def sensitivity():
    """Plan-ranking stability under lambda and weight perturbations."""
    plans = []
    for payout in (25, 44.63, 100, 250, 1000, 5000):
        for rarity in (20, 55, 85):
            snapshot = {"payoutUsd": float(payout),
                        "payoutAmount": f"{payout:.10f}",
                        "settlementSeconds": 90, "routeRarity": rarity}
            for split in (1, 2, 4):
                for delay in (0, 60, 720):
                    for denomination in (False, True):
                        for mode in server.MODES:
                            for reuse in ("fresh", "reused"):
                                plans.append((snapshot, split, delay,
                                              denomination, mode, reuse))
    cores = [server._score_core(snap, split, delay, denom, True, reuse,
                                 mode, 1.0)
             for snap, split, delay, denom, mode, reuse in plans]
    baseline = [c["li"] for c in cores]
    results = {"plans": len(plans), "lambda": {}, "weights": {}}
    for scale in (0.1, 0.5, 2.0, 10.0):
        perturbed = [server._score_core(snap, split, delay, denom, True,
                                        reuse, mode, scale)["li"]
                     for snap, split, delay, denom, mode, reuse in plans]
        results["lambda"][str(scale)] = {
            "spearman": round(spearman(baseline, perturbed), 4),
            "meanAbsDeltaLi": round(statistics.mean(
                abs(a - b) for a, b in zip(baseline, perturbed)), 2),
        }
    base_weights = {"a": 0.35, "b": 0.25, "c": 0.20, "d": 0.20}
    for key in base_weights:
        for factor in (0.5, 1.5):
            weights = dict(base_weights)
            weights[key] *= factor
            total = sum(weights.values())
            weights = {k: v / total for k, v in weights.items()}
            perturbed = [max(0.0, min(100.0,
                                      weights["a"] * c["a"]
                                      + weights["b"] * c["b"]
                                      + weights["c"] * c["c"]
                                      + weights["d"] * c["d"]
                                      + c["penalty"]))
                         for c in cores]
            results["weights"][f"{key}x{factor}"] = {
                "spearman": round(spearman(baseline, perturbed), 4),
                "meanAbsDeltaLi": round(statistics.mean(
                    abs(a - b) for a, b in zip(baseline, perturbed)), 2),
            }
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=20261227)
    parser.add_argument("--n", type=int, default=10000)
    args = parser.parse_args()
    rng = random.Random(args.seed)
    swaps = generate_population(rng, args.n)
    success = observer_success(rng, swaps)
    lis = [s["li"] for s in swaps]

    bands = []
    for low, high in ((0, 25), (25, 50), (50, 75), (75, 100.01)):
        members = [y for s, y in zip(swaps, success)
                   if low < s["li"] <= high or (low == 0 and s["li"] == 0)]
        bands.append({
            "band": f"{low}-{min(high, 100):.0f}",
            "n": len(members),
            "observerSuccessRate": (round(statistics.mean(members), 4)
                                    if members else None),
        })
    rates = [b["observerSuccessRate"] for b in bands
             if b["observerSuccessRate"] is not None]
    monotone = all(a <= b for a, b in zip(rates, rates[1:]))

    def subgroup_auc(predicate):
        members = [(s["li"], y) for s, y in zip(swaps, success)
                   if predicate(s)]
        return {"n": len(members),
                "auc": round(weighted_auc([m[0] for m in members],
                                          [m[1] for m in members]), 4)}

    component_auc = {}
    for name in ("amountUniqueness", "timeWindow", "routeRarity",
                 "addressReuse"):
        component_auc[name] = round(weighted_auc(
            [s["components"][name] for s in swaps], success), 4)

    print(json.dumps({
        "seed": args.seed,
        "n": args.n,
        "observerSuccessRateOverall": round(statistics.mean(success), 4),
        "aucLi": round(weighted_auc(lis, success), 4),
        "aucFreshOnly": subgroup_auc(lambda s: s["reuse"] == "fresh"),
        "aucFreshPublic": subgroup_auc(
            lambda s: s["reuse"] == "fresh" and s["mode"] == "public"),
        "aucByComponent": component_auc,
        "bands": bands,
        "monotoneBands": monotone,
        "liDistribution": {
            "median": round(statistics.median(lis), 1),
            "p10": round(sorted(lis)[len(lis) // 10], 1),
            "p90": round(sorted(lis)[9 * len(lis) // 10], 1),
        },
        "observerVariants": {
            name: {
                "auc": round(weighted_auc(
                    lis, observer_success(
                        random.Random(args.seed + 999), swaps, **kwargs)), 4),
                "observerSuccessRate": round(statistics.mean(
                    observer_success(
                        random.Random(args.seed + 999), swaps, **kwargs)), 4),
            }
            for name, kwargs in {
                "tolerance1Pct": {"tolerance": 0.01},
                "tolerance5Pct": {"tolerance": 0.05},
                "horizon2h": {"horizon_min": 120.0},
                "timingIgnored": {"time_divisor": 1e18},
                "timingStrong": {"time_divisor": 30.0},
            }.items()
        },
        "sensitivity": sensitivity(),
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
