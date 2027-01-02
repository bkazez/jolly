// An Order's number, tapped anywhere on the board or opened as a link, opens that Order's page, whatever its status (#399).
const { launch } = require('../quiet-chrome');
const assert = require('assert');
(async () => {
  const [, , url, running] = process.argv;
  const orders = { running, waiting: '601', open: '602', delivered: '603', cancelled: '604' };
  const browser = await launch();
  const failed = [];
  const check = async (name, fn) => { try { await fn(); } catch (e) { failed.push(`${name}: ${e.message.split('\n')[0]}`); } };
  const says = { running: /^(Running|Idle|Waiting)/, waiting: /^Waiting/, open: /^Waiting/, delivered: /^Finished/, cancelled: /^Cancelled$/ };
  // The page of that Order, whole and with its name
  const shown = async (page, id, status) => {
    await page.waitForFunction((oid) => {
      const view = document.getElementById('job-view'), title = document.getElementById('job-title').getBoundingClientRect();
      return !view.hidden && document.getElementById('active-view').hidden && state.job?.id === oid && document.getElementById('job-num').textContent === `#${oid}`
        && $('job-state').textContent && title.height > 0 && title.top >= 0 && title.right <= innerWidth + 1;
    }, { timeout: 20000 }, id);
    if (status) assert.match(await page.$eval('#job-state', (e) => e.textContent.trim()), says[status]);
  };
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
        await check(`${width}px, ${status}, from another tab`, async () => { await tap(id); await shown(page, id, status); });
        await check(`${width}px, ${status}, fresh load`, async () => {
          const fresh = await open(`#active/${id}`);
          await shown(fresh, id, status);
          await fresh.evaluate(() => refreshActive({ force: true }));
          await shown(fresh, id, status);
          assert.strictEqual(await fresh.evaluate(() => decodeURIComponent(location.hash)), `#active/${id}`);
          await fresh.close();
        });
      }
      await check(`${width}px, a finished Order has nothing to delete and joins no list`, async () => {
        await tap('602'); await shown(page, '602');
        assert.strictEqual((await page.$$('#job-view [data-job-delete]')).length, 1);
        const before = await listed(page);
        await tap('603'); await shown(page, '603');
        assert.strictEqual((await page.$$('#job-view [data-job-delete], #job-view select')).length, 0);
        await page.click('#worker-back');
        await page.waitForFunction(() => !state.job && !document.getElementById('active-view').hidden, { timeout: 5000 });
        assert.deepStrictEqual(await listed(page), before);
      });
      await check(`${width}px, an Order that is delivered while its page is open stays`, async () => {
        await tap('602'); await shown(page, '602');
        await page.evaluate(() => { DATA.orders = DATA.orders.filter((o) => o.id !== 602); renderWorkers(); });
        await shown(page, '602');
      });
      await check(`${width}px, a draft in the field outlives the next list`, async () => {
        await tap('601'); await shown(page, '601');
        await page.type('#job-view .order-reply-input', 'half a tho');
        await page.evaluate(() => { document.activeElement.blur(); renderWorkers(); });
        assert.strictEqual(await page.$eval('#job-view .order-reply-input', (e) => e.value), 'half a tho');
      });
      await check(`${width}px, an unknown number says so`, async () => {
        await tap('99999');
        await page.waitForFunction(() => /There is no order #99999/.test(document.getElementById('job-title').textContent), { timeout: 20000 });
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
  console.log('ok   an Order link opens its page: running, waiting, open, delivered and cancelled, from another tab and a fresh load, desktop and phone');
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
