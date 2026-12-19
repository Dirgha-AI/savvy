/* Harbor Chat — synthetic demo fixture behaviour. No network, no dependencies. */
(() => {
  'use strict';
  const data = window.MOCK_HARBOR;
  const channelList = document.getElementById('channel-list');
  const bodyEl = document.getElementById('chat-body');
  let current = null;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
  }

  function renderChannels() {
    channelList.innerHTML = '';
    data.channels.forEach((ch) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ch-btn';
      btn.dataset.channel = ch.id;
      btn.setAttribute('aria-label', `Open channel #${ch.name}`);
      btn.innerHTML = `<span class="ch-hash" aria-hidden="true">#</span><span>${esc(ch.name)}</span>`;
      btn.addEventListener('click', () => select(ch.id));
      channelList.appendChild(btn);
    });
  }

  function select(id) {
    const ch = data.channels.find((c) => c.id === id);
    if (!ch) return;
    current = ch;
    channelList.querySelectorAll('.ch-btn').forEach((b) => {
      if (b.dataset.channel === id) b.setAttribute('aria-current', 'true');
      else b.removeAttribute('aria-current');
    });
    document.title = `#${ch.name} — Harbor Chat`;
    document.getElementById('chat-title').textContent = `#${ch.name}`;
    document.getElementById('chat-topic').textContent = ch.topic;
    document.getElementById('chat-members').textContent = `${ch.members} members`;
    document.getElementById('composer-hint').textContent = `Message #${ch.name}`;

    const messages = data.messages[id] || [];
    bodyEl.innerHTML = `<div class="day-sep">Today</div>` + messages.map((m) => `
      <article class="msg">
        <span class="avatar" style="background:${esc(m.color)}" aria-hidden="true">${esc(m.initials)}</span>
        <div>
          <div class="msg-head">
            <span class="who">${esc(m.who)}</span>
            ${m.bot ? '<span class="bot-tag">BOT</span>' : ''}
            <span class="time">${esc(m.time)}</span>
          </div>
          <div class="msg-text">${esc(m.text)}</div>
          ${m.code ? `<div class="msg-code">${esc(m.code)}</div>` : ''}
        </div>
      </article>`).join('');

    const note = document.getElementById('chat-note');
    if (id === 'staging') {
      note.innerHTML = `<span class="tag">Pinned</span><span class="note-text">Release build 4821 lives here until Friday.</span>`;
    } else {
      note.innerHTML = '';
    }
  }

  renderChannels();
  select(data.defaultChannel);
  window.HarborChat = { select, current: () => current && current.id };
})();
