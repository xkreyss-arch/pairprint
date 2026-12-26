#!/usr/bin/env python3
"""Dry end-to-end agent example: check before swap, never swap.

An agent that is about to swap first asks Pairprint (dry quotes
only). If the Linkability Index is at/above the threshold it adopts
the priced Balanced fix plan; otherwise it keeps the swap as
planned. Either way it only PRINTS the manual plan with relative
offsets and per-chunk re-quote instructions. There is deliberately
no wallet, no deposit address, and no execution path in this file:
a human (or a separately authorised executor) acts later, after
re-quoting each chunk.

    python3 examples/agent-dry.py --pair bnb-wnear --amount 0.1
    PAIRPRINT_BASE=https://pairprint.go.altare.global \\
        python3 examples/agent-dry.py --threshold 50
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def pairprint_check(base, body):
    request = urllib.request.Request(
        base + "/api/check", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": "pairprint-agent-dry/1"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        data = json.loads(error.read() or b"{}")
        if error.code == 429:
            raise SystemExit(
                f"agent: rate limited; retry in "
                f"{data.get('retryAfterSeconds')}s, not swapping blind")
        raise SystemExit(f"agent: check failed: "
                         f"{data.get('error') or error.code}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", default="bnb-wnear")
    parser.add_argument("--amount", default="0.1",
                        help="amount in origin tokens")
    parser.add_argument("--mode", default="basic",
                        choices=("public", "basic", "advanced"))
    parser.add_argument("--reuse", default="fresh",
                        choices=("fresh", "reused", "known"))
    parser.add_argument("--threshold", type=float, default=50.0,
                        help="adopt the fix at/above this LI")
    parser.add_argument("--base", default=os.environ.get(
        "PAIRPRINT_BASE", "http://127.0.0.1:8765"))
    args = parser.parse_args()

    result = pairprint_check(args.base.rstrip("/"), {
        "pair": args.pair, "amountToken": args.amount,
        "mode": args.mode, "addressReuse": args.reuse,
    })
    verdict = result["verdict"]
    li = verdict["linkabilityIndex"]
    print(f"agent: planned {args.amount} on {args.pair} "
          f"({result['check']['pricedMode']} priced live)")
    print(f"agent: LI {li} ({verdict['band']}), range "
          f"{verdict['liInterval']['low']}-"
          f"{verdict['liInterval']['high']}")
    print(f"agent: {verdict['why']}")
    print(f"agent: {verdict['publicEndsText']}")

    if li < args.threshold:
        print(f"agent: LI below threshold {args.threshold:g}; "
              "plan = swap as planned, manually, after a fresh "
              "re-quote. Nothing executed by this script.")
        return 0
    if result["fix"] is None:
        print("agent: LI high but fix could not be priced live; "
              "STOP, do not swap blind. Retry the check shortly.")
        return 2
    fix = result["fix"]
    print(f"agent: LI at/above threshold; adopting Balanced fix: "
          f"LI {fix['linkabilityIndex']}, {fix['split']} chunk(s), "
          f"mode {fix['mode']}, extra fees ${fix['extraCostUsd']}, "
          f"about {fix['totalMinutes']} min total")
    for step in result["checklist"]["plan"]["steps"]:
        print(f"  t0+{step['scheduledOffsetMinutes']}min: manually "
              f"swap ~${step['chunkPayoutUsd']} payout in "
              f"{step['mode']} mode; first re-quote via "
              f"{step['requote']['endpoint']} "
              f"{json.dumps(step['requote']['body'])}")
    print("agent: dry plan only. No wallet connected, no funds "
          "moved, nothing executed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
