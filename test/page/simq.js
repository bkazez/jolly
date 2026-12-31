// Interactive simq queue controls on the Active view: plain-English hardware status (no manual load-cap knob), priority, bump, due set/clear/error, cancel/stop, and phone touch targets.
const puppeteer = require('puppeteer');
const assert = require('assert');
(async () => {
  const browser = await puppeteer.launch({ headless: 'shell' });
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => { throw e; });
    await page.setViewport({ width: 1280, height: 800 });
    await page.goto(process.argv[2], { waitUntil: 'load' });
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/workers') && r.status() === 200),
      page.click('#active-tab'),
    ]);
    await page.waitForSelector('#active-tasks [data-simq="101"]', { timeout: 5000 });

    const initial = await page.evaluate(() => ({
      ids: [...document.querySelectorAll('#active-tasks [data-simq]')].map((el) => el.dataset.simq),
      hostsText: document.getElementById('active-hosts')?.textContent.trim() || '',
      capBtns: document.querySelectorAll('#active-tasks [data-simq-cap-delta], #active-tasks .simq-step, #simq-cap-val').length,
      secOverflow: document.getElementById('active-tasks').scrollWidth > document.getElementById('active-tasks').clientWidth + 1,
      viewOverflow: document.getElementById('active-view').scrollWidth > document.getElementById('active-view').clientWidth + 1,
      docOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
    }));
    assert.deepStrictEqual(initial.ids, ['101', '102', '103'], JSON.stringify(initial));
    assert.strictEqual(initial.capBtns, 0, `manual load-cap stepper must be removed: ${JSON.stringify(initial)}`);
    assert(initial.hostsText.includes('Full · 52%'), `expected plain-English Full · 52% in #active-hosts: ${initial.hostsText}`);
    assert(!/\b(cap|slots)\b/i.test(initial.hostsText) && !/\bload\s+\d/i.test(initial.hostsText), `confusing raw load/cap numbers should not appear: ${initial.hostsText}`);
    assert(!initial.secOverflow && !initial.viewOverflow && !initial.docOverflow, `desktop horizontal overflow: ${JSON.stringify(initial)}`);

    // Barren 3-column fixed uniform 44px row heights + short ~8-word titles + Running & ETA columns + sortable headers + drag-to-reorder (#5604, #5616, #5618, #5628)
    const collapsed = await page.evaluate(() => {
      const headers = [...document.querySelectorAll('#active-tasks .simq-sort-btn')].map((b) => b.dataset.taskSort);
      const items = [...document.querySelectorAll('#active-tasks .simq-row')].map((row) => {
        const btn = row.querySelector('.simq-summary');
        const detail = row.querySelector('.simq-detail');
        return {
          id: row.dataset.simq,
          state: row.dataset.state,
          draggable: row.getAttribute('draggable'),
          rowH: Math.round(row.getBoundingClientRect().height),
          btnH: Math.round(btn.getBoundingClientRect().height),
          expanded: btn.getAttribute('aria-expanded'),
          detailHidden: detail.hidden,
          title: row.querySelector('.simq-summary-title')?.textContent.trim() || '',
          titleClipped: (() => { const t = row.querySelector('.simq-summary-title'); return !t || t.scrollWidth > t.clientWidth + 1 || t.getBoundingClientRect().right > row.getBoundingClientRect().right + 1; })(),
          hasHostBadgeInSummary: !!btn.querySelector('.host-badge'),
          elapsedText: row.querySelector('.simq-col-elapsed')?.textContent.trim() || '',
          etaText: row.querySelector('.simq-col-eta')?.textContent.trim() || '',
        };
      });
      const hs = items.map((i) => i.rowH);
      return { headers, items, minH: Math.min(...hs), maxH: Math.max(...hs) };
    });
    assert(JSON.stringify(collapsed.headers) === JSON.stringify(['title', 'elapsed', 'eta'])
      && collapsed.items.length === 3
      // Rows are min 44px and never clip text (#339): a short title is exactly 44px; a long unbroken filename wraps onto a second line instead of being cut off
      && collapsed.minH === 44 && collapsed.maxH <= 80
      && collapsed.items.every((i) => i.btnH === i.rowH && (i.title.length > 40 ? i.rowH > 44 : i.rowH === 44) && !i.titleClipped
        && i.expanded === 'false' && i.detailHidden
        && !i.hasHostBadgeInSummary && i.title.split(/\s+/).length <= 8
        && i.elapsedText && i.etaText)
      && collapsed.items[0].draggable === null && collapsed.items[1].draggable === 'true' && collapsed.items[2].draggable === 'true',
      `collapsed Tasks rows must be barren 3-column >=44px rows with wrapped unclipped titles, Running+ETA, and draggable waiting rows: ${JSON.stringify(collapsed)}`);

    // Drag-to-reorder queue: dragging #103 (low) above #102 (normal) persists exact order via /api/simq/reorder (#5628, #361)
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/reorder') && r.status() === 200),
      page.evaluate(() => { reorderSimqByDrop('103', '102', 'before'); }),
    ]);
    await page.waitForFunction(() => {
      const ids = [...document.querySelectorAll('#active-tasks [data-simq]')].map((el) => el.dataset.simq);
      return ids.join(',') === '101,103,102';
    }, { timeout: 3000 });
    // Restore #103 back after #102 via drag-after #102 so downstream select/bump tests run cleanly
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/reorder') && r.status() === 200),
      page.evaluate(() => { reorderSimqByDrop('103', '102', 'after'); }),
    ]);
    await page.waitForFunction(() => {
      const ids = [...document.querySelectorAll('#active-tasks [data-simq]')].map((el) => el.dataset.simq);
      return ids.join(',') === '101,102,103';
    }, { timeout: 3000 });

    // Sortable column headers: click Running (desc -> asc) and ETA (asc = soonest first) (#5618)
    await page.click('#active-tasks [data-task-sort="elapsed"]');
    const sortElapsedDesc = await page.evaluate(() => [...document.querySelectorAll('#active-tasks [data-simq]')].map((el) => el.dataset.simq));
    await page.click('#active-tasks [data-task-sort="elapsed"]');
    const sortElapsedAsc = await page.evaluate(() => [...document.querySelectorAll('#active-tasks [data-simq]')].map((el) => el.dataset.simq));
    await page.click('#active-tasks [data-task-sort="eta"]');
    const sortEtaAsc = await page.evaluate(() => ({
      ids: [...document.querySelectorAll('#active-tasks [data-simq]')].map((el) => el.dataset.simq),
      aria: document.querySelector('#active-tasks [data-task-sort="eta"]').getAttribute('aria-sort'),
    }));
    assert(sortElapsedDesc[0] === '101' && sortElapsedAsc[0] === '103'
      && sortEtaAsc.aria === 'ascending' && sortEtaAsc.ids[0] === '101',
      `Tasks column sorting failed: ${JSON.stringify({ sortElapsedDesc, sortElapsedAsc, sortEtaAsc })}`);
    // Reset sort back to natural server order for subsequent reorder tests
    await page.evaluate(() => { simqUi.taskSortCol = ''; renderWorkers(); });

    // Tapping #103 expands details + pixel-aligned controls; tapping again collapses back to 44px (#5604, #5616)
    await page.click('#active-tasks [data-simq-toggle="103"]');
    const expanded103 = await page.evaluate(() => {
      const row = document.querySelector('#active-tasks [data-simq="103"]');
      const btn = row.querySelector('.simq-summary');
      const detail = row.querySelector('.simq-detail');
      const barCtrls = [...detail.querySelectorAll('.simq-bar > select, .simq-bar > button')].map((el) => {
        const r = el.getBoundingClientRect();
        return { tag: el.tagName, top: Math.round(r.top), h: Math.round(r.height) };
      });
      const tops = barCtrls.map((c) => c.top);
      const hs = barCtrls.map((c) => c.h);
      return {
        rowH: Math.round(row.getBoundingClientRect().height),
        expanded: btn.getAttribute('aria-expanded'),
        detailHidden: detail.hidden,
        hasSelect: !!detail.querySelector('select[data-simq-priority="103"]'),
        hasBumpSvg: !!detail.querySelector('[data-simq-bump="103"] svg'),
        cmdText: detail.querySelector('.simq-detail-cmd')?.textContent.trim() || '',
        barCtrls,
        topSpread: Math.max(...tops) - Math.min(...tops),
        hSpread: Math.max(...hs) - Math.min(...hs),
      };
    });
    assert(expanded103.expanded === 'true' && !expanded103.detailHidden && expanded103.rowH > 44
      && expanded103.hasSelect && expanded103.hasBumpSvg && expanded103.cmdText.includes('Run iPhone UI test')
      && expanded103.barCtrls.length === 4 && expanded103.topSpread <= 1 && expanded103.hSpread <= 1,
      `tapping row #103 should expand details and pixel-aligned controls: ${JSON.stringify(expanded103)}`);
    await page.click('#active-tasks [data-simq-toggle="103"]');
    const recollapsed103 = await page.evaluate(() => {
      const row = document.querySelector('#active-tasks [data-simq="103"]');
      return {
        rowH: Math.round(row.getBoundingClientRect().height),
        expanded: row.querySelector('.simq-summary').getAttribute('aria-expanded'),
        detailHidden: row.querySelector('.simq-detail').hidden,
      };
    });
    assert(recollapsed103.rowH === 44 && recollapsed103.expanded === 'false' && recollapsed103.detailHidden,
      `tapping row #103 again should collapse back to 44px: ${JSON.stringify(recollapsed103)}`);

    // Top-right nav: clean single-row Active + CI tabs side by side in .side-nav, with plain-text ETA (with space) separated right beside gear (#6872)
    const etaInit = await page.evaluate(() => {
      const tab = document.getElementById('active-tab');
      const badge = document.getElementById('active-dot');
      const count = document.getElementById('active-count');
      const el = document.getElementById('next-eta');
      const val = document.getElementById('next-eta-val');
      const ciTab = document.getElementById('ci-tab');
      const ciCount = document.getElementById('ci-count');
      const gear = document.getElementById('gear');
      const tr = tab.getBoundingClientRect();
      const er = el.getBoundingClientRect();
      const cr = ciTab.getBoundingClientRect();
      const br = badge.getBoundingClientRect();
      const gr = gear.getBoundingClientRect();
      return {
        hidden: el.hidden,
        tagName: el.tagName,
        insideActiveTab: tab.contains(el),
        insideSideNav: document.querySelector('.side-nav').contains(el),
        tabText: tab.textContent.replace(/\s+/g, ' ').trim(),
        etaText: el.textContent,
        hasEtaIcon: !!document.querySelector('svg.ic-eta') || !!el.querySelector('svg'),
        dotWorking: badge.classList.contains('working') && Math.round(br.width) === 7 && Math.round(br.height) === 7,
        countText: count.textContent.trim(),
        val: val.textContent.trim(),
        title: el.title,
        tabTitle: tab.title,
        tabsAdjacentSingleRow: tr.right <= cr.left + 1 && Math.abs(tr.top - cr.top) <= 1 && Math.round(tr.height) <= 36 && Math.round(cr.height) <= 36,
        etaRightOfCi: cr.right < er.left && er.right <= gr.left + 1 && Math.round(er.height) <= 24,
        countVariant: getComputedStyle(count).fontVariantNumeric,
        etaVariant: getComputedStyle(val).fontVariantNumeric,
        ciVariant: getComputedStyle(ciCount).fontVariantNumeric,
      };
    });
    assert(!etaInit.hidden && etaInit.tagName === 'SPAN' && !etaInit.insideActiveTab && !etaInit.insideSideNav
      && /^Active\d+$|^Active \d+$/.test(etaInit.tabText)
      && /^ETA \d+m$/.test(etaInit.etaText)
      && !etaInit.hasEtaIcon && etaInit.dotWorking && /^\d+$/.test(etaInit.countText)
      && /^\d+m$/.test(etaInit.val) && etaInit.title.includes('Render Chamber T4')
      && etaInit.tabsAdjacentSingleRow && etaInit.etaRightOfCi
      && etaInit.countVariant.includes('lining-nums') && etaInit.countVariant.includes('tabular-nums')
      && etaInit.etaVariant.includes('lining-nums') && etaInit.etaVariant.includes('tabular-nums')
      && etaInit.ciVariant.includes('lining-nums') && etaInit.ciVariant.includes('tabular-nums'),
      `expected single-row Active + CI tab group and right-aligned ETA beside gear (#6872): ${JSON.stringify(etaInit)}`);

    // Under 1m: uses unified 'Ns' format matching Running time and ticks live (#7348); anchored non-rolling estimate ticks down and shows honest '—'/overdue when past median (#5658); parked workers excluded; clearing all hides #next-eta
    const etaDynamic = await page.evaluate(async () => {
      const savedAw = structuredClone(DATA.active_work);
      const savedOrders = structuredClone(DATA.orders);
      const savedWorkers = structuredClone(DATA.workers);
      const prevBusy = simqUi.busy;
      simqUi.busy = true;
      try {
        const el = document.getElementById('next-eta');
        const val = document.getElementById('next-eta-val');
        const now0 = Date.now();
        const soonIso = new Date(now0 + 45_000).toISOString();
        DATA.workers = [];
        DATA.orders = [{ id: 901, title: 'Earlier order ETA', status: 'running', eta_at: soonIso, host: 'homebase' }];
        renderWorkers();
        const t1 = val.textContent.trim();
        const title1 = el.title;
        await new Promise((r) => setTimeout(r, 2300));
        const t2 = val.textContent.trim();
        const h1m32 = fmtCountdown(1 * 3600 + 32 * 60);
        const h27m15 = fmtCountdown(27 * 3600 + 15 * 60);
        const m2 = fmtCountdown(135);
        // Running order WITHOUT explicit eta_at (started 5m ago, within 25m median) shows anchored countdown that ticks down
        const start5mAgo = new Date(now0 - 300_000).toISOString();
        DATA.orders = [{ id: 905, title: 'Running order no explicit eta', status: 'running', eta_at: '', started_at: start5mAgo, updated_at: start5mAgo, host: 'homebase' }];
        DATA.active_work = { ...savedAw, simq: [], next_eta: null };
        renderWorkers();
        const fallbackVisible = !el.hidden && /^\d+m$/.test(val.textContent.trim());
        const estAtT0 = computeNextEta(now0);
        const estAtT1 = computeNextEta(now0 + 120_000);
        const estTicksDown = !!(estAtT0 && estAtT1 && estAtT0.etaMs === estAtT1.etaMs && (estAtT1.etaMs - (now0 + 120_000)) === (estAtT0.etaMs - now0) - 120_000);
        const estDropsPastMedian = computeNextEta(now0 + 1_300_000) === null;
        // Order past median (started 3h ago) must NEVER produce rolling future 'ETA 22m'/'30m' -> header shows honest '—' and Orders omit ETA completely (#5736)
        const start3hAgo = new Date(now0 - 10_800_000).toISOString();
        DATA.orders = [{ id: 906, title: 'Overrun past median', status: 'running', eta_at: '', est_eta_at: '', eta_estimated: true, eta_overdue: true, started_at: start3hAgo, updated_at: start3hAgo, host: 'homebase' }];
        DATA.active_work = { ...savedAw, simq: [], next_eta: null };
        renderWorkers();
        const pastMedianHeader = !el.hidden && val.textContent.trim() === '—';
        const orderEtaText = document.querySelector('#active-tasks [data-order="906"] .simq-col-eta')?.textContent.trim() || '';
        // Worker past explicit eta_at shows '—' (never 'overdue') and '—' in header (#5736)
        const pastExpIso = new Date(now0 - 120_000).toISOString();
        DATA.workers = [{ name: 'past-w', session: 'w-past-w', host: 'homebase', state: 'active', parked: false, eta_at: pastExpIso, created_at: start3hAgo, order: { id: 907, title: 'Past explicit eta' } }];
        DATA.orders = [{ id: 907, title: 'Past explicit eta', status: 'running', worker: 'w-past-w', eta_at: pastExpIso, est_eta_at: '', eta_overdue: true, started_at: start3hAgo, host: 'homebase' }];
        renderWorkers();
        // The worker is attached to its running Order, so its timing is the Order row's ETA cell (no separate worker row)
        const pastExpWorkerRow = document.querySelector('#active-workers .worker-btn[data-worker="past-w"]') ? 'standalone worker row' : (document.querySelector('#active-tasks [data-order="907"] .simq-col-eta')?.textContent.trim() || '');
        const activeHasOverdue = /\boverdue\b/i.test(document.getElementById('active-view')?.innerText || '');
        // Parked worker's order (even with future eta_at and recent start) is excluded from header next-ETA and shows no fake countdown
        const futureIso = new Date(now0 + 600_000).toISOString();
        DATA.workers = [{ name: 'parked-w', session: 'w-parked-w', host: 'homebase', state: 'parked', parked: true, parked_reason: 'waiting at prompt', created_at: start5mAgo, order: { id: 908, title: 'Parked work' } }];
        DATA.orders = [{ id: 908, title: 'Parked work', status: 'running', worker: 'w-parked-w', worker_parked: true, eta_at: futureIso, started_at: start5mAgo, host: 'homebase' }];
        DATA.active_work = { ...savedAw, simq: [], next_eta: null };
        renderWorkers();
        const parkedHidesHeader = el.hidden;
        const parkedWorkerText = document.querySelector('.worker-btn[data-worker="parked-w"]') ? 'standalone worker row' : (document.querySelector('#active-tasks [data-order="908"] .simq-col-eta')?.textContent || '');
        // Bidirectional: unparking that same worker restores its future ETA in header
        DATA.workers = [{ name: 'parked-w', session: 'w-parked-w', host: 'homebase', state: 'active', parked: false, created_at: start5mAgo, order: { id: 908, title: 'Parked work' } }];
        DATA.orders = [{ id: 908, title: 'Parked work', status: 'running', worker: 'w-parked-w', worker_parked: false, eta_at: futureIso, started_at: start5mAgo, host: 'homebase' }];
        renderWorkers();
        const unparkedShowsHeader = !el.hidden && /^\d+m$/.test(val.textContent.trim());
        // Delivered/expired order + no active simq -> hides #next-eta cleanly
        DATA.workers = [];
        DATA.orders = [{ id: 901, title: 'Earlier order ETA', status: 'delivered', eta_at: soonIso, host: 'homebase' }];
        DATA.active_work = { ...savedAw, simq: [], next_eta: null };
        renderWorkers();
        const hiddenWhenEmpty = el.hidden;
        return {
          t1, t2, h1m32, h27m15, m2, title1, fallbackVisible, estTicksDown, estDropsPastMedian,
          pastMedianHeader, orderEtaText, pastExpWorkerRow, activeHasOverdue,
          parkedHidesHeader, parkedWorkerText, unparkedShowsHeader, hiddenWhenEmpty,
        };
      } finally {
        DATA.workers = savedWorkers;
        DATA.orders = savedOrders;
        DATA.active_work = savedAw;
        simqUi.busy = prevBusy;
        renderWorkers();
      }
    });
    const visibleAfterRestore = await page.evaluate(() => !document.getElementById('next-eta').hidden);
    assert(/^\d+s$/.test(etaDynamic.t1) && /^\d+s$/.test(etaDynamic.t2)
      && etaDynamic.t1 !== etaDynamic.t2
      && etaDynamic.h1m32 === '1h 32m' && etaDynamic.h27m15 === '27h 15m' && etaDynamic.m2 === '2m'
      && etaDynamic.title1.includes('Order #901')
      && etaDynamic.fallbackVisible && etaDynamic.estTicksDown && etaDynamic.estDropsPastMedian
      && etaDynamic.pastMedianHeader && etaDynamic.orderEtaText === '—'
      && etaDynamic.pastExpWorkerRow === '—' && !etaDynamic.activeHasOverdue
      && etaDynamic.parkedHidesHeader && etaDynamic.parkedWorkerText.includes('parked') && !etaDynamic.parkedWorkerText.includes('ETA')
      && etaDynamic.unparkedShowsHeader
      && etaDynamic.hiddenWhenEmpty && visibleAfterRestore,
      `dynamic header countdown + anchored ETA + parked exclusion check failed: ${JSON.stringify({ ...etaDynamic, visibleAfterRestore })}`);

    // Clicking Active (N) from a room or while scrolled down always lands cleanly at the TOP of #active-view (#5884)
    await page.evaluate(() => {
      const av = document.getElementById('active-view');
      const pad = document.createElement('div');
      pad.id = '__scroll-pad';
      pad.style.flex = 'none';
      pad.style.height = '1600px';
      av.appendChild(pad);
      av.scrollTop = 450;
    });
    await page.click('#ci-tab');
    await page.waitForFunction(() => document.getElementById('active-view').hidden);
    await page.click('#active-tab');
    await page.waitForFunction(() => !document.getElementById('active-view').hidden, { timeout: 3000 });
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    const topAfterOpen = await page.evaluate(() => {
      const av = document.getElementById('active-view');
      const afterSwitch = av.scrollTop;
      av.scrollTop = 500;
      return { afterSwitch, scrolledDown: av.scrollTop };
    });
    await page.click('#active-tab');
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    const topAfterReclick = await page.evaluate(() => {
      const av = document.getElementById('active-view');
      const top = av.scrollTop;
      const pad = document.getElementById('__scroll-pad');
      if (pad) pad.remove();
      renderWorkers();
      return top;
    });
    assert(topAfterOpen.afterSwitch === 0 && topAfterOpen.scrolledDown > 0 && topAfterReclick === 0,
      `clicking Active must always land at top of #active-view: ${JSON.stringify({ topAfterOpen, topAfterReclick })}`);

    // Verify all plain-English adaptive host states render cleanly across multi-host laptops + homebase inside #active-hosts
    const statesCheck = await page.evaluate(() => {
      const saved = structuredClone(DATA.active_work);
      const scenarios = [
        { mode: 'quiet', reason: 'user active', load_1m: 6, load_cap: 14, cpus: 16, utilization_pct: 43, expect: 'Quiet (user active)' },
        { mode: 'battery', reason: 'on battery', on_battery: true, battery_pct: 65, load_1m: 3, load_cap: 7, cpus: 16, utilization_pct: 43, expect: 'Low power (battery)' },
        { mode: 'battery', reason: 'not charging', on_battery: false, not_charging: true, battery_pct: 42, load_1m: 3, load_cap: 7, cpus: 16, utilization_pct: 43, expect: 'Low power (42% · not charging)' },
        { mode: 'low_battery', reason: 'low battery 7%', on_battery: false, not_charging: true, battery_pct: 7, paused: true, load_1m: 1, load_cap: 0, cpus: 16, utilization_pct: 100, expect: 'Low battery 7% · paused' },
        { mode: 'throttled', reason: 'memory pressure', load_1m: 6, load_cap: 9, cpus: 10, memory_pressure: 2, utilization_pct: 67, expect: 'Throttled (memory)' },
        { mode: 'throttled', reason: 'thermal throttle', load_1m: 8, load_cap: 10.8, cpus: 10, thermal_speed_limit: 60, utilization_pct: 74, expect: 'Throttled (thermal)' },
        { mode: 'full', reason: '', load_1m: 22, load_cap: 18, cpus: 10, utilization_pct: 122, expect: 'Busy · queued' },
      ];
      const out = [];
      for (const sc of scenarios) {
        DATA.active_work = {
          ...saved,
          hosts: [
            { host: 'homebase', local: true, host_load: { ...sc, cpus: sc.cpus } },
            { host: 'peer-laptop', local: false, host_load: { mode: 'battery', reason: 'on battery', load_1m: 3, load_cap: 7, cpus: 16, utilization_pct: 43 } },
          ],
        };
        renderWorkers();
        const hostsTxt = document.getElementById('active-hosts')?.textContent.trim() || '';
        out.push({ expect: sc.expect, ok: hostsTxt.includes(sc.expect) && hostsTxt.includes('Low power (battery)'), hostsTxt });
      }
      DATA.active_work = saved;
      renderWorkers();
      return out;
    });
    assert(statesCheck.every((s) => s.ok), `hardware status states failed: ${JSON.stringify(statesCheck)}`);

    // Expand #103, change priority via native select (low -> high) and verify it reorders ahead of #102
    await page.click('#active-tasks [data-simq-toggle="103"]');
    await page.waitForSelector('#active-tasks select[data-simq-priority="103"]', { timeout: 3000 });
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/priority') && r.status() === 200),
      page.select('#active-tasks select[data-simq-priority="103"]', 'high'),
    ]);
    await page.waitForFunction(() => {
      const ids = [...document.querySelectorAll('#active-tasks [data-simq]')].map((el) => el.dataset.simq);
      const sel = document.querySelector('#active-tasks select[data-simq-priority="103"]');
      return ids.join(',') === '101,103,102' && sel && sel.value === 'high';
    }, { timeout: 3000 });

    // Quick bump #103 (high -> urgent); bump button becomes disabled
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/priority') && r.status() === 200),
      page.click('#active-tasks [data-simq-bump="103"]'),
    ]);
    await page.waitForFunction(() => {
      const sel = document.querySelector('#active-tasks select[data-simq-priority="103"]');
      const bump = document.querySelector('#active-tasks [data-simq-bump="103"]');
      return sel && sel.value === 'urgent' && bump && bump.disabled;
    }, { timeout: 3000 });

    // Expand #102 and set due deadline (+90m)
    await page.click('#active-tasks [data-simq-toggle="102"]');
    await page.waitForSelector('#active-tasks [data-simq-due-edit="102"]', { timeout: 3000 });
    await page.click('#active-tasks [data-simq-due-edit="102"]');
    await page.waitForSelector('#active-tasks form[data-simq-due-form="102"] .simq-due-input', { timeout: 3000 });
    await page.type('#active-tasks form[data-simq-due-form="102"] .simq-due-input', '+90m');
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/due') && r.status() === 200),
      page.click('#active-tasks form[data-simq-due-form="102"] button[type="submit"]'),
    ]);
    await page.waitForFunction(() => {
      const pill = document.querySelector('#active-tasks [data-simq="102"] .simq-due-pill');
      return pill && /due in/i.test(pill.textContent);
    }, { timeout: 3000 });

    // Clear due deadline on #102
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/due') && r.status() === 200),
      page.click('#active-tasks [data-simq-due-clear="102"]'),
    ]);
    await page.waitForFunction(() => {
      return !document.querySelector('#active-tasks [data-simq="102"] .simq-due-pill')
        && !!document.querySelector('#active-tasks [data-simq-due-edit="102"]');
    }, { timeout: 3000 });

    // Invalid deadline surfaces inline error and cancel closes form
    await page.click('#active-tasks [data-simq-due-edit="102"]');
    await page.waitForSelector('#active-tasks form[data-simq-due-form="102"] .simq-due-input', { timeout: 3000 });
    await page.type('#active-tasks form[data-simq-due-form="102"] .simq-due-input', 'not-a-real-time');
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/due') && r.status() === 400),
      page.click('#active-tasks form[data-simq-due-form="102"] button[type="submit"]'),
    ]);
    await page.waitForFunction(() => !!document.querySelector('#active-tasks .simq-err')?.textContent.trim(), { timeout: 3000 });
    await page.click('#active-tasks [data-simq-due-cancel]');
    await page.waitForFunction(() => !document.querySelector('#active-tasks .simq-due-form'), { timeout: 3000 });

    // Cancel waiting job #103 (already expanded)
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/rm') && r.status() === 200),
      page.click('#active-tasks [data-simq-rm="103"]'),
    ]);
    await page.waitForFunction(() => !document.querySelector('#active-tasks [data-simq="103"]'), { timeout: 3000 });

    // Expand running job #101 and stop it
    await page.click('#active-tasks [data-simq-toggle="101"]');
    await page.waitForSelector('#active-tasks [data-simq-rm="101"]', { timeout: 3000 });
    await page.waitForFunction(() => !simqUi.busy, { timeout: 5000 }); // a post issued while the previous one is still refreshing is ignored by design
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/simq/rm') && r.status() === 200),
      page.click('#active-tasks [data-simq-rm="101"]'),
    ]);
    await page.waitForFunction(() => {
      const ids = [...document.querySelectorAll('#active-tasks [data-simq]')].map((el) => el.dataset.simq);
      return ids.join(',') === '102';
    }, { timeout: 4000 });

    // Phone viewport: zero horizontal overflow, exact 44px collapsed row height, clean single-row nav with >=44px touch targets (including gear)
    await page.setViewport({ width: 390, height: 844, isMobile: true, hasTouch: true });
    await page.waitForSelector('#active-tasks [data-simq-toggle="102"]', { timeout: 5000 });
    const phoneCollapsed = await page.evaluate(() => {
      const row = document.querySelector('#active-tasks [data-simq="102"]');
      return {
        rowH: Math.round(row.getBoundingClientRect().height),
        summaryH: Math.round(row.querySelector('.simq-summary').getBoundingClientRect().height),
        expanded: row.querySelector('.simq-summary').getAttribute('aria-expanded'),
        titleClipped: (() => { const t = row.querySelector('.simq-summary-title'); return t.scrollWidth > t.clientWidth + 1 || t.getBoundingClientRect().right > window.innerWidth; })(),
      };
    });
    // #102 has a long unbroken filename: the row is at least a 44px touch target and wraps it (never clips it, #339) with no hidden extra height
    assert(phoneCollapsed.rowH >= 44 && phoneCollapsed.rowH <= 90 && phoneCollapsed.summaryH === phoneCollapsed.rowH && phoneCollapsed.expanded === 'false' && !phoneCollapsed.titleClipped,
      `phone collapsed row must be a >=44px touch target with wrapped, unclipped title: ${JSON.stringify(phoneCollapsed)}`);
    await page.click('#active-tasks [data-simq-toggle="102"]');
    await page.waitForSelector('#active-tasks select[data-simq-priority="102"]', { timeout: 3000 });
    const phone = await page.evaluate(() => {
      const saved = structuredClone(DATA.active_work);
      const savedOrders = structuredClone(DATA.orders);
      DATA.orders = [{ id: 902, title: 'Phone ETA check', status: 'running', eta_at: new Date(Date.now() + 185_000).toISOString(), host: 'homebase' }];
      DATA.active_work = {
        ...saved,
        hosts: [
          { host: 'homebase', local: true, host_load: { mode: 'full', load_1m: 9.4, load_cap: 18, cpus: 10, utilization_pct: 52 } },
          { host: 'peer-laptop', local: false, host_load: { mode: 'quiet', reason: 'user active', load_1m: 6, load_cap: 14, cpus: 16, utilization_pct: 43 } },
        ],
      };
      renderWorkers();
      const av = document.getElementById('active-view');
      const sq = document.getElementById('active-tasks');
      const de = document.documentElement;
      const tabEl = document.getElementById('active-tab');
      const tabR = tabEl.getBoundingClientRect();
      const ciR = document.getElementById('ci-tab').getBoundingClientRect();
      const gearR = document.getElementById('gear').getBoundingClientRect();
      const etaEl = document.getElementById('next-eta');
      const summaryH = Math.round(document.querySelector('#active-tasks .simq-summary').getBoundingClientRect().height);
      const ctrls = [...document.querySelectorAll('#active-tasks .simq-bar button, #active-tasks .simq-bar select, #active-tasks .simq-summary')].map((el) => {
        const r = el.getBoundingClientRect();
        return { tag: el.tagName, text: el.textContent.trim().slice(0, 20), w: Math.round(r.width), h: Math.round(r.height) };
      });
      const res = {
        viewOverflow: av.scrollWidth > av.clientWidth + 1,
        secOverflow: sq.scrollWidth > sq.clientWidth + 1,
        docOverflow: de.scrollWidth > de.clientWidth + 1,
        barOverflow: document.querySelector('.topbar').scrollWidth > window.innerWidth + 1,
        etaHiddenOnPhone: getComputedStyle(etaEl).display === 'none',
        tabsSingleRow: Math.abs(tabR.top - ciR.top) <= 1 && Math.round(tabR.height) === 44 && Math.round(ciR.height) === 44 && tabR.right <= ciR.left + 1,
        gearW: Math.round(gearR.width),
        gearH: Math.round(gearR.height),
        tabW: Math.round(tabR.width),
        tabH: Math.round(tabR.height),
        summaryH,
        ctrls,
      };
      DATA.orders = savedOrders;
      DATA.active_work = saved;
      renderWorkers();
      return res;
    });
    assert(!phone.viewOverflow && !phone.secOverflow && !phone.docOverflow && !phone.barOverflow, `phone horizontal overflow: ${JSON.stringify(phone)}`);
    assert(phone.etaHiddenOnPhone && phone.tabsSingleRow && phone.tabH >= 44 && phone.tabW >= 44 && phone.gearW >= 44 && phone.gearH >= 44, `phone single-row topbar failed: ${JSON.stringify(phone)}`);
    assert(phone.summaryH >= 44 && phone.summaryH <= 90 && phone.ctrls.length >= 5 && phone.ctrls.every((c) => c.h >= 44), `phone fixed 44px row or touch targets < 44px: ${JSON.stringify(phone)}`);

    console.log('ok   Active queue panel has >=44px collapsed rows (long titles wrap, never clip), tap-to-expand details/controls, plain-English hardware status, zero overflow (desktop+phone), and >=44px phone touch targets');
  } finally { await browser.close(); }
})().catch((e) => { console.error('FAIL', e.stack || e.message); process.exit(1); });
