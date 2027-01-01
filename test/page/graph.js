// Order #345: the Active graph (sampled queue / running / blocked / simq waiting history) and child-simq dedup.
const { launch } = require('../quiet-chrome');
const assert = require('assert');
const fs = require('fs');

const measure = () => {
  const g = document.getElementById('active-graph');
  const box = g.getBoundingClientRect();
  const view = document.getElementById('active-view');
  const sizes = new Set();
  for (const el of document.querySelectorAll('#active-view *')) {
    if (el.closest('svg') && el.tagName !== 'svg') continue;
    if ([...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) sizes.add(getComputedStyle(el).fontSize);
  }
  const clipped = [...g.querySelectorAll('.ag-name span, .ag-name b, .ag-xaxis span, .ag-range button')]
    .filter((el) => el.scrollWidth > el.clientWidth + 1 || el.getBoundingClientRect().right > window.innerWidth + 0.5 || el.getBoundingClientRect().left < -0.5)
    .map((el) => el.textContent);
  const small = [...g.querySelectorAll('button')].map((b) => { const r = b.getBoundingClientRect(); return { t: b.textContent.trim(), w: Math.round(r.width), h: Math.round(r.height) }; });
  const plot = g.querySelector('[data-ag-plot]').getBoundingClientRect();
  return {
    hidden: g.hidden,
    points: Number(g.dataset.points),
    paths: [...g.querySelectorAll('.ag-line')].map((p) => [p.parentNode.dataset.s, (p.getAttribute('d') || '').length]),
    sizes: [...sizes],
    clipped,
    small,
    plotW: Math.round(plot.width), plotH: Math.round(plot.height),
    graphW: Math.round(box.width),
    docOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
    viewOverflow: view.scrollWidth > view.clientWidth + 1,
    graphOverflow: g.scrollWidth > g.clientWidth + 1,
    ids: [...document.querySelectorAll('#active-tasks [data-simq]')].map((e) => e.dataset.simq),
    orderSimq: [...document.querySelectorAll('#active-tasks .order-detail-simq')].map((e) => e.textContent.trim()),
    orderSimqClipped: [...document.querySelectorAll('#active-tasks .order-detail-simq')].some((e) => e.scrollWidth > e.clientWidth + 1),
    closedSimq: [...document.querySelectorAll('#active-tasks [data-order] [data-order-toggle]')].some((e) => /simq \d/.test(e.outerHTML)),
  };
};

// The order's queue line stands in what a tap opens
async function openGraphOrder(page) {
  await page.waitForFunction(() => {
    const row = [...document.querySelectorAll('#active-tasks [data-order]')].find((r) => r.textContent.includes('Graph demo order'));
    if (!row) return false;
    if (!simqUi.expandedOrders.has(row.dataset.order)) { simqUi.expandedOrders.add(row.dataset.order); renderWorkers(); }
    return !!document.querySelector('#active-tasks .order-detail-simq');
  }, { timeout: 8000 });
}

(async () => {
  const browser = await launch();
  const shots = process.env.GRAPH_SHOTS;
  if (shots) fs.mkdirSync(shots, { recursive: true });
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => { throw e; });
    await page.setViewport({ width: 1280, height: 800 });
    await page.goto(process.argv[2], { waitUntil: 'load' });
    await page.click('#active-tab');
    await page.waitForSelector('#active-graph:not([hidden]) .ag-line', { timeout: 8000 });
    await openGraphOrder(page);

    const ranges = await page.$$eval('[data-ag-range]', (bs) => bs.map((b) => `${b.textContent}${b.getAttribute('aria-pressed') === 'true' ? '*' : ''}`).join(' '));
    assert(ranges === '15m 1h 6h* 24h', `opens on 6h, with 15m, 1h and 24h to choose: ${ranges}`);
    const d = await page.evaluate(measure);
    assert(!d.hidden && d.points >= 6, `graph needs real points: ${JSON.stringify(d)}`);
    assert(d.paths.length === 4 && d.paths.every(([, n]) => n > 20), `four series must draw real paths: ${JSON.stringify(d.paths)}`);
    assert(d.plotH === 144 && d.plotW > d.graphW / 2, `four lanes of 36px, most of the Active column wide: ${d.plotW}x${d.plotH}`);
    assert(!d.docOverflow && !d.viewOverflow && !d.graphOverflow && !d.clipped.length, `desktop overflow/clipping: ${JSON.stringify(d)}`);
    assert(d.sizes.length <= 2, `at most 2 font sizes on Active: ${d.sizes}`);
    // Child simq jobs that belong to a running Order are its own queue line, not extra rows
    assert(!d.ids.includes('104') && !d.ids.includes('105') && d.ids.includes('106'), `owned simq jobs must not be top-level rows: ${d.ids}`);
    assert(d.orderSimq.length === 1 && !d.closedSimq && /simq 2 queued/.test(d.orderSimq[0]) && !d.orderSimqClipped, `order row carries its simq status: ${JSON.stringify(d.orderSimq)}`);
    // Each lane is drawn in the color of the gem beside its name, which is the gem of its rows; in light and in dark.
    for (const value of ['dark', 'light']) {
      await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value }]);
      const ink = await page.evaluate(() => {
        const names = [...document.querySelectorAll('.ag-name')];
        return [...document.querySelectorAll('.ag-lane')].map((l, n) => {
          const gem = names[n].querySelector('.dot');
          return { k: l.dataset.s, line: getComputedStyle(l.querySelector('.ag-line')).stroke, gem: getComputedStyle(gem).backgroundColor, tone: gem.className.replace('dot', '').trim(), val: names[n].querySelector('b').dataset.agVal };
        });
      });
      assert(ink.every((l) => l.line === l.gem && l.k === l.val) && new Set(ink.map((l) => l.line)).size === 4, `${value}: lanes wear their gems: ${JSON.stringify(ink)}`);
      assert(ink.map((l) => `${l.k}:${l.tone}`).join(' ') === 'running:working simq_waiting:waiting queued: blocked:blocked', `${value}: each state has the gem of its rows: ${JSON.stringify(ink)}`);
    }
    const noBlocked = await page.evaluate(() => /\b(share|banner|promo|sponsor|popup)\b|(^|[\s-_])ad([\s-_]|$)/i.test([...document.querySelectorAll('#active-graph *')].map((e) => `${e.className?.baseVal ?? e.className} ${e.id}`).join(' ')));
    assert(!noBlocked, 'graph class/id names must avoid ad-blocker words');
    if (shots) await page.screenshot({ path: `${shots}/desktop-active.png` });

    // Scrub: hovering shows the exact time and that moment's counts
    const plot = await page.$('[data-ag-plot]');
    const pb = await plot.boundingBox();
    const live = await page.$eval('[data-ag-val="simq_waiting"]', (e) => e.textContent);
    await page.mouse.move(pb.x + pb.width * 0.55, pb.y + 50);
    const scrub = await page.evaluate(() => ({
      tip: document.querySelector('[data-ag-tip]').textContent,
      tipShown: !document.querySelector('[data-ag-tip]').hidden,
      hair: !document.querySelector('[data-ag-hair]').hasAttribute('hidden') && getComputedStyle(document.querySelector('[data-ag-hair]')).display !== 'none',
      vals: Object.fromEntries([...document.querySelectorAll('[data-ag-val]')].map((e) => [e.dataset.agVal, e.textContent])),
    }));
    assert(scrub.tipShown && scrub.hair && /\d/.test(scrub.tip), `scrub tooltip: ${JSON.stringify(scrub)}`);
    assert(scrub.vals.simq_waiting !== live || scrub.vals.queued !== '' , `scrub readouts: ${JSON.stringify(scrub)}`);
    if (shots) await page.screenshot({ path: `${shots}/desktop-scrub.png` });
    await page.mouse.move(5, 5);

    // Range toggle changes the window; 15m shows each minute
    const before = await page.$eval('.ag-lane[data-s="running"] .ag-line', (e) => e.getAttribute('d'));
    await page.click('[data-ag-range="3600"]');
    const after = await page.$eval('.ag-lane[data-s="running"] .ag-line', (e) => e.getAttribute('d'));
    assert(before !== after && (await page.$eval('[data-ag-range="3600"]', (e) => e.getAttribute('aria-pressed'))) === 'true', 'range toggle must redraw');
    // A peak of a single sample shows at full height in every range that holds it
    const peaks = await page.evaluate(() => {
      const kept = DATA.active_metrics;
      const at = kept.length - 8;
      DATA.active_metrics = kept.map((r, i) => (i === at ? r.map((v, c) => (c ? 77 : v)) : r));
      const out = {};
      for (const [sec, label] of AG_RANGES) {
        agUi.range = sec; agUi.sig = ''; renderActiveGraph();
        out[label] = [...document.querySelectorAll('[data-ag-top]')].map((e) => e.textContent).join();
      }
      DATA.active_metrics = kept; agUi.sig = ''; renderActiveGraph();
      return out;
    });
    assert(Object.keys(peaks).length === 4 && Object.values(peaks).every((v) => v === '77,77,77,77'), `no range hides a peak: ${JSON.stringify(peaks)}`);
    // Blocked has a lane only where the range shown holds a blocked job, and gets it back as soon as there is one
    const blocked = await page.evaluate(() => {
      const kept = DATA.active_metrics;
      const now = Date.now() / 1000;
      const look = (range, count) => {
        DATA.active_metrics = kept.map((r) => r.map((v, c) => (c === 3 ? count(now - r[0]) : v)));
        agUi.range = range; agUi.sig = ''; renderActiveGraph();
        const names = [...document.querySelectorAll('.ag-name')].map((e) => e.querySelector('b').dataset.agVal);
        const lanes = [...document.querySelectorAll('.ag-lane')].map((e) => e.dataset.s);
        return `${names.join() === lanes.join()} ${lanes.includes('blocked')} ${lanes.length} ${document.querySelector('.ag-plot').offsetHeight}`;
      };
      const out = { never: look(21600, () => 0), longAgo1h: look(3600, (age) => (age > 7200 ? 1 : 0)), longAgo6h: look(21600, (age) => (age > 7200 ? 1 : 0)), now: look(900, (age) => (age < 90 ? 1 : 0)) };
      DATA.active_metrics = kept; agUi.sig = ''; renderActiveGraph();
      return out;
    });
    assert.deepStrictEqual(blocked, { never: 'true false 3 108', longAgo1h: 'true false 3 108', longAgo6h: 'true true 4 144', now: 'true true 4 144' }, 'the blocked lane shows only when something was blocked');
    await page.click('[data-ag-range="900"]');
    const quarter = await page.$eval('#active-graph', (e) => Number(e.dataset.points));
    assert(quarter === 15, `15m draws a step a minute: ${quarter}`);
    // No sample for longer than the range (the sampler slept): the last counts hold, and the buttons stay to choose another
    const stale = await page.evaluate(() => {
      const kept = DATA.active_metrics;
      DATA.active_metrics = kept.filter((r) => r[0] < Date.now() / 1000 - 1200);
      agUi.sig = ''; renderActiveGraph();
      const g = document.getElementById('active-graph');
      const out = { hidden: g.hidden, buttons: g.querySelectorAll('[data-ag-range]').length, line: g.querySelector('.ag-line')?.getAttribute('d') || '' };
      DATA.active_metrics = kept; agUi.sig = ''; renderActiveGraph();
      return out;
    });
    assert(!stale.hidden && stale.buttons === 4 && /H1000$/.test(stale.line), `a range without samples keeps its graph and buttons: ${JSON.stringify(stale)}`);
    await page.click('[data-ag-range="86400"]');

    // Backfilled 24h curve: with order history only (older than the 3h of samples) the range still has a curve
    assert((await page.$eval('.ag-xaxis', (e) => e.textContent)).includes('Now'), 'x axis ends at Now');

    for (const [w, h] of [[375, 812], [390, 844]]) {
      await page.setViewport({ width: w, height: h, isMobile: true, hasTouch: true });
      await page.goto(process.argv[2], { waitUntil: 'load' });
      await page.click('#active-tab');
      await page.waitForSelector('#active-graph:not([hidden]) .ag-line', { timeout: 8000 });
      await openGraphOrder(page);
      const m = await page.evaluate(measure);
      assert(!m.docOverflow && !m.viewOverflow && !m.graphOverflow && !m.clipped.length, `${w}px overflow/clipping: ${JSON.stringify(m)}`);
      assert(m.sizes.length <= 2, `${w}px font sizes: ${m.sizes}`);
      assert(m.small.length === 4 && m.small.every((b) => b.h >= 44 && b.w >= 44), `${w}px touch targets >= 44: ${JSON.stringify(m.small)}`);
      assert(!m.ids.includes('104') && !m.ids.includes('105') && m.orderSimq.length === 1 && !m.closedSimq && !m.orderSimqClipped, `${w}px dedup/clip: ${JSON.stringify(m)}`);
      if (shots) await page.screenshot({ path: `${shots}/phone-${w}-active.png` });
    }
    console.log('graph ok');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
