// Ben removes a room under the gear, hides or moves its messages, and brings it back.
const { launch } = require('../quiet-chrome');
const assert = require('assert');
(async () => {
  const browser = await launch();
  try {
    for (const width of [1280, 390]) {
      const page = await browser.newPage();
      await page.setViewport({ width, height: 800, isMobile: width < 700, hasTouch: width < 700 });
      await page.goto(process.argv[2], { waitUntil: 'load' });
      const rooms = () => page.$$eval('.room-btn[data-room]', (bs) => bs.map((b) => b.dataset.room));
      const said = (room) => page.evaluate((r) => activePosts().filter((p) => p.channel === r).length, room);
      const tap = async (selector) => { await page.$eval(selector, (el) => el.scrollIntoView({ block: 'center' })); await page.click(selector); };
      const change = async (selector) => {
        const saved = page.waitForResponse((r) => r.url().endsWith('/api/boards'));
        const refreshed = page.waitForResponse((r) => r.url().includes('/api/state'));
        await tap(selector); const r = await saved; if (r.status() === 200) await refreshed; await new Promise((ok) => setTimeout(ok, 100)); return r.status();
      };
      const before = await rooms();
      await page.click('#gear');
      const settingsRooms = await page.$$eval('#room-settings .room-line', (els) => els.filter((e) => !e.querySelector('[data-restore]')).map((e) => e.querySelector('span').textContent.replace(/^#/, '')));
      assert.deepStrictEqual(settingsRooms, [...settingsRooms].sort((a, b) => a.localeCompare(b)));
      assert(before.length === settingsRooms.length, JSON.stringify({ before, settingsRooms }));
      const short = await page.$$eval('#room-settings button', (bs) => bs.filter((b) => b.getBoundingClientRect().height < 44).length);
      assert(width > 700 || !short, `${short} buttons under 44px`);
      const edge = await page.evaluate(() => { const word = document.createRange(); word.selectNodeContents(document.querySelector('[data-remove=alps]')); return Math.abs(word.getBoundingClientRect().right - document.querySelector('#settings .box').getBoundingClientRect().right); });
      assert(edge <= 1, `Remove ends ${edge} px off the boxes above it`);
      const above = await page.$eval('#room-settings h2', (h) => h.getBoundingClientRect().top - document.querySelector('#settings label:last-of-type').getBoundingClientRect().bottom);
      assert(above >= 16, `Rooms stands ${above} px under the settings above it`);
      await tap('[data-remove=alps]');
      assert((await rooms()).includes('alps'), 'one tap must not remove it');
      assert.strictEqual(await change('[data-remove-now=alps]'), 200);
      assert(!(await rooms()).includes('alps') && await said('alps') === 0);
      assert.strictEqual(await change('[data-restore=alps]'), 200);
      assert((await rooms()).includes('alps') && await said('alps') === 1);
      const from = width > 700 ? 'brook' : 'cedar', had = await said('delta');
      await tap(`[data-remove=${from}]`);
      await page.select('#room-into', 'delta');
      assert.strictEqual(await change(`[data-remove-now=${from}]`), 200);
      assert(!(await rooms()).includes(from) && await said('delta') === had + 1);
      await page.close();
    }
    const stranger = await fetch(`${process.argv[2]}api/boards`, { method: 'POST', headers: { Origin: 'https://evil.example', 'Content-Type': 'application/json' }, body: '{"name":"delta","removed":true}' });
    assert.strictEqual(stranger.status, 403);
    console.log('ok   rooms are A to Z; Ben removes one, moves its messages or brings it back; another site cannot');
  } finally { await browser.close(); }
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
