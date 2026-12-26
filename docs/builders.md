# Pairprint for builders

Pairprint is a pre-swap linkability check: it shows how easily an observer could pair your public deposit and payout, then prices a denomination, split, or delay fix from live dry quotes.

Dry quotes only, end to end. Nothing in this document connects a
wallet, holds funds, or executes a swap. The checklist is a manual
plan; a human acts later, after re-quoting each chunk.

Live reference deployment: `https://pairprint.go.altare.global`
(quota-limited on purpose; self-host for production scale, see the
README "Rate limits and self-hosting").

## 1. Check API

`POST /api/check` — full contract (request fields, response shape,
degradation, errors, quota layers) is in the README section
"Check API for builders". Summary:

```sh
curl -s https://pairprint.go.altare.global/api/check \
  -H 'Content-Type: application/json' \
  -d '{"pair":"bnb-wnear","amountToken":"0.1","mode":"basic","addressReuse":"fresh"}'
```

Response keys: `ok`, `check` (including `pricedMode`, the mode
actually priced live, and `checkedAt`), `verdict` (headline, action,
why, `linkabilityIndex`, `liInterval`, `intervalText`,
`assumptionText`, `publicEndsText`), `quote`, `fix` (Balanced
preset), `hardest`, `checklist` (Balanced, Markdown + JSON plan),
`checklistHardest` (same shape for the Hardest preset),
`assumptions`, `warnings`. `fix`/`hardest`/both checklists are
`null` when the fix could not be priced live; the verdict is still
priced. Errors: `400` validation (before any upstream call), `405`
on GET, `429` with `retryAfterSeconds` (burst 1 uncached pricing op
/ 5 s / IP shared with the website, 120 uncached/hour/IP, 300
uncached/hour global by default, 240 total/minute/IP; identical
checks cached 60 s), `502` when nothing could be priced. CORS is
open on this endpoint only. There is no auth and no address field.

Ready-to-paste examples (no dependencies):

- JavaScript (Node 18+): [`examples/check.mjs`](../examples/check.mjs)
- Python 3.10+ stdlib: [`examples/check.py`](../examples/check.py)
- Dry agent that checks before a swap, adopts the fix when LI is
  high, prints the plan, and never executes:
  [`examples/agent-dry.py`](../examples/agent-dry.py)

All three default to a local instance (`http://127.0.0.1:8765`) so
copy-pasting spends no reference-deployment quota; set
`PAIRPRINT_BASE` to point them elsewhere.

Show `headline`, `action`, `why`, the interval and the assumptions
together. Stripping the interval or the both-ends-public line
misrepresents the result.

## 2. Machine-readable checklist JSON (`pairprint.checklist/1`)

`checklist.plan` and `checklistHardest.plan` in the check response
(and `plan` from `POST /api/export`) carry schema
`pairprint.checklist/1`. Real generated examples:
[`examples/checklist-balanced.json`](../examples/checklist-balanced.json)
and [`examples/checklist-hardest.json`](../examples/checklist-hardest.json)
(from a fixed illustrative snapshot, labelled in each file; live
plans come from the API). Note the Balanced example is a single
chunk with a 60-minute wait — delay is free, so that is often the
honest Balanced answer; the Hardest example shows the multi-chunk
schedule.

Top-level fields:

| Field | Meaning |
|---|---|
| `schema` | `"pairprint.checklist/1"` |
| `dryOnly` / `executes` | `true` / `false`, always. The plan executes nothing |
| `requoteBeforeEachStep` | `true`, always |
| `pair` / `pairId` | Human label / curated pair id (`pairId` may be `null` from a bare `/api/export` call without one) |
| `originSymbol` / `destinationSymbol` | Symbols, may be `null` via export |
| `mode` | `public` \| `basic` \| `advanced` for every step |
| `split`, `delayMinutes`, `spacingMinutes` | Chunk count, wait before chunk 1, spacing between chunks |
| `denomination`, `denominationPlan`, `jitter` | Standard-size plan (standard chunks + remainder) and jitter flag |
| `addressReuse` | `fresh` \| `reused` \| `known` as scored |
| `linkabilityIndex`, `liInterval`, `band` | Plan LI with its arrival-rate range |
| `baselinePayoutUsd`, `totalPayoutUsd`, `payoutDeltaUsd`, `extraCostUsd` | Payout honesty: total vs swapping all at once, delta, extra fees (`extraCostUsd` may be `null` via export) |
| `steps[]` | Ordered manual steps, below |
| `warnings[]` | Includes dry-only, re-quote, both-ends-public, fresh-address warnings |

Each step:

| Field | Meaning |
|---|---|
| `step` | 1-based order |
| `chunkPayoutUsd` / `targetPayoutUsd` | Target payout for this chunk in USD (same value; `targetPayoutUsd` is the schema name) |
| `kind` | `smaller swap`, or standard-size / remainder wording |
| `mode` | Mode to place this chunk in |
| `waitBeforeMinutes` | Wait before this chunk (delay for step 1, spacing after) |
| `scheduledOffsetMinutes` | Relative schedule: minutes after the user starts (t0). Deliberately not an absolute timestamp — prices and start time move |
| `jitter` | Vary size ±3% and timing (timing only for denomination chunks; keep those amounts exact) |
| `manualAction` | Plain instruction; states Pairprint executes nothing |
| `requote.instruction` | Re-quote this chunk right before acting |
| `requote.endpoint` | `"POST /api/check"` |
| `requote.body` | `{pair, amountUsd, mode, addressReuse}` template for that re-check; `amountUsd` is the chunk target payout as an approximation of input size — the live quote at action time decides |

Consumers should validate `schema`, refuse `executes != false`,
check `steps` length equals `split`, chunk payouts sum to
`totalPayoutUsd` (within rounding), and offsets are non-decreasing.
`tests/test_builder_sdk.py` contains a reference validator.

## 3. Deep links

### Pairprint's own prefilled check (zero quota)

```
https://pairprint.go.altare.global/?pair=bnb-wnear&amount=0.1&mode=basic&reuse=fresh
```

`pair` (curated id), `amount` (origin tokens, > 0, ≤ 1e9), `mode`
(`public|basic|advanced`), `reuse` (`fresh|reused|known`). Each
parameter is validated on its own; an invalid field falls back to
its default instead of analyzing an invented swap. The link carries
only planned inputs — no address, no frozen verdict; the check is
recomputed live when opened. The page's "Copy link to this check"
button produces exactly this URL.

### NEAR Intents / 1Click prefill: none documented

Checked live on 2026-12-27 against the official docs:

- 1Click quickstart,
  https://docs.near-intents.org/integration/distribution-channels/1click-api/quickstart/making-a-request
  — the documented flow is API-only: query tokens, `POST /v0/quote`
  (with `dry: true` for a quote without executing), then send tokens
  to the returned deposit address. No hosted swap page and no URL
  prefill parameters are documented.
- React widget,
  https://docs.near-intents.org/integration/devkit/react-widget
  — integration is a React component configured in code (Widget
  Studio export) with a wallet connected by the host app. No
  query-parameter prefill deep link is documented there either.

So there is **no verified official deep-link/prefill URL** that
opens a NEAR Intents swap prefilled without a wallet/funds flow,
and Pairprint does not invent one. The honest handoff is the
Pairprint deep link above plus the manual checklist: the user
places each chunk themselves in whatever NEAR Intents surface they
already use, re-quoting first. If NEAR documents a prefill scheme
later, it can be added behind the same checklist step.

## 4. Embed widget (script, not iframe)

The Pairprint page sends `frame-ancestors 'none'` and
`X-Frame-Options: DENY`, so iframing it is refused by design. The
embed is a script that calls the CORS-open `/api/check` from the
host page and renders the verdict in the host DOM (textContent
only, no `innerHTML` of API data):

```html
<script src="https://pairprint.go.altare.global/embed.js"
  data-pairprint data-pair="bnb-wnear" data-amount="0.1"
  data-mode="basic" data-reuse="fresh"></script>
```

Optional `data-api="https://your-deployment"` (defaults to the
script's origin) and `data-amount-usd` instead of `data-amount`.
Manual mount: `PairprintEmbed.mount(element, {api, pair,
amountToken, mode, addressReuse})`. Demo page:
[`examples/embed.html`](../examples/embed.html). The widget shows
headline, action, why, interval and the both-ends-public line
together, handles `429` and `fix: null`, and links to the prefilled
Pairprint check for the full checklist. It never receives an
address and executes nothing. Host pages must allow the script and
the API origin in their own CSP (`script-src` + `connect-src`).
