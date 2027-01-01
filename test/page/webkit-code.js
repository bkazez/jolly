// Quoted code in a folded post: every line readable without opening it, in a fixed-width face, with no fill behind it.
// Runs in WebKit and, through code.js, in Chrome, light and dark.
const out = [];
const dark = matchMedia('(prefers-color-scheme: dark)').matches;
const check = (what, ok, detail = '') => out.push([`${innerWidth} px ${dark ? 'dark' : 'light'}: ${what}`, !!ok, JSON.stringify(detail)]);
openRoom('quotes', { type: false });
await new Promise((r) => setTimeout(r, 400));
const pre = document.querySelector('#msgs .msg-body pre'), body = pre.closest('.msg-body'), code = pre.firstElementChild;
const inline = body.querySelector('p code');
const box = pre.getBoundingClientRect(), shown = body.getBoundingClientRect();
const folded = body.classList.contains('is-clamped');
const FADE = 36;
check('the post is folded, and its quoted file is whole above the fade', folded && box.bottom <= shown.bottom - FADE,
  { folded, codeEnds: box.bottom - shown.top, postShows: shown.height });
check('no line of it runs out of sight sideways', pre.scrollWidth <= pre.clientWidth && box.right <= innerWidth, { text: pre.scrollWidth, room: pre.clientWidth });
const fills = [];
for (const start of [code, inline]) {
  for (let el = start; el !== document.body; el = el.parentElement) {
    const bg = getComputedStyle(el).backgroundColor;
    if (bg !== 'rgba(0, 0, 0, 0)' && bg !== getComputedStyle(document.body).backgroundColor) fills.push(`${el.tagName}.${el.className} ${bg}`);
  }
}
check('nothing is filled behind quoted code or code in a sentence', !fills.length, fills);
const light = (css) => css.match(/[\d.]+/g).slice(0, 3).map((v) => v / 255).map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
  .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
const [lo, hi] = [light(getComputedStyle(code).color), light(getComputedStyle(document.body).backgroundColor)].sort((a, b) => a - b);
const contrast = (hi + 0.05) / (lo + 0.05);
check('its text stands out from the page', contrast >= 7, { contrast });
const width = (text) => { const s = document.createElement('span'); s.textContent = text; code.append(s); const w = s.getBoundingClientRect().width; s.remove(); return w; };
check('it is set in a fixed-width face', Math.abs(width('iiiiiiii') - width('MMMMMMMM')) < 0.5, getComputedStyle(code).fontFamily);
return out;
