async function api(app, type, payload) {
  const res = await fetch(`/api/${app}/action`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(Object.assign({ type }, payload || {})),
  });
  return await res.json();
}
async function getState(app) {
  const res = await fetch(`/api/${app}/state`);
  return await res.json();
}
function esc(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}
function byId(id) { return document.getElementById(id); }
