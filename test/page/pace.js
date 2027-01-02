// Order #591: how long jobs take, in one row at the top of Jobs, and each job's own times in what a tap opens; and the count on the tab and child-simq dedup under it.
const { launch } = require('../quiet-chrome');
const assert = require('assert');

// The widest text each column is likely to hold
const WIDE = { covers: 'since 31 Dec, 1288 jobs', times: ['On hold', 'First pickup', 'Running', 'In line'].map((label) => ({ label, text: '59m / 99h', says: 'a "b"' })) };

const measure = () => {
  const el = document.getElementById('pace'), view = document.getElementById('active-view');
  const cells = [...el.querySelectorAll('li')];
  const boxes = cells.map((c) => c.getBoundingClientRect());
  const next = [...view.children].filter((c) => c !== el).map((c) => c.getBoundingClientRect()).find((r) => r.height);
  const wide = (e) => { const r = document.createRange(); r.selectNodeContents(e); return r.getBoundingClientRect().width > e.parentElement.clientWidth + 0.5; };
  return {
    first: view.firstElementChild === el,
    head: [...el.querySelectorAll('.pace-head > *')].map((e) => e.textContent),
    text: cells.map((c) => [...c.children].map((e) => e.textContent).join(' ')),
    rows: new Set(boxes.map((b) => Math.round(b.top))).size,
    widths: new Set(boxes.map((b) => Math.round(b.width))).size,
    height: Math.round(el.getBoundingClientRect().height),
    gap: Math.round(next.top - el.getBoundingClientRect().bottom),
    clipped: [...el.querySelectorAll('b, span')].filter(wide).map((e) => e.textContent),
    sizes: [...new Set([...el.querySelectorAll('b, span')].map((e) => getComputedStyle(e).fontSize))],
    overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1 || view.scrollWidth > view.clientWidth + 1,
    times: [...document.querySelectorAll('#active-tasks .order-times span')].map((e) => e.textContent),
    ids: [...document.querySelectorAll('#active-tasks [data-simq]')].map((e) => e.dataset.simq),
    orderSimq: [...document.querySelectorAll('#active-tasks .order-detail-simq')].map((e) => e.textContent.trim()),
    closedSimq: [...document.querySelectorAll('#active-tasks [data-order] [data-order-toggle]')].some((e) => /simq \d/.test(e.outerHTML)),
    orderSimqClipped: [...document.querySelectorAll('#active-tasks .order-detail-simq')].some((e) => e.scrollWidth > e.clientWidth + 1),
  };
};

// The order's queue line stands in what a tap opens
async function openOrder(page) {
  await page.waitForFunction(() => {
    const row = [...document.querySelectorAll('#active-tasks [data-order]')].find((r) => r.textContent.includes('Show the health demo'));
    if (!row) return false;
    if (!simqUi.expandedOrders.has(row.dataset.order)) { simqUi.expandedOrders.add(row.dataset.order); renderWorkers(); }
    return !!document.querySelector('#active-tasks .order-detail-simq');
  }, { timeout: 8000 });
}

(async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => { throw e; });
    for (const [width, height, phone] of [[1280, 800], [375, 812, true], [390, 844, true]]) {
      const at = `${width}px`;
      await page.setViewport({ width, height, isMobile: !!phone, hasTouch: !!phone });
      await page.goto(process.argv[2], { waitUntil: 'load' });
      await page.click('#active-tab');
      await page.waitForSelector('#pace:not([hidden]) b', { timeout: 8000 });
      await openOrder(page);
      const served = await page.evaluate(measure);
      assert(served.first && served.rows === 1 && served.text.length === 4 && /^Time per job, median \/ p95$/.test(served.head[0]) && /^since \d+ \w+, \d+ jobs?$/.test(served.head[1]), `${at}: the times in one row, before anything else: ${JSON.stringify(served)}`);
      assert(served.text[2] === '— Running' && /^\d+[smhd] \/ \d+[smhd] First pickup$/.test(served.text[1]), `${at}: a dash where no job is delivered yet: ${JSON.stringify(served)}`);
      assert(served.times.length === 1 && /^First pickup \d+[sm]$/.test(served.times[0]), `${at}: an open job tells its own times: ${JSON.stringify(served.times)}`);
      assert(!served.ids.includes('104') && !served.ids.includes('105') && served.ids.includes('106'), `${at}: simq jobs of an order are no rows of their own: ${served.ids}`);
      assert(served.orderSimq.length === 1 && !served.closedSimq && /simq 2 queued/.test(served.orderSimq[0]) && !served.orderSimqClipped, `${at}: the order carries its simq status: ${JSON.stringify(served)}`);

      const wide = await page.evaluate((pace, look) => { DATA.pace = pace; renderPace(); return eval(`(${look})()`); }, WIDE, measure.toString());
      assert.deepStrictEqual(wide.text, WIDE.times.map((t) => `${t.text} ${t.label}`), at);
      assert(wide.rows === 1 && wide.widths === 1 && !wide.clipped.length && !wide.overflow, `${at}: one row of equal columns, nothing cut: ${JSON.stringify(wide)}`);
      assert(wide.height <= 70 && wide.gap <= 36 && wide.sizes.join() === '14px', `${at}: one text size, and the list starts right under it: ${JSON.stringify(wide)}`);

      // Times that are over stand still; the one that goes on counts up with the clock
      const ticks = await page.evaluate(() => {
        const order = DATA.orders.find((o) => o.title === 'Show the health demo'), now = Date.now();
        order.times = [{ label: 'On hold', ms: 31 * 60000 }, { label: 'Running', since: new Date(now - 52 * 60000).toISOString() }];
        renderWorkers();
        const text = () => [...document.querySelectorAll('#active-tasks .order-times span')].map((e) => e.textContent).join(', ');
        const before = text();
        tickActiveTimes(now + 2 * 60000);
        return [before, text()];
      });
      assert.deepStrictEqual(ticks, ['On hold 31m, Running 52m', 'On hold 31m, Running 54m'], at);
    }

    // The count on the tab is the rows of the page
    const sums = await page.evaluate(() => {
      renderWorkers();
      return {
        tab: Number(document.getElementById('active-count').textContent),
        rows: [...document.querySelectorAll('#active-tasks .act-sec-count, #active-workers .act-sec-count')].reduce((n, e) => n + Number(e.textContent), 0),
      };
    });
    assert(sums.tab > 0 && sums.tab === sums.rows, `the tab and the rows agree: ${JSON.stringify(sums)}`);

    console.log('pace ok');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
