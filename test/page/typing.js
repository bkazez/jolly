// However the text box, the reply line or the keyboard changes the list's height, the newest message stays in view, and a line he scrolled back to does not move.
const puppeteer = require('puppeteer');
const base = process.argv[2];
let failed = 0;
const check = (label, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${label}${ok ? '' : `: ${JSON.stringify(detail)}`}`); if (!ok) failed = 1; };
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

(async () => {
  const browser = await puppeteer.launch({ headless: 'shell' });
  const run = async (screen, viewport) => {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport(viewport);
    await page.goto(base, { waitUntil: 'load' });
    const at = () => page.evaluate(() => { const s = document.querySelector('#stream'); return { gap: Math.round(s.scrollHeight - s.scrollTop - s.clientHeight), top: Math.round(s.scrollTop), height: s.clientHeight }; });
    const lines = async (n) => { for (let i = 0; i < n; i++) { await page.keyboard.type('more words'); await page.keyboard.down('Shift'); await page.keyboard.press('Enter'); await page.keyboard.up('Shift'); await pause(40); } await pause(150); };
    const empty = async () => { await page.evaluate(() => { const ta = document.querySelector('#msg-input'); ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true })); }); await pause(400); };
    const back = async (px) => { await page.evaluate((d) => { const s = document.querySelector('#stream'); s.scrollTop = s.scrollHeight - s.clientHeight - d; }, px); await pause(400); };
    await page.evaluate(() => openRoom('long', { type: false })); await pause(500);
    await page.focus('#msg-input');
    const start = await at(); await lines(6); const tall = await at();
    check(`${screen}: the list stays at the end while the text box grows`, start.gap < 3 && tall.height < start.height - 40 && tall.gap < 3, { start, tall });
    await empty(); const short = await at();
    check(`${screen}: and when it shrinks again`, short.height === start.height && short.gap < 3, { start, short });
    for (const px of [900, 60]) {
      await back(px); const before = await at(); await lines(6); const after = await at();
      check(`${screen}: ${px} px back, what he reads does not move`, after.height < before.height - 40 && Math.abs(after.top - before.top) < 2, { before, after });
      await empty();
    }
    await back(0); const plain = await at();
    await page.evaluate(() => { const p = DATA.posts.find((x) => x.channel === 'long'); state.replyTo = { id: p.id, author: p.author }; renderReplyBanner(); }); await pause(200);
    const reply = await at();
    check(`${screen}: the reply line keeps the end in view too`, reply.height < plain.height && reply.gap < 3, { plain, reply });
    await page.setViewport({ ...viewport, height: viewport.height - 200 }); await pause(400);
    check(`${screen}: so does a shorter window`, (await at()).gap < 3, await at());
    await page.close();
  };
  try {
    await run('desktop', { width: 1280, height: 800 });
    await run('phone', { width: 390, height: 844, isMobile: true, hasTouch: true });
  } finally { await browser.close(); }
  process.exit(failed);
})();
