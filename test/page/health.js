// Order #580: the health of the system as four numbers at the top of Jobs; and the count on the tab and child-simq dedup under it.
const { launch } = require('../quiet-chrome');
const assert = require('assert');

// The widest text each number is likely to hold
const LOUD = [
  { key: 'clear', label: 'To clear', text: '99 h', over: true, says: 'a', action: '2 wait for #1', order: 1308 },
  { key: 'growth', label: 'Growth', text: '+137', over: true, says: 'b', action: '8 wait for #2', order: 1500 },
  { key: 'p95', label: 'p95', text: '99 h', over: true, says: 'c', action: '17 wait for #3', order: 1309 },
  { key: 'asks', label: 'Need you', text: '12', over: true, says: 'd "e"', action: '9 jobs wait for an answer', question: 19972 },
];

const measure = () => {
  const el = document.getElementById('health'), view = document.getElementById('active-view');
  const cells = [...el.querySelectorAll('li > *')];
  const boxes = cells.map((c) => c.getBoundingClientRect());
  const next = [...view.children].filter((c) => c !== el).map((c) => c.getBoundingClientRect()).find((r) => r.height);
  const wide = (e) => { const r = document.createRange(); r.selectNodeContents(e); return r.getBoundingClientRect().width > e.parentElement.clientWidth + 0.5; };
  return {
    first: view.firstElementChild === el,
    text: cells.map((c) => [...c.children].map((e) => e.textContent).join(' ')),
    rows: new Set(boxes.map((b) => Math.round(b.top))).size,
    widths: new Set(boxes.map((b) => Math.round(b.width))).size,
    height: Math.round(el.getBoundingClientRect().height),
    gap: Math.round(next.top - el.getBoundingClientRect().bottom),
    clipped: [...el.querySelectorAll('b, span')].filter(wide).map((e) => e.textContent),
    small: boxes.some((b) => b.width < 44 || b.height < 44),
    figure: getComputedStyle(el.querySelector('b')).fontSize,
    overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1 || view.scrollWidth > view.clientWidth + 1,
    red: cells.map((c) => getComputedStyle(c.querySelector('b')).color !== getComputedStyle(view).color),
    links: cells.map((c) => c.getAttribute('href')),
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
      await page.waitForSelector('#health:not([hidden]) b', { timeout: 8000 });
      await openOrder(page);
      const served = await page.evaluate(measure);
      assert(served.first && served.text.length === 4 && served.rows === 1, `${at}: four numbers in one row, before anything else: ${JSON.stringify(served)}`);
      assert(!served.ids.includes('104') && !served.ids.includes('105') && served.ids.includes('106'), `${at}: simq jobs of an order are no rows of their own: ${served.ids}`);
      assert(served.orderSimq.length === 1 && !served.closedSimq && /simq 2 queued/.test(served.orderSimq[0]) && !served.orderSimqClipped, `${at}: the order carries its simq status: ${JSON.stringify(served)}`);

      const loud = await page.evaluate((numbers, look) => { DATA.health = numbers; renderHealth(); return eval(`(${look})()`); }, LOUD, measure.toString());
      assert.deepStrictEqual(loud.text, ['99 h To clear #1308', '+137 Growth #1500', '99 h p95 #1309', '12 Need you #19972'], at);
      assert(loud.rows === 1 && loud.widths === 1 && !loud.clipped.length && !loud.overflow && !loud.small, `${at}: one row of equal columns, nothing cut: ${JSON.stringify(loud)}`);
      assert(loud.height <= 80 && loud.gap <= 36 && loud.figure === '28px', `${at}: the list starts right under it: ${JSON.stringify(loud)}`);
      assert(loud.red.every(Boolean), `${at}: a number past its limit is red`);
      assert.deepStrictEqual(loud.links, ['#active/1308', '#active/1500', '#active/1309', '#19972'], at);

      const calm = await page.evaluate((numbers, look) => {
        DATA.health = numbers.map(({ order, question, action, ...n }) => ({ ...n, over: false }));
        renderHealth();
        return eval(`(${look})()`);
      }, LOUD, measure.toString());
      assert(!calm.red.some(Boolean) && calm.links.every((l) => l === null) && calm.height < loud.height, `${at}: within the limits nothing is red and nothing is a link: ${JSON.stringify(calm)}`);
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

    // A tap opens the job it names, and a question opens in its room
    const real = await page.evaluate(() => ({ order: DATA.orders.find((o) => o.title === 'Show the health demo').id, question: activePosts()[0].id, room: activePosts()[0].channel }));
    const tap = async (number) => {
      await page.evaluate((n) => { DATA.health = [n]; renderHealth(); document.querySelector('#health a').click(); }, { label: 'p95', text: '30 h', over: true, says: 'a', ...number });
    };
    await tap({ order: real.order });
    await page.waitForFunction((id) => document.querySelector(`#active-tasks .order-row.is-expanded[data-order="${id}"]`), { timeout: 5000 }, String(real.order));
    await tap({ question: real.question });
    await page.waitForFunction((r) => state.room === r.room && document.querySelector(`#msgs [data-id="${r.question}"]`), { timeout: 5000 }, real);
    console.log('health ok');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
