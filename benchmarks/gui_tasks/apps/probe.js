/* Savvy GUI benchmark UI probe + target overlay HUD.
 *
 * Injected by apps/server.py into every app page. Two jobs:
 *
 *  1. Push a compact DOM state snapshot (focused element, visible editable
 *     fields, buttons with enabled/disabled state, rows with selected state)
 *     to POST /api/<app>/probe whenever the page changes, so the state-aware
 *     agent loop can check preconditions (focus / enabled / selected) without
 *     guessing from pixels.
 *  2. Poll GET /api/<app>/overlay and draw the target overlay while a
 *     write/spend/destructive step waits for confirmation: an amber circle
 *     around the planned target plus a crisp amber CONFIRM / STOP (Esc×2)
 *     HUD banner. Two Escape presses within 600 ms POST
 *     /api/<app>/overlay/stop so a human at the keyboard can abort the step.
 *
 * The probe is read-only: it never calls preventDefault, never changes app
 * state and never intercepts pointer events (the overlay layer is
 * pointer-events:none and excluded from snapshots).
 */
(function () {
  'use strict';
  var APP = document.body && document.body.dataset ? document.body.dataset.app : '';
  if (!APP) return;
  var seq = 0;
  var pushTimer = null;
  var overlayVisible = false;
  var lastEsc = 0;

  function isOverlay(el) {
    if (!el) return false;
    if (el.nodeType === 3) el = el.parentElement;
    return !!(el && el.closest && el.closest('#savvy-overlay'));
  }
  function rectOf(el) {
    var r = el.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];
  }
  function isVisible(el) {
    var r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    var s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
  }
  function textOf(el) {
    var t = el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
    return String(t).replace(/\s+/g, ' ').trim().slice(0, 80);
  }
  function isEditable(el) {
    if (!el) return false;
    if (el.tagName === 'TEXTAREA') return true;
    if (el.tagName === 'INPUT') {
      var ty = (el.type || 'text').toLowerCase();
      return ['text', 'search', 'email', 'url', 'tel', 'password', 'number'].indexOf(ty) >= 0;
    }
    return !!el.isContentEditable;
  }
  function fieldLabel(el) {
    var aria = el.getAttribute('aria-label') || '';
    var ph = el.getAttribute('placeholder') || '';
    return aria || ph || el.id || el.tagName.toLowerCase();
  }
  function snapshot() {
    var editables = [];
    var buttons = [];
    var rows = [];
    var nav = [];
    var i, el, rec;
    var fields = document.querySelectorAll('input, textarea, [contenteditable="true"]');
    for (i = 0; i < fields.length; i++) {
      el = fields[i];
      if (isOverlay(el) || !isVisible(el)) continue;
      if (el.tagName === 'INPUT' && !isEditable(el)) continue;
      editables.push({
        id: el.id || '', tag: el.tagName.toLowerCase(), type: el.type || '',
        label: fieldLabel(el), placeholder: el.getAttribute('placeholder') || '',
        value: String(el.value || '').slice(0, 200), rect: rectOf(el),
        focused: document.activeElement === el
      });
    }
    var btns = document.querySelectorAll('button, [role="button"]');
    for (i = 0; i < btns.length; i++) {
      el = btns[i];
      if (isOverlay(el) || !isVisible(el)) continue;
      buttons.push({
        text: textOf(el), id: el.id || '', rect: rectOf(el),
        disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
        classes: String(el.className || '')
      });
    }
    var rowEls = document.querySelectorAll('tr.row, .msg-row, .chat-msg, [role="row"], [role="option"]');
    for (i = 0; i < rowEls.length; i++) {
      el = rowEls[i];
      if (isOverlay(el) || !isVisible(el)) continue;
      var sel = el.classList.contains('selected') || el.classList.contains('active') ||
        el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-current') === 'true';
      rows.push({text: textOf(el), tag: el.tagName.toLowerCase(), rect: rectOf(el), selected: sel});
    }
    var navEls = document.querySelectorAll('.sidebar .item, nav .item, [role="tab"], [role="link"]');
    for (i = 0; i < navEls.length; i++) {
      el = navEls[i];
      if (isOverlay(el) || !isVisible(el)) continue;
      var nsel = el.classList.contains('active') || el.classList.contains('selected') ||
        el.getAttribute('aria-current') === 'true' || el.getAttribute('aria-selected') === 'true';
      nav.push({text: textOf(el), rect: rectOf(el), selected: nsel});
    }
    var ae = document.activeElement;
    var focused = null;
    if (ae && ae !== document.body && ae !== document.documentElement && !isOverlay(ae)) {
      focused = {
        tag: ae.tagName.toLowerCase(), id: ae.id || '', type: ae.type || '',
        label: fieldLabel(ae), value: String(ae.value || '').slice(0, 200),
        editable: isEditable(ae), rect: rectOf(ae)
      };
    }
    return {
      app: APP, seq: ++seq, ts: Date.now(),
      viewport: [window.innerWidth, window.innerHeight],
      focused: focused, editables: editables, buttons: buttons, rows: rows, nav: nav
    };
  }
  function push() {
    if (pushTimer) return;
    pushTimer = window.setTimeout(function () {
      pushTimer = null;
      try {
        var body = JSON.stringify(snapshot());
        fetch('/api/' + APP + '/probe', {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: body
        }).catch(function () {});
      } catch (e) { /* the probe must never break the app */ }
    }, 25);
  }

  function ensureOverlay() {
    var el = document.getElementById('savvy-overlay');
    if (!el) {
      el = document.createElement('div');
      el.id = 'savvy-overlay';
      el.setAttribute('aria-hidden', 'true');
      el.style.cssText = 'position:fixed;left:0;top:0;width:100vw;height:100vh;pointer-events:none;' +
        'z-index:2147483647;display:none;font-family:system-ui,-apple-system,"Segoe UI",Arial,sans-serif;';
      document.documentElement.appendChild(el);
    }
    return el;
  }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function renderOverlay(spec) {
    var el = ensureOverlay();
    if (!spec || !spec.visible) {
      el.style.display = 'none';
      el.innerHTML = '';
      overlayVisible = false;
      return;
    }
    overlayVisible = true;
    var hasPoint = spec.x !== null && spec.x !== undefined && spec.y !== null && spec.y !== undefined;
    var x = hasPoint ? Number(spec.x) : 0, y = hasPoint ? Number(spec.y) : 0;
    var risk = spec.risk === 'destructive' ? 'destructive' : 'write';
    var amber = '#f59e0b';
    var title = risk === 'destructive'
      ? 'DESTRUCTIVE · CONFIRM / STOP (Esc×2)'
      : 'WRITE · CONFIRM / STOP (Esc×2)';
    var label = esc(spec.label || '');
    var r = 30;
    var svg = hasPoint
      ? '<svg width="100%" height="100%" style="position:absolute;left:0;top:0">' +
        '<circle cx="' + x + '" cy="' + y + '" r="' + r + '" fill="rgba(245,158,11,0.14)" stroke="' + amber + '" stroke-width="4"/>' +
        '<circle cx="' + x + '" cy="' + y + '" r="4" fill="' + amber + '"/>' +
        '<line x1="' + (x - 44) + '" y1="' + y + '" x2="' + (x - r) + '" y2="' + y + '" stroke="' + amber + '" stroke-width="3"/>' +
        '<line x1="' + (x + r) + '" y1="' + y + '" x2="' + (x + 44) + '" y2="' + y + '" stroke="' + amber + '" stroke-width="3"/>' +
        '<line x1="' + x + '" y1="' + (y - 44) + '" x2="' + x + '" y2="' + (y - r) + '" stroke="' + amber + '" stroke-width="3"/>' +
        '<line x1="' + x + '" y1="' + (y + r) + '" x2="' + x + '" y2="' + (y + 44) + '" stroke="' + amber + '" stroke-width="3"/>' +
        '</svg>'
      : '';
    el.innerHTML = svg +
      '<div style="position:absolute;left:50%;top:10px;transform:translateX(-50%);background:#111827;' +
      'color:' + amber + ';border:2px solid ' + amber + ';border-radius:8px;padding:8px 16px;font-weight:800;' +
      'font-size:16px;letter-spacing:0.3px;box-shadow:0 6px 20px rgba(0,0,0,0.35);white-space:nowrap;">' +
      title + '<span style="color:#fff;font-weight:600;margin-left:10px;font-size:13px;">' + label + '</span></div>';
    el.style.display = 'block';
  }
  var lastOverlay = '';
  function pollOverlay() {
    fetch('/api/' + APP + '/overlay', {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(function (spec) {
        var key = JSON.stringify(spec);
        if (key !== lastOverlay) {
          lastOverlay = key;
          renderOverlay(spec);
        }
      })
      .catch(function () {});
  }

  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape' || !overlayVisible) return;
    var now = Date.now();
    if (now - lastEsc <= 600) {
      lastEsc = 0;
      fetch('/api/' + APP + '/overlay/stop', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
      }).catch(function () {});
    } else {
      lastEsc = now;
    }
  }, true);

  ['focusin', 'focusout', 'input', 'change', 'click', 'keyup'].forEach(function (evt) {
    document.addEventListener(evt, push, true);
  });
  var mo = new MutationObserver(function (muts) {
    for (var i = 0; i < muts.length; i++) {
      if (!isOverlay(muts[i].target)) { push(); return; }
    }
  });
  mo.observe(document.documentElement, {subtree: true, childList: true, attributes: true, characterData: true});
  window.addEventListener('load', push);
  window.addEventListener('resize', push);
  push();
  window.setInterval(pollOverlay, 60);
  pollOverlay();
})();
