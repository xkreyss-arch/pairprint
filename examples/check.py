#!/usr/bin/env python3
"""Pairprint builder example (Python 3.10+, standard library only).

Calls POST /api/check (dry quotes only), prints the verdict with its
interval and limits, the priced fix, and the manual checklist steps.
It executes nothing and never sees an address or a wallet.

    python3 examples/check.py
    PAIRPRINT_BASE=https://pairprint.go.altare.global \\
        python3 examples/check.py

Default base is a local instance so copy-pasting this does not spend
the reference deployment's quota. Identical checks are cached 60 s
server-side; respect 429 retryAfterSeconds.
"""
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("PAIRPRINT_BASE", "http://127.0.0.1:8765").rstrip("/")


def pairprint_check(body, base=BASE):
    request = urllib.request.Request(
        base + "/api/check",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": "pairprint-example/1"},
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        data = json.loads(error.read() or b"{}")
        if error.code == 429:
            raise SystemExit(
                f"rate limited; retry in {data.get('retryAfterSeconds')}s")
        raise SystemExit(data.get("error") or f"HTTP {error.code}")


def main():
    result = pairprint_check({
        "pair": "bnb-wnear", "amountToken": "0.1",
        "mode": "basic", "addressReuse": "fresh",
    })
    verdict = result["verdict"]
    # Show these together: headline alone reads as a guarantee.
    for line in (verdict["headline"], verdict["action"], verdict["why"],
                 verdict["intervalText"], verdict["assumptionText"],
                 verdict["publicEndsText"]):
        print(line)
    print(f"pricedMode={result['check']['pricedMode']} "
          f"checkedAt={result['check']['checkedAt']}")
    if result["fix"] is None:
        print("Fix could not be priced live; verdict above is priced.")
    else:
        fix = result["fix"]
        print(f"Fix (Balanced): LI {fix['linkabilityIndex']}, "
              f"{fix['split']} chunk(s), mode {fix['mode']}, "
              f"extra fees ${fix['extraCostUsd']}")
        for step in result["checklist"]["plan"]["steps"]:
            print(f"  step {step['step']}: "
                  f"t0+{step['scheduledOffsetMinutes']}min swap "
                  f"~${step['chunkPayoutUsd']} payout in {step['mode']} "
                  f"mode (re-quote first: {step['requote']['endpoint']})")
    print("Dry only: nothing was executed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
