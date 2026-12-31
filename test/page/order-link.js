// An Order's number, tapped anywhere on the board or opened as a link, shows that Order open and in view, whatever its status (#399).
const puppeteer = require('puppeteer');
const assert = require('assert');
(async () => {
  const [, , url, running] = process.argv;
  const orders = { running, waiting: '601', open: '602', delivered: '603', cancelled: '604' };
  const browser = await puppeteer.launch({ headless: 'shell' });
  const failed = [];
  const check = async (name, fn) => { try { await fn(); } catch (e) { failed.push(`${name}: ${e.message.split('\n')[0]}`); } };
  // The Order's row is open, wholly named, and inside the list's own window
  const shown = (page, id) => page.waitForFunction((oid) => {
    const view = document.getElementById('active-view'), row = view.querySelector(`.order-row[data-order="${oid}"]`);
    if (view.hidden || !row || !row.querySelector('.order-detail:not([hidden])')) return false;
    const r = row.getBoundingClientRect(), v = view.getBoundingClientRect();
    return r.height > 0 && r.top >= v.top - 1 && r.bottom <= Math.min(v.bottom, innerHeight) + 1 && r.left >= -1 && r.right <= innerWidth + 1;
  }, { timeout: 4000 }, id);
  const listed = (page) => page.evaluate(() => ({
    count: document.querySelector('#active-tasks .act-sec-count').textContent, tab: document.getElementById('active-count').textContent,
    order: [...document.querySelectorAll('#active-tasks .order-row')].map((r) => r.dataset.order),
  }));
  try {
    await Promise.all([1280, 390].map(async (width) => {
      const context = await browser.createBrowserContext();
      const open = async (hash) => {
        const page = await context.newPage();
        page.on('pageerror', (e) => failed.push(`${width}px page error: ${e.message}`));
        await page.setViewport({ width, height: 800, isMobile: width < 700, hasTouch: width < 700 });
        await page.goto(url + hash, { waitUntil: 'load' });
        return page;
      };
      const page = await open('#team');
      const tap = (id) => page.evaluate((oid) => {
        openRoom('team');
        const box = document.querySelector('#msgs .msg');
        box.insertAdjacentHTML('beforeend', `<p id="said-${oid}">${renderInlineMarkdown(`see Order #${oid}`)}</p>`);
        box.querySelector(`#said-${oid} a`).click();
      }, id);
      for (const [status, id] of Object.entries(orders)) {
        await check(`${width}px, ${status}, from another tab`, async () => { await tap(id); await shown(page, id); });
        await check(`${width}px, ${status}, fresh load`, async () => {
          const fresh = await open(`#active/${id}`);
          await shown(fresh, id);
          // Content above that arrives late does not push it away, and the next list keeps it
          await fresh.evaluate(() => { DATA.orders.unshift(...Array.from({ length: 12 }, (_, i) => ({ id: 900 + i, title: `Late ${i}`, status: 'running', deliverable: 'x', created_at: new Date().toISOString(), updated_at: new Date().toISOString() }))); renderWorkers(); });
          await shown(fresh, id);
          await fresh.evaluate(() => refreshActive({ force: true }));
          await shown(fresh, id);
          await fresh.close();
        });
      }
      await check(`${width}px, a finished Order is listed last, says so, and is not counted`, async () => {
        await tap('602'); await shown(page, '602');
        const before = await listed(page);
        await tap('603'); await shown(page, '603');
        const after = await listed(page);
        assert.deepStrictEqual([after.count, after.tab, after.order], [before.count, before.tab, [...before.order, '603']]);
        const row = await page.$eval('.order-row[data-order="603"]', (r) => ({ says: r.querySelector('.simq-col-elapsed').textContent, clipped: r.querySelector('.simq-col-elapsed').scrollWidth > r.querySelector('.simq-col-elapsed').clientWidth + 1, moves: r.querySelectorAll('.simq-grip, [data-order-move]').length }));
        assert.deepStrictEqual(row, { says: 'delivered', clipped: false, moves: 0 });
        await page.evaluate(() => { openRoom('team'); openActive(); });
        assert.deepStrictEqual((await listed(page)).order, before.order);
      });
      await check(`${width}px, an Order that is delivered while it is open on the page stays`, async () => {
        await tap('602'); await shown(page, '602');
        await page.evaluate(() => { DATA.orders = DATA.orders.filter((o) => o.id !== 602); renderWorkers(); });
        await shown(page, '602');
      });
      await check(`${width}px, once Ben scrolls, the list stays where he put it`, async () => {
        await tap('603'); await shown(page, '603');
        await page.evaluate(() => { $('active-view').dispatchEvent(new WheelEvent('wheel', { bubbles: true })); $('active-view').scrollTop = 0; renderWorkers(); });
        assert.strictEqual(await page.evaluate(() => $('active-view').scrollTop), 0);
      });
      await check(`${width}px, an unknown number says so`, async () => {
        await tap('99999');
        await page.waitForFunction(() => /no Order #99999/.test(document.querySelector('#active-tasks .simq-notice')?.textContent || ''), { timeout: 4000 });
      });
      await check(`${width}px, every number in a list of Orders links`, async () => {
        const ids = await page.evaluate(() => ['Orders #376, #377 and #375', 'Orders #54, #55, and #56', '**Orders #32 & #47**', 'Order #9, then #hall and arc#7', 'a bare #397', 'Order #5th'].map((t) => {
          const d = document.createElement('div'); d.innerHTML = renderInlineMarkdown(t);
          return [[...d.querySelectorAll('[data-order-link]')].map((a) => a.dataset.orderLink).join(), d.textContent];
        }));
        assert.deepStrictEqual(ids, [['376,377,375', 'Orders #376, #377 and #375'], ['54,55,56', 'Orders #54, #55, and #56'], ['32,47', 'Orders #32 & #47'], ['9', 'Order #9, then #hall and arc#7'], ['', 'a bare #397'], ['', 'Order #5th']]);
      });
      await context.close();
    }));
  } finally { await browser.close(); }
  assert(!failed.length, `\n${failed.join('\n')}`);
  console.log('ok   an Order link opens that Order in view: running, waiting, open, delivered and cancelled, from another tab and a fresh load, desktop and phone');
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
