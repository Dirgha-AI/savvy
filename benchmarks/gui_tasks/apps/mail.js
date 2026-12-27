const APP = 'mail';
let S = null;

async function act(type, payload) {
  S = await api(APP, type, payload);
  render();
}

function renderFolders() {
  const counts = {
    inbox: S.messages.filter((m) => m.folder === 'inbox').length,
    starred: S.messages.filter((m) => m.starred).length,
    sent: S.sent.length,
    archive: S.messages.filter((m) => m.folder === 'archive').length,
  };
  const items = [['inbox', 'Inbox'], ['starred', 'Starred'], ['sent', 'Sent'], ['archive', 'Archive']];
  byId('folders').innerHTML = items.map(([k, label]) =>
    `<div class="item ${S.folder === k ? 'active' : ''}" onclick="act('set_folder',{folder:'${k}'})">` +
    `<span>${label}</span><span class="muted">${counts[k]}</span></div>`).join('');
}

function renderList() {
  if (S.folder === 'sent') {
    byId('message-list').innerHTML = S.sent.length
      ? S.sent.map((m) =>
        `<div class="msg-row"><div><div class="from">To: ${esc(m.to)}</div>` +
        `<div class="subject">${esc(m.subject)}</div><div class="preview">${esc(m.body)}</div></div></div>`).join('')
      : '<div style="padding:16px" class="muted">No sent messages</div>';
    return;
  }
  const msgs = S.folder === 'starred'
    ? S.messages.filter((m) => m.starred)
    : S.messages.filter((m) => m.folder === S.folder);
  byId('message-list').innerHTML = msgs.length
    ? msgs.map((m) =>
      `<div class="msg-row ${S.open_id === m.id ? 'active' : ''}" onclick="act('open_message',{id:'${m.id}'})">` +
      `<div class="dot ${m.read ? 'read' : ''}"></div><div><div class="from">${esc(m.from)}</div>` +
      `<div class="subject">${esc(m.subject)}</div><div class="preview">${esc(m.preview)}</div></div>` +
      `<div class="star ${m.starred ? 'on' : ''}">${m.starred ? '★' : '☆'}</div></div>`).join('')
    : '<div style="padding:16px" class="muted">No messages in this folder</div>';
}

function renderReading() {
  const m = S.messages.find((x) => x.id === S.open_id);
  if (!m) {
    byId('reading').innerHTML = '<div class="muted">Select a message to read it.</div>';
    return;
  }
  let html = `<h2>${esc(m.subject)}</h2>` +
    `<div class="meta">From ${esc(m.from)} &lt;${esc(m.email)}&gt; · ${esc(m.label)}</div>` +
    `<div class="body">${esc(m.body)}</div>` +
    `<div class="actions">` +
    `<button class="btn" onclick="act('toggle_star',{id:'${m.id}'})">${m.starred ? 'Unstar' : 'Star'}</button>` +
    `<button class="btn" onclick="act('archive',{id:'${m.id}'})">Archive</button>` +
    `<button class="btn" onclick="act('open_reply',{id:'${m.id}'})">Reply</button>` +
    `<button class="btn danger" onclick="act('delete',{id:'${m.id}'})">Delete</button>` +
    `</div>`;
  if (S.reply_to === m.id) {
    html += `<div class="reply-box"><label class="field" for="reply-body">Reply to ${esc(m.from)}</label>` +
      `<textarea id="reply-body" rows="3" placeholder="Write your reply"></textarea>` +
      `<div style="margin-top:10px;display:flex;gap:8px">` +
      `<button class="btn primary" onclick="sendReply('${m.id}')">Send Reply</button>` +
      `<button class="btn" onclick="act('cancel_reply')">Cancel</button></div></div>`;
  }
  byId('reading').innerHTML = html;
}

function renderCompose() {
  const panel = byId('compose-panel');
  if (!S.compose) {
    panel.className = 'compose-panel hidden';
    panel.innerHTML = '';
    return;
  }
  panel.className = 'compose-panel';
  panel.innerHTML = `<h3>New Message</h3>` +
    `<label class="field" for="compose-to">To</label><input id="compose-to" type="text" placeholder="name@example.com" />` +
    `<label class="field" for="compose-subject">Subject</label><input id="compose-subject" type="text" placeholder="Subject" />` +
    `<label class="field" for="compose-body">Body</label><textarea id="compose-body" rows="4" placeholder="Write your message"></textarea>` +
    `<div class="row"><button class="btn" onclick="act('cancel_compose')">Cancel</button>` +
    `<button class="btn primary" onclick="sendNew()">Send</button></div>`;
}

function sendNew() {
  act('send_new', {
    to: byId('compose-to').value,
    subject: byId('compose-subject').value,
    body: byId('compose-body').value,
  });
}

function sendReply(id) {
  act('send_reply', { id, body: byId('reply-body').value });
}

function render() {
  renderFolders();
  renderList();
  renderReading();
  renderCompose();
}

(async () => {
  S = await getState(APP);
  render();
})();
