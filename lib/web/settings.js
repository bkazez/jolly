const computerName = (host) => DATA.computers?.[host] || host;
function hostLabel(host) {
  const h = String(host || '').trim();
  if (!h) return '';
  const custom = DATA.computers?.[h];
  if (custom && custom !== h) return custom;
  if (/macbook/i.test(h)) return 'laptop';
  return h;
}

function isNonHomebaseHost(host) {
  const h = String(host || '').trim().toLowerCase();
  return !!h && !h.startsWith('homebase');
}

const SETTINGS = [
  ['Workers', [
    ['team', 'Workers per job'],
  ]],
  ['Context', [
    ['full_k', 'Claude agent is full at, tokens', 'k'],
    ['agy_full_k', 'Agy agent is full at, tokens', 'k'],
  ]],
];
// Drawn when it opens, never on a refresh: that would take the field away from under his typing.
function renderSettings() {
  const row = (key, label, field, unit = '') => `<label><span>${esc(label)}</span><span class="box${key.startsWith('computer:') ? ' name' : ''}"><input data-key="${esc(key)}" ${field}>${unit}</span></label>`;
  $('settings').innerHTML = `<h2>Computers</h2>${Object.entries(DATA.computers).map(([host, name]) =>
    row(`computer:${host}`, host, `type="text" maxlength="30" autocomplete="off" placeholder="Name" value="${name === host ? '' : esc(name)}"`)).join('')}`
    + SETTINGS.map(([title, rows]) => `<h2>${title}</h2>${rows.map(([key, label, unit]) => {
      const { value, original, min, max } = DATA.limits[key];
      return row(key, label, `type="number" inputmode="numeric" min="${min}" max="${max}" placeholder="${original}" value="${value}"`, unit);
    }).join('')}`).join('') + '<div id="room-settings"></div>';
  renderRoomSettings();
}
function renderRoomSettings(asking = '') {
  const names = getRooms(activePosts()).slice(1).map((r) => r.name).sort((a, b) => a.localeCompare(b));
  const line = (name, button, label) => `<div class="room-line"><span>#${esc(name)}</span><button type="button" class="btn" data-${button}="${esc(name)}" aria-label="${label} #${esc(name)}">${label}</button></div>`;
  const ask = (name) => {
    const n = activePosts().filter((p) => p.channel === name).length;
    return `<div class="room-ask" role="group" aria-label="Remove #${esc(name)}"><b>Remove #${esc(name)}?</b>
      ${n ? `<select id="room-into" aria-label="Its messages"><option value="">Hide its ${n} message${n > 1 ? 's' : ''}</option>${names.filter((o) => o !== name).map((o) => `<option value="${esc(o)}">Move ${n > 1 ? 'them' : 'it'} to #${esc(o)}</option>`).join('')}</select>` : ''}
      <div class="room-form-actions"><button type="button" class="btn" data-keep>Cancel</button><button type="button" class="btn primary" data-remove-now="${esc(name)}">Remove</button></div></div>`;
  };
  $('room-settings').innerHTML = `<h2>Rooms</h2>${names.map((name) => (name === asking ? ask(name)
    : name === DATA.home ? `<div class="room-line"><span>#${esc(name)}</span></div>` : line(name, 'remove', 'Remove'))).join('')}`
    + (DATA.removed?.length ? `<h2>Removed rooms</h2>${DATA.removed.map((name) => line(name, 'restore', 'Bring back')).join('')}` : '');
  $('room-settings').querySelector('[data-remove-now]')?.focus();
}
async function changeRoom(change) {
  try {
    const r = await fetch('/api/boards', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(change) });
    if (!r.ok) throw new Error((await r.json()).error);
    await refresh();
    renderRoomSettings();
  } catch (e) {
    $('room-settings').querySelector('.wrong')?.remove();
    $('room-settings').insertAdjacentHTML('afterbegin', `<div class="wrong" role="alert">${esc(e instanceof TypeError ? 'Not saved: the board can’t be reached' : e.message)}</div>`);
  }
}
async function saveSetting(input) {
  const label = input.closest('label'), say = (text) => {
    if (label.nextElementSibling?.matches('.wrong')) label.nextElementSibling.remove();
    if (text) label.insertAdjacentHTML('afterend', `<div class="wrong" role="alert">${esc(text)}</div>`);
  };
  // A number field that holds letters reads as empty, which would mean "the original".
  if (input.validity.badInput) { say('Numbers only'); return; }
  try {
    const r = await fetch('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key: input.dataset.key, value: input.value }) });
    if (!r.ok) { say((await r.json()).error); return; }
    say('');
    if (input.type === 'number' && !input.value) input.value = input.placeholder;
    await refresh();
  } catch { say('Not saved: the board can’t be reached'); }
}
