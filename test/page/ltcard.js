const puppeteer = require('puppeteer');
let failed = 0;
const check = (what, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`); if (!ok) failed = 1; };
(async () => {
  const browser = await puppeteer.launch({ headless: 'shell', args: ['--no-sandbox', '--mute-audio'] });
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport({ width: 390, height: 844 });
    await page.goto(`${process.argv[2]}#${process.argv[3] || 'cards'}`);
    await new Promise((r) => setTimeout(r, 1200));
    const seen = await page.evaluate(() => {
      const card = document.querySelectorAll('.lt-card');
      const c = card[0];
      return {
        cards: card.length, tests: c?.dataset.tests, mixes: c ? c.querySelectorAll('.mix').length : 0,
        outside: [...document.querySelectorAll('.mix')].filter((m) => !m.closest('.lt-card')).length,
        takes: c ? [...c.querySelectorAll('.mix')].map((m) => [...m.querySelectorAll('.mix-take')].length) : [],
        links: c ? c.querySelectorAll('a').length : 0,
        wide: [...document.querySelectorAll('.stream *')].filter((e) => { const r = e.getBoundingClientRect(); return r.width && r.right > innerWidth + 1; }).length,
        accent: c ? getComputedStyle(c).borderLeftWidth : '',
      };
    });
    check('all of a share lives in one card', seen.cards === 1 && seen.outside === 0, seen);
    check('four pairs are four tests, two takes each', seen.tests === '4' && seen.mixes === 4 && seen.takes.every((n) => n === 2), seen);
    check('no per-file links, no overflow, no accent bar', seen.links <= 1 && !seen.wide && seen.accent === '1px', seen);

    // #7816: the clip context goes away when sent / room changes / unrelated reply.
    const r = await page.evaluate(() => {
      const out = {};
      state.room = 'cards';
      const post = (DATA.posts || []).find((p) => p.channel === 'cards');
      const mk = () => ({ key: 'k', postId: post.id, clipName: 'x.wav', timeSec: 3, playedAt: Date.now(), playing: false, source: 'post' });
      state.mediaContext = mk(); state.mediaContextDismissed = false; state.replyTo = null;
      out.freshSameRoom = mediaContextAppliesToCompose(state.mediaContext, null);
      state.room = 'other-room';
      out.freshOtherRoom = mediaContextAppliesToCompose(state.mediaContext, null);
      state.room = FOR_YOU;
      out.freshForYou = mediaContextAppliesToCompose(state.mediaContext, null);
      out.unrelatedReply = mediaContextAppliesToCompose(state.mediaContext, { id: 999999 });
      out.ownReply = mediaContextAppliesToCompose(state.mediaContext, { id: post.id });
      state.mediaContext = mk(); openRoom('elsewhere', { type: false, push: false });
      out.afterRoomSwitch = state.mediaContext;
      return out;
    });
    check('a clip applies to a fresh post only in its own room, and to its own thread', r.freshSameRoom && !r.freshOtherRoom && !r.freshForYou && !r.unrelatedReply && r.ownReply, r);
    check('switching rooms drops the clip', r.afterRoomSwitch === null, r);
  } finally { await browser.close(); }
  process.exit(failed);
})();
