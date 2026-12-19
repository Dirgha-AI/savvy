/* Savvy demo HUD — shadow-DOM overlay driven by the live runner.
 * Own styles, no external assets. Not part of the page's accessibility tree
 * (shadow DOM), so the browser snapshot sees only the app underneath. */
(() => {
  'use strict';

  const CSS = `
    :host { all: initial; }
    * { box-sizing: border-box; }
    .hud {
      position: fixed; inset: 0; pointer-events: none;
      font-family: "Segoe UI Variable Text", "Segoe UI", system-ui, -apple-system, "Inter", "Helvetica Neue", Arial, sans-serif;
      color: #1c1917; font-size: 14px; line-height: 1.4; -webkit-font-smoothing: antialiased;
    }
    .mono { font-family: "Cascadia Code", "Cascadia Mono", ui-monospace, "SF Mono", Consolas, monospace; }

    /* synthetic badge */
    .badge {
      position: fixed; left: 14px; bottom: 14px;
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 9px; border-radius: 6px;
      background: rgba(255,255,255,.86); border: 1px solid #e3ddd2;
      color: #7a7368; font-size: 10.5px; font-weight: 650; letter-spacing: .035em;
      box-shadow: 0 2px 8px rgba(28,25,23,.06);
      backdrop-filter: blur(8px);
    }
    .badge i { width: 5px; height: 5px; border-radius: 50%; background: #c2740c; display: block; }

    /* pill */
    .pill {
      position: fixed; left: 50%; bottom: 26px; transform: translateX(-50%);
      display: inline-flex; align-items: center; gap: 9px;
      height: 40px; padding: 0 16px 0 13px;
      border-radius: 999px; background: rgba(255,255,255,.94);
      border: 1px solid rgba(28,25,23,.10);
      box-shadow: 0 2px 6px rgba(28,25,23,.06), 0 12px 32px rgba(28,25,23,.16);
      backdrop-filter: blur(14px);
      opacity: 0; transition: opacity .28s ease, transform .28s cubic-bezier(.2,.7,.2,1);
    }
    .pill.show { opacity: 1; }
    .pill .dot { width: 8px; height: 8px; border-radius: 50%; background: #9a9388; transition: background .2s ease; }
    .pill[data-state="listening"] .dot { background: #2f5bd7; animation: pulse 1.25s ease-in-out infinite; }
    .pill[data-state="thinking"] .dot { background: #7c5cd6; animation: pulse 1.25s ease-in-out infinite; }
    .pill[data-state="acting"] .dot { background: #c2740c; animation: pulse .9s ease-in-out infinite; }
    .pill[data-state="done"] .dot { background: #17795e; }
    .pill .name { font-weight: 720; font-size: 12px; letter-spacing: .09em; }
    .pill .state { font-weight: 550; font-size: 13px; color: #57534e; }
    @keyframes pulse { 0%,100% { opacity: 1; transform: scale(1); } 50% { opacity: .45; transform: scale(.82); } }

    /* caption: the user's spoken request */
    .caption {
      position: fixed; left: 50%; bottom: 82px; transform: translate(-50%, 6px);
      max-width: 640px; display: flex; align-items: baseline; gap: 9px;
      padding: 9px 14px; border-radius: 12px;
      background: rgba(28,25,23,.86); color: #faf9f6;
      font-size: 14.5px; line-height: 1.45; font-weight: 480; letter-spacing: -.005em;
      box-shadow: 0 10px 30px rgba(28,25,23,.22);
      backdrop-filter: blur(10px);
      opacity: 0; visibility: hidden; transition: opacity .3s ease, transform .3s ease, visibility .3s;
    }
    .caption.show { opacity: 1; visibility: visible; transform: translate(-50%, 0); }
    .caption .who { flex: none; font-size: 10.5px; font-weight: 750; letter-spacing: .1em; text-transform: uppercase; color: #d6b98a; padding-top: 2px; }
    .caption .text { font-style: normal; }

    /* plan strip */
    .plan {
      position: fixed; left: 50%; top: 22px; transform: translate(-50%, -6px) scale(.98);
      display: flex; align-items: center; gap: 12px;
      padding: 8px 14px 8px 13px; border-radius: 12px;
      background: rgba(255,255,255,.95); border: 1px solid rgba(28,25,23,.09);
      box-shadow: 0 2px 6px rgba(28,25,23,.05), 0 14px 36px rgba(28,25,23,.12);
      backdrop-filter: blur(14px);
      opacity: 0; visibility: hidden; transition: opacity .28s ease, transform .28s ease, visibility .28s;
    }
    .plan.show { opacity: 1; visibility: visible; transform: translate(-50%, 0) scale(1); }
    .plan-title { font-size: 10px; font-weight: 760; letter-spacing: .12em; text-transform: uppercase; color: #8a8378; padding-right: 11px; border-right: 1px solid #e8e3da; white-space: nowrap; }
    .plan-steps { list-style: none; display: flex; align-items: center; gap: 6px; margin: 0; padding: 0; }
    .plan-steps li {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 9px 4px 7px; border-radius: 7px;
      font-size: 12.5px; font-weight: 560; color: #7a7368; white-space: nowrap;
      transition: background .2s ease, color .2s ease;
    }
    .plan-steps li .pdot { width: 12px; height: 12px; border-radius: 50%; border: 1.5px solid #d3ccc0; display: inline-grid; place-items: center; flex: none; }
    .plan-steps li[data-state="active"] { background: #eef2fd; color: #1f3d8f; font-weight: 640; }
    .plan-steps li[data-state="active"] .pdot { border-color: #2f5bd7; background: #2f5bd7; }
    .plan-steps li[data-state="done"] { color: #17795e; font-weight: 620; }
    .plan-steps li[data-state="done"] .pdot { border-color: #17795e; background: #17795e; }
    .plan-steps li[data-state="done"] .pdot::after { content: ""; width: 5px; height: 2.5px; border-left: 1.5px solid #fff; border-bottom: 1.5px solid #fff; transform: rotate(-45deg) translate(0.5px, -0.5px); display: block; }
    .plan-steps li[data-state="blocked"] { background: #fdecea; color: #b42318; font-weight: 660; }
    .plan-steps li[data-state="blocked"] .pdot { border-color: #b42318; background: #b42318; }

    /* verification toast */
    .verify {
      position: fixed; top: 22px; right: 24px;
      display: inline-flex; align-items: center; gap: 8px;
      max-width: 380px; padding: 8px 13px 8px 9px; border-radius: 11px;
      background: #eef8f4; border: 1px solid #cfe6dc; color: #114c3c;
      font-size: 13px; font-weight: 620;
      box-shadow: 0 8px 24px rgba(23,121,94,.10);
      opacity: 0; visibility: hidden; transform: translateY(-5px);
      transition: opacity .28s ease, transform .28s ease, visibility .28s;
    }
    .verify.show { opacity: 1; visibility: visible; transform: translateY(0); }
    .verify .tick { flex: none; width: 19px; height: 19px; border-radius: 50%; background: #17795e; display: grid; place-items: center; }

    /* receipt card */
    .receipt {
      position: fixed; right: 20px; bottom: 20px; width: 352px;
      background: #17181c; color: #e8e6e1;
      border: 1px solid rgba(255,255,255,.08); border-radius: 14px;
      padding: 14px 15px 12px;
      box-shadow: 0 18px 50px rgba(10,10,12,.36);
      opacity: 0; visibility: hidden; transform: translateY(10px);
      transition: opacity .32s ease, transform .32s ease, visibility .32s;
    }
    .receipt.show { opacity: 1; visibility: visible; transform: translateY(0); }
    .receipt-top { display: flex; align-items: center; justify-content: space-between; margin-bottom: 9px; }
    .receipt-kicker { font-size: 10px; font-weight: 760; letter-spacing: .14em; color: #9fe0c4; }
    .receipt-live { font-size: 10px; color: #8f8a80; letter-spacing: .03em; }
    .receipt-rows { display: flex; flex-direction: column; gap: 4px; }
    .rrow { display: grid; grid-template-columns: 56px minmax(0, 1fr); gap: 8px; font-family: "Cascadia Code", "Cascadia Mono", ui-monospace, Consolas, monospace; font-size: 11.5px; line-height: 1.45; }
    .rrow .rseq { color: #77736b; }
    .rrow .rtext { color: #d9d6cf; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .rrow .rtext b { color: #fff; font-weight: 600; }
    .rrow .rtext .ok { color: #8fe0c0; }
    .receipt-foot { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 10px; padding-top: 9px; border-top: 1px solid rgba(255,255,255,.09); font-family: "Cascadia Code", "Cascadia Mono", ui-monospace, Consolas, monospace; font-size: 10.5px; color: #9fe0c4; }
    .receipt-foot .hash { color: #7f7b73; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

    /* gate card */
    .scrim {
      position: fixed; inset: 0; background: rgba(22,20,17,.26);
      backdrop-filter: blur(2px);
      opacity: 0; visibility: hidden; transition: opacity .3s ease, visibility .3s;
    }
    .scrim.show { opacity: 1; visibility: visible; }
    .gate-wrap { position: fixed; inset: 0; display: grid; place-items: center; }
    .gate {
      --gc: #b45309; --gbg: #fdf5e7; --gline: #ecd3a8;
      width: 510px; max-width: calc(100vw - 48px);
      background: #fff; border-radius: 18px; overflow: hidden;
      border: 1px solid rgba(28,25,23,.10);
      box-shadow: 0 30px 90px rgba(15,14,12,.34), 0 4px 14px rgba(15,14,12,.12);
      opacity: 0; visibility: hidden; transform: translateY(10px) scale(.975);
      transition: opacity .26s ease, transform .26s cubic-bezier(.2,.75,.25,1), visibility .26s;
    }
    .gate.show { opacity: 1; visibility: visible; transform: translateY(0) scale(1); }
    .gate[data-decision="block"] { --gc: #b42318; --gbg: #fdecea; --gline: #f3c6c0; }
    .gate[data-resolved="allow"] { --gc: #17795e; --gbg: #e9f6f0; --gline: #bfe2d4; }
    .gate[data-resolved="deny"] { --gc: #b42318; --gbg: #fdecea; --gline: #f3c6c0; }
    .gate-bar { height: 4px; background: var(--gc); transition: background .3s ease; }
    .gate-inner { padding: 20px 24px 22px; }
    .gate-head { display: flex; align-items: center; justify-content: space-between; }
    .gate-kicker { font-size: 10.5px; font-weight: 780; letter-spacing: .14em; color: #8a8378; }
    .gate-dec {
      display: inline-flex; align-items: center; height: 24px; padding: 0 10px;
      border-radius: 7px; background: var(--gbg); border: 1px solid var(--gline); color: var(--gc);
      font-size: 11px; font-weight: 800; letter-spacing: .09em; transition: background .3s ease, color .3s ease, border-color .3s ease;
    }
    .gate-title { margin-top: 13px; font-size: 21px; line-height: 1.24; font-weight: 690; letter-spacing: -.022em; color: #1c1917; }
    .gate-detail { margin-top: 7px; font-size: 13.5px; line-height: 1.55; color: #6f6a63; }
    .gate-risk { margin-top: 13px; display: inline-flex; align-items: center; gap: 7px; font-size: 11.5px; font-weight: 620; color: var(--gc); background: var(--gbg); border: 1px solid var(--gline); border-radius: 8px; padding: 5px 10px; }
    .gate-risk i { width: 6px; height: 6px; border-radius: 50%; background: var(--gc); display: block; }
    .gate-resolved-text { display: none; margin-top: 14px; padding-top: 12px; border-top: 1px solid #efebe3; font-size: 13px; font-weight: 620; color: var(--gc); }
    .gate[data-resolved="allow"] .gate-resolved-text,
    .gate[data-resolved="deny"] .gate-resolved-text,
    .gate[data-decision="block"] .gate-resolved-text { display: block; }
    .gate-actions { display: flex; align-items: center; gap: 10px; margin-top: 18px; }
    .gate[data-resolution="done"] .gate-actions,
    .gate[data-decision="block"] .gate-actions { display: none; }
    .gbtn { pointer-events: auto; flex: 1; height: 40px; border-radius: 10px; font: inherit; font-size: 13.5px; font-weight: 660; cursor: pointer; border: 1px solid transparent; transition: background .15s ease, border-color .15s ease; }
    .gbtn-ghost { background: #fff; border-color: #e0dbd1; color: #44403c; }
    .gbtn-ghost:hover { background: #faf8f4; }
    .gbtn-solid { background: #1c1917; color: #fff; }
    .gbtn-solid:hover { background: #292524; }

    /* point highlight ring */
    .ring {
      position: fixed; border: 2px solid rgba(47,91,215,.88); border-radius: 11px;
      box-shadow: 0 0 0 4px rgba(47,91,215,.15);
      background: rgba(47,91,215,.045);
      transition: left .16s ease, top .16s ease, width .16s ease, height .16s ease, opacity .2s ease;
      opacity: 0; visibility: hidden;
    }
    .ring.show { opacity: 1; visibility: visible; }
    .ring .ring-label {
      position: absolute; left: -2px; top: -27px;
      height: 21px; padding: 0 8px; border-radius: 6px;
      background: #2f5bd7; color: #fff; font-size: 11px; font-weight: 650; letter-spacing: .01em;
      display: inline-flex; align-items: center; white-space: nowrap;
      box-shadow: 0 4px 12px rgba(47,91,215,.28);
    }
  `;

  const SVG_CHECK = '<svg width="11" height="11" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M2.5 6.2l2.3 2.3L9.6 3.7" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  const HTML = `
    <div class="hud">
      <div class="scrim"></div>
      <div class="badge"><i></i>Synthetic demo fixture · not real data</div>
      <div class="plan">
        <span class="plan-title">Plan</span>
        <ol class="plan-steps"></ol>
      </div>
      <div class="verify"><span class="tick">${SVG_CHECK}</span><span class="verify-text"></span></div>
      <div class="receipt">
        <div class="receipt-top"><span class="receipt-kicker">SAVVY RECEIPT</span><span class="receipt-live">hash-chained</span></div>
        <div class="receipt-rows"></div>
        <div class="receipt-foot"><span class="chain"></span><span class="hash"></span></div>
      </div>
      <div class="caption"><span class="who">You</span><span class="text"></span></div>
      <div class="pill" data-state="idle"><span class="dot"></span><span class="name">SAVVY</span><span class="state">Ready</span></div>
      <div class="gate-wrap">
        <div class="gate" data-decision="ask" data-resolution="open">
          <div class="gate-bar"></div>
          <div class="gate-inner">
            <div class="gate-head"><span class="gate-kicker">SAVVY GATE</span><span class="gate-dec">ASK</span></div>
            <div class="gate-title"></div>
            <div class="gate-detail"></div>
            <div class="gate-risk"><i></i><span class="gate-risk-text"></span></div>
            <div class="gate-resolved-text"></div>
            <div class="gate-actions">
              <button class="gbtn gbtn-ghost" type="button" data-act="deny">Block</button>
              <button class="gbtn gbtn-solid" type="button" data-act="allow">Allow</button>
            </div>
          </div>
        </div>
      </div>
      <div class="ring"><span class="ring-label"></span></div>
    </div>
  `;

  const HOST_CSS = 'position:fixed;inset:0;pointer-events:none;z-index:2147483000;';
  function mount() {
    let host = document.getElementById('savvy-hud-host');
    if (!host) {
      host = document.createElement('div');
      host.id = 'savvy-hud-host';
      host.setAttribute('data-savvy-hud', '1');
      (document.body || document.documentElement).appendChild(host);
    }
    host.style.cssText = HOST_CSS;
    const shadow = host.shadowRoot || host.attachShadow({ mode: 'open' });
    shadow.innerHTML = `<style>${CSS}</style>${HTML}`;
    return shadow;
  }

  let root = null;
  const $ = (sel) => (root || (root = mount())).querySelector(sel);
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const STATE_LABELS = { idle: 'Ready', listening: 'Listening', thinking: 'Thinking', acting: 'Acting', done: 'Done' };

  function setPill(state) {
    const pill = $('.pill');
    pill.dataset.state = state;
    $('.pill .state').textContent = STATE_LABELS[state] || 'Ready';
  }
  function hide(sel) { $(sel).classList.remove('show'); }
  function show(sel) { $(sel).classList.add('show'); }

  function renderGate(decision) {
    const gate = $('.gate');
    gate.dataset.decision = decision === 'block' ? 'block' : 'ask';
    gate.dataset.resolution = decision === 'block' ? 'done' : 'open';
    $('.gate-dec').textContent = decision === 'block' ? 'BLOCK' : 'ASK';
    $('.gate-resolved-text').textContent = decision === 'block'
      ? 'Blocked before dispatch · nothing ran'
      : '';
  }

  const api = {
    version: 1,
    reset() {
      hide('.plan'); hide('.verify'); hide('.receipt'); hide('.caption'); hide('.ring'); hide('.scrim');
      const gate = $('.gate');
      gate.classList.remove('show');
      gate.dataset.decision = 'ask';
      gate.dataset.resolution = 'open';
      $('.gate-title').textContent = '';
      $('.gate-detail').textContent = '';
      $('.gate-risk-text').textContent = '';
      $('.gate-resolved-text').textContent = '';
      $('.plan-steps').innerHTML = '';
      $('.receipt-rows').innerHTML = '';
      $('.verify-text').textContent = '';
      $('.caption .text').textContent = '';
      $('.ring-label').textContent = '';
      setPill('idle');
      show('.pill');
      return sleep(60).then(() => true);
    },

    listen(text) {
      $('.caption .text').textContent = text;
      show('.caption');
      setPill('listening');
      show('.pill');
      return sleep(420).then(() => true);
    },

    set(state) {
      setPill(state);
      return sleep(240).then(() => true);
    },

    plan(labels) {
      const ol = $('.plan-steps');
      ol.innerHTML = '';
      (labels || []).forEach((label) => {
        const li = document.createElement('li');
        li.dataset.state = 'todo';
        li.innerHTML = '<span class="pdot"></span><span class="plabel"></span>';
        li.querySelector('.plabel').textContent = label;
        ol.appendChild(li);
      });
      show('.plan');
      return sleep(320).then(() => true);
    },

    step(index, state) {
      const li = $('.plan-steps').children[index];
      if (li) li.dataset.state = state || 'active';
      return sleep(220).then(() => true);
    },

    point(selector, label) {
      let el = null;
      try { el = document.querySelector(selector); } catch (err) { el = null; }
      if (!el) return sleep(80).then(() => false);
      const r = el.getBoundingClientRect();
      const ring = $('.ring');
      ring.style.left = `${Math.round(r.left - 4)}px`;
      ring.style.top = `${Math.round(r.top - 4)}px`;
      ring.style.width = `${Math.round(r.width + 8)}px`;
      ring.style.height = `${Math.round(r.height + 8)}px`;
      $('.ring-label').textContent = label || '';
      show('.ring');
      return sleep(260).then(() => true);
    },

    pointOff() {
      hide('.ring');
      return sleep(80).then(() => true);
    },

    gate(opts) {
      const o = opts || {};
      const decision = o.decision === 'block' ? 'block' : 'ask';
      renderGate(decision);
      $('.gate-title').textContent = o.title || '';
      $('.gate-detail').textContent = o.detail || '';
      $('.gate-risk-text').textContent = o.risk || '';
      $('.gate').classList.add('show');
      show('.scrim');
      show('.pill');
      return sleep(560).then(() => true);
    },

    resolve(result) {
      const allow = result === 'allow';
      const gate = $('.gate');
      gate.dataset.resolved = allow ? 'allow' : 'deny';
      gate.dataset.resolution = 'done';
      $('.gate-dec').textContent = allow ? 'ALLOWED' : 'DENIED';
      $('.gate-resolved-text').textContent = allow
        ? 'Approved by you · action released'
        : 'Declined · nothing was run';
      return sleep(680).then(() => true);
    },

    hideGate() {
      hide('.gate-wrap .gate');
      hide('.scrim');
      return sleep(260).then(() => true);
    },

    verify(text) {
      $('.verify-text').textContent = text || 'Verified';
      show('.verify');
      return sleep(340).then(() => true);
    },

    receipt(data) {
      const d = data || {};
      const rows = $('.receipt-rows');
      rows.innerHTML = '';
      (d.rows || []).forEach((row) => {
        const div = document.createElement('div');
        div.className = 'rrow';
        const seq = document.createElement('span');
        seq.className = 'rseq';
        seq.textContent = row.seq || '';
        const text = document.createElement('span');
        text.className = 'rtext';
        text.innerHTML = row.html || '';
        if (!row.html) text.textContent = row.text || '';
        div.appendChild(seq);
        div.appendChild(text);
        rows.appendChild(div);
      });
      $('.receipt-foot .chain').textContent = d.chain || '';
      $('.receipt-foot .hash').textContent = d.hash || '';
      show('.receipt');
      return sleep(380).then(() => true);
    },

    done() {
      hide('.caption');
      setPill('done');
      return sleep(220).then(() => true);
    },

    hidePill() {
      hide('.pill');
      return sleep(120).then(() => true);
    }
  };

  // Manual clicks on the HUD gate buttons resolve the card (for human rehearsals).
  function wire() {
    const shadow = root || mount();
    root = shadow;
    shadow.querySelectorAll('.gbtn').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (btn.dataset.act === 'allow') api.resolve('allow');
        else api.resolve('deny');
      });
    });
  }

  root = mount();
  wire();
  window.SavvyHUD = api;
})();
