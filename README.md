# Pairprint

Your confidential swap, seen the way an observer sees it.

Pairprint is a pre-swap linkability check: it shows how easily an observer could pair your public deposit and payout, then prices a denomination, split, or delay fix from live dry quotes.

Live app: https://pairprint.go.altare.global · Code: https://github.com/xkreyss-arch/pairprint

Pairprint is a check-before-you-swap tool. Enter a planned NEAR Intents
swap and it prices it live in all three modes (public, basic, advanced)
with 1Click **dry quotes**, then answers in plain language: can an
observer watching public chains pair your deposit with your payout, and
if so, what is the priced fix? The verdict carries the Linkability
Index (0–100) with an uncertainty range, the key assumptions, and the
limit that both ends stay public. The fix — splitting, waiting, and
rounding payouts to standard denominations — is priced from the same
live quotes and downloads as a Markdown checklist in one click; the
checklist executes nothing. Below the verdict, an exploration lab shows
what the observer sees, and builders can embed the same check through
`POST /api/check` or a prefilled deep link (see "Check API for
builders").

The honest finding the tool is built around: switching mode moves the score
a few points, because the mode hides the middle of the swap. Your amount and
your timing give away the ends, and those levers move the score by tens of
points. Delay is free. Denominations are cheap. Splitting helps up to a
handful of chunks and then runs into the weakest chunk and minimum sizes.

Pairprint measures pairing risk. It does not make a swap invisible: the
deposit on the origin chain and the payout on the destination chain stay
public in every mode.

Built for the BNB Privacy hackathon, NEAR Intents track.

## Run it

No dependencies. Python 3.10+ standard library only, vanilla HTML/CSS/JS,
no build step, and no third-party requests from the page (no font CDN).

```sh
python3 server.py
# Pairprint on http://127.0.0.1:8765
```

Open the page. It immediately checks the default swap (0.1 BNB on BSC to
wNEAR, basic mode, fresh address) with live dry quotes and shows the
verdict and the priced fix first. Drag the split, delay and denomination
controls in the exploration lab below: the observer threads, the
exploring score and the three priced plans recompute instantly, with no
new quotes, and the verdict does not move. Changing the mode or address
status in the check bar recomputes the verdict from the same live
snapshot; changing the pair or amount marks the verdict stale until you
check again.

`PORT` changes the port. `HOST` changes the bind address (default
`127.0.0.1`); set `HOST=0.0.0.0` only behind your own reverse proxy or on a
host where you mean to expose it, and put TLS in front of it there.

Rate-limit buckets are per client IP, taken from the socket by default,
so a forged `X-Forwarded-For` header cannot bypass them. Behind your own
reverse proxy every visitor would otherwise share the proxy's bucket
(one pricing operation per 5 seconds for the whole site), so that
deployment — and only that deployment — should also set
`PAIRPRINT_TRUST_PROXY=1`: the last valid `X-Forwarded-For` address —
the hop your own proxy appended — then becomes the bucket. Earlier
entries arrived from the client, so prepending a random address in
front of the proxy's append cannot mint a fresh bucket. Never enable
it on a directly exposed deployment, where clients could forge the
whole header.

Connection hardening is built in, no configuration needed: reading
the request line, headers and body shares one 10-second total
deadline (dripping bytes cannot extend it; the deadline ends once
the body is in, so upstream quote latency never counts against it),
the request line is capped at 8 KiB, the header block at 16 KiB /
64 lines, the body at 64 KiB, and at most 32 connections are handled
at once — further connections get an immediate `503` with
`Retry-After` instead of a thread. Duplicate `Content-Length` and
`Transfer-Encoding` request bodies are rejected rather than guessed
at. A dry quote carrying a deposit address under any key casing
(`DepositAddress`, `DEPOSITADDRESS`, `deposit-address`, …) is refused
whole.

## Confidential modes and the partner JWT

Public quotes need no authentication. Basic and advanced need a NEAR
Intents partner JWT, sent as the `X-API-Key` header. The key is only ever
read server-side; it never reaches the browser, the repo, or the logs.

Set the environment variable `NEAR_INTENTS_JWT` in your deployment's
environment settings (see `.env.example`, which contains no values).
Never commit a real value.

Availability is checked honestly, not guessed: the server reports
confidential modes as available only when a non-empty env JWT is set,
and an analysis downgrades that to unavailable if the confidential quotes
themselves fail with a not-configured or auth error. When confidential
modes are unavailable the app still runs: public quotes stay live, the
basic/advanced controls are disabled, a banner says so, and **every
recommended plan is a public-mode plan** — it never recommends a mode the
deployment cannot price. Graceful degradation, not an error page and not a
false promise.

## Safety locks

- Every quote is a dry quote. The payload is built in exactly one function
  with dry locked on and asserted there. Tests check the payload builder
  for all three modes, scan the app sources for any dry-off pattern, and
  AST-check that every `dry` key in a dict literal in `server.py` is the
  constant `True`.
- If a response carries a deposit address anywhere in it, the server
  refuses it whole.
- Recipient and refund addresses in quotes are dummy placeholders. Nothing
  is deposited, no address is created, no funds can move through this app.
  The plan checklist is manual steps with warnings, not execution.
- A `User-Agent` header is always sent (the API returns an empty 403
  without one).
- Every POST must carry `Content-Type: application/json` (anything else
  is `415`, before any upstream call). That forces a CORS preflight for
  cross-origin browser calls, so a third-party page cannot drive the
  six-quote analyze path with a simple `text/plain` request from a
  visitor's IP and burn partner quota; builders use the quota-capped
  check endpoint instead.
- Quota protection, in order: strict input validation first (broken JSON,
  wrong types, non-finite numbers, unknown enums and oversize bodies are a
  tidy 400 JSON response and never fall back to a default analysis), then a
  bounded 60-second cache, then a rate limit of one uncached pricing
  operation per 5 seconds per IP, shared between analyze and the builder
  check API so the two cannot be alternated to double the rate — and only
  after all three may any upstream call happen, including the pricing
  probe behind `amountUsd`. The check API adds per-IP and global hourly
  caps (below). Upstream failures are never cached — including partial
  ones (`fix: null`, confidential degradation): a retry after upstream
  recovers always re-quotes instead of replaying the failure for 60 s. Score recomputation is rate-limited
  separately and never calls the quote API.
- Responses carry a Content-Security-Policy, `nosniff`, frame denial and a
  no-referrer policy; the `Server` header does not disclose a Python
  version. Upstream error text is sanitized server-side and escaped again
  in the browser before insertion.

## Architecture

```
Browser (vanilla HTML/CSS/JS, one page)        Builder app (any origin)
   │  POST /api/analyze    POST /api/score        │  POST /api/check
   │  POST /api/export                            │  (CORS, quota-capped)
   ▼
server.py (Python stdlib ThreadingHTTPServer, zero dependencies)
   │  POST https://1click.chaindefuser.com/v0/quote   (dry, locked)
   ▼
1Click API — public / basic / advanced
```

- `POST /api/analyze` `{pair, amountToken | amountUsd, mode, addressReuse,
  lambdaScale}` — six dry quotes (3 modes × full and quarter size). The two
  sizes per mode fit a linear cost model, `cost = fixed + proportional ×
  size`, which is what prices split plans. A failure in one mode never
  takes down the others; each card reports its own error. Pair and amount
  are required; there are no silent defaults. The response also carries an
  additive `verdict` object — the plain-language verdict for the swap
  exactly as entered — computed server-side by the same function the
  check API uses, so page and API copy can never diverge. The verdict is
  always scored at the standard arrival-rate assumption and in the mode
  actually priced live: the response carries `requestedMode`,
  `pricedMode` and `warnings`, and a confidential failure degrades to a
  labelled public-mode verdict rather than basic-mode numbers under a
  public label. The exploring slider never moves the verdict.
- `POST /api/score` `{snapshot, costModels, split, delayMinutes,
  denomination, jitter, addressReuse, mode, lambdaScale}` — recomputes the
  Linkability Index and the three Pareto plans from the snapshot. No quote
  calls. The scoring formula lives in exactly one place (Python), so the UI
  can never diverge from it. Split (1–8), delay (0–7 days) and lambda
  (0.1–10×) are clamped to sane ranges, and every clamp is reported in the
  response instead of happening silently.
- `POST /api/export` `{snapshot, plan, pairLabel, pairId, …}` — a Markdown
  checklist plus the same plan as JSON (`pairprint.checklist/1`):
  chunk steps in order, mode, waits, relative scheduled offsets and
  per-chunk re-quote instructions,
  total payout against baseline with the delta, extra fees, the LI range,
  and warnings (dry quotes only, re-quote before acting, both ends stay
  public). Scoring is recomputed server-side, so exported numbers match
  the model rather than client claims.
- `GET /api/pairs` — the curated pair list. A pair only enters the list
  after passing a live basic-mode dry-quote smoke test. Current pairs (8):
  BNB (BSC) to wNEAR, BNB (BSC) to USDC (Base), USDT (BSC) to wNEAR,
  USDC (BSC) to wNEAR, BNB (BSC) to ETH (Base), BNB (BSC) to USDC (NEAR),
  USDT (BSC) to USDC (Base), ASTER (BSC) to wNEAR. The last four passed
  smoke tests on 23 Dec 2026 (201, dry, no deposit address). Also tried
  that day: BNB (BSC) to SOL failed (400, dummy recipient rejected) and
  NEAR (BSC) to wNEAR passed but was left out as redundant.

## Check API for builders

`POST /api/check` is the embeddable version of the check: a builder's app
sends a planned swap and gets the verdict, the priced fix and the
checklist inline, in one call. It prices **only the requested mode**
(two dry quotes: full size and quarter size), so a public check spends
no partner quota at all and a confidential check spends half of what
analyze spends. There is no auth and no address field — the API never
receives a user address. CORS is open on this endpoint only
(`Access-Control-Allow-Origin: *`, no credentials), so it can be called
from a browser; analyze/score/export stay same-origin.

```sh
curl -s http://127.0.0.1:8765/api/check \
  -H 'Content-Type: application/json' \
  -d '{"pair":"bnb-wnear","amountToken":"0.1","mode":"basic","addressReuse":"fresh"}'
```

(Replace the host with your deployment. That exact call was run against
a local instance on 23 Dec 2026 and returned the response summarized
below; the numbers move with live prices, the shape is the contract.)

### Request

| Field | Required | Values |
|---|---|---|
| `pair` | yes | One of the 8 curated ids (`GET /api/pairs` lists them): `bnb-wnear`, `bnb-usdc-base`, `usdt-bsc-wnear`, `usdc-bsc-wnear`, `bnb-eth-base`, `bnb-usdc-near`, `usdt-bsc-usdc-base`, `aster-bsc-wnear` |
| `amountToken` | one of the two | Number or numeric string, > 0, ≤ 1e9. XOR with `amountUsd` |
| `amountUsd` | one of the two | JSON number, > 0, ≤ 1e9 |
| `mode` | no, default `basic` | `public` \| `basic` \| `advanced` |
| `addressReuse` | no, default `fresh` | `fresh` \| `reused` \| `known` |

Unknown fields are ignored. There is deliberately no
lambda/split/delay in the contract: a check scores the swap as entered
with the standard arrival-rate assumption, and says so in the response.
Note the fix here is priced in the mode you asked for; the website's
fix card prices all three modes, so its fix may switch mode and differ. Validation is
strict and runs before cache, rate limits or any upstream call: broken
JSON, wrong types, non-finite numbers, unknown enums, both amounts at
once, or a body over 64 KB are a `400 {"error": "..."}` and never fall
back to a default check.

### Response (200, truncated example)

```jsonc
{
  "ok": true,
  "check": {
    "pair": "bnb-wnear", "pairLabel": "BNB (BSC) to wNEAR (NEAR)",
    "amountToken": "0.1",
    "mode": "basic",            // what you asked for
    "pricedMode": "basic",      // what was actually priced live
    "addressReuse": "fresh", "confidentialAvailable": true,
    "checkedAt": "2026-12-23T14:39:54Z"   // quote time; cache keeps the original
  },
  "verdict": {
    "band": "Easy to pair",
    "headline": "An observer can probably pair this swap.",
    "action": "Don't swap like this if pairing matters. Use the fix.",
    "why": "Why: your payout amount is unusual — $44.63 matches few other payouts.",
    "linkabilityIndex": 67.0,
    "liInterval": { "low": 66.4, "high": 67.2, "note": "…" },
    "intervalText": "Linkability Index 67 (0–100, higher means easier to pair; an index, not a probability), range 66.4–67.2 if similar swaps arrive half or twice as often as we assume.",
    "assumptionText": "We assume about 1 similar swap per 10 minutes …",
    "publicEndsText": "Your deposit and payout stay public in every mode.",
    "candidateLabel": "…", "candidatePayouts": 0.02,
    "components": { "amountUniqueness": 100.0, "timeWindow": 97.8,
                    "routeRarity": 27.5, "addressReuse": 10.0 },
    "assumptions": ["…", "…", "…"], "warnings": [], "clamped": []
  },
  "quote": { "mode": "basic", "amountInUsd": 44.631,
             "amountOutUsd": 44.631, "amountOutFormatted": "20.8653…",
             "minAmountOutFormatted": "20.65668413",
             "timeEstimateSeconds": 37,
             "originSymbol": "BNB", "destinationSymbol": "wNEAR" },
  "fix":     { /* Balanced preset: mode, split, delayMinutes,
                  denominationPlan, linkabilityIndex 42.0, liInterval,
                  extraCostUsd, totalPayoutUsd, payoutDeltaUsd,
                  totalMinutes, warnings, note, … */ },
  "hardest": { /* Hardest-to-pair preset, same shape */ },
  "checklist": { "filename": "pairprint-plan.md",
                 "markdown": "# Pairprint plan checklist\n…",
                 "plan": { /* Balanced plan, pairprint.checklist/1 */ } },
  "checklistHardest": { /* same shape, Hardest-to-pair plan */ },
  "assumptions": { /* mode factor, prior and split notes, as in analyze */ },
  "warnings": []
}
```

Show `headline`, `action`, `why`, the interval and the assumptions
together. The verdict is not a guarantee and the copy is written so it
cannot be read as one; stripping the interval or the
both-ends-public line when embedding misrepresents the result.

### Degradation and errors

- **Confidential not configured, or the confidential quote is refused**
  (auth/configuration): the check degrades to public mode,
  `check.pricedMode` is `"public"`, `confidentialAvailable` is `false`,
  and `warnings` says the verdict and fix are public-mode results. It
  never claims basic/advanced was priced when it was not, and the fix
  never recommends a mode the deployment cannot price.
- **Fix cannot be priced** (full quote fine, quarter quote failed, so
  no cost model): still `200` with verdict and quote, but
  `fix`/`hardest`/`checklist` are `null` and `warnings` contains
  "The fix plan could not be priced live right now; the verdict above
  is priced." Builders must handle the nulls.
- **Nothing could be priced**: `502 {"ok": false, "error": "Could not
  price this swap live. Try again shortly.", "pricedMode": …,
  "quoteError": "<sanitized upstream text>"}`. There is no verdict
  without live quotes. Failures are never cached.
- `GET /api/check` is `405`; `OPTIONS /api/check` is the CORS
  preflight (`204`, `Allow-Methods: POST, OPTIONS`,
  `Allow-Headers: Content-Type`, `Max-Age: 86400`).
- Identical checks are cached for 60 seconds (bounded, 64 entries);
  a cache hit returns the stored response as-is, including the
  original `checkedAt`, and spends no pricing quota.

### Rate limits and self-hosting

| Layer | Limit |
|---|---|
| Burst, shared with analyze | 1 uncached pricing operation / 5 s / IP |
| Uncached checks | ≤ 120 / hour / IP |
| Uncached checks, global | ≤ 300 / hour across all IPs, set by env `PAIRPRINT_CHECK_PER_HOUR` (default 300; `0` disables uncached checks, cached ones still serve) |
| Total check requests (cached, uncached and invalid) | ≤ 240 / minute / IP |

`429` responses are `{"error": "…", "retryAfterSeconds": <int>}` with a
`Retry-After` header, and the message names the layer that tripped.
The total layer counts every check request, including broken JSON and
wrong Content-Types, so an invalid-request flood is bounded too. The
global cap is what contains distributed-IP and CORS abuse: at the
default, the check API can spend at most 600 partner quotes per hour
no matter how many IPs call it, and tripping it does not take down the
website. Limits are in-memory and per instance — running N instances
multiplies them by N, so cap at your proxy if that matters.

This reference deployment is quota-limited on purpose. Builders at
production scale should self-host Pairprint with their own NEAR
Intents JWT (`NEAR_INTENTS_JWT`, server-side only, never sent to a
browser) and set `PAIRPRINT_CHECK_PER_HOUR` to match their own quota.

### Deep link (zero-quota integration)

A builder that does not want to call the API can link to a prefilled
check:

```
https://<deployment>/?pair=bnb-wnear&amount=0.1&mode=basic&reuse=fresh
```

The link carries only the planned inputs — no address, and no frozen
verdict or LI: prices move, so the check is recomputed live when the
link is opened, and the checklist is one click from there. Each
parameter is validated on its own; an invalid pair, amount, mode or
reuse falls back to that field's default instead of analyzing an
invented swap. The page's "Copy link to this check" button produces
exactly this URL for the swap currently checked.

There is no verified official NEAR Intents/1Click prefill deep link
that opens a swap prefilled without a wallet/funds flow (checked
against the official 1Click quickstart and React-widget docs; see
`docs/builders.md` for the URLs and finding). Pairprint does not
invent one: the handoff is this deep link plus the manual checklist,
placed by the user in whatever NEAR Intents surface they already
use, re-quoting each chunk first.

### Checklist JSON schema, SDK examples, embed widget

`checklist.plan` / `checklistHardest.plan` carry the documented
machine-readable schema `pairprint.checklist/1`: ordered chunks with
target payout, mode, wait, relative `scheduledOffsetMinutes` (t0 =
whenever the user starts, never a frozen timestamp), and a per-chunk
`requote` instruction (`POST /api/check` body template).
`dryOnly: true`, `executes: false`, always. Full schema table, real
generated Balanced/Hardest examples, ready-to-paste JS/Python
examples, a dry agent example (check → adopt fix when LI is high →
print plan → execute nothing), and the script embed widget are in
[`docs/builders.md`](docs/builders.md) and `examples/`. The embed is
a script (`/embed.js`), not an iframe — this page sends
`frame-ancestors 'none'` / `X-Frame-Options: DENY` by design; the
script calls the CORS-open check API from the host page and renders
the verdict there.

## Method

```
Linkability Index = 0.35·A + 0.25·B + 0.20·C·mode factor + 0.20·D
```

- **A, amount uniqueness (0.35).** Distance of the payout to the nearest
  standard denomination ($10, $25, $50, $100, …) plus the length of its
  decimal tail. $44.781392 matches one deposit; $50.00 matches many.
- **B, time window (0.25).** Similar swaps are modelled as arriving at a
  prior rate (about 1 per 10 minutes for a major pair, scaled down for
  rarer routes). The window is estimated settlement plus your chosen
  delay, plus assumed spacing between split chunks (5–30 minutes per extra
  chunk, capped). Shown to the user as "about 1 of N candidate payouts".
  A sensitivity slider lets anyone stress the prior, and the score is
  always displayed with a range from halving and doubling that prior —
  the prior is an assumption, so the score is a range, not a point.
- **C, route rarity (0.20).** Prior tiers: both assets major 20, one major
  55, both minor 85. The mode factor multiplies only this component:
  public 1.0, basic 0.5, advanced 0.25.
- **D, address reuse (0.20).** Honest user input: fresh 10, used publicly
  before 60, publicly known as yours 95.

For a split plan the score is the weakest chunk — an observer only needs
one chunk to start unravelling — plus a pattern penalty when chunks are
equal-sized and evenly spaced. Jittering sizes (±3%) and spacing removes
the penalty; for denomination chunks the amount stays exact and only the
spacing is jittered. Two further Pairprint assumptions are labelled as
such in the UI: smaller chunks are modelled as blending into a busier
crowd (arrival rate scaled by 1 + 0.35 per extra chunk), and chunks are
spaced 5–30 minutes apart on top of the chosen delay.

**Denominations, honestly.** A denomination plan is standard-denomination
chunks plus one remainder chunk — for example $10 + $10 + $24.94 for a
$44.94 payout — so the total payout equals the baseline payout instead of
quietly shrinking the swap to $40 and calling it free. The remainder chunk
is scored like any other and is usually the weakest link. Every plan
states its total payout, its delta against the baseline in dollars, and
its extra fees separately; "no extra cost" is only shown when neither the
fees nor the payout total move by more than a cent. Rounding a single
chunk does resize the swap, and the panel warns whenever that resize
exceeds 2%. When denominations cannot fit a split at all (8 chunks of a
$45 payout), the plan says so instead of rounding anyway. Chunks under $5
are marked as below the minimum we treat as reasonably quotable, and are
not recommended when a quotable plan exists.

Recommendations search a small grid locally (split ∈ {1, 2, 3, 4, 6, 8} ×
denomination on/off × delay ∈ {0, 15 min, 1 h, 4 h, 12 h} × the modes
that actually have a live cost model; public is recommended only when it
is the only mode available) and return three Pareto presets — Fastest
(locked to the honest baseline: one chunk, no delay, no denomination,
baseline mode), Balanced (biggest score drop per dollar and hour), and
Hardest to pair — each with its LI range, extra fees, payout delta and
total time stated. No plan is called "best" without its price.

### Limits, stated plainly

- **The mode factor is a Pairprint modelling assumption, not a NEAR claim.**
  NEAR's public documentation does not define the difference between basic
  and advanced confidentiality (checked 23 Dec 2026). We model it as
  reducing route signal only, and label it as our assumption everywhere it
  appears. The split crowd/spacing factors are likewise ours.
- The arrival rate and route-rarity tiers are priors, not live pair volume;
  the quote API does not expose volume. Comparing plans for the same pair is
  far more trustworthy than comparing scores across pairs. The LI range
  covers arrival-rate uncertainty only, not every modelling choice.
- The observer is passive and sees only public chains. An observer with
  solver or relayer data, or one correlating many swaps at once, is
  stronger than this model.
- The index is not a probability. 80 does not mean an 80% chance of being
  identified.
- Deposit and payout stay public in every mode. This tool measures and
  reduces pairing risk; it does not erase the trail.

## Validation

Does the index actually rank pairing risk? Measured, with the
unflattering parts kept: a 10,000-swap observer-matching Monte Carlo
(seed fixed, LI computed by the live `score_plan`) gives AUC 0.896 and
monotone success across LI bands, but even the lowest band is paired
88.5% of the time under that sparse-crowd observer — LI ranks, it does
not promise. Plan rankings hold Spearman ≥ 0.945 under λ 0.1×–10× and
±50% weight perturbations, and a public-transfer calibration snapshot
(Base/BSC stablecoins, no API key) bounds the crowd assumptions.
Full numbers, observer definition, live latency/headers, and honest
bounds: [docs/validation.md](docs/validation.md), scripts in
`validation/`.

## Tests

```sh
python3 -m unittest discover tests -v
```

Covers monotonicity (more delay lowers the score, round denominations lower
it, split with jitter lowers it, address reuse raises it, mode lowers it
only a little), score bounds and weights, LI interval bracketing,
denomination honesty (standard chunks plus remainder sum to the baseline,
preset payout deltas, resize and below-minimum warnings), public-only
degradation, the locked Fastest baseline, Pareto ordering, the cost model,
plan export contents, the dry lock (payload, source scan, AST), a scan
proving no credential material exists anywhere in the app, and live-handler
tests with a mocked upstream: broken inputs of every shape return 400 JSON
without touching a quote, clamping is reported, cache/rate-limit checks run
before the `amountUsd` pricing probe, upstream failures are not cached,
the cache is bounded, and security headers are present. The check API has
its own suite (`tests/test_check_api.py`): verdict copy for all four bands
with the forbidden-word audit, the Why driver, exactly-two-quotes pricing
per mode, cache and failure handling, all four quota layers (shared burst,
per-IP hour, global env cap including `0`, total per minute), labelled
public degradation and auth fallback, the `fix: null` case, CORS only on
`/api/check`, `405` on GET, the inline checklist matching
`build_plan_export`, and the additive verdict in analyze/score.

## Files

```
server.py            backend, verdict, scoring, recommendations, export,
                     builder check API (stdlib only)
static/index.html    one page; check bar, verdict and fix first, then the
                     exploration lab, quotes, plans, builders, method
static/style.css     archive-paper palette, stamp verdict, responsive
static/app.js        verdict/fix rendering, observer threads (SVG), sliders,
                     deep link, checklist export
static/embed.js      script embed widget (calls /api/check from host page)
docs/builders.md     checklist schema, deep-link finding, SDK, embed
docs/validation.md   observer-matching AUC, sensitivity, calibration
validation/          validate_li.py, calibrate.py, benchmark.py
examples/            check.mjs, check.py, agent-dry.py, embed.html,
                     generated Balanced/Hardest checklist JSON
tests/               unittest suite (core, check API, hardening, builder SDK)
.env.example         variable names only, no values
.gitignore           keeps env files and caches out of git
LICENSE              MIT
```

## License

MIT. See `LICENSE`.
