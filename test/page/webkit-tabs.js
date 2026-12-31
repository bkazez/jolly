// The four tabs by swipe, finger and trackpad: @, #, Jobs, CI in order and back, never stealing a drag that belongs to
// a player, a graph or something that scrolls across. Runs in WebKit and, through swipe.js, in Chrome.
const out = [];
const check = (what, ok, detail = '') => out.push([`${innerWidth} px: ${what}`, !!ok, typeof detail === 'string' ? detail : JSON.stringify(detail)]);
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const split = matchMedia('(min-width: 1100px)').matches;
const tab = () => (split ? `${state.room === FOR_YOU ? '@' : '#'}+${state.side === 'active' ? 'Jobs' : 'CI'}`
  : (state.view === 'active' ? 'Jobs' : (state.view === 'ci' ? 'CI' : (state.room === FOR_YOU ? '@' : '#'))));
const VIEW = { '@': 'stream', '#': 'stream', Jobs: 'active-view', CI: 'ci-view' };
const at = (name) => $(VIEW[name]);
const go = async (name) => {
  if (name === 'Jobs') openActive(); else if (name === 'CI') openCi(); else openRoom(name === '@' ? FOR_YOU : state.lastRoom || getRooms(activePosts())[1].name, { type: false });
  await wait(60);
};
const settled = async () => { for (let i = 0; i < 60; i++) { await wait(25); if (!document.querySelector('.next-tab')) return; } };
const mid = [];
// Mac WebKit has no Touch, so a touch here is a plain event carrying the fields the page reads.
const swipe = async (el, dx, dy = 0) => {
  const box = el.getBoundingClientRect(), x0 = dx < 0 ? Math.min(box.right, innerWidth) - 40 : Math.max(box.left, 0) + 40, y0 = 320;
  let taken = 0;
  const fire = (type, x, y) => {
    const ev = new Event(type, { bubbles: true, cancelable: true }), t = { identifier: 1, clientX: x, clientY: y };
    Object.defineProperty(ev, 'touches', { value: type === 'touchend' ? [] : [t] });
    Object.defineProperty(ev, 'changedTouches', { value: [t] });
    el.dispatchEvent(ev);
    if (ev.defaultPrevented) taken++;
  };
  fire('touchstart', x0, y0);
  for (let i = 1; i <= 6; i++) { await wait(16); fire('touchmove', x0 + (dx * i) / 6, y0 + (dy * i) / 6); }
  const next = document.querySelector('.next-tab');
  if (next) {
    const r = next.getBoundingClientRect();
    mid.push({ words: next.textContent.trim().length, left: Math.round(r.left), width: Math.round(r.width), page: document.documentElement.scrollWidth });
  }
  fire('touchend', x0 + dx, y0 + dy);
  await settled();
  return { tab: tab(), taken };
};
const push = async (el, deltas) => {
  let taken = 0;
  for (const [deltaX, deltaY] of deltas) {
    const ev = new WheelEvent('wheel', { deltaX, deltaY, bubbles: true, cancelable: true });
    el.dispatchEvent(ev);
    if (ev.defaultPrevented) taken++;
    await wait(12);
  }
  await wait(160);
  await settled();
  return { tab: tab(), taken };
};
// One push of two fingers, then the tail the trackpad goes on sending after they lift.
const flick = (sign) => [4, 12, 26, 40, 48, 44, 36, 30, 24, 19, 15, 12, 9, 7, 5, 4, 3, 2, 1, 1].map((v) => [sign * v, 0]);
const far = () => Math.round((split ? innerWidth / 2 : innerWidth) * 0.6);

const walks = split
  ? [[['@', 'CI'], '@', [[1, '#+CI'], [-1, '@+CI']]], [['@', 'Jobs'], 'Jobs', [[1, '@+CI'], [-1, '@+Jobs']]]]
  : [[['@'], '@', [[1, '#'], [1, 'Jobs'], [1, 'CI'], [-1, 'Jobs'], [-1, '#'], [-1, '@']]]];
for (const [how, act] of [['finger', (el, s) => swipe(el, -s * far())], ['trackpad', (el, s) => push(el, flick(s))]]) {
  for (const [start, from, steps] of walks) {
    for (const s of start) await go(s);
    const seen = [];
    let here = from;
    for (const [s, want] of steps) {
      const r = await act(at(here), s);
      seen.push([r.tab, want]);
      here = split ? (VIEW[from] === 'stream' ? r.tab.split('+')[0] : r.tab.split('+')[1]) : r.tab;
      if (!VIEW[here]) break;
    }
    check(`${how}: swipes walk the tabs in order and back, one tab each`, seen.length === steps.length && seen.every(([a, b]) => a === b), seen);
  }
}
check('the tab coming in shows its own content, and the page never grows wider', mid.length > 0 && mid.every((m) => m.words > 0 && m.page <= innerWidth), mid);
check('nothing of a swipe is left behind', !document.querySelector('.next-tab') && ['chat-pane', 'active-pane', 'ci-pane', 'stream', 'active-view', 'ci-view'].every((id) => !$(id).style.transform && !$(id).style.clipPath && document.querySelectorAll(`#${id}`).length === 1));

await go('CI'); await go('@');
const first = tab();
check('a swipe past the first tab stays there', (await swipe(at('@'), far())).tab === first, tab());
await go('CI');
const last = tab();
check('a swipe past the last tab stays there', (await swipe(at('CI'), -far())).tab === last, tab());

const keep = async (name, make) => {
  await go(name);
  const box = document.createElement('div');
  box.innerHTML = make;
  at(name).prepend(box);
  at(name).scrollTop = 0;
  const here = tab(), el = box.querySelector('[data-t]');
  const finger = await swipe(el, -far()), back = await swipe(el, far()), pad = await push(el, flick(1)), pad2 = await push(el, flick(-1));
  box.remove();
  return { ok: [finger, back, pad, pad2].every((r) => r.tab === here && r.taken === 0), here, finger, back, pad, pad2 };
};
for (const [what, name, html] of [
  ['a player', '@', '<div class="mix-bar"><span data-t>x</span></div>'],
  ['a player in CI', 'CI', '<div class="mix-bar"><span data-t>x</span></div>'],
  ['the Jobs graph', 'Jobs', '<div class="ag-plot" data-ag-plot><span data-t>x</span></div>'],
  ['a queue grip', 'Jobs', '<span data-drag-handle data-t>x</span>'],
  ['a table that scrolls across', '#', '<div style="overflow-x:auto;width:200px"><div data-t style="width:900px">x</div></div>'],
]) {
  const r = await keep(name, html);
  check(`a drag on ${what} is left alone`, r.ok, r);
}
await go('Jobs');
const here = tab();
const slant = await swipe(at('Jobs'), -150, 200), down = await push(at('Jobs'), [[2, 20], [6, 40], [9, 40], [6, 30], [30, 20], [2, 9]]);
check('a scroll up or down that drifts sideways stays on the tab', slant.tab === here && slant.taken === 0 && down.tab === here && down.taken === 0, { slant, down });
check('a short push springs back', (await push(at('Jobs'), [[-6, 0], [-12, 0], [-14, 0], [-6, 0]])).tab === here, tab());
const twice = await push(at('Jobs'), split ? flick(1).slice(0, 14) : flick(-1).slice(0, 14));
const again = await push(at(split ? 'CI' : '#'), split ? flick(-1) : flick(-1));
check('a second push moves one more tab', split ? twice.tab.endsWith('CI') && again.tab.endsWith('Jobs') : twice.tab === '#' && again.tab === '@', { twice, again });
await go('@');
return out;
