const APP = 'settings';
let S = null;

const GROUPS = [
  { key: 'notifications', label: 'Notifications', options: [['true', 'On'], ['false', 'Off']], bool: true },
  { key: 'theme', label: 'Theme', options: [['light', 'Light'], ['dark', 'Dark']] },
  { key: 'timezone', label: 'Timezone', options: [['UTC', 'UTC'], ['Asia/Kolkata', 'Asia/Kolkata'], ['Europe/Amsterdam', 'Europe/Amsterdam'], ['America/New_York', 'America/New_York']] },
  { key: 'two_factor', label: 'Two-factor authentication', options: [['true', 'On'], ['false', 'Off']], bool: true },
  { key: 'auto_update', label: 'Automatic updates', options: [['true', 'On'], ['false', 'Off']], bool: true },
  { key: 'language', label: 'Language', options: [['English', 'English'], ['Deutsch', 'Deutsch'], ['Français', 'Français']] },
];

async function act(type, payload) {
  S = await api(APP, type, payload);
  render();
}

function setDraft(key, rawValue, isBool) {
  const value = isBool ? rawValue === 'true' : rawValue;
  act('set_draft', { key, value });
}

function render() {
  byId('settings-form').innerHTML = GROUPS.map((g) => {
    const current = String(S.draft[g.key]);
    const buttons = g.options.map(([val, label]) =>
      `<button class="btn ${current === val ? 'active' : ''}" onclick="setDraft('${g.key}','${val}',${g.bool ? 'true' : 'false'})">${label}</button>`).join('');
    return `<div class="settings-card"><div class="label">${g.label}</div><div class="seg">${buttons}</div></div>`;
  }).join('');
  const dirty = JSON.stringify(S.draft) !== JSON.stringify(S.settings);
  byId('save-state').textContent = dirty ? 'Unsaved changes' : 'Saved';
  byId('save-state').className = 'state' + (dirty ? '' : ' saved');
}

(async () => {
  S = await getState(APP);
  render();
})();
