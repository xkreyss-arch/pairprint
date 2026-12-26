"use strict";
/* Pairprint frontend. All scoring happens server-side in one place;
   sliders call /api/score with the live quote snapshot, no new quotes.
   Every string that arrives from the server is escaped before it is
   inserted as HTML, including upstream error text. */

const $ = (id) => document.getElementById(id);
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const state = {
  pairs: [],
  snapshot: null,      // live quote snapshot from /api/analyze
  costModels: null,
  recommendations: null,
  pairLabel: null,
  originSymbol: "BNB",
  destinationSymbol: "wNEAR",
  verdict: null,       // verdict for the swap exactly as entered
  fixPreset: null,     // Balanced preset shown in the fix card
  checkedInputs: null, // pair/amount/mode/reuse the verdict belongs to
  verdictLambda: 1,    // prior scale the verdict was computed with
  stale: false,
};

const MODE_LABEL = { public: "Public", basic: "Basic", advanced: "Advanced" };
const MODE_FACTOR = { public: "1.0", basic: "0.5", advanced: "0.25" };

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}
function fmtUsd(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  return "$" + Number(v).toLocaleString("en-US",
    { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtSignedUsd(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  const n = Number(v);
  return (n < 0 ? "−$" : "+$") + Math.abs(n).toLocaleString("en-US",
    { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtToken(v) {
  if (v === null || v === undefined) return "—";
  const n = Number(v);
  if (Number.isNaN(n)) return String(v);
  return n.toLocaleString("en-US", { maximumFractionDigits: 6 });
}
function fmtDelay(min) {
  if (!min) return "none";
  if (min < 60) return min + " min";
  const h = min / 60;
  return (Number.isInteger(h) ? h : h.toFixed(1)) + " h";
}
function currentParams() {
  return {
    split: Number($("split").value),
    delayMinutes: Number($("delay").value),
    denomination: $("denomination").checked,
    jitter: $("jitter").checked,
    addressReuse: $("reuse").value,
    mode: document.querySelector('input[name="mode"]:checked').value,
    lambdaScale: Number($("lambda").value),
  };
}
function syncOutputs() {
  const p = currentParams();
  $("split-out").textContent =
    p.split === 1 ? "1 swap" : p.split + " smaller swaps";
  $("delay-out").textContent = fmtDelay(p.delayMinutes);
  $("lambda-out").textContent =
    p.lambdaScale === 1 ? "as we assume" : p.lambdaScale + "× as we assume";
}
function setConfidentialAvailable(available) {
  $("confidential-banner").hidden = available;
  document.querySelectorAll('input[name="mode"]').forEach((el) => {
    if (el.value !== "public") el.disabled = !available;
  });
  if (!available) {
    document.querySelector('input[name="mode"][value="public"]').checked = true;
  }
}

/* ------------------------------------------------ observer threads
   Both columns are always populated: a board of deposits on the left,
   candidate payouts on the right. The red thread is your pairing; its
   certainty fades and the dashed candidate threads strengthen as the
   score falls. Candidate amounts are illustrative neighbours of your
   chunk size, not observed payouts. */
function drawThreads(score) {
  const svg = $("threads");
  const H = 400, leftX = 78, rightX = 322, rows = 7;
  const li = score ? score.linkabilityIndex : 70;
  const candidates = score ? score.candidatePayouts : 1;
  const activeCandidates = Math.max(1, Math.min(rows, Math.round(candidates) + 1));
  const yours = 3;
  const ys = Array.from({ length: rows }, (_, i) => 52 + i * ((H - 96) / (rows - 1)));
  const certainty = Math.max(0.08, Math.min(1, (li - 15) / 70));
  const chunkUsd = score ? Math.max(...(score.chunkPayoutsUsd || [score.chunkPayoutUsd])) : 44.94;
  // The thread shows the largest chunk, not the whole payout. Name it
  // for what it is: the remainder chunk of a denomination plan, one
  // chunk of a split, or the full payout when there is a single chunk.
  const chunkCount = score && score.chunkPayoutsUsd ? score.chunkPayoutsUsd.length : 1;
  const remainderUsd = score && score.denominationPlan
    ? score.denominationPlan.remainderUsd : null;
  const yoursPrefix = chunkCount > 1 && remainderUsd !== null
      && Math.abs(chunkUsd - remainderUsd) < 0.005
    ? "remainder "
    : chunkCount > 1 ? "your chunk " : "yours ";
  const neighbourFactors = [0.92, 1.07, 0.98, 1, 1.12, 0.88, 1.04];
  const parts = [];
  parts.push(`<text x="${leftX}" y="28" fill="#A9B8B4" font-size="17" text-anchor="middle">deposits</text>`);
  parts.push(`<text x="${rightX + 58}" y="28" fill="#A9B8B4" font-size="17" text-anchor="middle">payouts</text>`);
  // Other people's deposits thread to candidate payouts (permuted rows).
  const permutation = [2, 5, 0, 3, 6, 1, 4];
  ys.forEach((y, i) => {
    if (i === yours) return;
    const targetY = ys[permutation[i]];
    const midX = (leftX + rightX) / 2;
    parts.push(`<path d="M ${leftX} ${y} C ${midX} ${y}, ${midX} ${targetY}, ${rightX} ${targetY}"
      fill="none" stroke="#5E737C" stroke-width="1.3" opacity="0.45"/>`);
  });
  // Your deposit could plausibly pair with each active candidate.
  ys.forEach((y, i) => {
    if (i === yours) return;
    const distance = Math.abs(i - yours);
    const active = distance < activeCandidates;
    const midX = (leftX + rightX) / 2;
    parts.push(`<path d="M ${leftX} ${ys[yours]} C ${midX} ${ys[yours]}, ${midX} ${y}, ${rightX} ${y}"
      fill="none" stroke="#E4C15A" stroke-width="1.8" stroke-dasharray="6 4"
      opacity="${active ? 0.3 + (1 - certainty) * 0.65 : 0.14}"/>`);
  });
  // Your true pairing.
  const midX = (leftX + rightX) / 2;
  parts.push(`<path d="M ${leftX} ${ys[yours]} C ${midX} ${ys[yours]}, ${midX} ${ys[yours]}, ${rightX} ${ys[yours]}"
    fill="none" stroke="#D95F45" stroke-width="${1.5 + certainty * 4.5}"
    opacity="${0.3 + certainty * 0.7}"/>`);
  ys.forEach((y, i) => {
    const isYours = i === yours;
    parts.push(`<circle cx="${leftX}" cy="${y}" r="${isYours ? 8 : 5.5}"
      fill="${isYours ? "#E9ECE8" : "#5E737C"}"/>`);
    parts.push(`<circle cx="${rightX}" cy="${y}" r="${isYours ? 8 : 6}"
      fill="${isYours ? "#D95F45" : "#E4C15A"}"
      opacity="${isYours || Math.abs(i - yours) < activeCandidates ? 1 : 0.45}"/>`);
    const amount = chunkUsd * neighbourFactors[i];
    const label = isYours
      ? yoursPrefix + fmtUsd(chunkUsd)
      : "candidate " + fmtUsd(amount);
    parts.push(`<text x="${rightX + 16}" y="${y + 6}" fill="${isYours ? "#F0C9BE" : "#A9B8B4"}"
      font-size="16.5" font-family="IBM Plex Mono, ui-monospace, monospace">${esc(label)}</text>`);
  });
  parts.push(`<text x="${leftX - 62}" y="${ys[yours] + 32}" fill="#E9ECE8" font-size="16.5"
    text-anchor="start" font-family="IBM Plex Mono, ui-monospace, monospace">your deposit</text>`);
  svg.innerHTML = parts.join("");
}

/* ------------------------------------------------ rendering */
const COMPONENT_META = [
  ["amountUniqueness", "Amount uniqueness", "× 0.35"],
  ["timeWindow", "Time window", "× 0.25"],
  ["routeRarity", "Route rarity × mode factor*", "× 0.20"],
  ["addressReuse", "Address reuse", "× 0.20"],
];
function renderScore(score) {
  const range = score.liInterval
    ? ` (range ${score.liInterval.low}–${score.liInterval.high})` : "";
  $("exploring-score").textContent =
    `Exploring these settings: LI ${score.linkabilityIndex}${range}`;
  $("candidate-label").textContent = score.candidateLabel + ".";
  if (score.liInterval) {
    $("li-interval").textContent =
      `LI ${score.linkabilityIndex}, range ${score.liInterval.low}–${score.liInterval.high} ` +
      "if similar swaps arrive half or twice as often as we assume. " +
      "That arrival rate is an assumption, so the score is a range, " +
      "not a point.";
  }
  const notes = [];
  if (score.components.amountUniqueness > 60)
    notes.push("Your payout stands out because its amount is unique.");
  if (score.components.timeWindow > 60)
    notes.push("It also lands in a quiet time window, so few other payouts compete with it.");
  if (score.patternPenalty > 0)
    notes.push("Equal-sized swaps at regular intervals add a pattern penalty — the pattern itself is a fingerprint. Turn on varying the sizes and timing.");
  if (score.linkabilityIndex <= 25)
    notes.push("In this model fewer pairings stand out, but both ends stay public and a stronger observer may still pair them.");
  $("observer-note").textContent = notes.join(" ");
  const warnings = [...(score.warnings || []), ...(score.clamped || [])];
  $("score-warnings").innerHTML = warnings.length
    ? warnings.map((w) => `<p class="score-warning">${esc(w)}</p>`).join("")
    : "";
  $("components").innerHTML = COMPONENT_META.map(([key, label, weight]) => {
    const v = score.components[key];
    const cls = v > 60 ? "hot" : v < 30 ? "cool" : "";
    return `<div class="component"><div class="row">
      <span>${esc(label)} <span class="hint light">${esc(weight)}</span></span>
      <span class="value">${esc(v)}</span></div>
      <div class="bar"><div class="${cls}" data-width="${Math.min(100, v)}"></div></div></div>`;
  }).join("") + `<p class="hint light components-note">
    * Mode factor is a Pairprint modelling assumption (public 1.0, basic 0.5,
    advanced 0.25), as are the split crowd/spacing factors. NEAR's public
    docs do not define basic vs advanced.</p>`;
  // CSP style-src 'self' rejects inline style attributes in markup, so
  // bar widths are set through CSSOM, which the policy allows.
  document.querySelectorAll("#components .bar > div").forEach((el) => {
    el.style.width = el.dataset.width + "%";
  });
  drawThreads(score);
}

function renderQuotes(quotes) {
  $("quote-cards").innerHTML = ["public", "basic", "advanced"].map((mode) => {
    const q = quotes[mode];
    if (!q || !q.ok) {
      return `<article class="quote-card ${mode}"><h3>${esc(MODE_LABEL[mode])}</h3>
        <p class="error">${esc(q ? q.error : "No quote.")}</p>
        <p class="factor">Route-signal factor in our model: ${esc(MODE_FACTOR[mode])} (assumption, not a NEAR claim).</p></article>`;
    }
    return `<article class="quote-card ${mode}"><h3>${esc(MODE_LABEL[mode])}</h3>
      <p class="usd">${esc(fmtUsd(q.amountOutUsd))}</p>
      <dl>
        <dt>You send</dt><dd>${esc(fmtUsd(q.amountInUsd))}</dd>
        <dt>You receive</dt><dd>${esc(fmtToken(q.amountOutFormatted))} ${esc(state.destinationSymbol)}</dd>
        <dt>Minimum out</dt><dd>${esc(fmtToken(q.minAmountOutFormatted))} ${esc(state.destinationSymbol)}</dd>
        <dt>Est. settlement</dt><dd>${esc(q.timeEstimateSeconds ?? "—")} s</dd>
      </dl>
      <p class="factor">Route-signal factor in our model: ${esc(MODE_FACTOR[mode])} (assumption, not a NEAR claim).</p>
      </article>`;
  }).join("");
}

function presetCostText(p) {
  const delta = p.payoutDeltaUsd ?? 0;
  const deltaText = Math.abs(delta) <= 0.01
    ? `total payout ${fmtUsd(p.totalPayoutUsd)}, the same as swapping ` +
      "all at once"
    : `total payout ${fmtUsd(p.totalPayoutUsd)} vs ` +
      `${fmtUsd(p.baselinePayoutUsd)} swapping all at once ` +
      `(difference ${fmtSignedUsd(delta)})`;
  if (p.extraCostUsd === null || p.extraCostUsd === undefined) {
    return `fees not priced; ${deltaText}`;
  }
  // "No extra cost" is only honest when neither the fees nor the payout
  // total move. A resized payout is stated as a delta, never hidden.
  if (p.extraCostUsd <= 0.01 && Math.abs(delta) <= 0.01) {
    return `no extra cost; ${deltaText}`;
  }
  return `extra fees ${fmtSignedUsd(p.extraCostUsd)} (${p.extraCostPct}%); ${deltaText}`;
}

function presetStepsText(p) {
  const steps = [];
  if (p.split === 1) {
    steps.push(`One swap of about ${fmtUsd(p.chunkPayoutUsd)}`);
  } else if (p.denomination && p.denominationPlan) {
    steps.push(
      `Split into smaller swaps: ${p.denominationPlan.standardCount} ` +
      `of ${fmtUsd(p.denominationPlan.standardUsd)} plus a last one of ` +
      `${fmtUsd(p.denominationPlan.remainderUsd)} (total stays the same)`);
  } else {
    steps.push(
      `Split it into ${p.split} smaller swaps of about ` +
      `${fmtUsd(p.chunkPayoutUsd)} each, sizes varied a little`);
  }
  if (p.delayMinutes) {
    steps.push(`wait ${fmtDelay(p.delayMinutes)} first`);
  } else {
    steps.push("no extra wait");
  }
  if (p.split > 1 && p.spacingMinutes) {
    steps.push(`about ${fmtDelay(p.spacingMinutes)} between swaps`);
  }
  steps.push(MODE_LABEL[p.mode].toLowerCase() + " mode");
  return steps.join(", ");
}
function presetTimeText(p) {
  const total = p.totalMinutes < 90
    ? `about ${Math.round(p.totalMinutes)} min`
    : `about ${(p.totalMinutes / 60).toFixed(1)} h`;
  // The wait alone is not the whole plan: say what the total includes
  // so "wait 15 min" and the total never look contradictory.
  return p.split > 1 || p.delayMinutes
    ? `${total} in total (wait, spacing and settlement included)`
    : `${total} in total (settlement included)`;
}

function renderPresets(recs) {
  if (!recs || !recs.presets) return;
  state.recommendations = recs;
  $("preset-rows").innerHTML = recs.presets.map((p, i) => {
    const stepsText = presetStepsText(p);
    const time = presetTimeText(p);
    const interval = p.liInterval
      ? `range ${p.liInterval.low}–${p.liInterval.high}` : "";
    const warnings = (p.warnings || [])
      .map((w) => `<div class="note warning-note">${esc(w)}</div>`).join("");
    return `<article class="preset">
      <div><h3>${esc(p.name)}</h3><div class="li">LI ${esc(p.linkabilityIndex)}</div>
      <div class="note">${esc(interval)}</div>
      <div class="note">${esc(p.band)}${p.liDrop > 0 ? ` · ${esc(p.liDrop)} points lower` : ""}</div></div>
      <div class="detail">${esc(stepsText)}.<br>
        <span class="mono">${esc(presetCostText(p))}</span> · ${esc(time)}. ${esc(p.candidateLabel)}.
        <div class="note">${esc(p.note)}</div>${warnings}</div>
      <div class="preset-actions">
        <button type="button" data-preset="${i}">Try these settings</button>
        <button type="button" data-export="${i}">Download plan checklist</button>
      </div>
    </article>`;
  }).join("");
  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = recs.presets[Number(btn.dataset.preset)];
      $("split").value = p.split;
      $("delay").value = p.delayMinutes;
      $("denomination").checked = p.denomination;
      $("jitter").checked = true;
      const radio = document.querySelector(`input[name="mode"][value="${p.mode}"]`);
      if (radio && !radio.disabled) radio.checked = true;
      syncOutputs();
      requestScore(false);  // exploring only; the verdict does not move
      document.querySelector(".observer").scrollIntoView(
        { behavior: reducedMotion ? "auto" : "smooth", block: "nearest" });
    });
  });
  document.querySelectorAll("[data-export]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = recs.presets[Number(btn.dataset.export)];
      downloadPlan({
        split: p.split, delayMinutes: p.delayMinutes,
        denomination: p.denomination, jitter: true, mode: p.mode,
        addressReuse: currentParams().addressReuse,
        // Presets/fix are scored at the standard assumption, so
        // their checklist is too: same LI on screen and in the file,
        // whatever the exploring slider says.
        lambdaScale: 1,
        extraCostUsd: p.extraCostUsd,
      });
    });
  });
}

/* ------------------------------------------------ plan export */
async function downloadPlan(plan, statusId = "export-status") {
  if (!state.snapshot) return;
  const status = $(statusId);
  try {
    const res = await fetch("/api/export", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        snapshot: state.snapshot, plan,
        pairLabel: state.pairLabel,
        originSymbol: state.originSymbol,
        destinationSymbol: state.destinationSymbol,
      }),
    });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || "Export failed.");
    const blob = new Blob([data.markdown], { type: "text/markdown" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = data.filename || "pairprint-plan.md";
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    status.className = "status";
    status.textContent =
      "Checklist downloaded. It executes nothing: dry quotes only, " +
      "re-quote each smaller swap before acting manually.";
  } catch (e) {
    status.className = "status error";
    status.textContent = e.message;
  }
}

/* ------------------------------------------------ verdict + fix
   The verdict is for the swap exactly as entered and is computed
   server-side; this code only renders it. Exploring sliders never
   move it. Changing mode or address status in the check bar
   recomputes it from the live snapshot via /api/score. */
function setStale(stale, message) {
  state.stale = stale;
  const banner = $("verdict-stale");
  banner.hidden = !stale;
  if (stale) banner.textContent = message ||
    "Amount changed — check again for a live verdict.";
  $("export-fix").disabled = stale || !state.fixPreset;
  $("copy-check-link").disabled = stale || !state.verdict;
  document.querySelector(".verdict").classList.toggle("is-stale", stale);
  document.querySelector(".fix").classList.toggle("is-stale", stale);
  $("fix-stale").hidden = !stale;
  if (stale) {
    // A stale fix must not keep yesterday's download/copy status.
    $("fix-export-status").textContent = "";
    $("copy-link-status").textContent = "";
    $("copy-link-text").hidden = true;
  }
}

function renderVerdict(verdict, recs) {
  state.verdict = verdict;
  const stamp = $("stamp");
  stamp.textContent = `${verdict.band} · LI ${verdict.linkabilityIndex}`;
  stamp.className = "stamp " + (verdict.linkabilityIndex > 50 ? "danger"
    : verdict.linkabilityIndex > 25 ? "moderate" : "low");
  $("verdict-loading").textContent = "";
  $("verdict-error").hidden = true;
  $("verdict-headline").textContent = verdict.headline;
  $("verdict-action").textContent = verdict.action;
  $("verdict-why").textContent = verdict.why;
  $("verdict-interval").textContent = verdict.intervalText;
  $("verdict-assumptions").textContent =
    verdict.assumptionText + " " + verdict.publicEndsText;
  const warnings = [...(verdict.warnings || []), ...(verdict.clamped || [])];
  $("verdict-warnings").innerHTML = warnings.length
    ? warnings.map((w) => `<p class="score-warning verdict-warning">${esc(w)}</p>`).join("")
    : "";
  renderFix(verdict, recs);
  setStale(false);
}

function renderFix(verdict, recs) {
  const balanced = recs && recs.presets
    ? recs.presets.find((p) => p.name === "Balanced") : null;
  state.fixPreset = balanced || null;
  $("fix-title").textContent = verdict.band === "Hard to pair"
    ? "Make it harder, priced live" : "The fix, priced live";
  if (!balanced) {
    $("fix-summary").innerHTML =
      "<p>The fix plan could not be priced live right now; the verdict " +
      "above is priced. Check again in a moment.</p>";
    $("export-fix").disabled = true;
    $("copy-check-link").disabled = false;
    return;
  }
  const stepsText = presetStepsText(balanced);
  const range = balanced.liInterval
    ? ` (range ${balanced.liInterval.low}–${balanced.liInterval.high})` : "";
  const plannedMode = state.checkedInputs ? state.checkedInputs.mode : null;
  let switching = "";
  if (plannedMode && balanced.mode !== plannedMode) {
    switching = balanced.mode === "public"
      ? " This plan is priced in public mode because confidential " +
        "modes could not be priced live here."
      : ` Includes switching to ${MODE_LABEL[balanced.mode].toLowerCase()} ` +
        "mode — in our model it hides more route signal, not amount " +
        "or timing.";
  }
  const warnings = (balanced.warnings || [])
    .map((w) => `<p class="note warning-note">${esc(w)}</p>`).join("");
  $("fix-summary").innerHTML =
    `<p class="fix-li">LI ${esc(verdict.linkabilityIndex)} → ` +
    `${esc(balanced.linkabilityIndex)}${esc(range)}</p>` +
    `<p>${esc(stepsText)}.${esc(switching)}</p>` +
    `<p class="mono">${esc(presetCostText(balanced))} · ` +
    `${esc(presetTimeText(balanced))}.</p>${warnings}`;
  $("export-fix").disabled = state.stale;
  $("copy-check-link").disabled = state.stale;
}

function checkInputsFromBar() {
  return {
    pair: $("pair").value,
    amount: $("amount").value,
    mode: currentParams().mode,
    reuse: $("reuse").value,
  };
}

function refreshStale() {
  if (!state.verdict || !state.checkedInputs) return;
  const now = checkInputsFromBar();
  const samePair = now.pair === state.checkedInputs.pair;
  const sameAmount = Number(now.amount) === Number(state.checkedInputs.amount)
    && now.amount !== "";
  if (samePair && sameAmount) {
    if (state.stale) setStale(false);
  } else {
    setStale(true, samePair
      ? "Amount changed — check again for a live verdict."
      : "Pair changed — check again for a live verdict.");
  }
}

function checkLinkUrl() {
  const inputs = state.checkedInputs || checkInputsFromBar();
  const params = new URLSearchParams({
    pair: inputs.pair, amount: inputs.amount,
    mode: inputs.mode, reuse: inputs.reuse,
  });
  return `${window.location.origin}${window.location.pathname}?${params}`;
}

async function copyCheckLink() {
  const url = checkLinkUrl();
  const status = $("copy-link-status");
  const fallback = $("copy-link-text");
  try {
    if (!navigator.clipboard || !navigator.clipboard.writeText) {
      throw new Error("clipboard unavailable");
    }
    await Promise.race([
      navigator.clipboard.writeText(url),
      new Promise((_, reject) =>
        setTimeout(() => reject(new Error("clipboard timeout")), 800)),
    ]);
    fallback.hidden = true;
    status.className = "status";
    status.textContent =
      "Link copied. It carries only the planned inputs; the verdict " +
      "is recomputed live when the link is opened.";
  } catch (e) {
    // Clipboard can be refused (permissions, insecure context): show
    // the URL as selectable text instead of failing silently.
    fallback.value = url;
    fallback.hidden = false;
    fallback.focus();
    fallback.select();
    status.className = "status";
    status.textContent = "Copy this link manually:";
  }
}

/* ------------------------------------------------ network */
let scoreTimer = null;
let scoreSeq = 0;
let pendingVerdictUpdate = false;
function requestScore(updateVerdict) {
  if (!state.snapshot) return;
  // A mode/address change asks for a new verdict; a slider move right
  // after it must not cancel that request and leave the old verdict
  // standing unlabelled next to the new mode.
  pendingVerdictUpdate = pendingVerdictUpdate || updateVerdict;
  clearTimeout(scoreTimer);
  scoreTimer = setTimeout(async () => {
    const wantsVerdict = pendingVerdictUpdate;
    pendingVerdictUpdate = false;
    const seq = ++scoreSeq;
    try {
      const res = await fetch("/api/score", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ snapshot: state.snapshot,
                               costModels: state.costModels,
                               ...currentParams() }),
      });
      const data = await res.json();
      if (seq !== scoreSeq) return;  // a newer request owns the screen
      if (!data.ok) throw new Error(data.error || "Score failed.");
      renderScore(data.score);
      renderPresets(data.recommendations);
      if (wantsVerdict && data.verdict) {
        state.checkedInputs = checkInputsFromBar();
        renderVerdict(data.verdict, data.recommendations);
        refreshStale();
      }
    } catch (e) {
      if (seq !== scoreSeq) return;
      if (wantsVerdict && state.verdict) {
        setStale(true, "Stale — the mode or address changed but the " +
          "verdict could not be recomputed. Check again.");
      }
      /* exploring-only failure keeps the last good score on screen */
    }
  }, 150);
}

async function analyze() {
  const btn = $("analyze"), status = $("analyze-status");
  const previousVerdict = state.verdict;
  const previousRecs = state.recommendations;
  btn.disabled = true;
  status.className = "status";
  status.textContent = "";
  $("verdict-error").hidden = true;
  // No example verdict before live quotes return: the loading line is
  // the whole verdict area until pricing finishes.
  $("verdict-loading").textContent =
    "Pricing live dry quotes in all three modes…";
  if (!previousVerdict) {
    $("stamp").textContent = "Waiting for live quotes";
    $("verdict-headline").textContent = "";
    $("verdict-action").textContent = "";
    $("verdict-why").textContent = "";
    $("verdict-interval").textContent = "";
    $("verdict-assumptions").textContent = "";
    $("export-fix").disabled = true;
    $("copy-check-link").disabled = true;
    $("quote-cards").innerHTML = ["public", "basic", "advanced"].map(
      (mode) => `<article class="quote-card ${mode}">` +
        `<h3>${esc(MODE_LABEL[mode])}</h3>` +
        `<p class="loading-note">Pricing the ${mode} dry quote…</p>` +
        "</article>").join("");
    $("preset-rows").innerHTML =
      '<p class="loading-note">Pricing three plans from the live ' +
      "quotes…</p>";
  } else {
    setStale(true, "Checking again — the verdict below is from the " +
      "previous live quotes until the new ones land.");
  }
  const progressTimer = setTimeout(() => {
    $("verdict-loading").textContent =
      "Still pricing — live quotes can take a few seconds.";
  }, 2000);
  try {
    const inputs = checkInputsFromBar();
    const res = await fetch("/api/analyze", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        pair: inputs.pair,
        amountToken: inputs.amount,
        mode: inputs.mode,
        addressReuse: inputs.reuse,
        // No exploring slider in the verdict: it is always scored at
        // the standard arrival-rate assumption stated next to it.
        lambdaScale: 1,
      }),
    });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || "Analysis failed.");
    state.snapshot = data.snapshot;
    state.costModels = data.costModels;
    state.pairLabel = data.pairLabel;
    state.originSymbol = data.originSymbol;
    state.destinationSymbol = data.destinationSymbol;
    state.verdictLambda = 1;
    state.checkedInputs = inputs;
    setConfidentialAvailable(data.confidentialAvailable);
    // checkedInputs keeps the mode the user asked for. If confidential
    // pricing failed, the verdict says which mode was actually priced
    // (pricedMode) instead of quietly relabelling the plan public.
    renderQuotes(data.quotes);
    renderPresets(data.recommendations);
    renderVerdict(data.verdict, data.recommendations);
    refreshStale();
    status.textContent = `Live quotes in. Reference payout ${fmtUsd(data.snapshot.payoutUsd)} (${MODE_LABEL[data.snapshot.referenceMode]} mode).`;
    // Mode/address changed while pricing: recompute the verdict for
    // what is now in the check bar, from the same snapshot. A radio
    // forced to public by confidential degradation is not a user
    // change and must not overwrite the priced-mode label.
    const modeChanged = data.confidentialAvailable
      && currentParams().mode !== inputs.mode;
    if (modeChanged
        || currentParams().addressReuse !== inputs.reuse) {
      requestScore(true);
    } else {
      // Score the exploring panel from the same live snapshot at the
      // current slider settings, so it shows its real LI and
      // components right away instead of staying on "waiting for
      // live quotes" until a slider is dragged.
      requestScore(false);
    }
  } catch (e) {
    const detail = /[.!?]$/.test(e.message.trim())
      ? e.message.trim() : e.message.trim() + ".";
    const errorText =
      `Couldn't price this swap live. ${detail} ` +
      "No verdict without live quotes — try again.";
    $("verdict-loading").textContent = "";
    if (previousVerdict) {
      renderVerdict(previousVerdict, previousRecs);
      setStale(true, "Stale — this verdict is from the previous live " +
        "quotes. Check again for a live verdict.");
    } else {
      $("stamp").textContent = "No verdict";
      $("fix-summary").innerHTML =
        "<p>No fix plan without live quotes. Check again in a moment.</p>";
      $("export-fix").disabled = true;
      $("copy-check-link").disabled = true;
    }
    const errorEl = $("verdict-error");
    errorEl.textContent = errorText;
    errorEl.hidden = false;
    status.className = "status error";
    status.textContent = detail;
  } finally {
    clearTimeout(progressTimer);
    btn.disabled = false;
  }
}

/* Deep link: /?pair=&amount=&mode=&reuse= carries only planned
   inputs, never an address and never a frozen verdict. Each field is
   validated on its own; an invalid field falls back to its default
   and the check still runs live. */
function applyDeepLink(pairs) {
  const params = new URLSearchParams(window.location.search);
  const pair = params.get("pair");
  if (pair && pairs.some((p) => p.id === pair)) $("pair").value = pair;
  const found = pairs.find((p) => p.id === $("pair").value);
  if (found) {
    $("amount-unit").textContent = "in " + found.originSymbol;
    $("amount").value = found.defaultAmount;
  }
  const amount = params.get("amount");
  if (amount !== null && amount.length <= 40
      && /^(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$/.test(amount.trim())) {
    const value = Number(amount);
    if (Number.isFinite(value) && value > 0 && value <= 1e9) {
      // Write the normalized number, never the raw parameter: "0x10"
      // or an overlong string must fall back, not reach the server.
      $("amount").value = String(value);
    }
  }
  const mode = params.get("mode");
  if (["public", "basic", "advanced"].includes(mode)) {
    document.querySelector(`input[name="mode"][value="${mode}"]`).checked = true;
  }
  const reuse = params.get("reuse");
  if (["fresh", "reused", "known"].includes(reuse)) $("reuse").value = reuse;
}

async function init() {
  syncOutputs();
  drawThreads(null);
  const res = await fetch("/api/pairs");
  const data = await res.json();
  state.pairs = data.pairs;
  $("pair").innerHTML = data.pairs.map(
    (p) => `<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("");
  applyDeepLink(data.pairs);
  setConfidentialAvailable(data.confidentialAvailable);
  const syncPair = () => {
    const pair = state.pairs.find((p) => p.id === $("pair").value);
    if (pair) {
      $("amount-unit").textContent = "in " + pair.originSymbol;
      $("amount").value = pair.defaultAmount;
    }
    refreshStale();
  };
  $("pair").addEventListener("change", syncPair);
  $("amount").addEventListener("input", refreshStale);
  ["split", "delay", "denomination", "jitter", "lambda"].forEach((id) =>
    $(id).addEventListener("input", () => { syncOutputs(); requestScore(false); }));
  document.querySelectorAll('input[name="mode"]').forEach((el) =>
    el.addEventListener("change", () => requestScore(true)));
  $("reuse").addEventListener("change", () => requestScore(true));
  $("analyze").addEventListener("click", analyze);
  $("export-fix").addEventListener("click", () => {
    const p = state.fixPreset;
    if (!p || state.stale) return;
    downloadPlan({
      split: p.split, delayMinutes: p.delayMinutes,
      denomination: p.denomination, jitter: true, mode: p.mode,
      addressReuse: currentParams().addressReuse,
      lambdaScale: 1,
      extraCostUsd: p.extraCostUsd,
    }, "fix-export-status");
  });
  $("copy-check-link").addEventListener("click", copyCheckLink);
  $("export-current").addEventListener("click", () =>
    downloadPlan({ ...currentParams(), extraCostUsd: null }));
  analyze();  // first screen is the working check, with live prices
}
init();
