/* Signet Files — synthetic demo fixture behaviour. No network, no dependencies. */
(() => {
  'use strict';
  const data = window.MOCK_SIGNET;
  const rowsEl = document.getElementById('file-rows');
  const panelEl = document.getElementById('share-panel');
  let selected = null;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
  }
  function badge(file) {
    return `<span class="file-badge" style="background:${file.tint};color:${file.color}" aria-hidden="true">${esc(file.kind)}</span>`;
  }

  function renderFiles() {
    rowsEl.innerHTML = '';
    data.files.forEach((f) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'file-row';
      btn.dataset.file = f.id;
      btn.setAttribute('aria-label', `Open ${f.name}`);
      btn.innerHTML = `
        <span class="file-name">${badge(f)}<span><span class="nm">${esc(f.name)}</span><span class="meta">${esc(f.meta)}</span></span></span>
        <span class="file-col">${esc(f.size)}</span>
        <span class="file-col">${esc(f.modified)}</span>
        <span class="file-col">${esc(f.owner)}</span>`;
      btn.addEventListener('click', () => select(f.id));
      rowsEl.appendChild(btn);
    });
  }

  function select(id) {
    const f = data.files.find((x) => x.id === id);
    if (!f) return;
    selected = f;
    rowsEl.querySelectorAll('.file-row').forEach((b) => {
      if (b.dataset.file === id) b.setAttribute('aria-current', 'true');
      else b.removeAttribute('aria-current');
    });
    document.title = `${f.name} — Signet Files`;
    panelEl.innerHTML = `
      <h2>Share file</h2>
      <div class="panel-file">
        ${badge(f)}
        <div><div class="nm">${esc(f.name)}</div><div class="meta">${esc(f.size)} · ${esc(f.meta)}</div></div>
      </div>
      <form id="share-form" novalidate>
        <div class="field">
          <label for="recipient">Recipient email</label>
          <input id="recipient" name="recipient" type="email" aria-label="Recipient email" placeholder="name@company.example" autocomplete="off">
          <div class="suggestions">${data.suggestions.map((s) => `<span class="suggestion">${esc(s)}</span>`).join('')}</div>
        </div>
        <div class="field">
          <label for="message">Message (optional)</label>
          <textarea id="message" name="message" aria-label="Message (optional)" placeholder="Here is the Q4 ledger for review."></textarea>
        </div>
        <div class="panel-actions">
          <button class="btn btn-primary" type="button" data-action="create-link" aria-label="Create share link">Create link</button>
        </div>
      </form>`;
    const create = panelEl.querySelector('button[data-action="create-link"]');
    if (create) create.addEventListener('click', () => createLink(f));
  }

  function createLink(f) {
    const input = document.getElementById('recipient');
    const recipient = (input && input.value || '').trim();
    const ok = /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(recipient);
    if (!ok) {
      if (input) input.focus();
      return;
    }
    panelEl.innerHTML = `
      <h2>Share file</h2>
      <div class="panel-file">
        ${badge(f)}
        <div><div class="nm">${esc(f.name)}</div><div class="meta">${esc(f.size)} · ${esc(f.meta)}</div></div>
      </div>
      <div class="link-created" role="status" aria-label="Link created for ${esc(recipient)} — verified">
        <strong>Link created for ${esc(recipient)}</strong>
        Anyone with the link can view this file. The link expires in 7 days.
        <div class="url">signet.example/s/7f3a9c2d</div>
      </div>`;
    const row = rowsEl.querySelector(`.file-row[data-file="${f.id}"] .file-name .meta`);
    if (row) row.textContent = 'Shared with ' + recipient;
  }

  renderFiles();
  window.SignetFiles = { select };
})();
