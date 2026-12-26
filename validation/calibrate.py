#!/usr/bin/env python3
"""Calibration snapshot from public stablecoin transfers (no API key).

Reads Transfer logs for USDC on Base and USDC/USDT on BSC from the
chains' public JSON-RPC endpoints over a recent block span, and
summarises the crowd an observer actually faces on those chains:
transfer rate, amount distribution, how often amounts sit on a
standard denomination, and how many amount-similar (+-2%) transfers
arrive within 60 seconds of a typical transfer.

This is a proxy crowd, not NEAR Intents swap volume: the quote API
does not expose volume, and these are all stablecoin transfers on the
destination/origin chains, not confidential-swap payouts. It bounds
the plausibility of Pairprint's arrival-rate prior and denomination
list; it does not calibrate them directly. See docs/validation.md.

Usage:  python3 validation/calibrate.py [--blocks 1000]
Stdlib + curl. Read-only RPC calls; no keys, no funds. Per-chain
caps apply (the BSC endpoint serves only the latest ~250 blocks).
"""
import argparse
import json
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone

TRANSFER_TOPIC = ("0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628"
                  "f55a4df523b3ef")
DENOMINATIONS_USD = [10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000,
                     25000, 50000, 100000]
# Contract addresses copied from server.py PAIRS (lowercase there).
CHAINS = [
    # Public endpoints that answered eth_getLogs without a key on
    # 2026-12-26; several others (publicnode, dataseed, 1rpc) were
    # rate-limiting this IP. Swap endpoints freely -- the summary
    # only depends on the chain data, not the provider.
    ("USDC on Base", "https://base.drpc.org",
     "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", 6, 1000),
    ("USDC on BSC", "https://rpc-bsc.48.club",
     "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d", 18, 200),
    ("USDT on BSC", "https://rpc-bsc.48.club",
     "0x55d398326f99059ff775485246999027b3197955", 18, 200),
]


def rpc(url, method, params):
    """One read-only JSON-RPC call via curl (survives proxies that
    drop urllib connections on large eth_getLogs responses)."""
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                          "params": params})
    last_error = None
    for attempt in range(6):  # public endpoints drop connections
        proc = subprocess.run(
            ["curl", "-s", "-m", "60", "-X", "POST",
             "-H", "Content-Type: application/json",
             "-H", "User-Agent: pairprint-validation/0.1 (read-only)",
             "-d", payload, url],
            capture_output=True, text=True)
        try:
            body = json.loads(proc.stdout)
            break
        except Exception as error:  # retry the identical read
            last_error = error
            time.sleep(min(2 ** attempt, 15))
    else:
        raise last_error
    if "error" in body:
        raise RuntimeError(f"{method}: {body['error']}")
    return body["result"]


def summarise(name, url, address, decimals, span_blocks):
    head = int(rpc(url, "eth_blockNumber", []), 16)
    first = head - span_blocks
    block_first = rpc(url, "eth_getBlockByNumber", [hex(first), False])
    block_head = rpc(url, "eth_getBlockByNumber", [hex(head), False])
    t_first = int(block_first["timestamp"], 16)
    t_head = int(block_head["timestamp"], 16)
    logs = []
    chunk = 100  # public endpoints cap eth_getLogs ranges/responses
    for start in range(first, head + 1, chunk):
        time.sleep(0.3)  # stay polite with free public endpoints
        logs.extend(rpc(url, "eth_getLogs", [{
            "fromBlock": hex(start),
            "toBlock": hex(min(start + chunk - 1, head)),
            "address": address, "topics": [TRANSFER_TOPIC]}]))
    # Approximate each log's time by linear interpolation over blocks.
    seconds_per_block = (t_head - t_first) / max(span_blocks, 1)
    transfers = []
    for log in logs:
        amount = int(log["data"], 16) / (10 ** decimals)
        if amount <= 0:
            continue
        block = int(log["blockNumber"], 16)
        when = t_first + (block - first) * seconds_per_block
        transfers.append((when, amount))
    transfers.sort()
    amounts = sorted(a for _, a in transfers)
    minutes = (t_head - t_first) / 60.0
    n = len(amounts)

    def pct(values, q):
        return values[min(n - 1, int(q * n))] if n else None

    near_denom = sum(
        1 for a in amounts
        if min(abs(a - d) / d for d in DENOMINATIONS_USD) <= 0.005)
    exact_integer = sum(1 for a in amounts if abs(a - round(a)) < 1e-9)
    in_band = [a for a in amounts if 10 <= a <= 10000]
    # Amount-similar crowd: for every 25th transfer, count other
    # transfers within +-2% of its amount in the next 60 seconds
    # (spans are minutes long, so a longer window would truncate).
    similar_counts = []
    times = [t for t, _ in transfers]
    import bisect
    for index in range(0, n, 25):
        when, amount = transfers[index]
        if when > t_head - 60:
            continue  # full 60 s window must lie inside the span
        lo = bisect.bisect_left(times, when)
        hi = bisect.bisect_right(times, when + 60)
        similar_counts.append(sum(
            1 for j in range(lo, hi)
            if j != index and abs(transfers[j][1] - amount) <= 0.02 * amount))
    return {
        "asset": name,
        "rpc": url,
        "contract": address,
        "blocks": [first, head],
        "spanMinutes": round(minutes, 1),
        "transfers": n,
        "transfersPerMinute": round(n / minutes, 2) if minutes else None,
        "amountUsd": {
            "p25": round(pct(amounts, 0.25), 2),
            "median": round(statistics.median(amounts), 2),
            "p75": round(pct(amounts, 0.75), 2),
        },
        "nearDenominationWithin0.5Pct": round(near_denom / n * 100, 2),
        "exactIntegerAmountPct": round(exact_integer / n * 100, 2),
        "share10To10000UsdPct": round(len(in_band) / n * 100, 1),
        "rate10To10000PerMinute": round(len(in_band) / minutes, 2),
        "similarAmountWithin2PctNext60Sec": {
            "median": statistics.median(similar_counts),
            "mean": round(statistics.mean(similar_counts), 2),
            "sampledTransfers": len(similar_counts),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocks", type=int, default=1000)
    args = parser.parse_args()
    print(json.dumps({
        "accessedAtUtc": datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "source": "public JSON-RPC eth_getLogs, Transfer topic, no key",
        "note": "proxy crowd (all stablecoin transfers), not NEAR "
                "Intents swap volume",
        "chains": [summarise(name, url, addr, dec, min(args.blocks, cap))
                   for name, url, addr, dec, cap in CHAINS],
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
