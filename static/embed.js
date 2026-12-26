/* Pairprint embed widget — script embed, not an iframe.
 *
 * The Pairprint page itself sends frame-ancestors 'none' /
 * X-Frame-Options: DENY, so iframing it is refused by design.
 * This script instead calls the CORS-open POST /api/check from the
 * host page and renders the verdict in the host page's own DOM.
 * It never receives an address, never connects a wallet, and
 * executes nothing: every quote behind it is a dry quote.
 *
 * Usage (paste where the widget should appear):
 *   <script src="https://pairprint.go.altare.global/embed.js"
 *     data-pairprint data-pair="bnb-wnear" data-amount="0.1"
 *     data-mode="basic" data-reuse="fresh"></script>
 * Optional: data-api="https://your-deployment" (defaults to the
 * origin this script was loaded from), data-amount-usd="100"
 * instead of data-amount. Or mount manually:
 *   PairprintEmbed.mount(document.querySelector('#slot'),
 *     { pair: 'bnb-wnear', amountToken: '0.1', mode: 'basic' });
 */
(function () {
  'use strict';
  var MODES = ['public', 'basic', 'advanced'];
  var REUSE = ['fresh', 'reused', 'known'];

  function el(tag, text) {
    var node = document.createElement(tag);
    if (text != null) node.textContent = text; // never innerHTML
    return node;
  }

  function mount(target, opts) {
    opts = opts || {};
    var api = (opts.api || '').replace(/\/$/, '');
    var pair = opts.pair || 'bnb-wnear';
    var mode = MODES.indexOf(opts.mode) >= 0 ? opts.mode : 'basic';
    var reuse = REUSE.indexOf(opts.addressReuse) >= 0
      ? opts.addressReuse : 'fresh';
    var body = { pair: pair, mode: mode, addressReuse: reuse };
    if (opts.amountUsd != null) body.amountUsd = Number(opts.amountUsd);
    else body.amountToken = String(opts.amountToken || '0.1');

    var box = el('div');
    box.className = 'pairprint-embed';
    var title = el('strong', 'Pairprint check (dry quotes only)');
    var status = el('p', 'Prices the planned swap live and says ' +
      'whether an observer could pair deposit with payout. ' +
      'Nothing is executed.');
    var button = el('button', 'Check this swap');
    button.type = 'button';
    var out = el('div');
    box.appendChild(title); box.appendChild(status);
    box.appendChild(button); box.appendChild(out);
    target.appendChild(box);

    button.addEventListener('click', function () {
      button.disabled = true;
      out.textContent = '';
      out.appendChild(el('p', 'Checking with live dry quotes…'));
      fetch(api + '/api/check', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }).then(function (res) {
        return res.json().then(function (data) {
          return { status: res.status, data: data };
        });
      }).then(function (r) {
        out.textContent = '';
        if (r.status === 429) {
          out.appendChild(el('p', 'Rate limited. Retry in about ' +
            (r.data.retryAfterSeconds || '?') + ' s.'));
          return;
        }
        if (!r.data.ok) {
          out.appendChild(el('p', 'Could not price this swap live. ' +
            'Try again shortly.'));
          return;
        }
        var v = r.data.verdict;
        // Headline, action, why, interval and the both-ends-public
        // limit travel together; stripping them misrepresents it.
        out.appendChild(el('p', v.headline));
        out.appendChild(el('p', v.action));
        out.appendChild(el('p', v.why));
        out.appendChild(el('p', v.intervalText));
        out.appendChild(el('p', v.publicEndsText));
        if (r.data.fix) {
          out.appendChild(el('p', 'Priced fix: Linkability Index ' +
            r.data.fix.linkabilityIndex + ' with ' +
            r.data.fix.split + ' smaller swap(s), mode ' +
            r.data.fix.mode + '. Full manual checklist: open the ' +
            'Pairprint link below.'));
        } else {
          out.appendChild(el('p', 'The fix plan could not be ' +
            'priced live right now; the verdict above is priced.'));
        }
        var params = new URLSearchParams({
          pair: pair,
          amount: body.amountToken || '',
          mode: mode, reuse: reuse,
        });
        var link = el('a', 'Open this check on Pairprint');
        link.href = api + '/?' + params.toString();
        out.appendChild(link);
      }).catch(function () {
        out.textContent = '';
        out.appendChild(el('p', 'Check failed (network). ' +
          'Nothing was executed.'));
      }).then(function () { button.disabled = false; });
    });
    return box;
  }

  window.PairprintEmbed = { mount: mount };

  var script = document.currentScript;
  if (script && script.hasAttribute('data-pairprint')) {
    var api = script.getAttribute('data-api') || '';
    if (!api && script.src) {
      try { api = new URL(script.src).origin; } catch (e) { api = ''; }
    }
    var slot = el('div');
    script.parentNode.insertBefore(slot, script.nextSibling);
    mount(slot, {
      api: api,
      pair: script.getAttribute('data-pair') || undefined,
      amountToken: script.getAttribute('data-amount') || undefined,
      amountUsd: script.getAttribute('data-amount-usd') || undefined,
      mode: script.getAttribute('data-mode') || undefined,
      addressReuse: script.getAttribute('data-reuse') || undefined,
    });
  }
})();
