// Front-and-center Active view (live tmux workers, live agy subagents, orders, excluding retired) and 1:1 tmux worker chat.
const { launch } = require('../quiet-chrome');
const assert = require('assert');
const { execFileSync } = require('child_process');
const path = require('path');
const boardBin = path.resolve(__dirname, '../../bin/board');
(async () => {
  // The unified Active view (#339): Orders sit at the top of #active-tasks with their live attached workers inside
  // (expand the Order to reach them); only workers with NO running Order appear under "Agents with no task" in #active-workers.
  // `loose` is a real tmux worker with no Order, so it is the "Agents with no task" row; `demo` (Order #1) and `lap-demo`
  // (synced from peer-laptop, Order #88) are attached.
  execFileSync(boardBin, ['worker', 'spawn', 'loose', '--dir', require('os').tmpdir()], {
    env: { ...process.env, BOARD_WORKER_CMD: "sh -c 'echo IDLE; while IFS= read -r line; do echo ECHO:$line; done'" },
  });
  const browser = await launch();
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => { throw e; });
    // Open a worker from the Active view the way a person does: an attached worker lives inside its Order (expand it, then
    // click the worker link); a loose worker is its own row under "Agents with no task".
    const openWorker = async (name) => {
      const loose = `#active-workers .worker-btn[data-worker="${name}"]`;
      const orderId = await page.evaluate((n) => (DATA.orders.find((o) => o && o.worker === `w-${n}` && o.status === 'running') || {}).id || 0, name);
      if (!orderId) {
        await page.waitForSelector(loose, { timeout: 5000 });
        await page.click(loose);
        return;
      }
      const link = `#active-tasks [data-order="${orderId}"] .act-link[data-worker="${name}"]`;
      await page.waitForSelector(`#active-tasks [data-order="${orderId}"] [data-order-toggle]`, { timeout: 5000 });
      if (!(await page.$(link))) await page.click(`#active-tasks [data-order="${orderId}"] [data-order-toggle]`);
      // The Active list re-renders on every live poll, so retry a click that lands on a node that was just replaced
      for (let attempt = 0; ; attempt++) {
        try { await page.waitForSelector(link, { visible: true, timeout: 5000 }); await page.click(link); break; } catch (e) { if (attempt >= 3) throw e; }
      }
    };
    await page.setViewport({ width: 1280, height: 800 });
    await page.goto(process.argv[2], { waitUntil: 'load' });
    await page.waitForFunction(() => Number(document.getElementById('active-count').textContent) >= 2, { timeout: 5000 });

    await page.click('#active-tab');
    // Until its program has printed, the row shows the long command that started it.
    await page.waitForFunction(() => document.querySelector('#active-workers .worker-btn[data-worker="loose"] .worker-col-sub')?.textContent === 'IDLE', { timeout: 15000 });
    await page.waitForSelector('#active-tasks [data-order="1"]', { timeout: 5000 });
    const dash = await page.evaluate(() => ({
      activeHidden: document.getElementById('active-view').hidden,
      streamHidden: document.getElementById('stream').hidden,
      badge: document.getElementById('active-count').textContent.trim(),
      text: document.getElementById('active-view').innerText,
      workersText: document.getElementById('active-workers')?.innerText || '',
      tasksText: document.getElementById('active-tasks')?.innerText || '',
      workerBtnsInTasks: document.querySelectorAll('#active-tasks .worker-btn').length,
      ordersIds: [...document.querySelectorAll('#active-tasks [data-order]')].map((el) => el.dataset.order),
      subagents: [...document.querySelectorAll('#active-workers [data-subagent] .act-title')].map((el) => el.textContent.trim()),
      hasTalkGraph: !!document.querySelector('#talk, .talk-map, .talk-dot'),
      sectionIds: [...document.querySelectorAll('#active-view section.act-sec:not([hidden])')].map((s) => s.id),
    }));
    assert(!dash.activeHidden && !dash.streamHidden, JSON.stringify(dash));
    assert(!dash.hasTalkGraph, `communication graph must be removed: ${JSON.stringify(dash)}`);
    assert.deepStrictEqual(dash.sectionIds, ['active-tasks', 'active-hosts', 'active-workers'], JSON.stringify(dash));
    // Orders lead the view; each running Order owns its live attached worker (no duplicate worker rows) and the loose worker is an "Agents with no task" row
    assert(dash.workersText.includes('Agents with no task') && dash.workersText.includes('w-loose') && !dash.workersText.includes('w-demo') && !dash.workersText.includes('w-lap-demo'),
      `only workers without an Order belong under Agents with no task: ${JSON.stringify(dash)}`);
    assert(dash.tasksText.includes('Demo deliverable') && dash.tasksText.includes('Laptop Remote Order') && dash.tasksText.includes('Queued Laptop Order'), JSON.stringify(dash));
    assert(dash.ordersIds.join(',') === '88,1,90' || (dash.ordersIds.slice(0, 2).sort().join(',') === '1,88' && dash.ordersIds[2] === '90'),
      `running Orders (own workers) come before queued ones in #active-tasks: ${JSON.stringify(dash.ordersIds)}`);
    assert(dash.workerBtnsInTasks === 0, `attached workers must not render as standalone rows: ${JSON.stringify(dash)}`);
    // Attached workers are reached through their Order: expand it to see the worker, its age and (for a synced worker) its host
    for (const id of ['1', '88']) await page.click(`#active-tasks [data-order="${id}"] [data-order-toggle]`);
    const attached = await page.evaluate(() => ({
      demo: document.querySelector('#active-tasks [data-order="1"] .order-workers')?.parentElement.innerText.replace(/\s+/g, ' ').trim() || '',
      lap: document.querySelector('#active-tasks [data-order="88"] .order-worker')?.innerText.replace(/\s+/g, ' ').trim() || '',
      demoLink: document.querySelectorAll('#active-tasks [data-order="1"] .act-link[data-worker="demo"]').length,
      lapLink: document.querySelectorAll('#active-tasks [data-order="88"] .act-link[data-worker="lap-demo"]').length,
      lapHost: document.querySelector('#active-tasks [data-order="88"] .act-link[data-worker="lap-demo"]')?.dataset.host || '',
    }));
    assert(attached.demo.includes('w-demo') && attached.lap.includes('w-lap-demo') && /laptop/i.test(attached.lap) && attached.demoLink === 1 && attached.lapLink === 1 && attached.lapHost === 'peer-laptop', JSON.stringify(attached));
    for (const id of ['1', '88']) await page.click(`#active-tasks [data-order="${id}"] [data-order-toggle]`);
    assert(dash.subagents.includes('Chamber Mix Engineer') && dash.subagents.includes('Laptop Subagent') && dash.text.includes('Mixing Chamber T4 at 25% room.'), JSON.stringify(dash));
    assert(!dash.text.includes('Old Retired Agent') && !dash.text.includes('retired at 6:18'), JSON.stringify(dash));
    // Deduplication & delivered-zombie exclusion in Active (the stale peer-laptop copy of `demo` must not show up anywhere)
    await page.click('#active-tasks [data-order="1"] [data-order-toggle]');
    const dedupCheck = await page.evaluate(() => ({
      demoRows: document.querySelectorAll('[data-worker="demo"]').length,
      demoHost: document.querySelector('#active-tasks .act-link[data-worker="demo"]')?.dataset.host || '',
      hasFinished: !!document.querySelector('[data-worker="lap-finished"]'),
      text: document.getElementById('active-view').innerText,
    }));
    await page.click('#active-tasks [data-order="1"] [data-order-toggle]');
    assert(dedupCheck.demoRows === 1 && dedupCheck.demoHost === 'homebase'
      && !dedupCheck.hasFinished && !dedupCheck.text.includes('w-lap-finished') && !dedupCheck.text.includes('STALE_DUP_LAPTOP'),
      JSON.stringify(dedupCheck));
    // Consolidated unique count: 1 loose worker + 2 unowned subagents + 3 orders (2 running with their own workers + 1 queued) = 6 (attached workers are NOT double-counted)
    assert(Number(dash.badge) === 6, `expected consolidated active badge === 6, got ${dash.badge}`);

    // Compact tabular Workers & unified Tasks with sortable Running/ETA columns (never 'overdue'); Orders show '—' for ETA (#5736, #6840)
    const tableCheck = await page.evaluate(() => {
      const wRow = document.querySelector('#active-workers .worker-btn.worker-summary');
      const wH = wRow ? wRow.getBoundingClientRect().height : 999;
      const wHeaders = [...document.querySelectorAll('#active-workers [data-worker-sort]')].map((b) => b.dataset.workerSort);
      const tHeaders = [...document.querySelectorAll('#active-tasks [data-task-sort]')].map((b) => b.dataset.taskSort);
      const singleOpenEta = document.querySelector('#active-tasks [data-order="90"] .simq-col-eta')?.textContent.trim();
      const singleOpenAge = document.querySelector('#active-tasks [data-order="90"] .simq-col-elapsed')?.textContent.trim();
      const singleOpenH = Math.round(document.querySelector('#active-tasks [data-order="90"]')?.getBoundingClientRect().height || 999);
      const futureIso = new Date(Date.now() + 900 * 1000).toISOString();
      const pastIso = new Date(Date.now() - 300 * 1000).toISOString();
      // Bidirectional: future ETA on a worker shows countdown; past ETA shows '—' (never 'overdue'); Orders show '—' (no fake ETA)
      const looseW = DATA.workers.find((w) => w.name === 'loose');
      const prevEta = looseW ? looseW.eta_at : '';
      if (looseW) looseW.eta_at = futureIso;
      DATA.orders.push({ id: 999, title: 'Unstarted queued order', status: 'open', eta_at: pastIso, created_at: new Date().toISOString(), host: 'homebase', room: 'team' });
      renderWorkers();
      const futureWorkerEta = document.querySelector('#active-workers .worker-btn[data-worker="loose"] .simq-col-eta')?.textContent.trim();
      if (looseW) looseW.eta_at = pastIso;
      renderWorkers();
      const pastWorkerEtaEl = document.querySelector('#active-workers .worker-btn[data-worker="loose"] .simq-col-eta');
      const pastWorkerEta = pastWorkerEtaEl?.textContent.trim();
      const pastWorkerOverdueCls = !!pastWorkerEtaEl?.classList.contains('overdue');
      const tasksText = document.getElementById('active-tasks')?.innerText || '';
      const twoOpenH = Math.round(document.querySelector('#active-tasks [data-order="999"]')?.getBoundingClientRect().height || 999);
      const hasReorderBtns = document.querySelectorAll('#active-tasks [data-order="999"] [data-order-move]').length;
      if (looseW) looseW.eta_at = prevEta;
      DATA.orders = DATA.orders.filter((o) => o.id !== 999);
      renderWorkers();
      return { wH, wHeaders, tHeaders, singleOpenEta, singleOpenAge, singleOpenH, twoOpenH, hasReorderBtns, futureWorkerEta, pastWorkerEta, pastWorkerOverdueCls, tasksHasOverdue: /overdue/i.test(tasksText) };
    });
    assert(tableCheck.wH <= 64
      && tableCheck.wHeaders.join(',') === 'name,elapsed,eta'
      && tableCheck.tHeaders.join(',') === 'title,elapsed,eta'
      && tableCheck.singleOpenEta === '—'
      && tableCheck.singleOpenAge === 'queued'
      && tableCheck.singleOpenH === 44
      && tableCheck.twoOpenH === 44
      && tableCheck.hasReorderBtns === 2
      && /^\d+m$/.test(tableCheck.futureWorkerEta || '')
      && tableCheck.pastWorkerEta === '—'
      && !tableCheck.pastWorkerOverdueCls
      && !tableCheck.tasksHasOverdue,
      JSON.stringify(tableCheck));
    await page.click('#active-workers [data-worker-sort="eta"]');
    await page.waitForSelector('#active-workers [data-worker-sort="eta"].is-sorted', { timeout: 2000 });
    await page.click('#active-tasks [data-task-sort="elapsed"]');
    await page.waitForSelector('#active-tasks [data-task-sort="elapsed"].is-sorted', { timeout: 2000 });
    await page.evaluate(() => { simqUi.taskSortCol = ''; renderWorkers(); });

    // "Move to homebase on handoff" UI button/row is completely removed from worker and order cards (#6518, #6548)
    const noMigUi = await page.evaluate(() => {
      const avText = document.getElementById('active-view')?.innerText || '';
      const looseWorkerItem = document.querySelector('.worker-btn[data-worker="loose"]')?.closest('.act-item');
      const looseWorkerBtn = document.querySelector('.worker-btn[data-worker="loose"]');
      const lapOrderItem = document.querySelector('#active-tasks [data-order="90"]')?.closest('.act-item');
      const lapOrderSummary = document.querySelector('#active-tasks [data-order="90"] .order-summary');
      return {
        hasText: /Move to homebase/i.test(avText),
        migRows: document.querySelectorAll('.act-migrate-row, [data-worker-migrate], [data-order-migrate]').length,
        looseWorkerDeltaH: looseWorkerItem && looseWorkerBtn ? Math.round(looseWorkerItem.getBoundingClientRect().height - looseWorkerBtn.getBoundingClientRect().height) : 999,
        lapOrderH: lapOrderItem ? Math.round(lapOrderItem.getBoundingClientRect().height) : 999,
        lapOrderSummaryH: lapOrderSummary ? Math.round(lapOrderSummary.getBoundingClientRect().height) : 999,
      };
    });
    assert(!noMigUi.hasText && noMigUi.migRows === 0
      && noMigUi.looseWorkerDeltaH <= 2 && noMigUi.lapOrderH <= 46 && noMigUi.lapOrderSummaryH === 44,
      `Move to homebase row must be removed with zero added cell height: ${JSON.stringify(noMigUi)}`);

    // Compact zero-added-cell-height inline queue reordering (up/down buttons + drag-and-drop) persisted to SQLite (#6518)
    const { execFileSync } = require('child_process');
    const path = require('path');
    const boardBin = path.resolve(__dirname, '../../bin/board');
    const q1 = JSON.parse(execFileSync(boardBin, ['order', 'add', 'Queued alpha task', '--deliverable', 'Alpha', '--room', 'team', '--note', 'Scheduled: surplus budget only', '--json'], { encoding: 'utf8' })).id;
    const q2 = JSON.parse(execFileSync(boardBin, ['order', 'add', 'Queued beta task', '--deliverable', 'Beta', '--room', 'team', '--json'], { encoding: 'utf8' })).id;
    // A closed row says only its state; what it waits for, its note and its queue line stand whole in what a tap opens (#463)
    const q3 = JSON.parse(execFileSync(boardBin, ['order', 'add', 'A queued task with quite a long title that has to give way', '--deliverable', 'Gamma', '--room', 'team', '--note', 'then the vendored part', '--after', `${q1},${q2}`, '--json'], { encoding: 'utf8' })).id;
    const ask = await page.evaluate(async () => (await (await fetch('/api/posts', { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ board: 'team', author: 'cy', to: 'ben', tags: 'needs-reply', body: '@ben May the short task begin?' }) })).json()).id);
    const q4 = JSON.parse(execFileSync(boardBin, ['order', 'add', 'A short task', '--deliverable', 'Delta', '--room', 'team', '--after', `ben:${ask}`, '--json'], { encoding: 'utf8' })).id;
    for (const vp of [{ width: 375, height: 812, hasTouch: true, isMobile: true }, { width: 1280, height: 800, hasTouch: false, isMobile: false }]) {
      await page.setViewport(vp);
      await page.evaluate(() => refreshActive({ force: true }));
      for (const [id, state, reason] of [[q3, 'waiting', `waits for #${q1}, #${q2}: then the vendored part`], [q4, 'needs reply', 'waits for Ben']]) {
        const toggle = `#active-tasks [data-order="${id}"] [data-order-toggle]`;
        await page.waitForSelector(toggle, { visible: true, timeout: 5000 });
        const closed = await page.evaluate((oid) => {
          const row = document.querySelector(`#active-tasks [data-order="${oid}"]`);
          const box = (e) => { const r = e.getBoundingClientRect(); return { l: r.left, t: r.top, r: r.right, b: r.bottom }; };
          const st = row.querySelector('.order-status-col'), title = row.querySelector('.simq-summary-title');
          const words = document.createRange(); words.selectNodeContents(st);
          row.scrollIntoView({ block: 'center' });
          const r = words.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          return { text: row.innerText, html: row.outerHTML, state: st.innerText.trim(), st: box(words), title: box(title), row: box(row),
            link: hit?.closest('a')?.getAttribute('href') || '', linkH: st.getBoundingClientRect().height, titleH: row.querySelector('[data-order-toggle]').getBoundingClientRect().height, clipped: st.scrollWidth > st.clientWidth, onToggle: !!hit?.closest('[data-order-toggle]'), wide: document.documentElement.scrollWidth > innerWidth };
        }, id);
        assert(closed.state === state && !/waits for|vendored|simq \d/.test(closed.html) && !closed.wide
          && closed.st.t >= closed.row.t && closed.st.b <= closed.row.b, JSON.stringify(closed));
        const asks = id === q4;
        assert(closed.link === (asks ? `#${ask}` : '') && !closed.clipped, `only the words that ask are a link: ${JSON.stringify(closed)}`);
        if (asks && vp.width === 375) assert(closed.linkH >= 44 && closed.titleH >= 44, `the title and the question are 44px each: ${JSON.stringify(closed)}`);
        if (vp.width === 375) assert(closed.onToggle === !asks && closed.st.t >= closed.title.b - 1 && Math.abs(closed.st.l - closed.title.l) <= 1, `the state stands under the title, in its button: ${JSON.stringify(closed)}`);
        if (process.env.SHOT_DIR) { const el = await page.$(`#active-tasks [data-order="${id}"]`); await el.screenshot({ path: `${process.env.SHOT_DIR}/closed-${id}-${vp.width}.png` }); }
        await page.click(toggle);
        await page.waitForSelector(`#order-detail-${id}:not([hidden])`, { timeout: 3000 });
        const notes = await page.$$eval(`#order-detail-${id} .order-detail-note`, (els) => els.map((e) => e.textContent));
        assert.deepStrictEqual(notes.map((n) => n.replace(/ \(#\d+\)$/, '')), [reason]);
        if (process.env.SHOT_DIR) { const el = await page.$(`#active-tasks [data-order="${id}"]`); await el.screenshot({ path: `${process.env.SHOT_DIR}/open-${id}-${vp.width}.png` }); }
        await page.click(toggle);
      }
      // One tap on the words opens the post that asks, and Back returns to the list (#517)
      await page.click(`#active-tasks [data-order="${q4}"] a.needs-ben`);
      await page.waitForFunction((id) => {
        const post = document.querySelector(`#msgs .msg[data-id="${id}"]`), r = post?.getBoundingClientRect();
        // Beside the list on a computer, in its place on a phone: either way nothing covers the post.
        return r && r.height > 0 && r.top >= 0 && r.bottom <= innerHeight && post.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
      }, { timeout: 20000 }, ask).catch(async () => assert.fail(`the tap did not bring the question into view: ${JSON.stringify(await page.evaluate((id) => {
        const r = document.querySelector(`#msgs .msg[data-id="${id}"]`)?.getBoundingClientRect();
        return { hash: location.hash, active: !document.getElementById('active-view').hidden, top: r?.top, bottom: r?.bottom, inner: innerHeight, width: innerWidth, room: state.room, posts: document.querySelectorAll('#msgs .msg').length };
      }, ask))}`));
      await page.goBack();
      await page.waitForSelector(`#active-tasks [data-order="${q4}"] a.needs-ben`, { visible: true, timeout: 20000 });
    }
    // An agent's own page says it with the same link, and an answer takes the words away
    const meta = await page.evaluate((id) => {
      const saved = { worker: state.worker, workers: DATA.workers, orders: DATA.orders };
      try {
        DATA.orders = DATA.orders.map((o) => (o.id === id ? { ...o, worker: 'w-asks517' } : o));
        DATA.workers = [{ name: 'asks517', session: 'w-asks517', host: 'homebase', cwd: '/tmp', created_at: new Date().toISOString(), state: 'waiting', waiting: true, order: { id } }];
        state.worker = 'asks517';
        renderWorkerMeta();
        const a = document.querySelector('#worker-meta a.needs-ben');
        return a && { text: a.textContent, href: a.getAttribute('href') };
      } finally { Object.assign(DATA, { orders: saved.orders, workers: saved.workers }); state.worker = saved.worker; renderWorkerMeta(); }
    }, q4);
    assert.deepStrictEqual(meta, { text: 'needs reply', href: `#${ask}` });
    await page.evaluate(async (id) => { await fetch('/api/posts', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ board: 'team', author: 'ben', reply: id, body: 'Not yet, wait for the hall' }) }); await refreshActive({ force: true }); }, ask);
    await page.waitForFunction((id) => { const r = document.querySelector(`#active-tasks [data-order="${id}"]`); return r && !r.querySelector('.needs-ben'); }, { timeout: 20000 }, q4);
    // The same for an agent's row, and for a running order whose note says what it waits for
    const quiet = await page.evaluate(() => {
      const saved = { orders: DATA.orders, workers: DATA.workers, work: DATA.active_work, worker: state.worker, busy: simqUi.busy }, at = new Date().toISOString();
      simqUi.busy = true;
      try {
        const agent = (name, more) => ({ name, session: `w-${name}`, host: 'homebase', cwd: `/tmp/${name}`, created_at: at, state: 'waiting', waiting: true, waiting_reason: 'simq #801 (waiting for slot)', last_line: 'simq: #801 waits for cores', order: null, ...more });
        DATA.workers = [agent('idle463'), agent('busy463')];
        DATA.orders = [{ id: 963, title: 'Runs', status: 'running', note: 'Waits for the other fix', worker: 'w-busy463', host: 'homebase', deliverable: 'x', created_at: at, updated_at: at, started_at: at }];
        const job = (id, st, worker) => ({ id, state: st, label: `Suite ${id}`, worker, host: 'homebase', enqueued_at: at, started_at: at });
        DATA.active_work = { ...DATA.active_work, subagents: [], simq: [job('801', 'waiting', 'idle463'), job('802', 'running', 'busy463'), job('803', 'waiting', 'busy463')] };
        renderWorkers();
        const row = document.querySelector('#active-workers [data-worker="idle463"]');
        const closed = [row.outerHTML, document.querySelector('#active-tasks [data-order="963"]').outerHTML];
        const states = [row.querySelector('.simq-col-elapsed').textContent, document.querySelector('#active-tasks [data-order="963"] .simq-col-elapsed').textContent];
        simqUi.expandedOrders.add('963');
        renderWorkers();
        const order = [...document.querySelectorAll('#order-detail-963 :is(.order-detail-note, .order-detail-simq)')].map((e) => e.textContent);
        state.worker = 'idle463';
        renderWorkerMeta();
        return { closed, states, order, agent: document.getElementById('worker-meta').textContent };
      } finally {
        simqUi.expandedOrders.delete('963');
        DATA.orders = saved.orders; DATA.workers = saved.workers; DATA.active_work = saved.work; state.worker = saved.worker; simqUi.busy = saved.busy;
        renderWorkers();
      }
    });
    assert(quiet.closed.every((h) => !/simq #?\d|waits for|waiting for slot|Suite 80/i.test(h)) && quiet.states.join() === 'waiting,waiting', JSON.stringify(quiet));
    assert.deepStrictEqual(quiet.order, ['simq #801 (waiting for slot)', 'Waits for the other fix', 'simq 1 running · 1 queued: Suite 802, Suite 803']);
    assert(quiet.agent.includes('waiting · simq #801 (waiting for slot)') && quiet.agent.includes('simq 1 queued: Suite 801'), quiet.agent);
    execFileSync(boardBin, ['order', 'cancel', String(q4)]);
    execFileSync(boardBin, ['order', 'cancel', String(q3)]);
    try {
      // Forced: for 4 s after a tap, such as the sort above, an ordinary refresh leaves the rows alone.
      await page.evaluate(() => refreshActive({ force: true }));
      await page.waitForSelector(`#active-tasks [data-order="${q2}"] [data-order-move="${q2}"][data-dir="up"]`, { timeout: 5000 });
      const beforeReorder = await page.evaluate((ids) => {
        const rows = [...document.querySelectorAll('#active-tasks .order-row[data-status="open"]')];
        return {
          order: rows.map((r) => Number(r.dataset.order)),
          heights: rows.map((r) => Math.round(r.getBoundingClientRect().height)),
          draggables: rows.map((r) => r.getAttribute('draggable')),
          firstUpDisabled: !!rows[0]?.querySelector('[data-order-move][data-dir="up"]')?.disabled,
          lastDownDisabled: !!rows[rows.length - 1]?.querySelector('[data-order-move][data-dir="down"]')?.disabled,
          noteShown: /Scheduled: surplus/.test(document.querySelector(`#active-tasks [data-order="${ids[0]}"]`).outerHTML),
          targetIds: ids,
        };
      }, [q1, q2]);
      assert(beforeReorder.order.length >= 3
        && beforeReorder.heights.every((h) => h === 44)
        && beforeReorder.draggables.every((d) => d === 'true')
        && beforeReorder.firstUpDisabled && beforeReorder.lastDownDisabled
        && !beforeReorder.noteShown,
        `open queue rows must be exact 44px height with drag and up/down controls, and no note: ${JSON.stringify(beforeReorder)}`);

      // Click 'up' on the bottom open order -> moves up 1 slot via POST /api/orders/reorder without expanding row
      const bottomId = beforeReorder.order[beforeReorder.order.length - 1];
      const expectedAfterUp = [...beforeReorder.order];
      expectedAfterUp.splice(expectedAfterUp.length - 2, 0, expectedAfterUp.pop());
      await Promise.all([
        page.waitForResponse((r) => r.url().endsWith('/api/orders/reorder') && r.status() === 200),
        page.click(`#active-tasks [data-order="${bottomId}"] [data-order-move="${bottomId}"][data-dir="up"]`),
      ]);
      const afterUp = await page.evaluate((bid) => ({
        order: [...document.querySelectorAll('#active-tasks .order-row[data-status="open"]')].map((r) => Number(r.dataset.order)),
        expanded: document.querySelector(`#active-tasks [data-order="${bid}"] [data-order-toggle]`)?.getAttribute('aria-expanded'),
        rowH: Math.round(document.querySelector(`#active-tasks [data-order="${bid}"]`)?.getBoundingClientRect().height || 999),
      }), bottomId);
      assert.deepStrictEqual(afterUp.order, expectedAfterUp);
      assert(afterUp.expanded === 'false' && afterUp.rowH === 44, JSON.stringify(afterUp));

      // Real desktop mouse drag-and-drop via .simq-grip: drag bottomId above firstId -> persists via POST /api/orders/reorder (#7430)
      const firstId = afterUp.order[0];
      const dragPts = await page.evaluate((dId, tId) => {
        const g = document.querySelector(`#active-tasks .order-row[data-order="${dId}"] .simq-grip`);
        const t = document.querySelector(`#active-tasks .order-row[data-order="${tId}"]`);
        g.scrollIntoView({ block: 'center' });
        const gr = g.getBoundingClientRect();
        const tr = t.getBoundingClientRect();
        return { gx: gr.left + gr.width / 2, gy: gr.top + gr.height / 2, tx: tr.left + 20, ty: tr.top + 6 };
      }, bottomId, firstId);
      await page.mouse.move(dragPts.gx, dragPts.gy);
      await page.mouse.down();
      await page.mouse.move(dragPts.tx, dragPts.ty, { steps: 10 });
      await Promise.all([
        page.waitForResponse((r) => r.url().endsWith('/api/orders/reorder') && r.status() === 200),
        page.mouse.up(),
      ]);
      await page.waitForFunction((bid) => {
        const first = document.querySelector('#active-tasks .order-row[data-status="open"]');
        return first && Number(first.dataset.order) === bid;
      }, { timeout: 3000 }, bottomId);

      // Real desktop mouse drag starting on the row title (<button class="order-summary-main">): drag top row below last row without expanding (#7430)
      const lastBeforeTitleDrag = await page.evaluate(() => {
        const rows = [...document.querySelectorAll('#active-tasks .order-row[data-status="open"]')];
        return Number(rows[rows.length - 1].dataset.order);
      });
      const titlePts = await page.evaluate((dId, tId) => {
        const b = document.querySelector(`#active-tasks .order-row[data-order="${dId}"] .order-summary-main`);
        const t = document.querySelector(`#active-tasks .order-row[data-order="${tId}"]`);
        const br = b.getBoundingClientRect();
        const tr = t.getBoundingClientRect();
        return { bx: br.left + 30, by: br.top + br.height / 2, tx: tr.left + 30, ty: tr.bottom - 5 };
      }, bottomId, lastBeforeTitleDrag);
      await page.mouse.move(titlePts.bx, titlePts.by);
      await page.mouse.down();
      await page.mouse.move(titlePts.tx, titlePts.ty, { steps: 10 });
      await Promise.all([
        page.waitForResponse((r) => r.url().endsWith('/api/orders/reorder') && r.status() === 200),
        page.mouse.up(),
      ]);
      const afterTitleDrag = await page.evaluate((bid) => {
        const rows = [...document.querySelectorAll('#active-tasks .order-row[data-status="open"]')];
        const expanded = document.querySelector(`#active-tasks [data-order="${bid}"] [data-order-toggle]`)?.getAttribute('aria-expanded');
        return { lastId: Number(rows[rows.length - 1]?.dataset.order), expanded };
      }, bottomId);
      assert(afterTitleDrag.lastId === bottomId && afterTitleDrag.expanded === 'false',
        `dragging row title must move row without toggling expand: ${JSON.stringify(afterTitleDrag)}`);

      // Mobile 375x812 touch-target, zero-added-height, AND touch PointerEvent drag via .simq-grip back to top (#7430)
      await page.setViewport({ width: 375, height: 812, isMobile: true, hasTouch: true });
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      const mobQueue = await page.evaluate(() => {
        const rows = [...document.querySelectorAll('#active-tasks .order-row[data-status="open"]')];
        const first = rows[0];
        const gripEl = first.querySelector('.simq-grip');
        // What a finger can grab, which reaches past the drawn handle (#397)
        first.scrollIntoView({ block: 'center' });
        const gripR = gripEl.getBoundingClientRect(), gx = gripR.left + gripR.width / 2, gy = gripR.top + gripR.height / 2;
        const reach = (dx, dy) => Array.from({ length: 81 }, (_, i) => i - 40).filter((d) => gripEl.contains(document.elementFromPoint(gx + d * dx, gy + d * dy))).length;
        const mainR = first.querySelector('.order-summary-main').getBoundingClientRect();
        const upR = first.querySelector('[data-order-move][data-dir="up"]').getBoundingClientRect();
        const downR = first.querySelector('[data-order-move][data-dir="down"]').getBoundingClientRect();
        return {
          heights: rows.map((r) => Math.round(r.getBoundingClientRect().height)),
          gripVisible: getComputedStyle(gripEl).display !== 'none',
          gripW: reach(1, 0),
          gripH: reach(0, 1),
          upW: Math.round(upR.width),
          upH: Math.round(upR.height),
          downW: Math.round(downR.width),
          downH: Math.round(downR.height),
          gapMainUp: Math.round(upR.left - mainR.right),
          gapUpDown: Math.round(downR.left - upR.right),
          overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
        };
      });
      // Compact rows are min-height 44px with 8px block padding around the 44px reorder buttons (#339) and visible touch drag grip (#361)
      assert(mobQueue.heights.every((h) => h >= 44 && h <= 60 && h === mobQueue.heights[0])
        && mobQueue.gripVisible && mobQueue.gripW >= 24 && mobQueue.gripH >= 44
        && mobQueue.upW >= 44 && mobQueue.upH >= 44 && mobQueue.downW >= 44 && mobQueue.downH >= 44
        && mobQueue.gapMainUp >= 16 && mobQueue.gapUpDown >= 16 && !mobQueue.overflow,
        `mobile queue reorder geometry failed: ${JSON.stringify(mobQueue)}`);
      await Promise.all([
        page.waitForResponse((r) => r.url().endsWith('/api/orders/reorder') && r.status() === 200),
        page.evaluate((dId) => {
          const rows = [...document.querySelectorAll('#active-tasks .order-row[data-status="open"]')];
          const srcGrip = document.querySelector(`#active-tasks .order-row[data-order="${dId}"] .simq-grip`);
          const topRow = rows[0];
          const gr = srcGrip.getBoundingClientRect();
          const tr = topRow.getBoundingClientRect();
          srcGrip.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 7, pointerType: 'touch', isPrimary: true, clientX: gr.left + gr.width / 2, clientY: gr.top + gr.height / 2 }));
          document.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, cancelable: true, pointerId: 7, pointerType: 'touch', isPrimary: true, clientX: tr.left + 12, clientY: tr.top + 6 }));
          document.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 7, pointerType: 'touch', isPrimary: true, clientX: tr.left + 12, clientY: tr.top + 6 }));
        }, bottomId),
      ]);
      await page.waitForFunction((bid) => {
        const first = document.querySelector('#active-tasks .order-row[data-status="open"]');
        return first && Number(first.dataset.order) === bid;
      }, { timeout: 3000 }, bottomId);
      await page.setViewport({ width: 1280, height: 800 });
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

      // Refresh via /api/workers AND full page reload both preserve persisted SQLite order (#7430)
      await page.evaluate(() => refreshActive());
      await page.reload({ waitUntil: 'load' });
      await page.click('#active-tab');
      await page.waitForSelector(`#active-tasks [data-order="${bottomId}"]`, { timeout: 5000 });
      const reloadedFirst = await page.evaluate(() => Number(document.querySelector('#active-tasks .order-row[data-status="open"]')?.dataset.order));
      assert.strictEqual(reloadedFirst, bottomId, `expected persisted top order #${bottomId} after reload, got #${reloadedFirst}`);
    } finally {
      execFileSync(boardBin, ['order', 'cancel', String(q1), 'test cleanup']);
      execFileSync(boardBin, ['order', 'cancel', String(q2), 'test cleanup']);
      await page.evaluate(() => refreshActive({ force: true }));
      await page.waitForFunction((id1, id2) => !document.querySelector(`#active-tasks [data-order="${id1}"]`) && !document.querySelector(`#active-tasks [data-order="${id2}"]`), { timeout: 5000 }, q1, q2);
    }

    // Consolidation + live ops-cno-worker status & jobs + empty-section collapse + 390px mobile geometry (#5750, #5758)
    const opsAndConsolidation = await page.evaluate(() => {
      const savedWorkers = structuredClone(DATA.workers);
      const savedOrders = structuredClone(DATA.orders);
      const savedAw = structuredClone(DATA.active_work);
      try {
        const nowIso = new Date().toISOString();
        const looseW = DATA.workers.find((w) => w.name === 'loose');
        if (looseW) looseW.session_id = 'sid-demo-1';

        // 1. Owned simq job + owned subagent attach inline onto the Order-less w-loose ("Agents with no task"); a job owned by w-demo (attached to Order #1)
        //    shows inside that Order; unowned ones stay in Tasks/Agents with no task; blocked order stays in Tasks
        DATA.orders = [
          ...savedOrders.filter((o) => o.id !== 90),
          { id: 901, title: 'Blocked mix review', status: 'blocked', note: 'Needs Ben pick', host: 'homebase', room: 'team', created_at: nowIso },
        ];
        DATA.active_work = {
          ...savedAw,
          simq: [
            { id: 701, state: 'running', label: 'cno render owned by loose', worker: 'w-loose', host: 'homebase', started_at: nowIso },
            { id: 703, state: 'waiting', label: 'cno attached queued job', worker: 'w-demo', host: 'homebase', enqueued_at: nowIso },
            { id: 702, state: 'waiting', label: 'cno standalone queued job', worker: '', cwd: '/tmp/unowned', host: 'homebase', enqueued_at: nowIso },
          ],
          subagents: [
            { id: 'sub-child-1', short_id: 'sub-chil', kind: 'subagent', role: 'Child Researcher', status_line: 'Reading logs', state: 'running', parent_id: 'sid-demo-1', host: 'homebase', updated_at: nowIso },
            { id: 'sub-orphan-1', short_id: 'sub-orph', kind: 'subagent', role: 'Standalone Agent', status_line: 'Working', state: 'running', parent_id: 'other', cwd: '/tmp/elsewhere', host: 'homebase', updated_at: nowIso },
          ],
          ops_worker: {
            updated_at: nowIso,
            origin: { sha: 'b43bc1b92f', short_sha: 'b43bc1b', build: 4147 },
            homebase: { sha: '464e5a4655', short_sha: '464e5a4', build: 4145, current: false, stale: true },
            ops: {
              runner_id: 'ops-cno-worker', machine_type: 'c4a-standard-2', arch: 'linux/arm64', vcpus: 2, ram_gib: 7.7,
              reachable: true, status: 'Up 8 hours', cno_build: 4013, cno_sha: '1c0eff6',
              current: false, ready: false, load_1m: 0.42, mem_avail_mb: 6400, srv_avail_gb: 20,
            },
            jobs: {
              ok: true,
              active: [{ id: 'cloud-1', project: 'demo-album', state: 'running', label: 'cno render take4.cno', started_at: nowIso }],
              running: [{ id: 'cloud-1' }],
              queued: [],
            },
          },
        };
        simqUi.expandedOrders.add('1');
        renderWorkers();
        const attachedJob = document.querySelector('#active-tasks [data-order="1"] .order-workers')?.parentElement.innerText.replace(/\s+/g, ' ') || '';
        simqUi.expandedOrders.delete('1');
        renderWorkers();
        const stateA = {
          attachedJob,
          sectionIds: [...document.querySelectorAll('#active-view section.act-sec:not([hidden])')].map((s) => s.id),
          hasSummaryClutter: !!document.querySelector('#active-view .act-summary'),
          hasWorkersHeading: !!document.querySelector('#active-workers .act-sec-head'),
          hasTasksHeading: !!document.querySelector('#active-tasks .act-sec-head'),
          hasTalk: !!document.querySelector('#talk, .talk-map, .talk-dot'),
          closedRowNamesJob: !!document.querySelector('#active-workers [data-worker="loose"]')?.outerHTML.includes('simq #'),
          ownedSubBadge: document.querySelector('#active-workers [data-worker="loose"] [data-worker-subs]')?.textContent.trim() || '',
          queueIds: [...document.querySelectorAll('#active-tasks [data-simq]')].map((e) => e.dataset.simq),
          subTitles: [...document.querySelectorAll('#active-workers [data-subagent] .act-title')].map((e) => e.textContent.trim()),
          openOrderIds: [...document.querySelectorAll('#active-tasks [data-order]')].map((e) => e.dataset.order),
          opsJobInTasks: !!document.querySelector('#active-tasks [data-ops-job="cloud-1"]'),
          opsJobInHosts: !!document.querySelector('#active-hosts [data-ops-job]'),
          hostsText: document.getElementById('active-hosts')?.innerText || '',
          opsCnoState: document.querySelector('#active-hosts [data-host-row="ops-cno-worker"] [data-cno-state]')?.dataset.cnoState || '',
          opsCnoWarn: !!document.querySelector('#active-hosts [data-host-row="ops-cno-worker"] .host-cno.warn'),
          hbCnoState: document.querySelector('#active-hosts [data-host-row="homebase"] [data-cno-state]')?.dataset.cnoState || '',
          // Zero colored vertical left accent bars on new/active components
          leftBorders: [...document.querySelectorAll('#active-hosts .host-item, #active-workers .worker-summary, #active-tasks .order-summary, #active-tasks .simq-summary')]
            .map((el) => getComputedStyle(el).borderLeftWidth),
        };

        // 2. With no Orders at all, the Tasks section collapses completely and every live worker is an "Agents with no task" row + ops-cno-worker current/idle state
        DATA.orders = [];
        DATA.workers.forEach((w) => { w.order = null; });
        DATA.active_work = {
          ...DATA.active_work,
          simq: [DATA.active_work.simq[0]],
          subagents: [DATA.active_work.subagents[0]],
          ops_worker: {
            ...DATA.active_work.ops_worker,
            homebase: { sha: 'b43bc1b92f', short_sha: 'b43bc1b', build: 4147, current: true, stale: false },
            ops: { ...DATA.active_work.ops_worker.ops, cno_build: 4147, cno_sha: 'b43bc1b', current: true, ready: true },
            jobs: { ok: true, active: [], running: [], queued: [] },
          },
        };
        renderWorkers();
        const stateB = {
          sectionIds: [...document.querySelectorAll('#active-view section.act-sec:not([hidden])')].map((s) => s.id),
          hasTasksSec: !!document.getElementById('active-tasks'),
          opsCnoState: document.querySelector('#active-hosts [data-host-row="ops-cno-worker"] [data-cno-state]')?.dataset.cnoState || '',
          opsCnoWarn: !!document.querySelector('#active-hosts [data-host-row="ops-cno-worker"] .host-cno.warn'),
          opsJobsCount: document.querySelectorAll('#active-view [data-ops-job]').length,
          looseNames: [...document.querySelectorAll('#active-workers .worker-btn')].map((e) => e.dataset.worker).sort().join(','),
          hostsText: document.getElementById('active-hosts')?.innerText || '',
        };

        // 3. Unreachable ops-cno-worker degrades gracefully
        DATA.active_work.ops_worker = {
          ...DATA.active_work.ops_worker,
          ops: { ...DATA.active_work.ops_worker.ops, reachable: false, status: 'unreachable', error: 'ssh timeout', current: false, ready: false },
        };
        renderWorkers();
        const stateC = {
          reachableAttr: document.querySelector('#active-hosts [data-host-row="ops-cno-worker"]')?.dataset.opsReachable || '',
          unreachEl: document.querySelector('#active-hosts [data-ops-unreachable="1"]')?.textContent.trim() || '',
        };
        return { stateA, stateB, stateC };
      } finally {
        DATA.workers = savedWorkers;
        DATA.orders = savedOrders;
        DATA.active_work = savedAw;
        renderWorkers();
      }
    });
    assert(opsAndConsolidation.stateA.closedRowNamesJob === false
      && JSON.stringify(opsAndConsolidation.stateA.sectionIds) === JSON.stringify(['active-tasks', 'active-hosts', 'active-workers'])
      && !opsAndConsolidation.stateA.hasSummaryClutter
      && !opsAndConsolidation.stateA.hasWorkersHeading
      && !opsAndConsolidation.stateA.hasTasksHeading
      && !opsAndConsolidation.stateA.hasTalk
      && opsAndConsolidation.stateA.ownedSubBadge === '+1 agent'
      && opsAndConsolidation.stateA.queueIds.join(',') === '702'
      && opsAndConsolidation.stateA.subTitles.join(',') === 'Standalone Agent'
      && opsAndConsolidation.stateA.attachedJob.includes('w-demo') && /simq 1 queued: .*attached/.test(opsAndConsolidation.stateA.attachedJob)
      && [...opsAndConsolidation.stateA.openOrderIds].sort().join(',') === '1,88,901'
      && opsAndConsolidation.stateA.opsJobInTasks && !opsAndConsolidation.stateA.opsJobInHosts
      && opsAndConsolidation.stateA.hostsText.includes('ops-cno-worker')
      && opsAndConsolidation.stateA.hostsText.includes('cno 4013 · behind 4147')
      && opsAndConsolidation.stateA.opsCnoState === 'behind' && opsAndConsolidation.stateA.opsCnoWarn
      && opsAndConsolidation.stateA.hbCnoState === 'behind'
      && opsAndConsolidation.stateA.leftBorders.every((w) => w === '0px'),
      `stateA failed: ${JSON.stringify(opsAndConsolidation.stateA)}`);
    assert(!opsAndConsolidation.stateB.hasTasksSec
      && JSON.stringify(opsAndConsolidation.stateB.sectionIds) === JSON.stringify(['active-hosts', 'active-workers'])
      && opsAndConsolidation.stateB.looseNames === 'demo,lap-demo,loose'
      && opsAndConsolidation.stateB.opsCnoState === 'current' && !opsAndConsolidation.stateB.opsCnoWarn
      && opsAndConsolidation.stateB.opsJobsCount === 0 && opsAndConsolidation.stateB.hostsText.includes('cno 4147 · current'),
      `stateB failed: ${JSON.stringify(opsAndConsolidation.stateB)}`);
    assert(opsAndConsolidation.stateC.reachableAttr === '0' && opsAndConsolidation.stateC.unreachEl === 'unreachable',
      `stateC failed: ${JSON.stringify(opsAndConsolidation.stateC)}`);

    // Mobile 375x812 + 390x844 check (#7250): Active tab (one 14px size, #8876) renders both ETA and live running time cleanly without clipping, hiding, or header misalignment, plus live worker-meta timing
    for (const vp of [{ width: 375, height: 812, isMobile: true, hasTouch: true }, { width: 390, height: 844, isMobile: true, hasTouch: true }]) {
      await page.setViewport(vp);
      const mobActive = await page.evaluate(() => {
        const savedWorkers = structuredClone(DATA.workers);
        const savedOrders = structuredClone(DATA.orders);
        const savedAw = structuredClone(DATA.active_work);
        try {
          const now = Date.now();
          const nowIso = new Date(now).toISOString();
          const longAgoIso = new Date(now - (19 * 3600 + 35 * 60) * 1000).toISOString();
          const medAgoIso = new Date(now - (14 * 3600 + 22 * 60) * 1000).toISOString();
          const futureLongIso = new Date(now + (1 * 3600 + 32 * 60 + 30) * 1000).toISOString();
          const futureShortIso = new Date(now + 45 * 1000).toISOString();
          const futureOrderIso = new Date(now + (35 * 60 + 30) * 1000).toISOString();
          DATA.orders = [
            ...structuredClone(savedOrders),
            { id: 955, title: 'Remote running order with live ETA', status: 'running', worker: 'w-unlisted-remote', started_at: medAgoIso, eta_at: futureOrderIso, host: 'homebase', room: 'team' },
          ];
          const demoW = DATA.workers.find((w) => w.name === 'demo');
          if (demoW) {
            demoW.created_at = longAgoIso;
            demoW.eta_at = futureLongIso;
            if (demoW.order) demoW.order.started_at = longAgoIso;
          }
          const demoOrd = DATA.orders.find((o) => o && (o.worker === 'w-demo' || o.id === demoW?.order?.id));
          // The Order-less worker's own row (under "Agents with no task") carries the same timing columns
          const looseW = DATA.workers.find((w) => w.name === 'loose');
          if (looseW) { looseW.created_at = longAgoIso; looseW.eta_at = futureLongIso; }
          if (demoOrd) demoOrd.started_at = longAgoIso;
          const lapW = DATA.workers.find((w) => w.name === 'lap-demo');
          if (lapW) {
            lapW.created_at = new Date(now - 20 * 1000).toISOString();
            lapW.eta_at = futureShortIso;
            if (lapW.order) lapW.order.started_at = lapW.created_at;
          }
          const lapOrd = DATA.orders.find((o) => o && (o.worker === 'w-lap-demo' || o.id === lapW?.order?.id));
          if (lapOrd) lapOrd.started_at = lapW.created_at;
          DATA.active_work = {
            ...savedAw,
            ops_worker: {
              updated_at: nowIso,
              origin: { sha: 'b43bc1b', short_sha: 'b43bc1b', build: 4147 },
              homebase: { sha: '464e5a4', short_sha: '464e5a4', build: 4145, current: false, stale: true },
              ops: { runner_id: 'ops-cno-worker', machine_type: 'c4a-standard-2', arch: 'linux/arm64', vcpus: 2, reachable: true, cno_build: 4013, cno_sha: '1c0eff6', current: false, load_1m: 0.18, mem_avail_mb: 6866, srv_avail_gb: 20 },
              jobs: { ok: true, active: [{ id: 'cloud-m1', project: 'demo-album-mix', state: 'running', label: 'cno render /Users/demo/Music/long_take_file_name_v4.cno', started_at: nowIso }] },
            },
          };
          renderWorkers();
          const hostsEl = document.getElementById('active-hosts');
          const avEl = document.getElementById('active-view');
          const wHead = [...document.querySelectorAll('#active-workers .simq-col-head > *')].map((c) => c.getBoundingClientRect());
          const tHead = [...document.querySelectorAll('#active-tasks .simq-col-head > *')].map((c) => c.getBoundingClientRect());
          const demoRow = document.querySelector('#active-workers .worker-btn[data-worker="loose"]');
          const demoOrdRow = document.querySelector('#active-tasks [data-order="1"] .order-summary');
          const demoEl = demoRow.querySelector('.simq-col-elapsed');
          const demoEta = demoRow.querySelector('.simq-col-eta');
          const checkCell = (node, headR) => {
            const r = node.getBoundingClientRect();
            return {
              txt: node.textContent.trim(),
              disp: getComputedStyle(node).display,
              w: Math.round(r.width),
              h: Math.round(r.height),
              clipped: node.scrollWidth > node.clientWidth + 1 || r.right > window.innerWidth + 1,
              headDelta: Math.abs(Math.round(r.right) - Math.round(headR.right)),
            };
          };
          const demoElC = checkCell(demoEl, wHead[1]);
          const demoOrdElC = checkCell(demoOrdRow.querySelector('.simq-col-elapsed'), tHead[2]);
          const demoEtaC = checkCell(demoEta, wHead[2]);
          const demoElFs = parseFloat(getComputedStyle(demoEl).fontSize);
          const demoEtaFs = parseFloat(getComputedStyle(demoEta).fontSize);
          // A second worker mid-run: 20s old with a 45s ETA ticks live (both the Order-less worker row and its elapsed/ETA cells)
          if (looseW) { looseW.created_at = new Date(now - 20 * 1000).toISOString(); looseW.eta_at = futureShortIso; }
          renderWorkers();
          const lapRow = document.querySelector('#active-workers .worker-btn[data-worker="loose"]');
          const lapElBefore = lapRow.querySelector('.simq-col-elapsed').textContent.trim();
          const lapEtaBefore = lapRow.querySelector('.simq-col-eta').textContent.trim();
          tickActiveTimes(now + 2000);
          const lapElAfter = lapRow.querySelector('.simq-col-elapsed').textContent.trim();
          const lapEtaAfter = lapRow.querySelector('.simq-col-eta').textContent.trim();
          // Mobile Tasks stack Running above ETA in one right-aligned column (#328), so both line up under the last header
          const ordRow = document.querySelector('#active-tasks [data-order="955"] .order-summary');
          const ordEl = ordRow.querySelector('.simq-col-elapsed');
          const ordEta = ordRow.querySelector('.simq-col-eta');
          const openEta = document.querySelector('#active-tasks [data-order="90"] .simq-col-eta')?.textContent.trim() || '';
          return {
            hostsOverflow: hostsEl.scrollWidth > hostsEl.clientWidth + 1,
            viewOverflow: avEl.scrollWidth > avEl.clientWidth + 1,
            docOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
            wHeadH: Math.min(...wHead.map((r) => Math.round(r.height))),
            wHeadGap1: Math.round(wHead[1].left - wHead[0].right),
            wHeadGap2: Math.round(wHead[2].left - wHead[1].right),
            demoEl: demoElC,
            demoOrdEl: demoOrdElC,
            demoEta: demoEtaC,
            ordEl: checkCell(ordEl, tHead[2]),
            ordEta: checkCell(ordEta, tHead[2]),
            openEta,
            lapElBefore,
            lapElAfter,
            lapEtaBefore,
            lapEtaAfter,
            hostPlacement: (() => {
              const row = document.querySelector('#active-workers .worker-btn[data-worker="loose"]');
              const topHost = row?.querySelector('.worker-col-top .host-badge');
              const subRow = row?.querySelector('.worker-col-sub-row');
              const subHost = subRow?.querySelector('.host-badge');
              const subTxt = subRow?.querySelector('.worker-col-sub');
              const titleEl = row?.querySelector('.simq-summary-title');
              const hr = subHost?.getBoundingClientRect();
              const sr = subTxt?.getBoundingClientRect();
              return {
                inTop: !!topHost,
                inSubRow: !!subHost,
                leftOfSub: !!(hr && sr && hr.right <= sr.left + 14 && Math.abs(hr.top - sr.top) < 6),
                titleFs: titleEl ? parseFloat(getComputedStyle(titleEl).fontSize) : 0,
                elFs: demoElFs,
                etaFs: demoEtaFs,
              };
            })(),
          };
        } finally {
          DATA.workers = savedWorkers;
          DATA.orders = savedOrders;
          DATA.active_work = savedAw;
          renderWorkers();
        }
      });
      assert(!mobActive.hostsOverflow && !mobActive.viewOverflow && !mobActive.docOverflow
        && mobActive.wHeadH >= 44 && mobActive.wHeadGap1 >= 16 && mobActive.wHeadGap2 >= 16
        && mobActive.demoEl.disp !== 'none' && !mobActive.demoEl.clipped && mobActive.demoEl.headDelta <= 1 && mobActive.demoEl.txt === '19h 35m'
        && mobActive.demoEta.disp !== 'none' && !mobActive.demoEta.clipped && mobActive.demoEta.headDelta <= 1 && mobActive.demoEta.txt === '1h 32m'
        && !mobActive.demoOrdEl.clipped && mobActive.demoOrdEl.headDelta <= 1 && mobActive.demoOrdEl.txt === '19h 35m'
        && mobActive.ordEl.disp !== 'none' && !mobActive.ordEl.clipped && mobActive.ordEl.headDelta <= 1 && mobActive.ordEl.txt === '14h 22m'
        && mobActive.ordEta.disp !== 'none' && !mobActive.ordEta.clipped && mobActive.ordEta.headDelta <= 1 && mobActive.ordEta.txt === '35m'
        && mobActive.openEta === '—'
        && /^\d+s$/.test(mobActive.lapElBefore) && /^\d+s$/.test(mobActive.lapEtaBefore)
        && !mobActive.lapEtaBefore.includes(':')
        && mobActive.lapElBefore !== mobActive.lapElAfter && mobActive.lapEtaBefore !== mobActive.lapEtaAfter
        && !mobActive.hostPlacement.inTop && mobActive.hostPlacement.inSubRow && mobActive.hostPlacement.leftOfSub
        && mobActive.hostPlacement.elFs === mobActive.hostPlacement.titleFs
        && mobActive.hostPlacement.etaFs === mobActive.hostPlacement.titleFs && mobActive.hostPlacement.titleFs === 14,
        `mobile ${vp.width}px Active ETA/running time check failed: ${JSON.stringify(mobActive)}`);
    }
    await page.setViewport({ width: 1440, height: 900 });
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    const desk7402 = await page.evaluate(() => {
      const row = document.querySelector('#active-workers .worker-btn[data-worker="loose"]');
      const topHost = row?.querySelector('.worker-col-top .host-badge');
      const subRow = row?.querySelector('.worker-col-sub-row');
      const subHost = subRow?.querySelector('.host-badge');
      const subTxt = subRow?.querySelector('.worker-col-sub');
      const titleEl = row?.querySelector('.simq-summary-title');
      const elEl = row?.querySelector('.simq-col-elapsed');
      const etaEl = row?.querySelector('.simq-col-eta');
      const hr = subHost?.getBoundingClientRect();
      const sr = subTxt?.getBoundingClientRect();
      return {
        inTop: !!topHost,
        inSubRow: !!subHost,
        leftOfSub: !!(hr && sr && hr.right <= sr.left + 14 && Math.abs(hr.top - sr.top) < 6),
        titleFs: titleEl ? parseFloat(getComputedStyle(titleEl).fontSize) : 0,
        elFs: elEl ? parseFloat(getComputedStyle(elEl).fontSize) : 0,
        etaFs: etaEl ? parseFloat(getComputedStyle(etaEl).fontSize) : 0,
        elClipped: elEl ? elEl.scrollWidth > elEl.clientWidth + 1 : true,
        etaClipped: etaEl ? etaEl.scrollWidth > etaEl.clientWidth + 1 : true,
        docOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
      };
    });
    assert(!desk7402.inTop && desk7402.inSubRow && desk7402.leftOfSub
      && desk7402.elFs === desk7402.titleFs && desk7402.etaFs === desk7402.titleFs && desk7402.titleFs === 14
      && !desk7402.elClipped && !desk7402.etaClipped && !desk7402.docOverflow,
      `desktop 1440px #7402 worker host/duration check failed: ${JSON.stringify(desk7402)}`);
    await page.setViewport({ width: 1280, height: 800 });
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

    // Clicking remote synced worker opens its synced tail and queues sends cleanly
    await openWorker('lap-demo');
    await page.waitForFunction(() => !document.getElementById('worker-view').hidden && document.getElementById('worker-tail').textContent.includes('REMOTE_TAIL_READY'), { timeout: 5000 });
    await page.type('#msg-input', 'queued ping for laptop');
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/workers/lap-demo/send') && r.status() === 200),
      page.click('#compose-bar [type=submit]'),
    ]);
    await page.waitForFunction(() => document.getElementById('said').textContent.includes('Queued for peer-laptop'), { timeout: 5000 });
    await page.click('#worker-back');
    await openWorker('demo');
    await page.waitForFunction(() => !document.getElementById('worker-view').hidden && document.getElementById('worker-tail').textContent.includes('READY'), { timeout: 5000 });

    // Integrated breadcrumb nav hierarchy on worker/order view: compact borderless Active back link + separator + Active tab stays selected
    const navHierarchy = await page.evaluate(() => {
      const back = document.getElementById('worker-back');
      const sep = document.getElementById('worker-sep');
      const head = document.getElementById('room-heading');
      const tab = document.getElementById('active-tab');
      const bcs = getComputedStyle(back);
      const br = back.getBoundingClientRect();
      const sr = sep.getBoundingClientRect();
      const hr = head.getBoundingClientRect();
      return {
        backHidden: back.hidden,
        sepHidden: sep.hidden,
        tabActive: tab.classList.contains('active'),
        borderWidth: bcs.borderTopWidth,
        backHeight: br.height,
        inOrder: br.right <= sr.left + 1 && sr.right <= hr.left + 1,
        heading: head.textContent.trim(),
      };
    });
    assert(!navHierarchy.backHidden && !navHierarchy.sepHidden && navHierarchy.tabActive
      && navHierarchy.borderWidth === '0px' && navHierarchy.backHeight <= 36
      && navHierarchy.inOrder && navHierarchy.heading === 'w-demo',
      JSON.stringify(navHierarchy));

    // Unmistakable worker-vs-room composer UI (desktop + mobile touch targets + suppressed room @-mentions)
    const wComp = await page.evaluate(() => {
      const bar = document.getElementById('compose-bar');
      const tgt = document.getElementById('compose-target');
      const inp = document.getElementById('msg-input');
      const sw = document.getElementById('compose-to-room');
      return {
        isWorker: bar.classList.contains('is-worker'),
        targetHidden: tgt.hidden,
        targetText: tgt.innerText.replace(/\s+/g, ' ').trim(),
        tagText: tgt.querySelector('.compose-target-tag')?.textContent.trim() || '',
        placeholder: inp.placeholder,
        ariaLabel: inp.getAttribute('aria-label') || '',
        switchRoom: sw?.dataset.switchRoom || '',
      };
    });
    assert(wComp.isWorker && !wComp.targetHidden
      && wComp.targetText.includes('Direct to') && wComp.tagText === 'w-demo' && wComp.targetText.includes('terminal')
      && wComp.placeholder === 'Send directly to w-demo…'
      && wComp.ariaLabel.includes('w-demo')
      && wComp.switchRoom === 'team',
      JSON.stringify(wComp));

    // Typing @team inside worker terminal composer must NOT open board @-mention room autocomplete or #reply-bar
    await page.type('#msg-input', '@team');
    const mentionInWorker = await page.evaluate(() => ({
      mentionHidden: document.getElementById('mention-menu').hidden,
      replyBarHidden: document.getElementById('reply-bar').hidden,
    }));
    assert(mentionInWorker.mentionHidden === true && mentionInWorker.replyBarHidden === true,
      `mention-menu and reply-bar must stay hidden in worker terminal composer: ${JSON.stringify(mentionInWorker)}`);
    await page.evaluate(() => {
      const inp = document.getElementById('msg-input');
      inp.value = '';
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    });

    // Mobile 390x844 geometry check: >=44px touch target, >=16px gap to textarea/mic, zero horizontal overflow, plus live running time & ETA in #worker-meta (#7250)
    await page.setViewport({ width: 390, height: 844 });
    const mobComp = await page.evaluate(() => {
      const demoW = DATA.workers.find((w) => w.name === 'demo');
      const demoOrd = DATA.orders.find((o) => o && (o.worker === 'w-demo' || o.id === demoW?.order?.id));
      const prevEta = demoW ? demoW.eta_at : '';
      const prevCreated = demoW ? demoW.created_at : '';
      const prevOrdStarted = demoOrd ? demoOrd.started_at : '';
      if (demoW) {
        demoW.created_at = new Date(Date.now() - 420_000).toISOString();
        demoW.eta_at = new Date(Date.now() + 930_000).toISOString();
        if (demoOrd) demoOrd.started_at = demoW.created_at;
        renderWorkerMeta();
      }
      const wm = document.getElementById('worker-meta');
      const wmR = wm.getBoundingClientRect();
      const wmEl = wm.querySelector('.worker-meta-elapsed');
      const wmEta = wm.querySelector('.worker-meta-eta');
      const wmRes = {
        metaH: Math.round(wmR.height),
        elTxt: wmEl?.textContent.trim() || '',
        elVis: !!wmEl && getComputedStyle(wmEl).display !== 'none' && wmEl.getBoundingClientRect().right <= window.innerWidth,
        etaTxt: wmEta?.textContent.trim() || '',
        etaVis: !!wmEta && getComputedStyle(wmEta).display !== 'none' && wmEta.getBoundingClientRect().right <= window.innerWidth,
      };
      if (demoW) {
        demoW.eta_at = prevEta;
        demoW.created_at = prevCreated;
        if (demoOrd) demoOrd.started_at = prevOrdStarted;
        renderWorkerMeta();
      }
      const tgt = document.getElementById('compose-target');
      const sw = document.getElementById('compose-to-room').getBoundingClientRect();
      const ta = document.getElementById('msg-input').getBoundingClientRect();
      const mic = document.getElementById('mic').getBoundingClientRect();
      return {
        overflow: tgt.scrollWidth > tgt.clientWidth + 1,
        swW: sw.width,
        swH: sw.height,
        gapToTa: ta.top - sw.bottom,
        gapToMic: mic.top - sw.bottom,
        wmRes,
      };
    });
    assert(!mobComp.overflow && mobComp.swW >= 44 && mobComp.swH >= 44
      && mobComp.gapToTa >= 15.5 && mobComp.gapToMic >= 15.5
      && mobComp.wmRes.metaH <= 44 && mobComp.wmRes.elVis && /^\d+m$/.test(mobComp.wmRes.elTxt)
      && mobComp.wmRes.etaVis && /^ETA \d+m$/.test(mobComp.wmRes.etaTxt),
      JSON.stringify(mobComp));
    await page.setViewport({ width: 1280, height: 800 });
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

    await page.type('#msg-input', 'ping direct from browser');
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/workers/demo/send') && r.status() === 200),
      page.click('#compose-bar [type=submit]'),
    ]);
    await page.waitForFunction(() => document.getElementById('worker-tail').textContent.includes('ECHO:ping direct from browser'), { timeout: 5000 });

    // Worker tail bidirectional scroll check (#7174): sending while scrolled up keeps scrollTop; sending at bottom follows end
    const workerScroll = await page.evaluate(async () => {
      const origFetch = window.fetch.bind(window);
      const filler = Array.from({ length: 80 }, (_, i) => `history line ${i + 1}`).join('\n');
      window.fetch = async (...args) => {
        const res = await origFetch(...args);
        const url = typeof args[0] === 'string' ? args[0] : args[0]?.url || '';
        if (url.includes('/api/workers/demo/tail') && res.ok) {
          const d = await res.json();
          d.tail = `${filler}\n${d.tail || ''}`;
          return new Response(JSON.stringify(d), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return res;
      };
      try {
        await new Promise((r) => setTimeout(r, 600)); // a poll sent before the filler was added would swap the short tail back in
        await refreshWorkerTail(true);
        const tail = document.getElementById('worker-tail');
        tail.scrollTop = 120;
        const beforeUp = Math.round(tail.scrollTop);
        const waitForText = async (needle) => {
          const deadline = Date.now() + 4000;
          while (Date.now() < deadline) {
            if (tail.textContent.includes(needle)) return true;
            await new Promise((r) => setTimeout(r, 150));
          }
          return tail.textContent.includes(needle);
        };
        const ta = document.getElementById('msg-input');
        ta.value = 'scrolled-up-worker-ping';
        ta.dispatchEvent(new Event('input', { bubbles: true }));
        document.getElementById('compose-bar').requestSubmit();
        const hasUp = await waitForText('ECHO:scrolled-up-worker-ping');
        const afterUp = Math.round(tail.scrollTop);
        const upGap = Math.round(tail.scrollHeight - tail.scrollTop - tail.clientHeight);
        // Now scroll to bottom and send again -> should stay at bottom
        tail.scrollTop = tail.scrollHeight;
        await new Promise((r) => setTimeout(r, 60));
        ta.value = 'at-bottom-worker-ping';
        ta.dispatchEvent(new Event('input', { bubbles: true }));
        document.getElementById('compose-bar').requestSubmit();
        const hasBottom = await waitForText('ECHO:at-bottom-worker-ping');
        const bottomGap = Math.round(tail.scrollHeight - tail.scrollTop - tail.clientHeight);
        return { beforeUp, afterUp, upGap, bottomGap, hasUp, hasBottom };
      } finally {
        window.fetch = origFetch;
      }
    });
    assert(workerScroll.hasUp && workerScroll.hasBottom
      && Math.abs(workerScroll.afterUp - workerScroll.beforeUp) <= 2 && workerScroll.upGap > 100
      && workerScroll.bottomGap < 40,
      `worker tail scroll preservation failed: ${JSON.stringify(workerScroll)}`);

    // Clicking "Post in #team" switches cleanly to #team, preserves unsent draft, and clears worker composer styling
    await page.type('#msg-input', 'draft meant for room');
    await page.click('#compose-to-room');
    const switched = await page.evaluate(() => ({
      workerHidden: document.getElementById('worker-view').hidden,
      streamHidden: document.getElementById('stream').hidden,
      isWorker: document.getElementById('compose-bar').classList.contains('is-worker'),
      targetHidden: document.getElementById('compose-target').hidden,
      draft: document.getElementById('msg-input').value,
      placeholder: document.getElementById('msg-input').placeholder,
    }));
    assert(switched.workerHidden && !switched.streamHidden && !switched.isWorker && switched.targetHidden
      && switched.draft === 'draft meant for room' && switched.placeholder.includes('#team'),
      JSON.stringify(switched));
    await page.evaluate(() => {
      const inp = document.getElementById('msg-input');
      inp.value = '';
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    });

    // Re-open demo and verify Back to Active works cleanly
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/workers') && r.status() === 200),
      page.click('#active-tab'),
    ]);
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    await openWorker('demo');
    await page.waitForSelector('#worker-back:not([hidden])', { timeout: 5000 });
    await page.click('#worker-back');
    const backActive = await page.evaluate(() => ({
      workerHidden: document.getElementById('worker-view').hidden,
      activeHidden: document.getElementById('active-view').hidden,
      isWorker: document.getElementById('compose-bar').classList.contains('is-worker'),
      targetHidden: document.getElementById('compose-target').hidden,
    }));
    assert(backActive.workerHidden && !backActive.activeHidden && !backActive.isWorker && backActive.targetHidden, JSON.stringify(backActive));

    // Switching back to a room via Rooms picker keeps the open right pane (Active) while updating chat on left; clicking CI switches right pane to CI.
    await page.click('#rooms-trigger');
    await page.waitForFunction(() => document.getElementById('rooms-menu').matches(':popover-open'));
    await page.click('#rooms-menu .room-btn[data-room="team"]');
    const back = await page.evaluate(() => ({
      workerHidden: document.getElementById('worker-view').hidden,
      activeHidden: document.getElementById('active-view').hidden,
      streamHidden: document.getElementById('stream').hidden,
      ciHidden: document.getElementById('ci-view').hidden,
    }));
    assert(back.workerHidden && !back.activeHidden && !back.streamHidden && back.ciHidden, JSON.stringify(back));
    await page.click('#ci-tab');
    await page.waitForFunction(() => !document.getElementById('ci-view').hidden);
    await page.click('#rooms-trigger');
    await page.waitForFunction(() => document.getElementById('rooms-menu').matches(':popover-open'));
    await page.click('#rooms-menu .room-btn[data-room="team"]');

    // Browser Back/Forward history works normally across Rooms, Active, Worker, and CI (#5894)
    const snapView = () => page.evaluate(() => ({
      hash: location.hash,
      view: state.view,
      room: state.room,
      worker: state.worker,
      streamHidden: document.getElementById('stream').hidden,
      activeHidden: document.getElementById('active-view').hidden,
      workerHidden: document.getElementById('worker-view').hidden,
      ciHidden: document.getElementById('ci-view').hidden,
    }));
    // Currently on #team; navigate: #team -> #active -> #w-demo -> #ci -> Back x3 -> Forward x3
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/workers') && r.status() === 200),
      page.click('#active-tab'),
    ]);
    await page.waitForFunction(() => location.hash === '#active' && !document.getElementById('active-view').hidden);
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    await openWorker('demo');
    await page.waitForFunction(() => location.hash === '#w-demo' && !document.getElementById('worker-view').hidden);
    await page.click('#ci-tab');
    await page.waitForFunction(() => location.hash === '#ci' && !document.getElementById('ci-view').hidden);

    await page.goBack();
    await page.waitForFunction(() => location.hash === '#w-demo' && !document.getElementById('worker-view').hidden, { timeout: 3000 });
    const hBack1 = await snapView();
    await page.goBack();
    await page.waitForFunction(() => location.hash === '#active' && !document.getElementById('active-view').hidden, { timeout: 3000 });
    const hBack2 = await snapView();
    await page.goBack();
    await page.waitForFunction(() => location.hash === '#team' && !document.getElementById('stream').hidden, { timeout: 3000 });
    const hBack3 = await snapView();

    await page.goForward();
    await page.waitForFunction(() => location.hash === '#active' && !document.getElementById('active-view').hidden, { timeout: 3000 });
    const hFwd1 = await snapView();
    await page.goForward();
    await page.waitForFunction(() => location.hash === '#w-demo' && !document.getElementById('worker-view').hidden, { timeout: 3000 });
    const hFwd2 = await snapView();
    await page.goForward();
    await page.waitForFunction(() => location.hash === '#ci' && !document.getElementById('ci-view').hidden, { timeout: 3000 });
    const hFwd3 = await snapView();

    assert(hBack1.worker === 'demo' && !hBack1.workerHidden
      && hBack2.view === 'active' && !hBack2.activeHidden && hBack2.worker === ''
      && hBack3.view === 'room' && hBack3.room === 'team' && !hBack3.streamHidden
      && hFwd1.view === 'active' && !hFwd1.activeHidden
      && hFwd2.worker === 'demo' && !hFwd2.workerHidden
      && hFwd3.view === 'ci' && !hFwd3.ciHidden,
      `browser Back/Forward history failed: ${JSON.stringify({ hBack1, hBack2, hBack3, hFwd1, hFwd2, hFwd3 })}`);

    // A worker with no Order is its own "Agents with no task" row: it opens to its live tail and 1:1 chat just like an attached one
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/workers') && r.status() === 200),
      page.click('#active-tab'),
    ]);
    await openWorker('loose');
    await page.waitForFunction(() => location.hash === '#w-loose' && !document.getElementById('worker-view').hidden && document.getElementById('worker-tail').textContent.includes('IDLE'), { timeout: 5000 });
    await page.type('#msg-input', 'hello loose worker');
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/workers/loose/send') && r.status() === 200),
      page.click('#compose-bar [type=submit]'),
    ]);
    await page.waitForFunction(() => document.getElementById('worker-tail').textContent.includes('ECHO:hello loose worker'), { timeout: 5000 });

    // A draft to an agent is told to the board (never its words), and taken back when it is sent, cleared or left behind.
    const drafts = [];
    page.on('request', (r) => { if (r.url().endsWith('/draft')) drafts.push([r.url().split('/').at(-2), JSON.parse(r.postData())]); });
    const told = async (n) => {
      await page.waitForFunction(() => draftCalls.then(() => true));
      assert(drafts.length === n, `expected ${n} draft calls: ${JSON.stringify(drafts)}`);
      return drafts.at(-1);
    };
    await page.type('#msg-input', 'a secret');
    const [who, first] = await told(1);
    assert(who === 'loose' && first.draft === true && first.page && !JSON.stringify(first).includes('secret'), JSON.stringify(first));
    await page.click('#worker-back');
    assert((await told(2))[1].draft === false, 'leaving the agent takes the draft back');
    await openWorker('loose');
    assert((await told(3))[1].draft === true, 'the text still stands in the field: coming back tells it again');
    await Promise.all([page.waitForResponse((r) => r.url().endsWith('/loose/send')), page.click('#compose-bar [type=submit]')]);
    await page.waitForFunction(() => !draftHeld);
    assert((await told(4))[1].draft === false, 'once sent, it is no draft');
    await page.click('#worker-back');
    await page.waitForSelector('#active-workers .worker-btn[data-worker="loose"]', { timeout: 5000 });

    // Giving that worker an Order moves it out of "Agents with no task" and into the Order; taking the Order away moves it back (no duplicate rows either way)
    const moved = await page.evaluate(() => {
      const snap = () => ({
        other: !!document.querySelector('#active-workers .worker-btn[data-worker="loose"]'),
        rows: document.querySelectorAll('[data-worker="loose"]:not([data-worker-delete])').length,
        inOrder: !!document.querySelector('#active-tasks [data-order="777"]'),
        otherHeader: document.querySelector('#active-workers .simq-col-head')?.innerText.replace(/\s+/g, ' ').trim() || '',
        badge: Number(document.getElementById('active-count').textContent),
      });
      const before = snap();
      DATA.orders.push({ id: 777, title: 'Attach the loose worker', status: 'running', worker: 'w-loose', started_at: new Date().toISOString(), host: 'homebase', room: 'team' });
      simqUi.expandedOrders.add('777');
      renderWorkers();
      const attached = snap();
      attached.link = document.querySelectorAll('#active-tasks [data-order="777"] .act-link[data-worker="loose"]').length;
      simqUi.expandedOrders.delete('777');
      DATA.orders = DATA.orders.filter((o) => o.id !== 777);
      renderWorkers();
      return { before, attached, after: snap() };
    });
    assert(moved.before.other && moved.before.rows === 1 && !moved.before.inOrder
      && !moved.attached.other && moved.attached.inOrder && moved.attached.link === 1 && moved.attached.rows === 1
      && moved.attached.badge === moved.before.badge
      && moved.after.other && moved.after.rows === 1 && !moved.after.inOrder && moved.after.badge === moved.before.badge,
      `worker must move between Agents with no task and its Order without duplicating: ${JSON.stringify(moved)}`);

    console.log('ok   Active view shows live workers, live agy subagents (zero retired), and orders; clicking a worker opens 1:1 live tail & chat; browser Back/Forward works across all views');
  } finally {
    await browser.close();
    try { execFileSync(boardBin, ['worker', 'kill', 'loose'], { stdio: 'ignore' }); } catch (e) { /* already gone */ }
  }
})().catch((e) => { console.error('FAIL', e.stack || e.message); process.exit(1); });
