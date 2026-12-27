const APP = 'files';
let S = null;
const FOLDER_NAMES = { home: 'Home', reports: 'Reports', invoices: 'Invoices', design: 'Design' };

async function act(type, payload) {
  S = await api(APP, type, payload);
  render();
}

function folderLabel(name) {
  return FOLDER_NAMES[name] || name;
}

function renderFolders() {
  byId('folders').innerHTML = S.folders.map((f) =>
    `<div class="item ${S.folder === f ? 'active' : ''}" onclick="act('open_folder',{folder:'${f}'})">` +
    `<span>${esc(folderLabel(f))}</span><span class="muted">${S.files.filter((x) => x.folder === f).length}</span></div>`).join('');
}

function renderPanel(sel) {
  if (!S.panel) return '';
  if (S.panel === 'rename' && sel) {
    return `<div class="panel"><span class="panel-label">Rename <b>${esc(sel.name)}</b> to</span>` +
      `<input id="rename-input" class="grow" type="text" placeholder="New file name" />` +
      `<button class="btn primary" onclick="doRename('${sel.id}')">Save Name</button>` +
      `<button class="btn" onclick="act('cancel_panel')">Cancel</button></div>`;
  }
  if (S.panel === 'move' && sel) {
    const targets = S.folders.filter((f) => f !== sel.folder).map((f) =>
      `<button class="btn" onclick="act('move',{id:'${sel.id}',folder:'${f}'})">${esc(folderLabel(f))}</button>`).join('');
    return `<div class="panel"><span class="panel-label">Move <b>${esc(sel.name)}</b> to</span>${targets}` +
      `<button class="btn" onclick="act('cancel_panel')">Cancel</button></div>`;
  }
  if (S.panel === 'new_folder') {
    return `<div class="panel"><span class="panel-label">New folder name</span>` +
      `<input id="new-folder-input" class="grow" type="text" placeholder="Folder name" />` +
      `<button class="btn primary" onclick="doCreateFolder()">Create Folder</button>` +
      `<button class="btn" onclick="act('cancel_panel')">Cancel</button></div>`;
  }
  return '';
}

function renderMain() {
  const files = S.files.filter((f) => f.folder === S.folder);
  const sel = S.files.find((f) => f.id === S.selected) || null;
  const rows = files.length
    ? files.map((f) =>
      `<tr class="row ${S.selected === f.id ? 'selected' : ''}" onclick="act('select_file',{id:'${f.id}'})">` +
      `<td class="name">${f.starred ? '★ ' : ''}${esc(f.name)}</td><td>${esc(f.size)}</td><td>${esc(f.modified)}</td>` +
      `<td>${f.shared ? '<span class="badge green">Shared</span>' : '<span class="badge">Private</span>'}</td></tr>`).join('')
    : '<tr><td colspan="4" class="muted" style="padding:18px">This folder is empty</td></tr>';
  byId('files-main').innerHTML =
    `<div class="files-toolbar">` +
    `<div class="crumb">${esc(folderLabel(S.folder))}</div>` +
    `<button class="btn" onclick="act('start_new_folder')">New Folder</button>` +
    `<button class="btn" ${sel ? '' : 'disabled'} onclick="act('start_rename',{id:'${sel ? sel.id : ''}'})">Rename</button>` +
    `<button class="btn" ${sel ? '' : 'disabled'} onclick="act('start_move',{id:'${sel ? sel.id : ''}'})">Move</button>` +
    `<button class="btn" ${sel ? '' : 'disabled'} onclick="act('toggle_share',{id:'${sel ? sel.id : ''}'})">${sel && sel.shared ? 'Unshare' : 'Share'}</button>` +
    `<button class="btn" ${sel ? '' : 'disabled'} onclick="act('toggle_star',{id:'${sel ? sel.id : ''}'})">${sel && sel.starred ? 'Unstar' : 'Star'}</button>` +
    `<button class="btn danger" ${sel ? '' : 'disabled'} onclick="act('delete',{id:'${sel ? sel.id : ''}'})">Delete</button>` +
    `</div>` +
    `<table class="file-table"><thead><tr><th>Name</th><th>Size</th><th>Modified</th><th>Sharing</th></tr></thead>` +
    `<tbody>${rows}</tbody></table>` +
    renderPanel(sel);
}

function doRename(id) {
  act('rename', { id, name: byId('rename-input').value });
}

function doCreateFolder() {
  act('create_folder', { name: byId('new-folder-input').value });
}

function render() {
  renderFolders();
  renderMain();
}

(async () => {
  S = await getState(APP);
  render();
})();
