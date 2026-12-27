const APP = 'chat';
let S = null;
const STATUS_LABELS = { online: 'Online', away: 'Away', dnd: 'Do not disturb' };

async function act(type, payload) {
  S = await api(APP, type, payload);
  render();
}

function renderSidebar() {
  byId('channels').innerHTML = S.channels.map((c) =>
    `<div class="item ${S.channel === c ? 'active' : ''}" onclick="act('set_channel',{channel:'${c}'})">` +
    `<span>#${esc(c)}</span></div>`).join('');
  byId('status-buttons').innerHTML = Object.entries(STATUS_LABELS).map(([k, label]) =>
    `<button class="btn small ${S.status === k ? 'active' : ''}" onclick="act('set_status',{status:'${k}'})">${label}</button>`).join('');
  byId('status-pill').textContent = 'Status: ' + STATUS_LABELS[S.status];
}

function renderMessages() {
  const msgs = S.messages.filter((m) => m.channel === S.channel);
  byId('chat-header').innerHTML = `<h2>#${esc(S.channel)}</h2><span class="badge">${msgs.length} messages</span>`;
  byId('chat-messages').innerHTML = msgs.map((m) =>
    `<div class="chat-msg"><div class="head"><span class="author">${esc(m.author)}</span>` +
    `${m.pinned ? '<span class="badge amber">Pinned</span>' : ''}</div>` +
    `<div class="text">${esc(m.text)}</div>` +
    `<div class="msg-actions">` +
    `<button class="btn small" onclick="act('toggle_pin',{id:'${m.id}'})">${m.pinned ? 'Unpin' : 'Pin'}</button>` +
    `<button class="btn small" onclick="act('react',{id:'${m.id}',emoji:'thumbs_up'})">Thumbs up</button>` +
    `${m.own ? `<button class="btn small danger" onclick="act('delete',{id:'${m.id}'})">Delete</button>` : ''}` +
    `<span class="reactions">${m.reactions.map((r) => `<span class="badge blue">${esc(r === 'thumbs_up' ? 'Thumbs up' : r)}</span>`).join(' ')}</span>` +
    `</div></div>`).join('');
}

function send() {
  const input = byId('chat-input');
  const text = input.value;
  if (text.trim()) {
    input.value = '';
    act('send', { text });
  }
}

function render() {
  renderSidebar();
  renderMessages();
}

(async () => {
  S = await getState(APP);
  render();
  byId('chat-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') send();
  });
})();
