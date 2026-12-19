/* Northwind Mail — synthetic demo fixture behaviour. No network, no dependencies. */
(() => {
  'use strict';
  const data = window.MOCK_MAIL;
  const listEl = document.getElementById('mail-list');
  const readingEl = document.getElementById('reading');
  const TICK = '<svg width="10" height="10" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M2.5 6.2l2.3 2.3L9.6 3.7" stroke="#17795e" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
  }

  function renderList() {
    const unread = data.messages.filter((m) => m.unread).length;
    document.getElementById('inbox-count').textContent = String(unread);
    document.getElementById('inbox-sub').textContent = `${data.messages.length} conversations · ${unread} unread`;
    listEl.innerHTML = '';
    data.messages.forEach((m) => {
      const li = document.createElement('li');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'mail-row' + (m.unread ? ' unread' : '');
      btn.dataset.mail = m.id;
      btn.setAttribute('aria-label', `${m.from} — ${m.subject}`);
      btn.innerHTML = `
        <span class="top"><span class="from">${esc(m.from)}</span><span class="time">${esc(m.time)}</span></span>
        <span class="subject">${esc(m.subject)}</span>
        <span class="preview">${esc(m.preview)}</span>
        <span class="row-meta"><span class="tag">${esc(m.label)}</span></span>`;
      btn.addEventListener('click', () => openMessage(m.id));
      li.appendChild(btn);
      listEl.appendChild(li);
    });
  }

  function invoiceHtml(m) {
    const inv = m.invoice;
    return `
      <div class="invoice">
        <div class="invoice-head">
          <div>
            <div class="who">Halcyon Supply Co.</div>
            <div class="num">${esc(inv.number)} · issued ${esc(inv.issued)}</div>
          </div>
          <div class="due">Due<strong>${esc(inv.due)}</strong></div>
        </div>
        <div class="invoice-rows">
          ${inv.lines.map((l) => `<div class="inv-row"><span>${esc(l.item)}</span><span>${esc(l.amount)}</span></div>`).join('')}
          <div class="inv-row total"><span>Total due</span><span>${esc(inv.total)}</span></div>
        </div>
        <div class="invoice-foot" id="invoice-foot">
          <span class="hint">Synthetic invoice · demo fixture</span>
          <button class="btn btn-primary" type="button" data-action="schedule" aria-label="Schedule payment for invoice ${esc(inv.number)} on Friday">Schedule payment</button>
        </div>
      </div>`;
  }

  function openMessage(id) {
    const m = data.messages.find((x) => x.id === id);
    if (!m) return;
    m.unread = false;
    const row = listEl.querySelector(`button[data-mail="${id}"]`);
    listEl.querySelectorAll('.mail-row').forEach((b) => b.removeAttribute('aria-current'));
    if (row) {
      row.setAttribute('aria-current', 'true');
      row.classList.remove('unread');
    }
    document.getElementById('inbox-count').textContent = String(data.messages.filter((x) => x.unread).length);
    document.getElementById('inbox-sub').textContent = `${data.messages.length} conversations · ${data.messages.filter((x) => x.unread).length} unread`;

    document.title = `${m.subject} — Northwind Mail`;
    readingEl.innerHTML = `
      <article class="reading-inner">
        <header class="thread-head">
          <span class="avatar" style="background:${esc(m.color)}" aria-hidden="true">${esc(m.initials)}</span>
          <div>
            <h2>${esc(m.subject)}</h2>
            <div class="thread-meta"><strong>${esc(m.from)}</strong> &lt;${esc(m.email)}&gt; · to ${esc(data.user.email)}</div>
          </div>
        </header>
        <div class="thread-body">
          ${m.body.map((p) => `<p>${esc(p)}</p>`).join('')}
          ${m.invoice ? invoiceHtml(m) : ''}
          <div class="thread-sign">${esc(m.signoff)}</div>
        </div>
      </article>`;

    const schedule = readingEl.querySelector('button[data-action="schedule"]');
    if (schedule) schedule.addEventListener('click', () => setReminder(m));
  }

  function setReminder(m) {
    const foot = document.getElementById('invoice-foot');
    if (!foot) return;
    foot.innerHTML = `
      <span class="hint">Reminder saved in Savvy</span>
      <span class="reminder-set" role="status" aria-label="Reminder set for Friday at 09:00 — verified"><span class="tick">${TICK}</span>Reminder set · Fri 09:00</span>`;
    const row = listEl.querySelector(`button[data-mail="${m.id}"] .row-meta`);
    if (row && !row.querySelector('[data-chip="reminder"]')) {
      const chip = document.createElement('span');
      chip.className = 'tag';
      chip.dataset.chip = 'reminder';
      chip.textContent = 'Reminder set';
      row.appendChild(chip);
    }
  }

  renderList();
  window.NorthwindMail = { openMessage };
})();
