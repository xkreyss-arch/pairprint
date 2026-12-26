# Validating the Linkability Index

Pairprint is a pre-swap linkability check: it shows how easily an observer could pair your public deposit and payout, then prices a denomination, split, or delay fix from live dry quotes.

Measured 2026-12-26 (UTC times below). Everything here is reproducible
from `validation/`; the exact commands are at the end. Headline first,
including the part that does not flatter the model:

- **LI ranks risk well under an explicit observer.** In a 10,000-swap
  synthetic ground-truth population, LI predicts observer pairing
  success with **AUC 0.896**, and success rises monotonically across
  the four LI bands.
- **LI's absolute bands are optimistic under that observer.** Even the
  lowest band (LI 0–25, "Hard to pair") was paired 88.5% of the time,
  because the simulated same-pair crowd is sparse and amount+timing
  ranking is strong. LI is a ranking index, not a probability — this
  is the measured size of that warning.
- **Plan rankings are stable.** Perturbing the arrival-rate prior
  0.1×–10× or any weight ±50% keeps Spearman rank correlation of
  1,944 plan scores at **≥ 0.945**.
- No model weights were changed as a result. Refitting weights to a
  synthetic observer whose rules partly mirror the model would be
  circular; the numbers below say what would need real data to move.

## 1. Observer-matching Monte Carlo

`validation/validate_li.py`, seed `20261227`, N = 10,000 swaps. LI is
computed by importing `server.score_plan` — the live code path, not a
copy. The population and observer are stated in full in the script
docstring; the essentials:

- Deposits arrive as a Poisson process (0.25/min overall) across the 8
  curated pairs (weights 3 / 1.5 / 0.5 by rarity tier 20 / 55 / 85, so
  actual per-pair arrival ≈ 0.044 / 0.022 / 0.007 per min — slower
  than LI's prior of 0.10 / 0.036 / 0.024; the test does not replay
  the prior). Mode 30/45/25 public/basic/advanced, address reuse
  60/30/10 fresh/reused/known, payout 30% exact standard denomination
  and 70% lognormal (median $120), delay 0–720 min, fee ≈ 0.3%.
- Observer: known address paired with p = 0.95, reused with p = 0.55
  via a cluster label (these mirror component D, so that slice is
  circular by construction — fresh-only AUC is reported to remove
  it). Otherwise the observer ranks candidate payouts in
  [deposit, deposit + 24 h] with the same origin/destination symbols
  (both ends are public in every mode, so mode gives the observer no
  filter — LI's mode factor is tested, not assumed) and amount within
  ±2% of deposit × 0.997, by amount closeness plus timing closeness
  to expected settlement. Success = true payout ranked first, ties
  credited fractionally.

Results (seed 20261227):

| Metric | Value |
|---|---|
| Observer success overall | 0.9747 |
| **AUC, LI vs success** | **0.8960** |
| AUC, fresh addresses only (n = 5,921) | 0.8982 |
| AUC, fresh + public mode (n = 1,806) | 0.9080 |
| AUC by component: A amount | 0.7529 |
| AUC by component: B time window | 0.9074 |
| AUC by component: C route rarity | 0.5654 |
| AUC by component: D address reuse | 0.6194 |
| LI distribution | p10 16.5, median 50.0, p90 71.1 |

Success per LI band — monotone, as required, but read the levels:

| LI band | n | Observer success |
|---|---|---|
| 0–25 "Hard to pair" | 1,673 | 0.8846 |
| 25–50 "Moderate" | 3,335 | 0.9850 |
| 50–75 "Easy to pair" | 4,513 | 0.9978 |
| 75–100 "Almost certainly found" | 479 | 1.0000 |

Observer variants (same population, one rule changed): AUC stays
above the 0.75 target in every variant — tolerance ±1% 0.9096,
±5% 0.8977, 2 h horizon 0.7688, timing ignored 0.8710, timing
weighted 4× stronger 0.8699.

Two honest readings:

1. Component B alone (0.9074) out-ranks the full LI (0.8960) in this
   simulation, because delay is doing heavy work against this
   observer. That suggests B may be underweighted — or that this
   observer over-rewards timing. Synthetic data cannot decide which;
   the weights stay until there is ground truth that is not ours.
2. Absolute success is dominated by crowd sparsity. If the real
   same-pair crowd is denser than simulated, success falls everywhere
   and the bands mean more; if sparser, even a good plan is usually
   paired. Section 3 bounds how dense the surrounding chains are;
   nobody public measures the same-pair NEAR Intents crowd.

## 2. Sensitivity (tornado)

1,944 plans (payout × rarity × split × delay × denomination × mode ×
reuse), baseline LI vs perturbed LI. Spearman is the rank correlation
of plan scores; mean |ΔLI| is the tornado bar.

Arrival-rate prior λ (via `lambda_scale`):

| λ scale | Spearman | mean \|ΔLI\| |
|---|---|---|
| 0.1× | 0.9535 | 7.32 |
| 0.5× | 0.9944 | 2.03 |
| 2× | 0.9940 | 1.77 |
| 10× | 0.9486 | 4.82 |

Weights ±50%, renormalised to sum to 1:

| Weight | ×0.5 Spearman / mean \|ΔLI\| | ×1.5 Spearman / mean \|ΔLI\| |
|---|---|---|
| A amount (0.35) | 0.9449 / 4.06 | 0.9754 / 2.85 |
| B time (0.25) | 0.9571 / 2.99 | 0.9782 / 2.32 |
| C route (0.20) | 0.9850 / 1.91 | 0.9880 / 1.56 |
| D reuse (0.20) | 0.9835 / 2.32 | 0.9856 / 1.90 |

Worst case is 0.9449 (halving A's weight) — above the 0.90 stability
target everywhere. The λ prior moves scores most in absolute terms,
which is why the UI shows LI as a λ-halved/doubled range.

## 3. Calibration snapshot from public transfers

`validation/calibrate.py`, accessed **2026-12-26T20:45:50Z**, public
JSON-RPC `eth_getLogs` (Transfer topic), no API key: USDC on Base via
`base.drpc.org` (blocks 75636886–75637886), USDC and USDT on BSC via
`rpc-bsc.48.club` (blocks 141666576–141666776 and
141666592–141666792; that endpoint serves only the latest ~250
blocks). Several other public endpoints rate-limited this IP that
day; the script notes them.

| Asset | Span | Transfers | /min | Median $ | Near a denomination (±0.5%) | Exact-integer $ | $10–10k rate/min | Similar ±2% in next 60 s (median) |
|---|---|---|---|---|---|---|---|---|
| USDC Base | 3.3 min | 4,714 | 1,414 | 15.18 | 5.98% | 8.89% | 758 | 6 (n=131 sampled) |
| USDC BSC | 1.5 min | 311 | 207 | 11.68 | 1.29% | 4.50% | 111 | 2 (n=5 sampled) |
| USDT BSC | 1.5 min | 15,164 | 10,109 | 4.90 | 3.94% | 14.61% | 3,633 | 39.5 (n=206 sampled) |

What this does and does not calibrate:

- It is a **proxy crowd** — all stablecoin transfers on the
  origin/destination chains, not NEAR Intents payouts. The quote API
  exposes no volume, so the same-pair crowd LI's λ prior describes
  (0.1/min major pair) is not directly measurable from public data.
- The surrounding chains are dense: even restricting to $10–$10,000,
  111–3,633 transfers/min. If an observer had to search that whole
  crowd, pairing would be far harder than LI suggests. They do not:
  origin/destination assets narrow the pool to same-pair payouts,
  whose rate is unknown and plausibly near or below the prior. The
  truth sits between those bounds, and LI's λ slider exists for
  exactly that uncertainty.
- Denomination-shaped amounts are a minority on-chain (1.3–6.0%
  within 0.5% of a standard denomination; medians $4.90–$15.18, far
  below typical swap payouts). A denomination payout blends with
  other denomination payouts, not with the average transfer — the
  plan's value depends on how many other swappers also round, which
  is again unmeasured.
- Spans are minutes, one snapshot, sampled similar-amount counts for
  BSC USDC rest on 5 transfers. Treat rates as order-of-magnitude.

## 4. Live deployment measurements

`validation/benchmark.py` against https://pairprint.go.altare.global,
measured **2026-12-26T20:41:22Z** from the build VM (so numbers
include that VM's proxy + Cloudflare path; the cached floor is
network path, not server compute). Uncached checks spaced 6 s to
respect the 1-per-5 s burst bucket; 20/20 attempts succeeded first
try.

| POST /api/check | n | Median | p95 | Min | Max |
|---|---|---|---|---|---|
| Uncached, basic mode | 10 | 2,634 ms | 2,766 ms | 1,339 ms | 2,766 ms |
| Cached (same payload) | 10 | 974 ms | 1,211 ms | 804 ms | 1,211 ms |

p95 at n = 10 is effectively the max; the uncached figure is two
upstream dry quotes plus network. Security headers on `GET /`
(200): CSP `default-src 'self'; script-src 'self'; style-src 'self';
img-src 'self' data:; connect-src 'self'; font-src 'self';
frame-ancestors 'none'; base-uri 'none'; form-action 'self'`,
`X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`,
`Referrer-Policy: no-referrer`,
`Cross-Origin-Opener-Policy: same-origin`, `Server: cloudflare`
(no version disclosed). **No `Strict-Transport-Security` header was
present** in this measurement — noted, not hidden.

Tests, run the same day: **101/101 pass**
(`python3 -m unittest discover tests`), and line coverage of
`server.py` is **89.1%** (1,507/1,691 lines, stdlib `trace` module
over the test suite).

## 5. Bounds, stated plainly

- The Monte Carlo is synthetic. AUC 0.896 means LI discriminates
  under the stated observer and population — including two observer
  rules (known/reused shortcuts) that mirror the model. Fresh-only
  and fresh+public AUCs (0.898 / 0.908) remove the circular slice and
  hold up; the absolute success rates do not transfer to reality.
- No public ground-truth set of confidential-swap deposit/payout
  pairs exists to validate against, and creating one would require
  moving funds, which this tool never does.
- Calibration is a minutes-long proxy snapshot, not pair volume.
- Latency is one VM, one hour, n = 10 per path.

## Reproduce

```sh
python3 validation/validate_li.py --seed 20261227 --n 10000
python3 validation/calibrate.py --blocks 1000
python3 validation/benchmark.py https://pairprint.go.altare.global --n 10
python3 -m unittest discover tests
```

`validate_li.py` is deterministic and offline. `calibrate.py` reads
public RPC endpoints (no key; endpoints may rate-limit — swap them in
the script). `benchmark.py` spends dry-quote quota politely (6 s
spacing); do not raise `--n` against a deployment you do not operate.
