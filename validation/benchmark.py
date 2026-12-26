#!/usr/bin/env python3
"""Latency + security-header snapshot of a live Pairprint deployment.

POST /api/check is quota-protected (1 uncached pricing operation per
5 s per IP, 60 s cache, hourly caps), so this benchmark is polite by
construction: uncached checks use a slightly different amount each
time and are spaced 6 s apart, then the last payload is repeated to
measure the cached path. Default n=10 uncached + 10 cached spends 20
dry quotes of partner quota in basic mode. Do not raise n casually
against a deployment you do not operate.

Transport is curl (time_total per request) because it measures the
same thing everywhere and survives proxies that drop Python's
urllib connections; a dropped attempt is retried after the burst
spacing and attempts are counted, so a flaky network cannot hide
inside the numbers.

Usage:  python3 validation/benchmark.py [base_url] [--n 10]
Dry quotes only; no funds, no addresses beyond the server's own
dummy placeholders.
"""
import argparse
import json
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone


def post_check(base, amount_token):
    payload = json.dumps({
        "pair": "bnb-wnear", "amountToken": amount_token,
        "mode": "basic", "addressReuse": "fresh"})
    attempts = 0
    while True:
        attempts += 1
        proc = subprocess.run(
            ["curl", "-s", "-m", "60", "-w", "\n%{http_code} %{time_total}",
             "-X", "POST", "-H", "Content-Type: application/json",
             "-H", "User-Agent: pairprint-validation/0.1 (benchmark)",
             "-d", payload, base.rstrip("/") + "/api/check"],
            capture_output=True, text=True)
        lines = proc.stdout.rsplit("\n", 1)
        if proc.returncode == 0 and len(lines) == 2:
            status, seconds = lines[1].split()
            return int(status), json.loads(lines[0]), \
                float(seconds) * 1000.0, attempts
        if attempts >= 4:
            raise RuntimeError(f"curl failed: {proc.stderr[:200]}")
        time.sleep(6.0)


def summarise(samples_ms):
    ordered = sorted(samples_ms)
    return {
        "n": len(ordered),
        "medianMs": round(statistics.median(ordered), 1),
        "p95Ms": round(ordered[min(len(ordered) - 1,
                                    int(0.95 * len(ordered)))], 1),
        "minMs": round(ordered[0], 1),
        "maxMs": round(ordered[-1], 1),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", nargs="?",
                        default="https://pairprint.go.altare.global")
    parser.add_argument("--n", type=int, default=10)
    args = parser.parse_args()

    uncached, cached = [], []
    attempts_total = 0
    last_amount = None
    for index in range(args.n):
        if index:
            time.sleep(6.0)  # stay inside the 1-per-5s burst bucket
        last_amount = f"{0.1000 + index * 0.0007:.4f}"
        status, body, elapsed, attempts = post_check(args.base, last_amount)
        attempts_total += attempts
        assert status == 200 and body.get("ok"), (status, body)
        uncached.append(elapsed)
    for _ in range(args.n):
        status, body, elapsed, attempts = post_check(args.base, last_amount)
        attempts_total += attempts
        assert status == 200 and body.get("ok"), (status, body)
        cached.append(elapsed)

    headers = {}
    home_status = None
    for attempt in range(4):
        proc = subprocess.run(
            ["curl", "-s", "-m", "30", "-o", "/dev/null", "-D", "-",
             "-H", "User-Agent: pairprint-validation/0.1 (benchmark)",
             args.base.rstrip("/") + "/"],
            capture_output=True, text=True)
        if proc.returncode == 0 and "HTTP/" in proc.stdout:
            for line in proc.stdout.splitlines():
                if line.startswith("HTTP/") and "Connection" not in line:
                    home_status = int(line.split()[1])
                elif ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            break
        if attempt == 3:
            raise RuntimeError(f"curl failed: {proc.stderr[:200]}")
        time.sleep(3.0)
    interesting = ["content-security-policy", "x-content-type-options",
                   "x-frame-options", "referrer-policy",
                   "cross-origin-opener-policy",
                   "strict-transport-security", "server"]
    print(json.dumps({
        "measuredAtUtc": datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "base": args.base,
        "checkUncachedBasic": summarise(uncached),
        "checkCached": summarise(cached),
        "attemptsTotal": attempts_total,
        "homeStatus": home_status,
        "securityHeaders": {name: headers.get(name)
                            for name in interesting},
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
