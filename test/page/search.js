// Search as he types, in every room or only the open one, and from a find to its place in its room.
const { launch } = require('../quiet-chrome');
const assert = require('assert');
(async () => {
  const browser = await launch();
  try {
    for (const width of [1280, 390]) {
      const page = await browser.newPage();
      await page.setViewport({ width, height: 800, isMobile: width < 700, hasTouch: width < 700 });
      await page.goto(process.argv[2], { waitUntil: 'load' });
      await page.evaluate(() => {
        const at = new Date().toISOString();
        for (let n = 0; n < 60; n++) DATA.posts.push({ id: 5000 + n, arrived: 5000 + n, author: 'a/one', to_agent: '', channel: n % 2 ? 'alps' : 'brook', created_at: at, title: '', status: 'open', parent_id: null, body: n % 20 ? `note ${n}` : `The Reverb tail ${n}` });
        state.room = 'alps'; render(true);
      });
      const look = () => page.evaluate(() => ({
        scope: $('search-scope').hidden ? null : [...document.querySelectorAll('#search-scope button')].map((b) => [b.textContent, b.getAttribute('aria-pressed')]),
        found: [...document.querySelectorAll('#msgs .msg')].map((m) => m.dataset.id), lit: CSS.highlights.get('found')?.size || 0, room: state.room,
      }));
      // The box slides open and shut; a fixed sleep measured it halfway on a busy Mac.
      const settled = () => page.evaluate(async () => {
        await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
        await Promise.allSettled($('search').parentElement.getAnimations({ subtree: true }).map((a) => a.finished));
      });
      assert.strictEqual((await look()).scope, null);
      // Both desktop (1280) and mobile (390) compress #search to a magnifying glass icon until clicked or '/' pressed.
      const beforeOpen = await page.evaluate(() => {
        const s = $('search'), r = s.getBoundingClientRect(), x = $('search-x');
        return {
          open: s.parentElement.classList.contains('open'),
          w: Math.round(r.width),
          h: Math.round(r.height),
          xDisplay: getComputedStyle(x).display,
        };
      });
      assert(!beforeOpen.open && beforeOpen.w <= (width < 700 ? 46 : 34) && beforeOpen.xDisplay === 'none', JSON.stringify({ width, beforeOpen }));
      await page.click('#search');
      await settled();
      const settledOpen = await page.evaluate(() => ({
        open: $('search').parentElement.classList.contains('open'),
        w: Math.round($('search').getBoundingClientRect().width),
        xDisplay: getComputedStyle($('search-x')).display,
        gearClear: innerWidth < 700 || $('gear').getBoundingClientRect().left >= $('search').getBoundingClientRect().right - 1,
      }));
      assert(settledOpen.open && settledOpen.w >= 160 && settledOpen.xDisplay !== 'none' && settledOpen.gearClear, JSON.stringify({ width, settledOpen }));
      await page.keyboard.type('rever');
      let at = await look();
      assert.deepStrictEqual(at.scope, [['All rooms · 3', 'true'], ['#alps · 0', 'false']]);
      assert.deepStrictEqual([at.found, at.lit], [['5000', '5020', '5040'], 3]);
      await page.keyboard.type('b 40');
      at = await look();
      assert.deepStrictEqual([at.found, at.lit], [['5040'], 2]);
      await page.click('#search-scope button:last-child');
      assert.deepStrictEqual((await look()).found, []);
      await page.click('#search-scope button:first-child');
      await page.click('[data-go="5040"]');
      await new Promise((r) => setTimeout(r, 300));
      at = await look();
      const seen = await page.evaluate(() => { const r = document.querySelector('#msgs [data-id="5040"]').getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight; });
      assert.deepStrictEqual([at.scope, at.room, at.lit, seen, at.found.includes('5038')], [null, 'brook', 0, true, true], JSON.stringify(at));
      // Search by exact post number (both '5040' and '#5040') finds post #5040 directly (#5666)
      await page.click('#search');
      await settled();
      await page.keyboard.type('#5040');
      const byHashId = await look();
      assert.deepStrictEqual(byHashId.found, ['5040'], `expected #5040 search to match post 5040: ${JSON.stringify(byHashId)}`);
      await page.click('#search-x');
      await page.click('#search');
      await settled();
      await page.keyboard.type('5040');
      const byBareId = await look();
      assert.deepStrictEqual(byBareId.found, ['5040'], `expected 5040 search to match post 5040: ${JSON.stringify(byBareId)}`);
      await page.click('#search-x');
      // Bidirectional keyboard shortcut '/' opens compressed search on desktop, and Escape / #search-x collapses it back.
      if (width >= 700) {
        await page.evaluate(() => { document.activeElement?.blur(); });
        await page.keyboard.press('/');
        await settled();
        const bySlash = await page.evaluate(() => ({
          open: $('search').parentElement.classList.contains('open'),
          focused: document.activeElement?.id === 'search',
          w: Math.round($('search').getBoundingClientRect().width),
        }));
        assert(bySlash.open && bySlash.focused && bySlash.w >= 160, JSON.stringify(bySlash));
        await page.keyboard.press('Escape');
        await settled();
        const afterEsc = await page.evaluate(() => ({
          open: $('search').parentElement.classList.contains('open'),
          w: Math.round($('search').getBoundingClientRect().width),
        }));
        assert(!afterEsc.open && afterEsc.w <= 34, JSON.stringify(afterEsc));
      }
      // Under @ben without an active search query, #search-scope stays hidden (no Everything / Waiting for you bar, #5290).
      const benView = await page.evaluate(() => {
        const at = new Date().toISOString(), post = (id, more) => ({ id, arrived: id, thread_id: 6000, author: 'a/one', to_agent: 'ben', channel: 'alps', tags: 'plan', created_at: at, title: '', status: 'open', parent_id: null, body: '@ben shall I?', ...more });
        DATA.posts.push(post(5999, { author: 'a/three', tags: '' }), post(6000), post(6001, { author: 'a/two' }), post(6002, { author: 'ben', to_agent: '', tags: '', body: 'on another matter' }));
        DATA.waiting = [6000, 6001];
        state.room = FOR_YOU; render(true);
        const shown = () => [...document.querySelectorAll('#msgs .msg')].map((m) => m.dataset.id);
        const scopeHidden = $('search-scope').hidden;
        const showsAll = shown().includes('5999') && shown().includes('6000') && shown().includes('6001');
        DATA.posts.push(post(6004, { author: 'board', tags: 'reminder', body: '@ben 1 question waits for you. [See it here, with the audio](#waiting).' }));
        state.room = 'alps'; render(true);
        document.querySelector('#msgs [data-id="6004"] a[href="#waiting"]').click();
        const openedBen = state.room === FOR_YOU && $('search-scope').hidden;
        DATA.waiting = []; render(true);
        return { scopeHidden, showsAll, openedBen };
      });
      assert.deepStrictEqual(benView, { scopeHidden: true, showsAll: true, openedBen: true });
      await page.close();
    }
    console.log('ok   search finds as he types, here or in every room, and a find opens in its room; @ben shows everything directly with no Waiting bar');
  } finally { await browser.close(); }
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
