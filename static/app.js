"use strict";
/* Pairprint frontend. All scoring happens server-side in one place;
   sliders call /api/score with the live quote snapshot, no new quotes.
   Every string that arrives from the server is escaped before it is
   inserted as HTML, including upstream error text. */

const $ = (id) => document.getElementById(id);
const motionQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
let reducedMotion = motionQuery.matches;
/* SMIL flow particles cannot be stopped from CSS, so pause the SVG
   timeline itself when reduced motion is on (and if it flips live). */
function applyReducedMotion() {
  reducedMotion = motionQuery.matches;
  const svg = $("observer-diagram");
  if (svg && svg.pauseAnimations) {
    if (reducedMotion) svg.pauseAnimations();
    else svg.unpauseAnimations();
  }
}
if (motionQuery.addEventListener) {
  motionQuery.addEventListener("change", applyReducedMotion);
}

/* Spring number animation: critically-damped-ish with a hair of
   overshoot (Apple damping ~0.85), integrated per frame from the
   value currently on screen and carrying velocity through a
   re-target, so flipping modes mid-flight never jumps. */
const springJobs = new Map();
function springNumber(key, from, to, render, done) {
  const prev = springJobs.get(key);
  if (prev) cancelAnimationFrame(prev.raf);
  if (reducedMotion || from === to) {
    springJobs.delete(key);
    render(to);
    if (done) done();
    return;
  }
  const job = { value: from, velocity: prev ? prev.velocity : 0, raf: 0 };
  springJobs.set(key, job);
  const stiffness = 90, damping = 16;  // settle ~0.8s, tiny overshoot
  let last = performance.now();
  const step = (now) => {
    const dt = Math.min(0.032, (now - last) / 1000);
    last = now;
    const accel = stiffness * (to - job.value) - damping * job.velocity;
    job.velocity += accel * dt;
    job.value += job.velocity * dt;
    if (Math.abs(to - job.value) < 0.04 && Math.abs(job.velocity) < 0.6) {
      springJobs.delete(key);
      render(to);
      if (done) done();
      return;
    }
    render(job.value);
    job.raf = requestAnimationFrame(step);
  };
  job.raf = requestAnimationFrame(step);
}
function currentSpringValue(key, fallback) {
  const job = springJobs.get(key);
  return job ? job.value : fallback;
}
/* One-shot WAAPI pop for numerals/labels; silent under reduced motion. */
function pop(el, scale = 1.06) {
  if (!el || reducedMotion || !el.animate) return;
  el.animate(
    [{ transform: `scale(${scale})` }, { transform: "scale(1)" }],
    { duration: 380, easing: "cubic-bezier(.34,1.45,.64,1)" });
}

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
  quotes: null,        // last live quotes by mode (mode strip $ labels)
  displayedLi: null,   // LI currently on screen (count-up animation)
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
/* Server validation errors name API fields; the person reading the
   page gets human words instead. */
function humanizeError(message) {
  const text = String(message || "");
  if (/amount(Token|Usd)?\b.*(must be|out of range|required)/i.test(text)
      || /must be a (finite )?number/i.test(text)) {
    return "Enter an amount, like 0.1";
  }
  return text;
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
  parts.push(`<text x="${leftX}" y="28" fill="#9DB0A8" font-size="17" text-anchor="middle">deposits</text>`);
  parts.push(`<text x="${rightX + 58}" y="28" fill="#9DB0A8" font-size="17" text-anchor="middle">payouts</text>`);
  // Other people's deposits thread to candidate payouts (permuted rows).
  const permutation = [2, 5, 0, 3, 6, 1, 4];
  ys.forEach((y, i) => {
    if (i === yours) return;
    const targetY = ys[permutation[i]];
    const midX = (leftX + rightX) / 2;
    parts.push(`<path d="M ${leftX} ${y} C ${midX} ${y}, ${midX} ${targetY}, ${rightX} ${targetY}"
      fill="none" stroke="#54625B" stroke-width="1.3" opacity="0.45"/>`);
  });
  // Your deposit could plausibly pair with each active candidate.
  ys.forEach((y, i) => {
    if (i === yours) return;
    const distance = Math.abs(i - yours);
    const active = distance < activeCandidates;
    const midX = (leftX + rightX) / 2;
    parts.push(`<path class="thread-cand" d="M ${leftX} ${ys[yours]} C ${midX} ${ys[yours]}, ${midX} ${y}, ${rightX} ${y}"
      fill="none" stroke="#D9A62E" stroke-width="1.8" stroke-dasharray="6 4"
      opacity="${active ? 0.3 + (1 - certainty) * 0.65 : 0.14}"/>`);
  });
  // Your true pairing.
  const midX = (leftX + rightX) / 2;
  parts.push(`<path class="thread-yours" d="M ${leftX} ${ys[yours]} C ${midX} ${ys[yours]}, ${midX} ${ys[yours]}, ${rightX} ${ys[yours]}"
    fill="none" stroke="#E05A4C" stroke-dasharray="9 6" stroke-width="${1.5 + certainty * 4.5}"
    opacity="${0.3 + certainty * 0.7}"/>`);
  ys.forEach((y, i) => {
    const isYours = i === yours;
    parts.push(`<circle cx="${leftX}" cy="${y}" r="${isYours ? 8 : 5.5}"
      fill="${isYours ? "#FAFAF8" : "#54625B"}"/>`);
    parts.push(`<circle class="${isYours || Math.abs(i - yours) < activeCandidates ? "dot-pulse" : ""}" cx="${rightX}" cy="${y}" r="${isYours ? 8 : 6}"
      fill="${isYours ? "#E05A4C" : "#D9A62E"}"
      opacity="${isYours || Math.abs(i - yours) < activeCandidates ? 1 : 0.45}"/>`);
    const amount = chunkUsd * neighbourFactors[i];
    const label = isYours
      ? yoursPrefix + fmtUsd(chunkUsd)
      : "candidate " + fmtUsd(amount);
    parts.push(`<text x="${rightX + 16}" y="${y + 6}" fill="${isYours ? "#F6CFC9" : "#9DB0A8"}"
      font-size="16.5" font-family="-apple-system, Segoe UI, Roboto, sans-serif" font-weight="${isYours ? 700 : 400}">${esc(label)}</text>`);
  });
  parts.push(`<text x="${leftX - 62}" y="${ys[yours] + 32}" fill="#FAFAF8" font-size="16.5"
    text-anchor="start" font-family="-apple-system, Segoe UI, Roboto, sans-serif" font-weight="600">your deposit</text>`);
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
  $("components").innerHTML = COMPONENT_META.map(([key, label, weight], ci) => {
    const v = score.components[key];
    const cls = v > 60 ? "hot" : v < 30 ? "cool" : "";
    return `<div class="component" data-i="${ci}"><div class="row">
      <span>${esc(label)} <span class="hint light">${esc(weight)}</span></span>
      <span class="value">${esc(v)}</span></div>
      <div class="bar"><div class="${cls}" data-width="${Math.min(100, v)}"></div></div></div>`;
  }).join("") + `<p class="hint light components-note">
    * Mode factor is a Pairprint modelling assumption (public 1.0, basic 0.5,
    advanced 0.25), as are the split crowd/spacing factors. NEAR's public
    docs do not define basic vs advanced.</p>`;
  // CSP style-src 'self' rejects inline style attributes in markup, so
  // bar widths are set through CSSOM, which the policy allows.
  document.querySelectorAll("#components .component").forEach((el) => {
    el.style.setProperty("--i", el.dataset.i);
    const bar = el.querySelector(".bar > div");
    if (bar) bar.style.setProperty("--i", el.dataset.i);
  });
  // Widths land next frame so the cascade transition actually runs.
  requestAnimationFrame(() => {
    document.querySelectorAll("#components .bar > div").forEach((el) => {
      el.style.width = el.dataset.width + "%";
    });
  });
  drawThreads(score);
}

/* Mode strip: three LI bars side by side so the small gap is visible
   in one second. LI per mode is arithmetic on the server-scored
   components (only the route term carries the mode factor), never a
   second scoring model: LI(mode) = LI(priced) - 0.20*route(priced)
   + 0.20*route(priced)/factor(priced)*factor(mode). A mode this
   deployment could not price gets a hatched bar and no dollar label,
   never a priced claim. */
const MODE_FACTOR_NUM = { public: 1.0, basic: 0.5, advanced: 0.25 };
const modeLiShown = { public: null, basic: null, advanced: null };
function renderModeBars() {
  const verdict = state.verdict;
  document.querySelectorAll(".mode-row").forEach((row) => {
    const mode = row.dataset.mode;
    const fill = row.querySelector(".mode-fill");
    const liEl = row.querySelector(".mode-li");
    const usdEl = row.querySelector(".mode-usd");
    const quote = state.quotes ? state.quotes[mode] : null;
    const priced = Boolean(quote && quote.ok);
    row.classList.toggle("selected",
      Boolean(verdict && verdict.pricedMode === mode));
    if (!verdict || !verdict.components) {
      liEl.textContent = "–";
      usdEl.textContent = "";
      fill.style.width = "0%";
      return;
    }
    const pricedFactor = MODE_FACTOR_NUM[verdict.pricedMode] || 0.5;
    const route = verdict.components.routeRarity;
    // The priced mode shows the verdict LI itself, never the strip
    // arithmetic on rounded components (which can drift 0.1 from it).
    const li = mode === verdict.pricedMode
      ? verdict.linkabilityIndex
      : Math.max(0, Math.min(100,
        verdict.linkabilityIndex - 0.20 * route
        + 0.20 * (route / pricedFactor) * MODE_FACTOR_NUM[mode]));
    const band = li > 50 ? "band-danger" : li > 25 ? "band-moderate"
      : "band-low";
    fill.className = "mode-fill " + band + (priced ? "" : " not-priced");
    fill.style.width = li + "%";
    const shown = currentSpringValue("mode-" + mode, modeLiShown[mode]);
    modeLiShown[mode] = li;
    springNumber("mode-" + mode, shown === null ? 0 : shown, li, (v) => {
      liEl.textContent = Math.round(v * 10) / 10;
    });
    usdEl.textContent = priced ? fmtUsd(quote.amountOutUsd) : "not priced";
  });
}

function renderQuotes(quotes) {
  state.quotes = quotes;
  renderModeBars();
  $("quote-cards").innerHTML = ["public", "basic", "advanced"].map((mode, qi) => {
    const q = quotes[mode];
    if (!q || !q.ok) {
      return `<article class="quote-card ${mode}" data-i="${qi}"><h3>${esc(MODE_LABEL[mode])}</h3>
        <p class="error">${esc(q ? q.error : "No quote.")}</p>
        <p class="factor">Route-signal factor in our model: ${esc(MODE_FACTOR[mode])} (assumption, not a NEAR claim).</p></article>`;
    }
    return `<article class="quote-card ${mode}" data-i="${qi}"><h3>${esc(MODE_LABEL[mode])}</h3>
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
  document.querySelectorAll(".quote-card").forEach((el) => {
    el.style.setProperty("--i", el.dataset.i || 0);
    pop(el.querySelector(".usd"), 1.05);
  });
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
    return `<article class="preset" data-i="${i}">
      <div><h3>${esc(p.name)}</h3><div class="li ${p.linkabilityIndex > 50 ? "danger" : p.linkabilityIndex > 25 ? "moderate" : "low"}">LI ${esc(p.linkabilityIndex)}</div>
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
  document.querySelectorAll(".preset").forEach((el) => {
    el.style.setProperty("--i", el.dataset.i || 0);
  });
  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = recs.presets[Number(btn.dataset.preset)];
      $("split").value = p.split;
      $("delay").value = p.delayMinutes;
      $("denomination").checked = p.denomination;
      $("jitter").checked = true;
      const radio = document.querySelector(`input[name="mode"][value="${p.mode}"]`);
      if (radio && !radio.disabled) radio.checked = true;
      positionPill();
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

/* The one short sentence in the verdict block. The full headline,
   action, why, interval and assumptions live in the details panel. */
const VERDICT_SENTENCE = {
  "Hard to pair": "OK as planned.",
  "Moderate": "Fix it first.",
  "Easy to pair": "Fix it first.",
  "Almost certainly found": "Fix it first.",
};

/* Observer diagram state: veil density by mode, pairing-thread
   weight by LI, candidate dots/threads by how many competing payouts
   share the window. Elements persist so CSS transitions animate the
   change; values go through CSSOM (CSP rejects inline styles). */
function updateDiagram(verdict) {
  const mode = verdict.pricedMode
    || (state.checkedInputs ? state.checkedInputs.mode : "basic");
  const modeEl = $("diagram-mode");
  if (modeEl.textContent !== mode) {
    modeEl.textContent = mode;
    pop(modeEl, 1.18);
  }
  const verdictEl = document.querySelector(".verdict");
  verdictEl.classList.remove("mode-public", "mode-basic", "mode-advanced");
  verdictEl.classList.add("mode-" + mode);
  // The veil thickens per mode; public has no veil at all. Advanced
  // also breathes (CSS) and slows the flow particles below.
  if (mode !== "advanced") {
    $("diagram-veil").style.opacity =
      mode === "public" ? "0" : "0.55";
  } else {
    $("diagram-veil").style.opacity = "";
  }
  $("diagram-center").style.strokeDasharray =
    mode === "public" ? "2 7" : mode === "basic" ? "7 5" : "10 4";
  $("diagram-center").style.strokeWidth =
    mode === "advanced" ? "3.4px" : "2.4px";
  const li = verdict.linkabilityIndex;
  const main = $("thread-main");
  main.style.strokeWidth = (2 + (li / 100) * 8) + "px";
  main.style.opacity = String(0.35 + (li / 100) * 0.65);
  // The pairing thread flows faster the easier you are to pair.
  main.style.animationDuration = (2.4 - (li / 100) * 1.5) + "s";
  // Flow particles: public runs straight through, the veil slows
  // the middle. Retime SMIL in place; begin offsets keep spacing.
  const flowDur = mode === "public" ? 1.35 : mode === "basic" ? 2.2 : 3.4;
  document.querySelectorAll(".flow-dot animateMotion").forEach((anim, i) => {
    anim.setAttribute("dur", flowDur + "s");
    anim.setAttribute("begin", (-(i % 3) * flowDur / 3
      - (i >= 3 ? flowDur * 0.16 : 0)) + "s");
  });
  document.querySelectorAll(".flow-out").forEach((dot) => {
    dot.style.opacity = String(0.45 + (li / 100) * 0.55);
  });
  // The observer's pupil drifts toward your payout as LI rises,
  // and back to the veil when pairing gets hard.
  $("diagram-pupil").style.transform =
    `translate(${(li / 100) * 11 - 3}px, ${(li / 100) * 4}px)`;
  // Active candidates: your payout plus the competing ones. The
  // further a dot sits from yours, the fainter its thread. Active
  // dots pulse with a stagger; threads fade in sequence.
  const candidates = Math.max(1, Math.min(7,
    Math.round(verdict.candidatePayouts || 0) + 1));
  document.querySelectorAll(".candidate-dot").forEach((dot) => {
    const distance = Math.abs(Number(dot.dataset.i) - 3);
    const active = distance < candidates;
    dot.style.opacity = active ? "1" : "0.62";
    dot.classList.toggle("is-active", active);
    dot.style.animationDelay = (distance * 0.28) + "s";
    dot.style.transitionDelay = (distance * 70) + "ms";
  });
  document.querySelectorAll(".thread-candidate").forEach((thread) => {
    const distance = Math.abs(Number(thread.dataset.i) - 3);
    const active = distance < candidates;
    thread.style.opacity = active
      ? String(0.45 + (1 - li / 100) * 0.55) : "0.34";
    thread.style.transitionDelay = (distance * 70) + "ms";
  });
}

/* LI numeral springs to its new value: from zero when the first
   live result lands, from the on-screen value (velocity carried)
   when the mode flips mid-flight. Instant under reduced motion.
   The whole numeral breathes with the spring's speed. */
function animateLi(target) {
  const el = $("verdict-li");
  const from = currentSpringValue("verdict-li", state.displayedLi);
  state.displayedLi = target;
  springNumber("verdict-li", from === null ? 0 : from, target, (v) => {
    el.textContent = Math.round(v * 10) / 10;
    if (!reducedMotion) {
      const stretch = 1 + Math.min(0.035, Math.abs(target - v) / 900);
      el.parentElement.style.transform = `scale(${stretch})`;
    }
  }, () => {
    el.textContent = target;
    el.parentElement.style.transform = "";
    const marker = $("li-gauge-marker");
    marker.classList.remove("landed");
    void marker.offsetWidth;
    marker.classList.add("landed");
  });
}

function renderVerdict(verdict, recs) {
  state.verdict = verdict;
  const band = verdict.linkabilityIndex > 50 ? "danger"
    : verdict.linkabilityIndex > 25 ? "moderate" : "low";
  const stamp = $("stamp");
  stamp.textContent = verdict.band;
  stamp.className = "stamp " + band;
  void stamp.offsetWidth;  // restart the slam on every verdict
  stamp.classList.add("slam");
  // The one-second read: stamp, giant LI, observer diagram and gauge
  // all carry the same band. One short sentence; no paragraphs here.
  animateLi(verdict.linkabilityIndex);
  $("verdict-sentence").textContent =
    VERDICT_SENTENCE[verdict.band] || "";
  document.querySelector(".li-gauge").style.setProperty("--li",
    Math.max(0, Math.min(100, verdict.linkabilityIndex)));
  const verdictEl = document.querySelector(".verdict");
  verdictEl.classList.remove("band-danger", "band-moderate", "band-low");
  verdictEl.classList.add("band-" + band);
  verdictEl.classList.remove("settled");
  void verdictEl.offsetWidth;  // restart the settle animation
  verdictEl.classList.add("settled");
  updateDiagram(verdict);
  renderModeBars();
  $("verdict-loading").textContent = "";
  $("verdict-loading-wrap").hidden = true;
  $("verdict-error").hidden = true;
  $("verdict-headline").textContent = verdict.headline;
  $("verdict-action").textContent = verdict.action;
  $("verdict-why").textContent = verdict.why;
  $("verdict-interval").textContent = verdict.intervalText;
  $("verdict-assumptions").textContent =
    verdict.assumptionText + " " + verdict.publicEndsText
    + " " + verdict.candidateLabel + ".";
  const warnings = [...(verdict.warnings || []), ...(verdict.clamped || [])];
  $("verdict-warnings").innerHTML = warnings.length
    ? warnings.map((w) => `<p class="score-warning verdict-warning">${esc(w)}</p>`).join("")
    : "";
  renderFix(verdict, recs);
  setStale(false);
}

/* The fix drawn, not described: LI before -> after, chunk blocks
   whose widths are proportional to chunk payouts (amber = the
   denomination remainder), a delay timeline with a tick per chunk,
   and the before/after totals as big numbers with an explicit cost
   chip. Full sentences go to the details panel. */
function renderFix(verdict, recs) {
  const balanced = recs && recs.presets
    ? recs.presets.find((p) => p.name === "Balanced") : null;
  state.fixPreset = balanced || null;
  $("fix-title").textContent = verdict.band === "Hard to pair"
    ? "Harder still" : "The fix";
  if (!balanced) {
    $("fix-summary").innerHTML =
      "<p class=\"fix-waiting\">The fix plan could not be priced live " +
      "right now; the verdict is priced. Check again in a moment.</p>";
    $("fix-details-text").textContent = "";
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

  const chunks = (balanced.chunkPayoutsUsd && balanced.chunkPayoutsUsd.length)
    ? balanced.chunkPayoutsUsd : [balanced.totalPayoutUsd];
  const maxChunk = Math.max(...chunks);
  const remainderUsd = balanced.denominationPlan
    ? balanced.denominationPlan.remainderUsd : null;
  // Deterministic height jitter so equal chunks do not read as one
  // repeated stamp; widths stay exactly proportional to payout.
  const heightJitter = [100, 84, 94, 78, 98, 86, 92, 80];
  const blocks = chunks.map((chunk, i) => {
    const isRemainder = remainderUsd !== null && i === chunks.length - 1
      && Math.abs(chunk - remainderUsd) < 0.005;
    return `<div class="chunk-block${isRemainder ? " remainder" : ""}"` +
      ` data-i="${i}" data-grow="${chunk}" data-height="${Math.round(
        (chunk / maxChunk) * heightJitter[i % heightJitter.length])}"` +
      ` title="${esc(fmtUsd(chunk))}"></div>`;
  }).join("");

  const totalMinutes = Math.max(balanced.totalMinutes || 1, 1);
  const delayPct = Math.min(100,
    ((balanced.delayMinutes || 0) / totalMinutes) * 100);
  const ticks = chunks.map((_, i) => {
    const at = (balanced.delayMinutes || 0)
      + i * (balanced.spacingMinutes || 0);
    const pct = Math.min(100, (at / totalMinutes) * 100);
    return `<span class="timeline-tick" data-i="${i}" data-left="${pct}"></span>`;
  }).join("");
  const delayLabel = balanced.delayMinutes
    ? `<span class="timeline-delay-label">wait ${esc(fmtDelay(balanced.delayMinutes))}</span>`
    : "";

  const delta = balanced.payoutDeltaUsd ?? 0;
  const equalTotals = Math.abs(delta) <= 0.01;
  const noExtraCost = equalTotals
    && balanced.extraCostUsd !== null
    && balanced.extraCostUsd !== undefined
    && balanced.extraCostUsd <= 0.01;
  let costChip;
  if (noExtraCost) {
    costChip = `<span class="cost-chip">no extra cost</span>`;
  } else if (balanced.extraCostUsd === null
      || balanced.extraCostUsd === undefined) {
    costChip = `<span class="cost-chip costly">fees not priced</span>`;
  } else {
    costChip = `<span class="cost-chip costly">extra fees ` +
      `${esc(fmtSignedUsd(balanced.extraCostUsd))}</span>`;
  }
  const caption = balanced.split > 1
    ? `Split ×${balanced.split}` : "One swap";
  const modeNote = plannedMode && balanced.mode !== plannedMode
    ? ` + ${balanced.mode}` : "";

  $("fix-summary").innerHTML =
    `<div class="fix-li-row">` +
    `<span class="fix-li-from">${esc(verdict.linkabilityIndex)}</span>` +
    `<svg class="fix-arrow" viewBox="0 0 44 24" width="44" height="24" aria-hidden="true">` +
    `<path d="M4 12 H36 M28 4 L38 12 L28 20" fill="none" stroke="#2FA97E" ` +
    `stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/></svg>` +
    `<span class="fix-li-to">${esc(balanced.linkabilityIndex)}</span>` +
    `<span class="fix-caption">${esc(caption)}${esc(modeNote)}</span></div>` +
    `<div class="chunk-row" role="img" aria-label="${esc(
      chunks.length + " smaller swaps: "
      + chunks.map((c) => fmtUsd(c)).join(", "))}">${blocks}</div>` +
    `<div class="timeline" aria-hidden="true">` +
    (balanced.delayMinutes
      ? `<span class="timeline-delay" data-width="${delayPct}"></span>` : "")
    + ticks + delayLabel +
    `<span class="timeline-total">${esc(fmtDelay(Math.round(totalMinutes)))}</span></div>` +
    `<div class="fix-totals">` +
    `<span class="fix-total before">${esc(fmtUsd(balanced.baselinePayoutUsd))}</span>` +
    `<span class="fix-eq${equalTotals ? "" : " unequal"}">${equalTotals ? "=" : "→"}</span>` +
    `<span class="fix-total">${esc(fmtUsd(balanced.totalPayoutUsd))}</span>` +
    costChip + `</div>` + warnings;
  // Proportional widths/heights/positions through CSSOM (CSP).
  document.querySelectorAll(".chunk-block").forEach((el) => {
    el.style.setProperty("--i", el.dataset.i || 0);
    el.style.flexGrow = el.dataset.grow;
    el.style.height = el.dataset.height + "%";
  });
  document.querySelectorAll(".timeline-tick").forEach((el) => {
    el.style.setProperty("--i", el.dataset.i || 0);
    el.style.left = el.dataset.left + "%";
  });
  // Fix LI counts down from the verdict LI; totals count up to the
  // equal amounts so the equality is felt, not just read.
  const fixTo = document.querySelector(".fix-li-to");
  if (fixTo) {
    springNumber("fix-li", verdict.linkabilityIndex,
      balanced.linkabilityIndex, (v) => {
        fixTo.textContent = Math.round(v * 10) / 10;
      }, () => { fixTo.textContent = balanced.linkabilityIndex; });
  }
  document.querySelectorAll(".fix-total").forEach((el, ti) => {
    const target = ti === 0 ? balanced.baselinePayoutUsd
      : balanced.totalPayoutUsd;
    springNumber("fix-total-" + ti, 0, target, (v) => {
      el.textContent = fmtUsd(v);
    }, () => { el.textContent = fmtUsd(target); });
  });
  const delayEl = document.querySelector(".timeline-delay");
  if (delayEl) delayEl.style.width = delayEl.dataset.width + "%";

  $("fix-details-text").textContent =
    `The fix: LI ${verdict.linkabilityIndex} → ` +
    `${balanced.linkabilityIndex}${range}. ${stepsText}.${switching} ` +
    `${presetCostText(balanced)} · ${presetTimeText(balanced)}. ` +
    (balanced.candidateLabel
      ? `With this fix: ${balanced.candidateLabel.charAt(0).toLowerCase() + balanced.candidateLabel.slice(1)}.`
      : "");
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
    const copyBtn = $("copy-check-link");
    copyBtn.classList.add("copied");
    pop(copyBtn, 1.14);
    setTimeout(() => copyBtn.classList.remove("copied"), 1600);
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
  btn.classList.add("is-busy");
  document.querySelector(".verdict").classList.add("is-loading");
  status.className = "status check-status sr-only";
  status.textContent = "";
  $("verdict-error").hidden = true;
  // No example verdict before live quotes return: the loading line is
  // the whole verdict area until pricing finishes.
  $("verdict-loading").textContent =
    "Pricing live dry quotes in all three modes…";
  $("verdict-loading-wrap").hidden = false;
  if (!previousVerdict) {
    $("stamp").textContent = "Waiting for live quotes";
    $("stamp").className = "stamp";
    $("verdict-li").textContent = "–";
    state.displayedLi = null;
    $("verdict-sentence").textContent = "";
    document.querySelector(".li-gauge").style.setProperty("--li", 0);
    document.querySelector(".verdict").classList.remove(
      "band-danger", "band-moderate", "band-low", "settled");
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
    positionPill();
    // checkedInputs keeps the mode the user asked for. If confidential
    // pricing failed, the verdict says which mode was actually priced
    // (pricedMode) instead of quietly relabelling the plan public.
    renderQuotes(data.quotes);
    renderPresets(data.recommendations);
    renderVerdict(data.verdict, data.recommendations);
    refreshStale();
    // Success is announced to screen readers only; the instrument
    // itself is the visible confirmation (word budget, first screen).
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
    const human = humanizeError(e.message).trim();
    const detail = /[.!?]$/.test(human) ? human : human + ".";
    const errorText =
      `Couldn't price this swap live. ${detail} ` +
      (previousVerdict
        ? "The verdict below is from the previous live quotes."
        : "No verdict without live quotes — try again.");
    $("verdict-loading").textContent = "";
    $("verdict-loading-wrap").hidden = true;
    if (previousVerdict) {
      renderVerdict(previousVerdict, previousRecs);
      setStale(true, "Stale — this verdict is from the previous live " +
        "quotes. Check again for a live verdict.");
    } else {
      $("stamp").textContent = "No verdict";
      $("stamp").className = "stamp danger";
      $("verdict-li").textContent = "–";
      state.displayedLi = null;
      $("verdict-sentence").textContent = "";
      document.querySelector(".li-gauge").style.setProperty("--li", 0);
      $("fix-summary").innerHTML =
        "<p class=\"fix-waiting\">No fix plan without live quotes. " +
        "Check again in a moment.</p>";
      $("export-fix").disabled = true;
      $("copy-check-link").disabled = true;
    }
    const errorEl = $("verdict-error");
    errorEl.textContent = errorText;
    errorEl.hidden = false;
    status.className = "status check-status error";
    status.textContent = detail;
  } finally {
    clearTimeout(progressTimer);
    btn.disabled = false;
    btn.classList.remove("is-busy");
    document.querySelector(".verdict").classList.remove("is-loading");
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

/* Segmented pill: measured from the checked label and sprung to it
   on every mode change; re-measured on resize and when confidential
   modes enable/disable. The radios stay the real control. */
function positionPill(animate = true) {
  const seg = document.querySelector(".segmented");
  const pill = seg ? seg.querySelector(".segmented-pill") : null;
  const checked = seg
    ? seg.querySelector(".radio:has(input:checked)") : null;
  if (!seg || !pill || !checked) return;
  if (!animate) pill.style.transitionDuration = "0ms";
  pill.style.width = checked.offsetWidth + "px";
  pill.style.transform =
    `translate(${checked.offsetLeft}px, -50%)`;
  seg.classList.add("pill-ready");
  if (!animate) {
    void pill.offsetWidth;
    pill.style.transitionDuration = "";
  }
}

/* Scroll reveal once per section; armed only when IO exists and
   motion is welcome, so content is never hidden without a reveal. */
function armReveal() {
  if (reducedMotion || !("IntersectionObserver" in window)) return;
  const targets = document.querySelectorAll(
    "section.explore, section.quotes, section.plans, "
    + "section.builders, section.method, .verdict-details");
  const io = new IntersectionObserver((entries) => {
    entries.forEach((entry) => {
      if (entry.isIntersecting) {
        entry.target.classList.add("inview");
        io.unobserve(entry.target);
      }
    });
  }, { threshold: 0.08, rootMargin: "0px 0px -40px 0px" });
  targets.forEach((el) => { el.classList.add("reveal"); io.observe(el); });
}

async function init() {
  syncOutputs();
  drawThreads(null);
  applyReducedMotion();
  positionPill(false);
  armReveal();
  window.addEventListener("resize", () => positionPill(false));
  const res = await fetch("/api/pairs");
  const data = await res.json();
  state.pairs = data.pairs;
  // Compact visible label ("BNB→wNEAR"); full route in the title.
  $("pair").innerHTML = data.pairs.map((p) => {
    const short = p.label.replace(/\s*\([^)]*\)\s*to\s*/, "→")
      .replace(/\s*\([^)]*\)\s*$/, "");
    return `<option value="${esc(p.id)}" title="${esc(p.label)}">` +
      `${esc(short)}</option>`;
  }).join("");
  applyDeepLink(data.pairs);
  setConfidentialAvailable(data.confidentialAvailable);
  positionPill(false);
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
    $(id).addEventListener("input", () => {
      syncOutputs();
      pop(document.querySelector(`label[for="${id}"] output`), 1.12);
      requestScore(false);
    }));
  document.querySelectorAll('input[name="mode"]').forEach((el) =>
    el.addEventListener("change", () => { positionPill(); requestScore(true); }));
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
