// The phone's CI tab in WebKit: each project's name and one status, nothing else until a tap, with long real names.
const frame = () => new Promise((r) => setTimeout(r, 60));
document.getElementById('ci-tab').click();
for (let i = 0; i < 50 && !document.querySelector('#ci-view .ci-row'); i++) await frame();
const view = document.getElementById('ci-view');
const shown = (el) => el.getClientRects().length > 0;
const longNames = ['Uithuizen (Hammerschmidt / Lehrer)', 'Vlieland 1 (Elgar / Lorbeer / Schubert)', 'LAF Concert — Mondonville (A facie Domini)'];
const saved = DATA.ci.projects.map((p) => p.name);
longNames.forEach((n, i) => { if (DATA.ci.projects[i]) DATA.ci.projects[i].name = n; });
renderCi();
const read = () => [...view.querySelectorAll('.ci-row')].map((row) => {
  const n = row.querySelector('.ci-proj-name').getBoundingClientRect(), s = row.querySelector('.ci-col-state').getBoundingClientRect();
  const text = [...row.querySelectorAll('*')].filter((el) => shown(el) && [...el.childNodes].some((c) => c.nodeType === 3 && c.nodeValue.trim())).map((el) => el.textContent.trim());
  return { text, h: Math.round(row.getBoundingClientRect().height), apart: Math.round(s.left - n.right), left: Math.round(n.left), right: Math.round(s.right) };
});
const rows = read();
const out = [];
out.push(['phone CI tab: every closed row reads as a name and one status, nothing more', rows.length > 0 && rows.every((r) => r.text.length === 2), JSON.stringify(rows)]);
out.push(['phone CI tab: no heading, counts or buttons above the list',
  !['.ci-head', '.ci-col-head'].some((s) => shown(view.querySelector(s))) && [...view.querySelectorAll('button')].filter(shown).every((b) => b.classList.contains('ci-summary')), '']);
out.push(['phone CI tab: long names stay clear of the status, on the same two edges, 44 px or taller, with no sideways scroll',
  rows.every((r) => r.apart >= 8 && r.left === rows[0].left && r.right === rows[0].right && r.h >= 44) && view.scrollWidth <= view.clientWidth + 1, JSON.stringify(rows)]);
const first = view.querySelector('.ci-row');
first.querySelector('.ci-summary').click();
await frame();
out.push(['phone CI tab: a tap opens that project alone, with its details and actions',
  shown(first.querySelector('.ci-detail')) && shown(first.querySelector('.ci-proj-sub')) && !!first.querySelector('[data-ci-run]')
  && read().slice(1).every((r) => r.text.length === 2), first.innerText]);
const stacked = [...first.querySelectorAll('.ci-sentinel-head')].filter(shown).map((h) => {
  const n = h.querySelector('.ci-sentinel-labels').getBoundingClientRect(), b = h.querySelector('.ci-sentinel-right').getBoundingClientRect();
  return [Math.round(n.bottom), Math.round(b.top), Math.round(n.width), Math.round(h.clientWidth)];
});
out.push(['phone CI tab: an opened mix has its name on a line of its own above its buttons, and no commit, runner or dead button shows',
  stacked.length > 0 && stacked.every(([bottom, top, w, all]) => top >= bottom && w === all)
  && ![...first.querySelectorAll('.ci-build, .ci-actions button:disabled')].some(shown) && !/[A-Z][a-z]{2} \d+ ago/.test(first.innerText), JSON.stringify(stacked)]);
const guitar = DATA.ci.projects.find((p) => p.sentinels?.some((m) => m.playable)), mix = guitar.sentinels.find((m) => m.playable);
mix.stem_lead_url = `${mix.audio_url}?solo`; mix.stem_residual_url = `${mix.audio_url}?rest`;
const wasOpen = ciUi.expanded.has(guitar.slug);
ciUi.expanded.add(guitar.slug);
renderCi();
const mixRow = view.querySelector(`.ci-row[data-ci-slug="${guitar.slug}"] .ci-sentinel-row.mix`), menu = mixRow.querySelector('.ci-takes'), menuBtn = mixRow.querySelector('.ci-takes-open');
mixRow.scrollIntoView({ block: 'center' });
const stood = mixRow.getBoundingClientRect();
menuBtn.click();
await frame();
const m = menu.getBoundingClientRect(), b = menuBtn.getBoundingClientRect(), stands = mixRow.getBoundingClientRect();
out.push(['phone CI tab: the other takes open beside their button, inside the screen, and move nothing (#420)',
  menu.matches(':popover-open') && Math.min(Math.abs(m.top - b.bottom), Math.abs(b.top - m.bottom)) <= 8 && m.left >= 0 && m.right <= innerWidth && Math.abs(m.left - b.left) <= 130
  && stood.top === stands.top && stood.height === stands.height, JSON.stringify([m, b])]);
menu.hidePopover();
if (!wasOpen) ciUi.expanded.delete(guitar.slug);
renderCi();
first.querySelector('.ci-summary').click();
await frame();
out.push(['phone CI tab: a second tap closes it again', read().every((r) => r.text.length === 2), '']);
saved.forEach((n, i) => { DATA.ci.projects[i].name = n; });
renderCi();
return out;
