#!/usr/bin/env node
// Pairprint builder example (Node 18+, no dependencies).
// Calls POST /api/check (dry quotes only), prints the verdict with
// its interval and limits, the priced fix, and the manual checklist
// steps. It executes nothing and never sees an address or a wallet.
//
//   node examples/check.mjs
//   PAIRPRINT_BASE=https://pairprint.go.altare.global node examples/check.mjs
// Default base is a local instance so copy-pasting this does not
// spend the reference deployment's quota. Identical checks are
// cached 60 s server-side; respect 429 retryAfterSeconds.
const BASE = (process.env.PAIRPRINT_BASE || 'http://127.0.0.1:8765')
  .replace(/\/$/, '');

export async function pairprintCheck(body) {
  const res = await fetch(`${BASE}/api/check`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 429) {
    throw new Error(`rate limited; retry in ${data.retryAfterSeconds}s`);
  }
  if (!res.ok || !data.ok) {
    throw new Error(data.error || `check failed (HTTP ${res.status})`);
  }
  return data;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const result = await pairprintCheck({
    pair: 'bnb-wnear', amountToken: '0.1',
    mode: 'basic', addressReuse: 'fresh',
  });
  const v = result.verdict;
  // Show these together: headline alone reads as a guarantee.
  console.log(v.headline);
  console.log(v.action);
  console.log(v.why);
  console.log(v.intervalText);
  console.log(v.assumptionText);
  console.log(v.publicEndsText);
  console.log(`pricedMode=${result.check.pricedMode} ` +
    `checkedAt=${result.check.checkedAt}`);
  if (result.fix === null) {
    console.log('Fix could not be priced live; verdict above is priced.');
  } else {
    console.log(`Fix (Balanced): LI ${result.fix.linkabilityIndex}, ` +
      `${result.fix.split} chunk(s), mode ${result.fix.mode}, ` +
      `extra fees $${result.fix.extraCostUsd}`);
    for (const step of result.checklist.plan.steps) {
      console.log(`  step ${step.step}: t0+${step.scheduledOffsetMinutes}min ` +
        `swap ~$${step.chunkPayoutUsd} payout in ${step.mode} mode ` +
        `(re-quote first: ${step.requote.endpoint})`);
    }
  }
  console.log('Dry only: nothing was executed.');
}
