// The overlord's row: always there and first in the Jobs tab's workers, phone and desktop, even while it owns an Order; one tap opens its live screen.
const puppeteer = require('puppeteer');
let failed = 0;
const check = (what, ok, detail) => {
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`);
  if (!ok) failed = 1;
};
(async () => {
  const browser = await puppeteer.launch({ headless: 'shell' });
  try {
    for (const [size, viewport] of [['phone', { width: 390, height: 844, hasTouch: true, isMobile: true }], ['desktop', { width: 1280, height: 800 }]]) {
      const page = await browser.newPage();
      page.on('pageerror', (e) => check('no script error', false, e.message));
      await page.setViewport(viewport);
      await page.goto(process.argv[2], { waitUntil: 'load' });
      await page.click('#active-tab');
      await page.waitForSelector('#active-workers .worker-btn[data-worker="overlord"]', { timeout: 5000 });
      const list = () => page.evaluate(() => {
        const rows = [...document.querySelectorAll('#active-workers .act-list > li > :first-child')];
        const o = rows[0];
        return { names: rows.map((r) => r.dataset.worker || r.dataset.subagent), waiting: o.dataset.waiting, text: o.innerText, count: Number(document.querySelector('#active-workers .act-sec-count').textContent), del: !!o.parentElement.querySelector('.worker-del') };
      });
      const seen = [await list()];
      for (const col of ['name', 'name', 'elapsed', 'elapsed', 'eta', 'eta']) {
        await page.evaluate((c) => document.querySelector(`#active-workers [data-worker-sort="${c}"]`).click(), col);
        seen.push(await list());
      }
      check(`${size}: the overlord is the first worker under every sort, though it owns a running Order`,
        seen.every((s) => s.names[0] === 'overlord' && s.names.includes('aardvark') && s.count === s.names.length - 1), seen);
      check(`${size}: it is never marked as waiting on a job in the queue it prints, and cannot be deleted`,
        seen.every((s) => s.waiting === '0' && !/waiting/i.test(s.text) && !s.del), seen[0]);
      const heads = await page.evaluate(() => {
        const sec = () => document.getElementById('active-workers');
        const first = sec().firstElementChild.querySelector('[data-worker="overlord"]');
        const withOthers = sec().querySelector('.simq-col-head').innerText;
        const saved = { workers: DATA.workers, aw: DATA.active_work };
        DATA.workers = DATA.workers.filter((w) => w.name === 'overlord');
        DATA.active_work = { ...DATA.active_work, subagents: [] };
        renderWorkers();
        const alone = { heads: sec().querySelectorAll('.simq-col-head').length, rows: sec().querySelectorAll('.worker-btn').length };
        DATA.workers = saved.workers; DATA.active_work = saved.aw;
        renderWorkers();
        return { first: !!first, withOthers, alone };
      });
      check(`${size}: the overlord stands above the heading, and "Agents with no task" is there only when there are any`,
        heads.first && /Agents with no task/i.test(heads.withOthers) && heads.alone.heads === 0 && heads.alone.rows === 1, heads);
      check(`${size}: its Order is not counted twice on the tab`, await page.evaluate(() => {
        const o = DATA.workers.find((w) => w.name === 'overlord'), full = activeCount();
        DATA.workers = DATA.workers.filter((w) => w !== o);
        const without = activeCount();
        DATA.workers.push(o);
        return full === without;
      }));
      await page.evaluate(() => document.querySelector('#active-workers .worker-btn[data-worker="overlord"]').click());
      const live = await page.waitForFunction(() => /OVERLORD SCREEN/.test(document.getElementById('worker-tail').innerText) && !document.getElementById('worker-view').hidden, { timeout: 8000 }).then(() => true, () => false);
      check(`${size}: one tap opens its live screen`, live, await page.evaluate(() => document.getElementById('active-pane').innerText));
      await page.close();
    }
  } finally {
    await browser.close();
  }
  process.exit(failed);
})();
