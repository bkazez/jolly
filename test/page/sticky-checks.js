// Column headers in Jobs and CI stay at the top of the tab while the rows scroll under them. Runs in WebKit and, through sticky.js, in Chrome.
const out = [];
const check = (what, ok, detail = '') => out.push([`${innerWidth} px: ${what}`, !!ok, typeof detail === 'string' ? detail : JSON.stringify(detail)]);
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (ok) => { for (let i = 0; i < 100 && !ok(); i++) await wait(50); };
const shown = (el) => el.getClientRects().length > 0;
const bars = [...document.querySelectorAll('.topbar')];
// The live refresh would put back the lists this check makes long.
refreshActive = async () => {}; refreshCi = async () => {};

// Scrolls until half of the rows under this header have gone past, and reads what is at the top of the tab.
const scrolledPast = async (view, find) => {
  // The rows are the list after the header or, on the CI page, the header's own siblings up to the next header.
  const list = () => {
    const rows = [];
    for (let n = find().nextElementSibling; n && !n.matches('.simq-col-head'); n = n.nextElementSibling) {
      if (n.tagName === 'UL') return n.getBoundingClientRect();
      if (n.tagName === 'LI') rows.push(n.getBoundingClientRect());
    }
    const { left, top, width } = rows[0];
    return new DOMRect(left, top, width, rows.at(-1).bottom - top);
  };
  view.scrollTop = 0;
  await wait(60);
  const top = () => view.getBoundingClientRect().top;
  view.scrollTop = list().top - top() + list().height / 2;
  await wait(120);
  const head = find(), h = head.getBoundingClientRect(), l = list();
  const bar = Math.max(...bars.map((b) => b.getBoundingClientRect().bottom));
  let covered = 0, points = 0;
  for (let y = Math.ceil(top()) + 1; y < h.bottom - 1; y += 3) {
    for (let x = h.left + 2; x < h.right - 2; x += 12) { points++; if (head.contains(document.elementFromPoint(x, y))) covered++; }
  }
  const ground = getComputedStyle(head).backgroundColor;
  return {
    past: Math.round(h.bottom - l.top), off: Math.round(h.top - top()), underBar: h.top >= bar - 1, covered: points > 0 && covered === points,
    solid: ground === getComputedStyle(document.body).backgroundColor && !/, 0\)|transparent/.test(ground), wide: Math.abs(h.width - l.width) <= 1,
    room: parseFloat(getComputedStyle(view).scrollPaddingTop) >= h.height, // a row brought into view stops below the header
  };
};
const good = (r) => r.past > 20 && Math.abs(r.off) <= 1 && r.underBar && r.covered && r.solid && r.wide && r.room;

const order = { ...DATA.orders[0] };
const now = new Date().toISOString();
DATA.orders = Array.from({ length: 50 }, (_, i) => ({ ...order, id: 800 + i, uid: `s-${i}`, title: `Row ${i}`, status: 'open', worker: '', created_at: now, updated_at: now }));
DATA.workers = Array.from({ length: 40 }, (_, i) => ({ name: `idle-${i}`, session: `w-idle-${i}`, cwd: `/tmp/idle-${i}`, host: 'homebase', state: 'idle', created_at: now }));
openActive();
renderWorkers();
await wait(100);
const jobs = $('active-view');
for (const [name, sec] of [['Tasks', '#active-tasks'], ['Agents', '#active-workers']]) {
  const r = await scrolledPast(jobs, () => jobs.querySelector(`${sec} .simq-col-head`));
  check(`the ${name} headers stay at the top of the scrolling list on a solid ground`, good(r), r);
}
const taskHead = () => jobs.querySelector('#active-tasks .simq-col-head');
await scrolledPast(jobs, taskHead);
const b = taskHead().querySelectorAll('.simq-sort-btn')[0], at = b.getBoundingClientRect();
const hit = document.elementFromPoint(at.left + at.width / 2, at.top + at.height / 2);
const listed = () => [...jobs.querySelectorAll('#active-tasks .order-row')].map((r) => r.dataset.order).join();
const orders = [listed()];
hit?.click(); await wait(80); orders.push(listed());
taskHead().querySelectorAll('.simq-sort-btn')[0].click(); await wait(80); orders.push(listed());
check('a tap on a header that is stuck still sorts', b.contains(hit) && orders[1] !== orders[2]);
check('a header is where it was before the page scrolls', (() => { jobs.scrollTop = 0; const h = taskHead().getBoundingClientRect(); return h.top > jobs.getBoundingClientRect().top + 20; })());

openCi();
await until(() => document.querySelector('#ci-view .ci-row'));
const ci = $('ci-view'), ciHeads = [...ci.querySelectorAll('.ci-list > .simq-col-head')].filter(shown);
for (const h of ciHeads) { const row = h.nextElementSibling; row.after(...Array.from({ length: 50 }, () => row.cloneNode(true))); }
check('the CI page has headings to keep', ciHeads.length > 1, ciHeads.length);
for (const h of ciHeads) {
  const r = await scrolledPast(ci, () => h);
  check(`the CI heading "${h.textContent.trim()}" stays at the top while its own rows scroll, over the heading before it`, good(r), r);
}
return out;
