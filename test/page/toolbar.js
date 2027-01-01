// The desktop toolbar: full width, six items in one order on one baseline; the phone bar unchanged.
const { launch } = require('../quiet-chrome');
const assert = require('assert');
(async () => {
  const browser = await launch();
  try {
    const shots = process.env.TOOLBAR_SHOTS;
    for (const width of [1280, 1440, 1920, 390]) {
      const page = await browser.newPage();
      const phone = width < 700;
      await page.setViewport({ width, height: 800, isMobile: phone, hasTouch: phone });
      await page.goto(process.argv[2], { waitUntil: 'load' });
      const measure = () => page.evaluate(() => {
        const ids = ['ben-tab', 'rooms-trigger', 'active-tab', 'ci-tab', 'search', 'gear'];
        const box = (id) => { const e = $(id), r = e.getBoundingClientRect(); return { id, shown: !e.hidden && getComputedStyle(e).display !== 'none', l: r.left, r: r.right, t: r.top, b: r.bottom }; };
        const bar = document.querySelector('.topbar').getBoundingClientRect();
        const items = ids.map(box);
        const visible = items.filter((i) => i.shown);
        // Text baseline of the labels: vertical centre of each box in one row.
        const mids = visible.map((i) => (i.t + i.b) / 2);
        return { items, bar: { l: bar.left, r: bar.right, h: bar.height }, vw: innerWidth, rowSpread: Math.max(...mids) - Math.min(...mids),
          overflow: document.documentElement.scrollWidth > innerWidth, barOverflow: document.querySelector('.topbar').scrollWidth > innerWidth + 1,
          eta: getComputedStyle($('next-eta')).display };
      });
      const check = (m, label) => {
        const vis = m.items.filter((i) => i.shown);
        assert(!m.overflow && !m.barOverflow, label + ' overflow ' + JSON.stringify(m));
        if (phone) return;
        assert.deepStrictEqual(m.items.map((i) => i.id).filter((id, k) => m.items[k].shown || id === 'gear'), m.items.filter((i) => i.shown || i.id === 'gear').map((i) => i.id));
        for (let k = 1; k < vis.length; k++) assert(vis[k].l >= vis[k - 1].r - 0.5, label + ' order ' + JSON.stringify(vis));
        assert(m.bar.l === 0 && Math.abs(m.bar.r - m.vw) <= 1, label + ' bar not full width');
        assert(vis[0].l <= 40 && m.vw - vis[vis.length - 1].r <= 40, label + ' items not spread across the width ' + JSON.stringify(vis));
        assert(m.rowSpread <= 2, label + ' not one baseline ' + m.rowSpread);
        assert.strictEqual(m.eta, 'none', label + ' eta in bar');
      };
      // gear is hidden until settings load; show it for the measure.
      await page.evaluate(() => { $('gear').hidden = false; });
      let m = await measure();
      if (!phone) assert.deepStrictEqual(m.items.map((i) => i.id), ['ben-tab', 'rooms-trigger', 'active-tab', 'ci-tab', 'search', 'gear']);
      if (!phone) assert(m.items.every((i) => i.shown), JSON.stringify(m.items));
      check(m, width + ' base');
      if (shots) await page.screenshot({ path: `${shots}/toolbar-${width}.png`, clip: { x: 0, y: 0, width, height: 120 } });
      if (!phone) {
        // A long room name, unread counts, search open, an ETA: the row must hold.
        await page.evaluate(() => {
          $('rooms-label').textContent = 'a-very-long-room-name-that-goes-on-and-on-and-on-forever-and-ever';
          for (const id of ['ben-unread', 'active-count', 'ci-count']) { $(id).hidden = false; $(id).textContent = '128'; }
          $('next-eta').hidden = false;
        });
        check(await measure(), width + ' stress');
        await page.click('#search');
        await page.evaluate(async () => { await Promise.allSettled($('search').parentElement.getAnimations({ subtree: true }).map((a) => a.finished)); });
        m = await measure();
        check(m, width + ' search open');
        const s = m.items.find((i) => i.id === 'search'), g = m.items.find((i) => i.id === 'gear');
        assert(s.r - s.l >= 160 && g.l >= s.r - 1, 'search open box ' + JSON.stringify({ s, g }));
        if (shots) await page.screenshot({ path: `${shots}/toolbar-${width}-stress.png`, clip: { x: 0, y: 0, width, height: 120 } });
      }
      await page.close();
    }
    console.log('ok toolbar');
  } finally { await browser.close(); }
})().catch((e) => { console.error(e.stack || e); process.exit(1); });
