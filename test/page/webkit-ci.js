// The phone's CI tab in WebKit: each project's name, a word where somebody must act and its age, nothing else until a tap, with long real names.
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
  const n = row.querySelector('.ci-proj-name').getBoundingClientRect(), s = row.querySelector('.ci-when').getBoundingClientRect();
  const text = [...row.querySelectorAll('*')].filter((el) => shown(el) && [...el.childNodes].some((c) => c.nodeType === 3 && c.nodeValue.trim())).map((el) => el.textContent.trim());
  return { text, bare: text.length === (row.querySelector('.ci-proj-sub.bad') ? 3 : 2), h: Math.round(row.getBoundingClientRect().height), apart: Math.round(s.left - n.right), left: Math.round(n.left), right: Math.round(s.right) };
});
const rows = read();
const out = [];
out.push(['phone CI tab: every closed row reads as a name, a status only where somebody must act, and an age', rows.length > 0 && rows.every((r) => r.bare) && rows.some((r) => r.text.length === 2), JSON.stringify(rows)]);
out.push(['phone CI tab: a section heading stands first, with no Mixer row and no button but the one that starts fixes',
  view.querySelector('.ci-list').firstElementChild.matches('.simq-col-head') && ![...view.querySelectorAll('.is-cno')].some(shown) && [...view.querySelectorAll('button')].filter(shown).every((b) => b.classList.contains('ci-summary') || b.id === 'ci-sweep-btn'), '']);
out.push(['phone CI tab: long names stay clear of the age, on the same two edges, 44 px or taller, with no sideways scroll',
  rows.every((r) => r.apart >= 8 && r.left === rows[0].left && r.right === rows[0].right && r.h >= 44) && view.scrollWidth <= view.clientWidth + 1, JSON.stringify(rows)]);
const first = view.querySelector('.ci-row');
first.querySelector('.ci-summary').click();
await frame();
out.push(['phone CI tab: a tap opens that project alone, with its details and actions',
  shown(first.querySelector('.ci-facts')) && !!first.querySelector('[data-ci-run]')
  && read().slice(1).every((r) => r.bare), first.innerText]);
const stacked = [...first.querySelectorAll('.ci-sentinel-head')].filter(shown).map((h) => {
  const n = h.querySelector('.ci-name').getBoundingClientRect(), b = h.querySelector('.ci-sentinel-right').getBoundingClientRect();
  return [Math.round(n.bottom), Math.round(b.top), Math.round(h.clientWidth - n.width)];
});
out.push(['phone CI tab: an opened mix has its name on a line of its own above its buttons, no passed check, and no dead button shows',
  stacked.length > 0 && stacked.every(([bottom, top, short]) => top >= bottom && short === 0)
  && !/passed|details/i.test(first.innerText) && ![...first.querySelectorAll('.ci-actions button:disabled')].some(shown) && !/[A-Z][a-z]{2} \d+ ago/.test(first.innerText), JSON.stringify(stacked)]);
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
out.push(['phone CI tab: a second tap closes it again', read().every((r) => r.bare), '']);
saved.forEach((n, i) => { DATA.ci.projects[i].name = n; });
renderCi();
return out;
