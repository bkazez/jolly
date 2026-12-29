function dedupWorkers(raw) {
  const byName = new Map();
  for (const w of raw || []) {
    if (!w || !w.name) continue;
    const prev = byName.get(w.name);
    if (!prev) { byName.set(w.name, w); continue; }
    const score = (x) => (isNonHomebaseHost(x.host) ? 2 : 0) + (x.migrate_to ? 1 : 0);
    if (score(w) < score(prev)) byName.set(w.name, w);
  }
  return [...byName.values()];
}

function partitionActiveWork(
  workersIn = dedupWorkers(DATA.workers),
  subsIn = (DATA.active_work || {}).subagents || [],
  simqIn = (DATA.active_work || {}).simq || [],
  ordersIn = DATA.orders || [],
  opsWorkerIn = (DATA.active_work || {}).ops_worker || null,
) {
  const workers = Array.isArray(workersIn) ? workersIn : [];
  const subs = Array.isArray(subsIn) ? subsIn : [];
  const simq = Array.isArray(simqIn) ? simqIn : [];
  const orders = Array.isArray(ordersIn) ? ordersIn : [];
  const opsWorker = (opsWorkerIn && typeof opsWorkerIn === 'object') ? opsWorkerIn : null;
  const localHost = String((DATA.active_work || {}).local_host || '').trim().toLowerCase();
  const normHost = (h) => String(h || '').trim().toLowerCase();
  const normCwd = (p) => String(p || '').trim().replace(/\/+$/, '');
  const workerSess = (w) => String(w.session || (w.name ? `w-${w.name}` : '')).trim();
  const workerSid = (w) => String(w.session_id || w.order?.worker_session_id || '').trim();

  const ownedByWorker = new Map();
  const byHostSess = new Map();
  const bySess = new Map();
  const bySid = new Map();
  const cwdCounts = new Map();
  const byHostCwd = new Map();

  for (const w of workers) {
    ownedByWorker.set(w, { orders: [], simq: [], subs: [] });
    const sess = workerSess(w);
    const short = String(w.name || sess.replace(/^w-/, '')).trim();
    const h = normHost(w.host || localHost);
    if (sess) {
      bySess.set(sess, w);
      if (h) byHostSess.set(`${h}|${sess}`, w);
    }
    if (short) {
      if (!bySess.has(short)) bySess.set(short, w);
      if (h && !byHostSess.has(`${h}|${short}`)) byHostSess.set(`${h}|${short}`, w);
    }
    const sid = workerSid(w);
    if (sid && !bySid.has(sid)) bySid.set(sid, w);
    const cwd = normCwd(w.cwd);
    if (cwd) {
      const key = `${h}|${cwd}`;
      cwdCounts.set(key, (cwdCounts.get(key) || 0) + 1);
      byHostCwd.set(key, w);
    }
  }

  const findByWorkerRef = (rawW, rawHost) => {
    const ref = String(rawW || '').trim();
    if (!ref) return null;
    const sess = ref.startsWith('w-') ? ref : `w-${ref}`;
    const short = ref.replace(/^w-/, '');
    const h = normHost(rawHost);
    if (h) {
      const m = byHostSess.get(`${h}|${sess}`) || byHostSess.get(`${h}|${short}`);
      if (m) return m;
    }
    return bySess.get(sess) || bySess.get(short) || null;
  };
  const findByUniqueCwd = (rawCwd, rawHost) => {
    const cwd = normCwd(rawCwd);
    if (!cwd) return null;
    const h = normHost(rawHost || localHost);
    const key = `${h}|${cwd}`;
    return cwdCounts.get(key) === 1 ? (byHostCwd.get(key) || null) : null;
  };

  const unownedOrders = [];
  const ownedOrderIds = new Set();
  for (const o of orders) {
    if (!o) continue;
    if (o.status === 'open' || o.status === 'blocked') {
      unownedOrders.push(o);
      continue;
    }
    let owner = workers.find((w) => w.order && o.id != null && w.order.id === o.id) || null;
    if (!owner && o.status === 'running' && o.worker) {
      owner = findByWorkerRef(o.worker, o.host);
    }
    if (owner) {
      ownedByWorker.get(owner).orders.push(o);
      if (o.id != null) ownedOrderIds.add(o.id);
    } else {
      unownedOrders.push(o);
    }
  }

  const unownedSimq = [];
  const ownedSimqIds = new Set();
  for (const j of simq) {
    if (!j) continue;
    let owner = findByWorkerRef(j.worker, j.host);
    if (!owner && j.session_id) owner = bySid.get(String(j.session_id).trim()) || null;
    if (!owner) owner = findByUniqueCwd(j.cwd, j.host);
    if (owner) {
      ownedByWorker.get(owner).simq.push(j);
      if (j.id != null) ownedSimqIds.add(String(j.id));
    } else {
      unownedSimq.push(j);
    }
  }

  const unownedSubs = [];
  for (const a of subs) {
    if (!a) continue;
    let owner = null;
    const aid = String(a.id || '').trim();
    const pid = String(a.parent_id || '').trim();
    if (aid) owner = bySid.get(aid) || null;
    if (!owner && pid) owner = bySid.get(pid) || null;
    if (!owner) owner = findByUniqueCwd(a.cwd, a.host);
    if (owner) ownedByWorker.get(owner).subs.push(a);
    else unownedSubs.push(a);
  }

  const opsActiveJobs = Array.isArray(opsWorker?.jobs?.active)
    ? opsWorker.jobs.active.filter((j) => j && (j.state === 'running' || j.state === 'queued'))
    : [];

  return {
    workers,
    ownedByWorker,
    ownedOrderIds,
    ownedSimqIds,
    unownedOrders,
    unownedSimq,
    unownedSubs,
    opsWorker,
    opsActiveJobs,
  };
}

function activeCount() {
  const p = partitionActiveWork();
  return p.workers.length + p.unownedSubs.length + p.unownedSimq.length + p.unownedOrders.length + p.opsActiveJobs.length;
}

const SIMQ_PRIOS = ['low', 'normal', 'high', 'urgent'];
const simqUi = { dueEditId: '', dueDraft: '', busy: false, epoch: 0, error: '', notice: '', noticeTimer: null, expanded: new Set(), expandedOrders: new Set(), taskSortCol: '', taskSortDir: 'asc', workerSortCol: '', workerSortDir: 'asc' };
const simqDrag = { id: '', host: '' };
const orderDrag = { id: '' };

function shortTitle(raw, maxWords = 8) {
  let s = String(raw || '').trim();
  if (!s) return '';
  s = s.replace(/\s*\(#\d+(?:,\s*#\d+)*\)\s*$/g, '');
  s = s.replace(/(?:\/[A-Za-z0-9._-]+){2,}\/([A-Za-z0-9._-]+)/g, '$1');
  const words = s.split(/\s+/).filter(Boolean);
  if (words.length <= maxWords) return words.join(' ');
  return words.slice(0, maxWords).join(' ') + '…';
}

function reorderSimqByDrop(dragId, targetId, position = 'before') {
  if (!LIVE || !dragId || !targetId || String(dragId) === String(targetId)) return null;
  const jobs = (DATA.active_work || {}).simq || [];
  const dragged = jobs.find((j) => String(j.id) === String(dragId));
  const target = jobs.find((j) => String(j.id) === String(targetId));
  if (!dragged || !target || dragged.state === 'running' || target.state === 'running') return null;
  const dIdx = Math.max(0, SIMQ_PRIOS.indexOf(SIMQ_PRIOS.includes(dragged.priority) ? dragged.priority : 'normal'));
  const tIdx = Math.max(0, SIMQ_PRIOS.indexOf(SIMQ_PRIOS.includes(target.priority) ? target.priority : 'normal'));
  let nextIdx = tIdx;
  if (position === 'before') {
    nextIdx = dIdx <= tIdx ? Math.min(SIMQ_PRIOS.length - 1, tIdx + (dIdx === tIdx ? 1 : 0)) : tIdx;
  } else {
    nextIdx = dIdx >= tIdx ? Math.max(0, tIdx - (dIdx === tIdx ? 1 : 0)) : tIdx;
  }
  const nextPrio = SIMQ_PRIOS[nextIdx];
  return simqPost('priority', { id: Number(dragged.id), priority: nextPrio, host: dragged.host || '' });
}

function setSimqNotice(text) {
  simqUi.notice = text || '';
  if (simqUi.noticeTimer) { clearTimeout(simqUi.noticeTimer); simqUi.noticeTimer = null; }
  if (text) {
    simqUi.noticeTimer = setTimeout(() => {
      simqUi.notice = '';
      simqUi.noticeTimer = null;
      renderWorkers();
    }, 6000);
  }
}

function simqIsInteracting() {
  if (simqUi.dueEditId) return true;
  const sec = $('active-tasks');
  const ae = document.activeElement;
  return !!(sec && ae && sec.contains(ae) && ae.matches('input, select'));
}

async function simqPost(action, payload) {
  if (!LIVE || simqUi.busy) return null;
  simqUi.busy = true;
  simqUi.epoch += 1;
  simqUi.error = '';
  setSimqNotice('');
  try {
    const r = await fetch(`/api/simq/${action}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      simqUi.error = d.error || `Queue update failed (${r.status})`;
      renderWorkers();
      return null;
    }
    if (action === 'due' && String(payload.id) === simqUi.dueEditId) {
      simqUi.dueEditId = '';
      simqUi.dueDraft = '';
    }
    if (action === 'rm' && String(payload.id) === simqUi.dueEditId) {
      simqUi.dueEditId = '';
      simqUi.dueDraft = '';
    }
    if (d.active_work) DATA.active_work = d.active_work;
    if (d.queued) {
      const target = hostLabel(d.host || payload.host || 'remote');
      setSimqNotice(`Queued for ${target} (syncs in ~5s)`);
      setTimeout(() => { if (state.view === 'active') refreshActive(); }, 5500);
    }
    renderWorkers();
    return d;
  } catch {
    simqUi.error = 'Could not reach board server';
    renderWorkers();
    return null;
  } finally {
    simqUi.busy = false;
  }
}

function currentDisplayedOpenOrderIds() {
  const domIds = [...document.querySelectorAll('#active-tasks .order-row[data-status="open"]')]
    .map((el) => Number(el.dataset.order))
    .filter((id) => Number.isFinite(id) && id > 0);
  if (domIds.length) return domIds;
  return (DATA.orders || [])
    .filter((o) => o && o.status === 'open' && Number.isFinite(Number(o.id)))
    .map((o) => Number(o.id));
}

async function submitOrderReorder(nextIds) {
  if (!LIVE || !Array.isArray(nextIds) || nextIds.length < 2) return null;
  const cleanIds = nextIds.map((x) => Number(x)).filter((x) => Number.isFinite(x) && x > 0);
  if (cleanIds.length < 2) return null;
  simqUi.taskSortCol = '';
  const epoch = ++simqUi.epoch;
  const prevOrders = Array.isArray(DATA.orders) ? [...DATA.orders] : [];
  const rankMap = new Map(cleanIds.map((id, i) => [id, i + 1]));
  const openBucket = prevOrders
    .filter((o) => o && o.status === 'open')
    .map((o) => (rankMap.has(Number(o.id)) ? { ...o, sort_order: rankMap.get(Number(o.id)) } : o))
    .sort((a, b) => (rankMap.get(Number(a.id)) ?? 1e9) - (rankMap.get(Number(b.id)) ?? 1e9));
  let openCursor = 0;
  DATA.orders = prevOrders.map((o) => (o && o.status === 'open' ? openBucket[openCursor++] : o));
  renderWorkers();
  try {
    const r = await fetch('/api/orders/reorder', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: cleanIds }),
    });
    const d = await r.json().catch(() => null);
    if (!r.ok || !d) {
      if (simqUi.epoch === epoch) {
        DATA.orders = prevOrders;
        renderWorkers();
      }
      return null;
    }
    if (simqUi.epoch === epoch) {
      if (Array.isArray(d.orders)) DATA.orders = d.orders;
      if (Array.isArray(d.workers)) DATA.workers = d.workers;
      renderWorkers();
    }
    return d;
  } catch {
    if (simqUi.epoch === epoch) {
      DATA.orders = prevOrders;
      renderWorkers();
    }
    return null;
  }
}

function moveOrderByStep(orderId, dir) {
  const ids = currentDisplayedOpenOrderIds();
  const idx = ids.indexOf(Number(orderId));
  if (idx < 0) return null;
  const target = dir === 'up' ? idx - 1 : idx + 1;
  if (target < 0 || target >= ids.length) return null;
  const next = [...ids];
  const [item] = next.splice(idx, 1);
  next.splice(target, 0, item);
  return submitOrderReorder(next);
}

function reorderOrderByDrop(dragId, targetId, position = 'before') {
  const dId = Number(dragId);
  const tId = Number(targetId);
  if (!LIVE || !dId || !tId || dId === tId) return null;
  const ids = currentDisplayedOpenOrderIds();
  const fromIdx = ids.indexOf(dId);
  if (fromIdx < 0 || !ids.includes(tId)) return null;
  const next = ids.filter((id) => id !== dId);
  const toIdx = next.indexOf(tId) + (position === 'after' ? 1 : 0);
  next.splice(toIdx, 0, dId);
  if (next.every((id, i) => id === ids[i])) return null;
  return submitOrderReorder(next);
}

function fmtCountdown(sec) {
  const s = Math.max(0, Math.floor(sec));
  if (s >= 86400) {
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    return h ? `${d}d ${h}h` : `${d}d`;
  }
  if (s >= 3600) {
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return m ? `${h}h ${m}m` : `${h}h`;
  }
  if (s >= 300) return `${Math.floor(s / 60)}m`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}:${String(rem).padStart(2, '0')}`;
}

function isOrderParked(o, workers = null) {
  if (!o) return false;
  if (o.worker_parked || o.status === 'blocked') return true;
  const rawW = String(o.worker || '').trim();
  if (!rawW) return false;
  const sess = rawW.startsWith('w-') ? rawW : `w-${rawW}`;
  const short = rawW.replace(/^w-/, '');
  const oHost = String(o.host || '').toLowerCase();
  const list = workers || dedupWorkers(DATA.workers);
  const w = list.find((item) => (item.session === sess || item.name === short) && (!oHost || !item.host || String(item.host).toLowerCase() === oHost))
    || list.find((item) => item.session === sess || item.name === short);
  return !!(w && (w.parked || w.state === 'parked'));
}

function simqJobEtaMs(j, nowMs = Date.now()) {
  if (!j) return { ms: NaN, estimated: false, overdue: false };
  let ts = j.eta_at ? Date.parse(j.eta_at) : NaN;
  let overdue = !!j.eta_overdue;
  if (!Number.isFinite(ts) || ts <= nowMs) {
    if (Number.isFinite(ts) && ts <= nowMs) overdue = true;
    const dueMs = j.due_at ? Date.parse(j.due_at) : NaN;
    if (j.state === 'running' && typeof j.est_sec === 'number' && j.est_sec > 0 && j.started_at) {
      const sMs = Date.parse(j.started_at);
      if (Number.isFinite(sMs)) {
        if (sMs + j.est_sec * 1000 > nowMs) {
          ts = sMs + j.est_sec * 1000;
          overdue = false;
          if (Number.isFinite(dueMs) && dueMs > nowMs && dueMs < ts) ts = dueMs;
        } else {
          overdue = true;
        }
      }
    }
    if ((!Number.isFinite(ts) || ts <= nowMs) && Number.isFinite(dueMs) && dueMs > nowMs) {
      ts = dueMs;
      overdue = false;
    }
  }
  if (Number.isFinite(ts) && ts > nowMs) return { ms: ts, estimated: false, overdue: false };
  const estTs = j.est_eta_at ? Date.parse(j.est_eta_at) : NaN;
  if (Number.isFinite(estTs)) {
    if (estTs > nowMs) return { ms: estTs, estimated: true, overdue: false };
    return { ms: NaN, estimated: true, overdue: true };
  }
  return { ms: NaN, estimated: !j.est_sec && !j.eta_at, overdue };
}

function orderEtaMs(o, nowMs = Date.now(), workers = null) {
  if (!o || o.status !== 'running') return { ms: NaN, estimated: false, overdue: false, parked: false };
  if (isOrderParked(o, workers)) return { ms: NaN, estimated: false, overdue: false, parked: true };
  const ts = o.eta_at ? Date.parse(o.eta_at) : NaN;
  if (Number.isFinite(ts)) {
    if (ts > nowMs) return { ms: ts, estimated: false, overdue: false, parked: false };
    return { ms: NaN, estimated: false, overdue: true, parked: false };
  }
  const estTs = o.est_eta_at ? Date.parse(o.est_eta_at) : NaN;
  if (Number.isFinite(estTs)) {
    if (estTs > nowMs) return { ms: estTs, estimated: true, overdue: false, parked: false };
    return { ms: NaN, estimated: true, overdue: true, parked: false };
  }
  if (o.est_eta_at === '' || o.eta_overdue) {
    return { ms: NaN, estimated: !!o.eta_estimated, overdue: !!o.eta_overdue, parked: false };
  }
  const refMs = Date.parse(o.started_at || o.updated_at || o.created_at || '');
  if (Number.isFinite(refMs)) {
    const anchorMs = refMs + 1500 * 1000;
    if (anchorMs > nowMs) return { ms: anchorMs, estimated: true, overdue: false, parked: false };
    return { ms: NaN, estimated: true, overdue: true, parked: false };
  }
  return { ms: NaN, estimated: false, overdue: false, parked: false };
}

function computeNextEta(nowMs = Date.now()) {
  let best = null;
  let bestEst = null;
  const consider = (etaMs, info, estimated = false) => {
    if (!Number.isFinite(etaMs) || etaMs <= nowMs) return;
    if (estimated) {
      if (!bestEst || etaMs < bestEst.etaMs) bestEst = { ...info, etaMs, estimated: true };
    } else if (!best || etaMs < best.etaMs) {
      best = { ...info, etaMs, estimated: false };
    }
  };
  const workers = dedupWorkers(DATA.workers);
  const aw = DATA.active_work || {};
  const simq = aw.simq || [];
  const part = partitionActiveWork(workers, aw.subagents || [], simq, DATA.orders || [], aw.ops_worker || null);
  for (const j of simq) {
    if (!j) continue;
    const { ms, estimated } = simqJobEtaMs(j, nowMs);
    if (Number.isFinite(ms) && ms > nowMs) {
      const lbl = j.label || j.project || 'queue job';
      const sec = (j.id != null && part.ownedSimqIds.has(String(j.id))) ? 'active-workers' : 'active-tasks';
      consider(ms, {
        eta_at: new Date(ms).toISOString(),
        kind: 'simq',
        section: sec,
        label: j.id ? `#${j.id} ${lbl}` : lbl,
        host: j.host || '',
      }, estimated);
    }
  }
  const orders = DATA.orders || [];
  for (const o of orders) {
    if (!o || o.status !== 'running') continue;
    const { ms, estimated } = orderEtaMs(o, nowMs, workers);
    if (Number.isFinite(ms) && ms > nowMs) {
      const sec = (o.id != null && part.ownedOrderIds.has(o.id)) ? 'active-workers' : 'active-tasks';
      consider(ms, {
        eta_at: new Date(ms).toISOString(),
        kind: 'order',
        section: sec,
        label: o.id ? `Order #${o.id}: ${o.title || 'order'}` : (o.title || 'order'),
        host: o.host || '',
      }, estimated);
    }
  }
  for (const w of workers) {
    if (!w || w.parked || w.state === 'parked' || !w.eta_at) continue;
    const wMs = Date.parse(w.eta_at);
    if (Number.isFinite(wMs) && wMs > nowMs) {
      const ord = w.order;
      consider(wMs, {
        eta_at: new Date(wMs).toISOString(),
        kind: ord && ord.id ? 'order' : 'worker',
        section: 'active-workers',
        label: ord && ord.id ? `Order #${ord.id}: ${ord.title || 'order'}` : (w.session || `w-${w.name}`),
        host: w.host || '',
      }, false);
    }
  }
  if (!best && aw.next_eta && aw.next_eta.eta_at) {
    const nextOrd = aw.next_eta.kind === 'order' ? orders.find((o) => o && o.id === aw.next_eta.id) : null;
    if (!nextOrd || !isOrderParked(nextOrd, workers)) {
      const ts = Date.parse(aw.next_eta.eta_at);
      if (Number.isFinite(ts) && ts > nowMs) {
        consider(ts, {
          eta_at: aw.next_eta.eta_at,
          kind: aw.next_eta.kind || 'simq',
          section: 'active-tasks',
          label: aw.next_eta.label || 'next result',
          host: aw.next_eta.host || '',
        }, !!aw.next_eta.estimated);
      }
    }
  }
  return best || bestEst;
}

function hasActiveUnparkedWork() {
  const workers = dedupWorkers(DATA.workers);
  const aw = DATA.active_work || {};
  const simq = aw.simq || [];
  if (simq.some((j) => j && j.state === 'running')) return true;
  if (workers.some((w) => w && !w.parked && w.state !== 'parked' && w.eta_at)) return true;
  const orders = DATA.orders || [];
  return orders.some((o) => o && o.status === 'running' && !isOrderParked(o, workers));
}

function renderNextEta(nowMs = Date.now()) {
  const el = $('next-eta');
  const valEl = $('next-eta-val');
  if (!el || !valEl) return;
  const next = computeNextEta(nowMs);
  if (!next) {
    if (hasActiveUnparkedWork()) {
      if (el.hidden) el.hidden = false;
      if (valEl.textContent !== '—') valEl.textContent = '—';
      if (el.dataset.etaAt) delete el.dataset.etaAt;
      const tip = 'Running past estimate — no upcoming ETA';
      if (el.title !== tip) el.title = tip;
      const aria = 'ETA —: no upcoming estimate';
      if (el.getAttribute('aria-label') !== aria) el.setAttribute('aria-label', aria);
      return;
    }
    if (!el.hidden) el.hidden = true;
    if (el.dataset.etaAt) delete el.dataset.etaAt;
    if (el.title) el.title = '';
    if (el.hasAttribute('aria-label')) el.removeAttribute('aria-label');
    return;
  }
  const remSec = Math.max(1, Math.ceil((next.etaMs - nowMs) / 1000));
  const txt = fmtCountdown(remSec);
  if (el.hidden) el.hidden = false;
  if (valEl.textContent !== txt) valEl.textContent = txt;
  if (el.dataset.etaAt !== next.eta_at) {
    el.dataset.etaAt = next.eta_at;
    const wall = fmtTimeTz(new Date(next.etaMs).toISOString());
    const kindWord = next.estimated ? 'Estimated next result' : 'Next expected result';
    const tip = `${kindWord}: ${next.label} (~${wall})`;
    if (el.title !== tip) el.title = tip;
  }
  const aria = `ETA ${txt}: ${next.label}`;
  if (el.getAttribute('aria-label') !== aria) el.setAttribute('aria-label', aria);
}

function workerTiming(w, linkedOrd, workers, nowMs = Date.now()) {
  const isParked = !!(w && (w.parked || w.state === 'parked'));
  let wEta = { ms: NaN, estimated: false, overdue: false, parked: isParked };
  if (!isParked && w?.eta_at) {
    const wMs = Date.parse(w.eta_at);
    if (Number.isFinite(wMs)) {
      wEta = wMs > nowMs
        ? { ms: wMs, estimated: false, overdue: false, parked: false }
        : { ms: NaN, estimated: false, overdue: true, parked: false };
    }
  } else if (!isParked && linkedOrd && linkedOrd.status === 'running') {
    wEta = orderEtaMs(linkedOrd, nowMs, workers);
  }
  const startIso = (linkedOrd && linkedOrd.status === 'running' ? (linkedOrd.started_at || '') : '') || w?.created_at || '';
  const startMs = startIso ? Date.parse(startIso) : NaN;
  const elapsedSec = Number.isFinite(startMs) ? Math.max(0, (nowMs - startMs) / 1000) : -1;
  const age = startIso ? fmtElapsed(startIso, nowMs) : '—';
  let wEtaCell = '—';
  let wEtaTip = 'No ETA';
  if (isParked) {
    wEtaCell = 'parked';
    wEtaTip = w?.parked_reason || 'Worker parked';
  } else if (Number.isFinite(wEta.ms) && wEta.ms > nowMs) {
    wEtaCell = `${wEta.estimated ? '~' : ''}${fmtCountdown(Math.ceil((wEta.ms - nowMs) / 1000))}`;
    wEtaTip = `${wEta.estimated ? 'Estimated' : 'Expected'} around ${fmtTimeTz(new Date(wEta.ms).toISOString())}`;
  } else if (wEta.overdue) {
    wEtaCell = '—';
    wEtaTip = 'Refreshing ETA';
  }
  const etaRank = isParked
    ? Number.POSITIVE_INFINITY
    : (Number.isFinite(wEta.ms) && wEta.ms > nowMs ? (wEta.ms - nowMs) / 1000 : Number.POSITIVE_INFINITY - 1);
  return { isParked, startIso, elapsedSec, age, wEta, wEtaCell, wEtaTip, etaRank };
}

function tickActiveTimes(nowMs = Date.now()) {
  const roots = [];
  const av = $('active-view');
  if (av && !av.hidden) roots.push($('active-body'));
  const wv = $('worker-view');
  if (wv && !wv.hidden) roots.push($('worker-meta'));
  for (const root of roots) {
    if (!root) continue;
    for (const el of root.querySelectorAll('[data-elapsed-since]')) {
      const iso = el.dataset.elapsedSince;
      if (!iso) continue;
      const txt = fmtElapsed(iso, nowMs);
      if (txt && el.textContent !== txt) el.textContent = txt;
    }
    for (const el of root.querySelectorAll('[data-eta-ms]')) {
      const ms = Number(el.dataset.etaMs);
      if (!Number.isFinite(ms)) continue;
      const prefix = el.dataset.etaPrefix || '';
      const est = el.dataset.etaEst === '1';
      const txt = ms > nowMs ? `${prefix}${est ? '~' : ''}${fmtCountdown(Math.ceil((ms - nowMs) / 1000))}` : (prefix ? `${prefix}—` : '—');
      if (el.textContent !== txt) el.textContent = txt;
    }
  }
}

function renderWorkers() {
  const rawWorkers = dedupWorkers(DATA.workers);
  const aw = DATA.active_work || {};
  const rawSubs = aw.subagents || [];
  const rawSimq = aw.simq || [];
  const rawOrders = DATA.orders || [];
  const opsWorker = aw.ops_worker || null;
  const part = partitionActiveWork(rawWorkers, rawSubs, rawSimq, rawOrders, opsWorker);
  const { workers, ownedByWorker, unownedOrders: orders, unownedSimq: simq, unownedSubs: subs, opsActiveJobs } = part;
  const hostsList = aw.hosts || DATA.hosts || [];
  const localHost = (aw.local_host || '').toLowerCase();
  const seenHosts = new Set([
    ...hostsList.map((h) => (h.host || '').toLowerCase()),
    ...workers.map((w) => (w.host || '').toLowerCase()),
    ...rawSubs.map((a) => (a.host || '').toLowerCase()),
    ...rawSimq.map((j) => (j.host || '').toLowerCase()),
    ...rawOrders.map((o) => (o.host || '').toLowerCase()),
  ].filter(Boolean));
  const multiHost = seenHosts.size > 1;
  const hostBadge = (h) => {
    const raw = String(h || '').trim();
    if (!raw) return '';
    const isRemote = !!(localHost && raw.toLowerCase() !== localHost);
    if (!multiHost && !isRemote) return '';
    return `<span class="host-badge" title="${esc(raw)}">${esc(hostLabel(raw))}</span>`;
  };
  const total = workers.length + subs.length + simq.length + orders.length + opsActiveJobs.length;
  const anyRunning = workers.length > 0
    || subs.some((s) => s.state === 'running')
    || simq.some((j) => j.state === 'running')
    || opsActiveJobs.some((j) => j.state === 'running');

  const tab = $('active-tab');
  if (tab) {
    const activeOn = WIDE_2_MQ.matches
      ? (state.side === 'active' || !!state.worker)
      : (state.view === 'active' && (!state.worker || state.workerReturn !== 'ci'));
    tab.classList.toggle('active', activeOn);
    const tone = anyRunning ? 'working' : (total ? 'waiting' : '');
    $('active-dot').className = `active-badge${tone ? ` ${tone}` : ''}`;
    const countEl = $('active-count');
    if (countEl) {
      countEl.textContent = total ? String(total) : '';
      countEl.hidden = !total;
    }
    const base = total ? `Active (${total})` : 'Active';
    if (tab.title !== base) tab.title = base;
    if (tab.getAttribute('aria-label') !== base) tab.setAttribute('aria-label', base);
  }
  renderNextEta();

  const host = $('active-body');
  if (!host) return;
  const sections = [];
  const nowMs = Date.now();

  const fmtCnoChip = (info, originInfo) => {
    if (!info || typeof info !== 'object') return '';
    const build = info.cno_build ?? info.build ?? null;
    const sha = String(info.cno_sha || info.short_sha || (info.sha ? String(info.sha).slice(0, 7) : '')).trim();
    const oBuild = originInfo?.build ?? null;
    const oSha = String(originInfo?.short_sha || (originInfo?.sha ? String(originInfo.sha).slice(0, 7) : '')).trim();
    const ver = build ? `cno ${build}` : (sha ? `cno ${sha}` : '');
    if (!ver) return '';
    if (info.current) {
      return `<span class="host-cno" data-cno-state="current" title="${esc(`${ver}${sha ? ` (${sha})` : ''} matches origin/main`)}">${esc(ver)} · current</span>`;
    }
    const target = oBuild ? String(oBuild) : oSha;
    const suffix = target ? `behind ${target}` : 'behind';
    const tip = `${ver}${sha ? ` (${sha})` : ''} lags origin/main${oBuild ? ` ${oBuild}` : ''}${oSha ? ` (${oSha})` : ''}`;
    return `<span class="host-cno warn" data-cno-state="behind" title="${esc(tip)}">${esc(ver)} · ${esc(suffix)}</span>`;
  };

  const waitingByHost = new Map();
  for (const j of rawSimq) {
    if (!j || j.state !== 'waiting') continue;
    const k = String(j.host || aw.local_host || '').toLowerCase();
    waitingByHost.set(k, (waitingByHost.get(k) || 0) + 1);
  }

  const buildHostLoadBrief = (h, hostKey = '') => {
    const hl = (h && typeof h.host_load === 'object' && h.host_load) ? h.host_load : (h || {});
    const cpus = Number(hl.cpus ?? h?.cpus) || 0;
    const load1m = typeof hl.load_1m === 'number'
      ? hl.load_1m
      : (Array.isArray(h?.load) && typeof h.load[0] === 'number' ? h.load[0] : (Number(h?.load_1m) || 0));
    const baseCap = Number(hl.base_cap) || (cpus ? Math.round(Math.max(2, cpus * 1.75) * 10) / 10 : 18);
    const rawCap = hl.load_cap ?? h?.load_cap;
    const cap = (typeof rawCap === 'number' && Number.isFinite(rawCap) && rawCap >= 0) ? rawCap : baseCap;
    const pct = typeof hl.utilization_pct === 'number'
      ? Math.max(0, Math.round(hl.utilization_pct))
      : (cap > 0 ? Math.max(0, Math.round((load1m / cap) * 100)) : 100);
    const mode = String(hl.mode || 'full');
    const reason = String(hl.reason || '');
    const over = typeof hl.at_cap === 'boolean' ? hl.at_cap : (load1m >= cap);
    const batteryPct = typeof hl.battery_pct === 'number' ? Math.round(hl.battery_pct) : null;
    const waitingHere = waitingByHost.get(String(hostKey || h?.host || aw.local_host || '').toLowerCase()) || 0;
    if (mode === 'low_battery') {
      return { text: batteryPct !== null ? `Low battery ${batteryPct}% · paused` : 'Low battery · paused', cls: 'bad', mode };
    }
    if (mode === 'throttled') {
      return { text: reason.includes('thermal') ? 'Throttled (thermal)' : 'Throttled (memory)', cls: (Number(hl.memory_pressure) || 1) >= 4 ? 'bad' : 'warn', mode };
    }
    if (mode === 'battery') {
      const txt = (hl.not_charging && !hl.on_battery)
        ? (batteryPct !== null ? `Low power (${batteryPct}% · not charging)` : 'Low power (not charging)')
        : 'Low power (battery)';
      return { text: txt, cls: 'warn', mode };
    }
    if (mode === 'quiet') {
      return { text: 'Quiet (user active)', cls: over ? 'warn' : '', mode };
    }
    if (over) {
      return { text: waitingHere > 0 ? 'Busy · queued' : `Busy · ${pct}%`, cls: load1m >= cap * 1.25 ? 'bad' : 'warn', mode };
    }
    return { text: `Full · ${pct}%`, cls: '', mode };
  };

  // 1. Single unified Workers list (tmux workers + standalone live subagents)
  const workerCount = workers.length + subs.length;
  if (workerCount > 0) {
    const workerItems = [
      ...workers.map((w) => {
        const owned = ownedByWorker.get(w) || { orders: [], simq: [], subs: [] };
        const rawOrd = owned.orders[0] || ((w.order && w.order.status !== 'open' && w.order.status !== 'blocked') ? w.order : null);
        const linkedOrd = rawOrd ? (rawOrders.find((o) => o.id === rawOrd.id) || rawOrd) : null;
        const timing = workerTiming(w, linkedOrd, workers, nowMs);
        return { kind: 'worker', sortName: String(w.session || w.name || ''), w, ord: linkedOrd, owned, ...timing };
      }),
      ...subs.map((a) => {
        const ts = a.updated_at ? Date.parse(a.updated_at) : NaN;
        const elapsedSec = Number.isFinite(ts) ? Math.max(0, (nowMs - ts) / 1000) : -1;
        return { kind: 'subagent', sortName: String(a.role || a.short_id || 'Agent'), a, elapsedSec, etaRank: Number.POSITIVE_INFINITY };
      }),
    ];
    if (simqUi.workerSortCol) {
      const dir = simqUi.workerSortDir === 'desc' ? -1 : 1;
      workerItems.sort((a, b) => {
        if (simqUi.workerSortCol === 'name') {
          return dir * a.sortName.localeCompare(b.sortName);
        }
        if (simqUi.workerSortCol === 'elapsed') {
          return dir * (a.elapsedSec - b.elapsedSec);
        }
        if (simqUi.workerSortCol === 'eta') {
          const av = a.etaRank;
          const bv = b.etaRank;
          if (!Number.isFinite(av) && !Number.isFinite(bv)) return 0;
          if (!Number.isFinite(av)) return 1;
          if (!Number.isFinite(bv)) return -1;
          return dir * (av - bv);
        }
        return 0;
      });
    }
    const wSortBtn = (col, label, isNum = false) => {
      const active = simqUi.workerSortCol === col;
      const ariaSort = active ? (simqUi.workerSortDir === 'desc' ? 'descending' : 'ascending') : 'none';
      const arrow = active ? `<span class="simq-sort-dir" aria-hidden="true">${simqUi.workerSortDir === 'desc' ? '↓' : '↑'}</span>` : '';
      return `<button type="button" class="simq-sort-btn${isNum ? ' num' : ''}${active ? ' is-sorted' : ''}" data-worker-sort="${col}" aria-sort="${ariaSort}">${label}${arrow}</button>`;
    };
    const rows = workerItems.map((item) => {
      if (item.kind === 'subagent') {
        const a = item.a;
        const isRun = a.state === 'running';
        const dotCls = isRun ? 'working' : 'waiting';
        const stateTxt = isRun ? (a.updated_at ? fmtAgo(a.updated_at) : 'running') : 'waiting';
        const subLine = a.status_line || a.project || '';
        return `<li class="act-item"><div class="act-row worker-summary task-static-summary" data-subagent="${esc(a.id || a.short_id || '')}" data-host="${esc(a.host || '')}">
          <span class="worker-col-main">
            <span class="worker-col-top">
              <span class="dot ${dotCls}"></span>
              <span class="simq-summary-title act-title">${esc(a.role || a.short_id || 'Agent')}</span>
              ${hostBadge(a.host)}
            </span>
            ${subLine ? `<span class="worker-col-sub">${esc(subLine)}</span>` : ''}
          </span>
          <span class="simq-col-elapsed ${isRun ? 'running' : ''}">${esc(stateTxt)}</span>
          <span class="simq-col-eta">—</span>
        </div></li>`;
      }
      const { w, ord, owned, isParked, wEta, startIso, age, wEtaCell, wEtaTip } = item;
      const ordLine = ord ? `#${ord.id} ${shortTitle(ord.title, 9)}` : '';
      const subText = ordLine || (owned.simq.length ? '' : (w.last_line || ''));
      const subIsMono = !ordLine && !owned.simq.length && !!w.last_line;
      const simqInline = owned.simq.map((j) => {
        const jLbl = shortTitle(j.label || j.project || 'job', 7);
        const jTag = j.state === 'running' ? 'running' : 'queued';
        return `<span class="worker-col-simq" data-worker-simq="${esc(j.id)}" data-state="${esc(j.state)}" title="#${esc(j.id)} ${esc(j.label || '')}"><span class="worker-simq-tag">${esc(jTag)}</span><span class="worker-simq-lbl">${esc(jLbl)}</span></span>`;
      }).join('');
      const subCountBadge = owned.subs.length
        ? `<span class="worker-sub-count" data-worker-subs="${owned.subs.length}" title="${esc(owned.subs.map((s) => s.role || s.short_id).join(', '))}">+${owned.subs.length} agent${owned.subs.length === 1 ? '' : 's'}</span>`
        : '';
      const wHost = w.host || '';
      const mig = w.migrate_to || ord?.migrate_to || '';
      const migBadge = mig ? `<span class="migrate-badge" data-migrate-badge="worker:${esc(w.name)}">→ ${esc(mig)}</span>` : '';
      const tipTitle = [w.cwd || w.session, ord ? `Order #${ord.id}: ${ord.title}` : '', w.last_line || ''].filter(Boolean).join(' · ');
      const elSinceAttr = !isParked && startIso ? ` data-elapsed-since="${esc(startIso)}"` : '';
      const etaLiveAttr = !isParked && Number.isFinite(wEta.ms) && wEta.ms > nowMs
        ? ` data-eta-ms="${wEta.ms}" data-eta-est="${wEta.estimated ? '1' : '0'}"`
        : '';
      return `<li class="act-item"><button type="button" class="act-row worker-btn worker-summary" data-worker="${esc(w.name)}" data-host="${esc(wHost)}" data-parked="${isParked ? '1' : '0'}" title="${esc(tipTitle)}">
        <span class="worker-col-main">
          <span class="worker-col-top">
            <span class="dot ${isParked ? 'waiting' : 'working'}"></span>
            <span class="simq-summary-title">${esc(w.session || `w-${w.name}`)}</span>
            ${hostBadge(wHost)}
            ${subCountBadge}
            ${migBadge}
          </span>
          ${subText ? `<span class="worker-col-sub${subIsMono ? ' mono' : ''}">${esc(subText)}</span>` : ''}
          ${simqInline}
        </span>
        <span class="simq-col-elapsed ${isParked ? '' : 'running'}"${elSinceAttr} title="${isParked ? esc(w.parked_reason || 'Parked') : 'Elapsed'}">${esc(age)}</span>
        <span class="simq-col-eta"${etaLiveAttr} title="${esc(wEtaTip)}">${esc(wEtaCell)}</span>
      </button></li>`;
    }).join('');
    sections.push(`<section class="act-sec" id="active-workers" aria-label="Workers">
      <div class="simq-col-head" role="row">
        ${wSortBtn('name', `Workers <span class="act-sec-count">${workerCount}</span>`, false)}
        ${wSortBtn('elapsed', 'Running', true)}
        ${wSortBtn('eta', 'ETA', true)}
      </div>
      <ul class="act-list">${rows}</ul>
    </section>`);
  }

  // 2. Single unified Tasks list (ops cloud jobs + simq queue jobs + open/queued/blocked/unassigned orders)
  const gripSvg = '<svg viewBox="0 0 10 14" width="10" height="14" fill="currentColor" aria-hidden="true"><circle cx="3" cy="3" r="1.1"/><circle cx="7" cy="3" r="1.1"/><circle cx="3" cy="7" r="1.1"/><circle cx="7" cy="7" r="1.1"/><circle cx="3" cy="11" r="1.1"/><circle cx="7" cy="11" r="1.1"/></svg>';
  const upArrowSvg = '<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9.5V2.5M2.75 5.75 6 2.5l3.25 3.25"/></svg>';
  const downArrowSvg = '<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 2.5v7M2.75 6.25 6 9.5l3.25-3.25"/></svg>';

  const taskItems = [];
  let natIdx = 0;
  for (const j of opsActiveJobs) {
    const isRun = j.state === 'running';
    const refIso = isRun ? (j.started_at || j.created_at) : j.created_at;
    const refMs = refIso ? Date.parse(refIso) : NaN;
    const elapsedSec = isRun && Number.isFinite(refMs) ? Math.max(0, (nowMs - refMs) / 1000) : -1;
    taskItems.push({
      kind: 'ops',
      groupRank: isRun ? 0 : 2,
      natIdx: natIdx++,
      sortTitle: String(j.label || j.project || 'cno job'),
      elapsedSec,
      etaMs: Number.POSITIVE_INFINITY,
      j,
      isRun,
      refIso,
    });
  }
  for (const j of simq) {
    const running = j.state === 'running';
    const sinceIso = running ? (j.started_at || j.enqueued_at) : j.enqueued_at;
    const sinceMs = sinceIso ? Date.parse(sinceIso) : NaN;
    const elapsedSec = Number.isFinite(sinceMs) ? Math.max(0, (nowMs - sinceMs) / 1000) : -1;
    const { ms: etaMs, estimated: etaEst } = simqJobEtaMs(j, nowMs);
    taskItems.push({
      kind: 'simq',
      groupRank: running ? 1 : 2,
      natIdx: natIdx++,
      sortTitle: String(j.label || 'simq job'),
      elapsedSec,
      etaMs: Number.isFinite(etaMs) && etaMs > nowMs ? etaMs : Number.POSITIVE_INFINITY,
      etaEst,
      j,
      running,
      sinceIso,
    });
  }
  const workerByName = new Map(workers.map((w) => [w.name, w]));
  for (const o of orders) {
    const oParked = isOrderParked(o, workers);
    const isStarted = o.status === 'running';
    const oRef = isStarted ? (o.started_at || o.updated_at || o.created_at) : '';
    const oRefMs = oRef ? Date.parse(oRef) : NaN;
    const elapsedSec = isStarted && Number.isFinite(oRefMs) ? Math.max(0, (nowMs - oRefMs) / 1000) : -1;
    const oEta = isStarted ? orderEtaMs(o, nowMs, workers) : { ms: NaN, estimated: false, overdue: false, parked: oParked };
    const etaMs = isStarted && !oParked && Number.isFinite(oEta.ms) && oEta.ms > nowMs ? oEta.ms : Number.POSITIVE_INFINITY;
    const groupRank = isStarted ? 1 : (o.status === 'blocked' ? 3 : 4);
    taskItems.push({
      kind: 'order',
      groupRank,
      natIdx: natIdx++,
      sortTitle: String(o.title || ''),
      elapsedSec,
      etaMs,
      o,
      oParked,
      oEta,
      isStarted,
      oRef,
    });
  }

  if (taskItems.length) {
    if (simqUi.taskSortCol) {
      const dir = simqUi.taskSortDir === 'desc' ? -1 : 1;
      taskItems.sort((a, b) => {
        let cmp = 0;
        if (simqUi.taskSortCol === 'title') {
          cmp = a.sortTitle.localeCompare(b.sortTitle, undefined, { sensitivity: 'base' }) * dir;
        } else if (simqUi.taskSortCol === 'elapsed') {
          if (a.elapsedSec < 0 && b.elapsedSec < 0) cmp = 0;
          else if (a.elapsedSec < 0) return 1;
          else if (b.elapsedSec < 0) return -1;
          else cmp = (a.elapsedSec - b.elapsedSec) * dir;
        } else if (simqUi.taskSortCol === 'eta') {
          if (a.etaMs === b.etaMs) cmp = 0;
          else if (!Number.isFinite(a.etaMs)) return 1;
          else if (!Number.isFinite(b.etaMs)) return -1;
          else cmp = (a.etaMs - b.etaMs) * dir;
        }
        return cmp || (a.natIdx - b.natIdx);
      });
    } else {
      taskItems.sort((a, b) => (a.groupRank - b.groupRank) || (a.natIdx - b.natIdx));
    }
    const tSortBtn = (col, label, isNum = false) => {
      const active = simqUi.taskSortCol === col;
      const ariaSort = active ? (simqUi.taskSortDir === 'desc' ? 'descending' : 'ascending') : 'none';
      const arrow = active ? `<span class="simq-sort-dir" aria-hidden="true">${simqUi.taskSortDir === 'desc' ? '↓' : '↑'}</span>` : '';
      return `<button type="button" class="simq-sort-btn${isNum ? ' num' : ''}${active ? ' is-sorted' : ''}" data-task-sort="${col}" aria-sort="${ariaSort}">${label}${arrow}</button>`;
    };
    const openOrderIds = taskItems.filter((it) => it.kind === 'order' && it.o.status === 'open').map((it) => it.o.id);
    const canReorderQueue = LIVE && openOrderIds.length >= 2;
    const rows = taskItems.map((item) => {
      if (item.kind === 'ops') {
        const { j, isRun, refIso } = item;
        const title = shortTitle(j.label || j.project || 'cno job', 8);
        const ageTxt = isRun ? (refIso ? fmtElapsed(refIso, nowMs) : 'running') : 'queued';
        const opsSinceAttr = isRun && refIso ? ` data-elapsed-since="${esc(refIso)}"` : '';
        return `<li class="act-item"><div class="act-row simq-summary task-static-summary" data-ops-job="${esc(j.id || '')}" data-state="${esc(j.state)}" title="${esc([j.project, j.label].filter(Boolean).join(' · '))}">
          <span class="simq-col-job">
            <span class="dot ${isRun ? 'working' : 'waiting'}"></span>
            <span class="simq-summary-title">${esc(title)}</span>
            <span class="host-badge">ops</span>
          </span>
          <span class="simq-col-elapsed ${isRun ? 'running' : ''}"${opsSinceAttr}>${esc(ageTxt)}</span>
          <span class="simq-col-eta">—</span>
        </div></li>`;
      }
      if (item.kind === 'simq') {
        const { j, running, sinceIso, etaMs, etaEst } = item;
        const idStr = String(j.id);
        const dotCls = running ? 'working' : '';
        const elapsed = sinceIso ? fmtElapsed(sinceIso) : '—';
        const prio = SIMQ_PRIOS.includes(j.priority) ? j.priority : 'normal';
        const prioIdx = SIMQ_PRIOS.indexOf(prio);
        const nextPrio = prioIdx < SIMQ_PRIOS.length - 1 ? SIMQ_PRIOS[prioIdx + 1] : '';
        const jobHost = j.host || '';
        const dueUrg = j.due_urgency || 'none';
        const dueUrgCls = (dueUrg === 'overdue' || dueUrg === 'critical' || dueUrg === 'soon') ? dueUrg : '';
        const isExpanded = simqUi.expanded.has(idStr) || simqUi.dueEditId === idStr;
        const etaCell = Number.isFinite(etaMs) && etaMs > nowMs
          ? `${etaEst ? '~' : ''}${fmtCountdown(Math.ceil((etaMs - nowMs) / 1000))}`
          : (j.due_label || '—');
        const etaDetail = Number.isFinite(etaMs) && etaMs > nowMs
          ? `ETA ${etaEst ? '~' : ''}${esc(fmtCountdown(Math.ceil((etaMs - nowMs) / 1000)))} (${esc(fmtTimeTz(new Date(etaMs).toISOString()))})`
          : '';
        const detailMeta = [
          `<span>#${esc(j.id)} · ${esc(j.state)}${elapsed !== '—' ? ` ${esc(elapsed)}` : ''}</span>`,
          j.project ? `<span>${esc(j.project)}</span>` : '',
          jobHost ? `<span>${esc(hostLabel(jobHost))}</span>` : '',
          prio !== 'normal' ? `<span>${esc(prio)} priority</span>` : '',
          j.due_label ? `<span class="simq-due-ro ${dueUrgCls}">${esc(j.due_label)}</span>` : '',
          etaDetail ? `<span>${etaDetail}</span>` : '',
        ].filter(Boolean);
        let barHtml = '';
        if (LIVE && running) {
          barHtml = `<div class="simq-bar">
            <button type="button" class="simq-btn simq-danger" data-simq-rm="${esc(j.id)}" data-host="${esc(jobHost)}" title="Stop running job #${esc(j.id)}" aria-label="Stop job #${esc(j.id)}">Stop</button>
          </div>`;
        } else if (LIVE && !running) {
          const editingDue = simqUi.dueEditId === idStr;
          const prioOpts = SIMQ_PRIOS.map((lvl) => `<option value="${lvl}"${lvl === prio ? ' selected' : ''}>${lvl[0].toUpperCase()}${lvl.slice(1)}</option>`).join('');
          const dueCtrl = editingDue
            ? `<form class="simq-due-form" data-simq-due-form="${esc(j.id)}" data-host="${esc(jobHost)}">
                <input type="text" class="simq-due-input" name="due" value="${esc(simqUi.dueDraft)}" placeholder="+90m or 22:00 CET" aria-label="Deadline for #${esc(j.id)}">
                <button type="submit" class="simq-btn simq-primary">Set</button>
                <button type="button" class="simq-btn" data-simq-due-cancel="1">Cancel</button>
              </form>`
            : (j.due_at
              ? `<button type="button" class="simq-btn simq-due-pill ${dueUrgCls}" data-simq-due-edit="${esc(j.id)}" data-due-current="${esc(j.due_at)}" data-host="${esc(jobHost)}" title="Edit deadline (${esc(j.due_at)})">${esc(j.due_label || j.due_at)}</button><button type="button" class="simq-btn simq-due-clear" data-simq-due-clear="${esc(j.id)}" data-host="${esc(jobHost)}" title="Clear deadline" aria-label="Clear deadline for #${esc(j.id)}">×</button>`
              : `<button type="button" class="simq-btn" data-simq-due-edit="${esc(j.id)}" data-due-current="" data-host="${esc(jobHost)}">+ Due</button>`);
          barHtml = `<div class="simq-bar">
            <select class="simq-prio" data-simq-priority="${esc(j.id)}" data-prio="${esc(prio)}" data-host="${esc(jobHost)}" aria-label="Priority for #${esc(j.id)}">${prioOpts}</select>
            <button type="button" class="simq-btn simq-bump" data-simq-bump="${esc(j.id)}" data-next-prio="${esc(nextPrio)}" data-host="${esc(jobHost)}" title="${nextPrio ? `Raise priority to ${nextPrio}` : 'Already urgent'}" aria-label="Bump priority of #${esc(j.id)}"${nextPrio ? '' : ' disabled'}>${upArrowSvg}</button>
            ${dueCtrl}
            <button type="button" class="simq-btn simq-danger" data-simq-rm="${esc(j.id)}" data-host="${esc(jobHost)}" title="Remove waiting job #${esc(j.id)}" aria-label="Cancel job #${esc(j.id)}">Cancel</button>
          </div>`;
        }
        const detailHtml = isExpanded
          ? `<div class="simq-detail" id="simq-detail-${esc(j.id)}">
              <div class="simq-detail-cmd">#${esc(j.id)} ${esc(j.label || 'simq job')}</div>
              ${detailMeta.length ? `<div class="simq-detail-meta">${detailMeta.join('')}</div>` : ''}
              ${barHtml}
            </div>`
          : `<div class="simq-detail" id="simq-detail-${esc(j.id)}" hidden></div>`;
        const leadMark = (LIVE && !running)
          ? `<span class="simq-grip" title="Drag to reorder priority">${gripSvg}</span>`
          : `<span class="dot ${dotCls}"></span>`;
        const titleBrief = shortTitle(j.label || 'simq job', 8);
        const simqSinceAttr = sinceIso ? ` data-elapsed-since="${esc(sinceIso)}"` : '';
        const simqEtaAttr = Number.isFinite(etaMs) && etaMs > nowMs ? ` data-eta-ms="${etaMs}" data-eta-est="${etaEst ? '1' : '0'}"` : '';
        return `<li class="act-item"><div class="act-row simq-row${isExpanded ? ' is-expanded' : ''}" data-simq="${esc(j.id)}" data-host="${esc(jobHost)}" data-state="${esc(j.state)}"${LIVE && !running ? ' draggable="true"' : ''}>
          <button type="button" class="simq-summary" data-simq-toggle="${esc(j.id)}" aria-expanded="${isExpanded ? 'true' : 'false'}" aria-controls="simq-detail-${esc(j.id)}">
            <span class="simq-col-job">
              ${leadMark}
              <span class="simq-summary-title">${esc(titleBrief)}</span>
            </span>
            <span class="simq-col-elapsed ${running ? 'running' : ''}"${simqSinceAttr} title="${esc(j.state)} ${esc(elapsed)}">${esc(elapsed)}</span>
            <span class="simq-col-eta"${simqEtaAttr} title="${etaDetail ? esc(etaDetail) : 'ETA'}">${esc(etaCell)}</span>
          </button>
          ${detailHtml}
        </div></li>`;
      }
      const { o, oParked, oEta, isStarted, oRef } = item;
      const idStr = String(o.id);
      const isExpanded = simqUi.expandedOrders.has(idStr);
      const wshort = (o.worker || '').replace(/^w-/, '');
      const liveW = wshort ? workerByName.get(wshort) : null;
      const dotCls = o.status === 'blocked' ? 'blocked' : (isStarted ? (oParked ? 'waiting' : 'working') : '');
      const ownerPart = liveW
        ? `<button type="button" class="act-link" data-worker="${esc(wshort)}" data-host="${esc(liveW.host || o.host || '')}">${esc(o.worker)} →</button>`
        : (o.worker ? `<span>${esc(o.worker)}</span>` : '');
      const roomPart = o.room ? `<button type="button" class="act-link" data-room="${esc(o.room)}">#${esc(o.room)}</button>` : '';
      const oMig = o.migrate_to || '';
      const oMigBadge = oMig ? `<span class="migrate-badge" data-migrate-badge="order:${esc(o.id)}">→ ${esc(oMig)}</span>` : '';
      const oNoteInline = o.note
        ? `<span class="order-note-inline" data-order-note="${esc(o.id)}" title="${esc(o.note)}">${esc(shortTitle(o.note, 5))}</span>`
        : '';
      const footBits = [
        o.deliverable ? `<span>${esc(o.deliverable)}</span>` : '',
        ownerPart,
        roomPart,
        hostBadge(o.host),
        `<span class="act-status ${esc(o.status)}">${esc(o.status)}</span>`,
        o.note ? `<span class="act-status blocked">${esc(o.note)}</span>` : '',
      ].filter(Boolean).join('');
      const oAge = isStarted && oRef ? fmtElapsed(oRef, nowMs) : (o.status === 'blocked' ? 'blocked' : 'queued');
      const oAgeCls = isStarted && !oParked ? 'running' : (o.status === 'blocked' ? 'blocked' : '');
      const oSinceAttr = isStarted && !oParked && oRef ? ` data-elapsed-since="${esc(oRef)}"` : '';
      let oEtaCell = '—';
      let oEtaTip = 'No ETA';
      let oEtaAttr = '';
      if (isStarted && oParked) {
        oEtaCell = 'parked';
        oEtaTip = 'Worker parked';
      } else if (isStarted && Number.isFinite(oEta.ms) && oEta.ms > nowMs) {
        oEtaCell = `${oEta.estimated ? '~' : ''}${fmtCountdown(Math.ceil((oEta.ms - nowMs) / 1000))}`;
        oEtaTip = `${oEta.estimated ? 'Estimated' : 'Expected'} around ${fmtTimeTz(new Date(oEta.ms).toISOString())}`;
        oEtaAttr = ` data-eta-ms="${oEta.ms}" data-eta-est="${oEta.estimated ? '1' : '0'}"`;
      }
      const oTitleShort = shortTitle(o.title, 8);
      const detailHtml = isExpanded
        ? `<div class="order-detail" id="order-detail-${esc(o.id)}">
            <div class="simq-detail-cmd">#${esc(o.id)} ${esc(o.title)}</div>
            ${o.ben_words ? `<div class="act-quote" title="${esc(o.ben_words)}">${esc(o.ben_words)}</div>` : ''}
            ${footBits ? `<div class="act-foot">${footBits}</div>` : ''}
          </div>`
        : `<div class="order-detail" id="order-detail-${esc(o.id)}" hidden></div>`;
      const openIdx = o.status === 'open' ? openOrderIds.indexOf(o.id) : -1;
      const reorderable = canReorderQueue && openIdx >= 0;
      const summaryHtml = reorderable
        ? `<div class="order-summary-row">
            <button type="button" class="order-summary-main" data-order-toggle="${esc(o.id)}" aria-expanded="${isExpanded ? 'true' : 'false'}" aria-controls="order-detail-${esc(o.id)}">
              <span class="simq-col-job">
                <span class="simq-grip" title="Drag to reorder queue">${gripSvg}</span>
                <span class="simq-summary-title">${esc(oTitleShort)}</span>
                ${oNoteInline}
                ${oMigBadge}
              </span>
            </button>
            <span class="simq-col-elapsed order-status-col">queued</span>
            <span class="order-reorder">
              <button type="button" class="order-move-btn" data-order-move="${esc(o.id)}" data-dir="up" title="Move up in queue" aria-label="Move order #${esc(o.id)} up"${openIdx === 0 ? ' disabled' : ''}>${upArrowSvg}</button>
              <button type="button" class="order-move-btn" data-order-move="${esc(o.id)}" data-dir="down" title="Move down in queue" aria-label="Move order #${esc(o.id)} down"${openIdx === openOrderIds.length - 1 ? ' disabled' : ''}>${downArrowSvg}</button>
            </span>
          </div>`
        : `<button type="button" class="order-summary" data-order-toggle="${esc(o.id)}" aria-expanded="${isExpanded ? 'true' : 'false'}" aria-controls="order-detail-${esc(o.id)}">
            <span class="simq-col-job">
              <span class="dot ${dotCls}"></span>
              <span class="simq-summary-title">${esc(oTitleShort)}</span>
              ${oNoteInline}
              ${oMigBadge}
            </span>
            <span class="simq-col-elapsed ${oAgeCls}"${oSinceAttr}>${esc(oAge)}</span>
            <span class="simq-col-eta"${oEtaAttr} title="${esc(oEtaTip)}">${esc(oEtaCell)}</span>
          </button>`;
      return `<li class="act-item"><div class="act-row order-row${isExpanded ? ' is-expanded' : ''}" data-order="${esc(o.id)}" data-status="${esc(o.status)}" data-host="${esc(o.host || '')}"${reorderable ? ' draggable="true"' : ''}>
        ${summaryHtml}
        ${detailHtml}
      </div></li>`;
    }).join('');
    const errHtml = simqUi.error ? `<div class="simq-err" role="alert">${esc(simqUi.error)}</div>` : '';
    const noticeHtml = !simqUi.error && simqUi.notice ? `<div class="simq-notice" role="status">${esc(simqUi.notice)}</div>` : '';
    sections.push(`<section class="act-sec" id="active-tasks" aria-label="Tasks">
      ${errHtml}${noticeHtml}
      <div class="simq-col-head" role="row">
        ${tSortBtn('title', `Tasks <span class="act-sec-count">${taskItems.length}</span>`, false)}
        ${tSortBtn('elapsed', 'Running', true)}
        ${tSortBtn('eta', 'ETA', true)}
      </div>
      <ul class="act-list">${rows}</ul>
    </section>`);
  }

  // 3. Single unified Hosts list (homebase, ops-cno-worker, laptop, etc. — no nested task lists)
  {
    const hostRows = [];
    const byKey = new Map();
    for (const h of hostsList) {
      if (h && h.host) byKey.set(String(h.host).toLowerCase(), h);
    }
    for (const [hk, hv] of Object.entries(aw.hosts_load || {})) {
      const key = hk.toLowerCase();
      if (!byKey.has(key) && hv && typeof hv === 'object') {
        byKey.set(key, { host: hk, host_load: hv, cpus: hv.cpus });
      }
    }
    if (!byKey.size && (aw.local_host || aw.host_load || aw.cpus)) {
      const lh = aw.local_host || 'homebase';
      byKey.set(lh.toLowerCase(), { host: lh, local: true, host_load: aw.host_load || aw, cpus: aw.host_load?.cpus || aw.cpus });
    }
    const originInfo = opsWorker?.origin || null;

    // 1. homebase row (first when present)
    const hbEntry = byKey.get('homebase') || null;
    if (hbEntry || opsWorker?.homebase) {
      const hbLoad = hbEntry ? buildHostLoadBrief(hbEntry, 'homebase') : null;
      const hbCno = fmtCnoChip(opsWorker?.homebase, originInfo);
      const hbActive = hbEntry ? Number(hbEntry.active_workers || 0) : 0;
      const hbDot = hbLoad?.cls === 'bad' ? 'blocked' : (hbActive > 0 ? 'working' : '');
      const hbCpus = hbEntry?.host_load?.cpus || hbEntry?.cpus || 0;
      const hbStats = [
        hbLoad ? `<span class="host-state-txt${hbLoad.cls ? ` ${hbLoad.cls}` : ''}" data-host-mode="${esc(hbLoad.mode)}">${esc(hbLoad.text)}</span>` : '',
        hbCno,
      ].filter(Boolean).join('');
      hostRows.push(`<li class="host-item" data-host-row="homebase">
        <div class="host-row">
          <span class="host-main">
            <span class="dot ${hbDot}"></span>
            <span class="host-name">homebase</span>
            ${hbCpus ? `<span class="host-spec">${hbCpus} cores</span>` : ''}
          </span>
          <span class="host-right">${hbStats}</span>
        </div>
      </li>`);
    }

    // 2. ops-cno-worker row
    if (opsWorker) {
      const ops = opsWorker.ops || {};
      const specs = opsWorker.ops_specs || {};
      const reachable = !!ops.reachable;
      const runnerId = String(ops.runner_id || specs.runner_id || 'ops-cno-worker');
      const mType = String(ops.machine_type || specs.machine_type || 'c4a-standard-2');
      const vcpus = ops.vcpus || specs.vcpus || 2;
      const archRaw = String(ops.arch || specs.arch || 'linux/arm64');
      const archLbl = archRaw.includes('arm64') ? 'ARM64' : archRaw;
      const specText = `${mType} · ${vcpus} vCPU ${archLbl}`;
      const opsRunCount = opsActiveJobs.filter((j) => j.state === 'running').length;
      const opsQueueCount = opsActiveJobs.filter((j) => j.state === 'queued').length;
      const opsDot = !reachable ? 'blocked' : (opsRunCount > 0 ? 'working' : (opsQueueCount > 0 ? 'waiting' : ''));
      const ramFree = typeof ops.mem_avail_mb === 'number' && ops.mem_avail_mb > 0
        ? `${(ops.mem_avail_mb / 1024).toFixed(1)} GB RAM`
        : '';
      const diskFree = typeof ops.srv_avail_gb === 'number' && ops.srv_avail_gb >= 0
        ? `${ops.srv_avail_gb} GB free`
        : '';
      const opsCpuPct = typeof ops.cpu_pct === 'number'
        ? Math.max(0, Math.min(100, Math.round(ops.cpu_pct)))
        : (typeof ops.load_1m === 'number' && vcpus > 0 ? Math.max(0, Math.min(100, Math.round((ops.load_1m / vcpus) * 100))) : null);
      const cpuStr = opsCpuPct !== null ? `${opsCpuPct}% CPU` : '';
      const loadStr = typeof ops.load_1m === 'number' ? `load ${ops.load_1m.toFixed(2)}` : '';
      const activeProc = String(ops.active_proc || '').trim();
      const jobsBrief = opsRunCount || opsQueueCount
        ? [opsRunCount ? `${opsRunCount} running` : '', opsQueueCount ? `${opsQueueCount} queued` : ''].filter(Boolean).join(', ')
        : (activeProc ? '1 active' : (reachable ? 'idle' : ''));
      const opsCno = reachable ? fmtCnoChip(ops, originInfo) : '';
      const opsStats = reachable
        ? [
          cpuStr ? `<span class="host-stat" data-ops-cpu="${opsCpuPct}">${esc(cpuStr)}</span>` : '',
          loadStr ? `<span class="host-stat">${esc(loadStr)}</span>` : '',
          ramFree ? `<span class="host-stat">${esc(ramFree)}</span>` : '',
          diskFree ? `<span class="host-stat">${esc(diskFree)}</span>` : '',
          jobsBrief ? `<span class="host-stat">${esc(jobsBrief)}</span>` : '',
          opsCno,
        ].filter(Boolean).join('<span class="host-sep" aria-hidden="true"> · </span>')
        : `<span class="host-state-txt bad" data-ops-unreachable="1" title="${esc(ops.error || 'Could not reach ops-cno-worker')}">unreachable</span>`;
      const opsNoteHtml = reachable && !opsActiveJobs.length && ops.idle_reason
        ? `<div class="ops-idle-reason${!ops.current ? ' warn' : ''}" data-ops-idle-reason="1">${esc(ops.idle_reason)}</div>`
        : '';
      hostRows.push(`<li class="host-item" data-host-row="ops-cno-worker" data-ops-reachable="${reachable ? '1' : '0'}">
        <div class="host-row">
          <span class="host-main">
            <span class="dot ${opsDot}"></span>
            <span class="host-name">${esc(runnerId)}</span>
            <span class="host-spec">${esc(specText)}</span>
          </span>
          <span class="host-right">${opsStats}</span>
        </div>
        ${opsNoteHtml}
      </li>`);
    }

    // 3. Other synced hosts (e.g. laptop)
    for (const [key, h] of byKey.entries()) {
      if (key === 'homebase' || key === 'ops-cno-worker') continue;
      const hLoad = buildHostLoadBrief(h, key);
      const activeW = Number(h.active_workers || 0);
      const hDot = hLoad.cls === 'bad' ? 'blocked' : (activeW > 0 ? 'working' : '');
      const hCpus = h.host_load?.cpus || h.cpus || 0;
      const hStats = [
        `<span class="host-state-txt${hLoad.cls ? ` ${hLoad.cls}` : ''}" data-host-mode="${esc(hLoad.mode)}">${esc(hLoad.text)}</span>`,
        activeW > 0 ? `<span class="host-stat">${activeW} worker${activeW === 1 ? '' : 's'}</span>` : '',
      ].filter(Boolean).join('');
      hostRows.push(`<li class="host-item" data-host-row="${esc(key)}">
        <div class="host-row">
          <span class="host-main">
            <span class="dot ${hDot}"></span>
            <span class="host-name">${esc(hostLabel(h.host))}</span>
            ${hCpus ? `<span class="host-spec">${hCpus} cores</span>` : ''}
          </span>
          <span class="host-right">${hStats}</span>
        </div>
      </li>`);
    }

    if (hostRows.length) {
      sections.push(`<section class="act-sec" id="active-hosts" aria-label="Hosts">
        <div class="act-sec-head"><span>Hosts</span><span class="act-sec-count">${hostRows.length}</span></div>
        <ul class="hosts-list">${hostRows.join('')}</ul>
      </section>`);
    }
  }

  const nextHtml = sections.length
    ? (total === 0 ? '<div class="empty">Nothing running right now.</div>' : '') + sections.join('')
    : '<div class="empty">Nothing running right now. Live workers, tasks, and hosts appear here.</div>';
  if (host._rendered !== nextHtml) {
    host._rendered = nextHtml;
    host.innerHTML = nextHtml;
  }
  if (state.worker) renderWorkerMeta(nowMs);
}

function renderWorkerMeta(nowMs = Date.now()) {
  const el = $('worker-meta');
  if (!el || !state.worker) return;
  const workers = dedupWorkers(DATA.workers);
  const w = workers.find((x) => x.name === state.worker && (!state.workerHost || x.host === state.workerHost))
    || workers.find((x) => x.name === state.worker);
  const rawOrd = w?.order || null;
  const ord = rawOrd ? ((DATA.orders || []).find((o) => o && o.id === rawOrd.id) || rawOrd) : null;
  const timing = workerTiming(w, ord, workers, nowMs);
  const repo = (w?.cwd || '').split('/').filter(Boolean).pop() || '';
  const wHost = state.workerHost || w?.host || '';
  const elSinceAttr = !timing.isParked && timing.startIso ? ` data-elapsed-since="${esc(timing.startIso)}"` : '';
  const hasFutureEta = !timing.isParked && Number.isFinite(timing.wEta.ms) && timing.wEta.ms > nowMs;
  const etaPart = timing.isParked
    ? `<span class="worker-meta-eta" title="${esc(timing.wEtaTip)}">parked</span>`
    : (hasFutureEta
      ? `<span class="worker-meta-eta" data-eta-ms="${timing.wEta.ms}" data-eta-est="${timing.wEta.estimated ? '1' : '0'}" data-eta-prefix="ETA " title="${esc(timing.wEtaTip)}">ETA ${esc(timing.wEtaCell)}</span>`
      : '');
  const html = [
    `<span class="dot ${timing.isParked ? 'waiting' : 'working'}"></span>`,
    timing.startIso ? `<span class="worker-meta-elapsed${timing.isParked ? '' : ' running'}"${elSinceAttr} title="${timing.isParked ? esc(w?.parked_reason || 'Parked') : 'Elapsed'}">${esc(timing.age)}</span>` : '',
    timing.startIso && etaPart ? `<span class="worker-meta-sep" aria-hidden="true">·</span>` : '',
    etaPart,
    wHost ? `<span class="host-badge" title="${esc(wHost)}">${esc(hostLabel(wHost))}</span>` : '',
    w?.migrate_to ? `<span class="migrate-badge">→ ${esc(w.migrate_to)}</span>` : '',
    repo ? `<span class="worker-meta-repo" title="${esc(w?.cwd || '')}">${esc(repo)}</span>` : '',
    ord ? `<span class="worker-meta-order" title="${esc(`Order #${ord.id}: ${ord.title}`)}"><strong>Order #${ord.id}:</strong> ${esc(ord.title)}</span>` : '',
  ].filter(Boolean).join('') || '<span>Direct 1:1 tmux worker session</span>';
  if (el._rendered !== html) {
    el._rendered = html;
    el.innerHTML = html;
  }
}

function renderOrders() {}

let workerPoll = null;
async function refreshWorkerTail(scrollToEnd = false) {
  if (!LIVE || !state.worker) return;
  const name = state.worker;
  const q = new URLSearchParams({ n: '120' });
  if (state.workerHost) q.set('host', state.workerHost);
  const r = await fetch(`/api/workers/${encodeURIComponent(name)}/tail?${q}`).catch(() => null);
  if (state.worker !== name) return;
  const tailEl = $('worker-tail');
  if (!r || !r.ok) {
    tailEl.textContent = '(worker is no longer running)';
    return;
  }
  const d = await r.json();
  if (d.host && !state.workerHost) state.workerHost = d.host;
  const prevTop = tailEl.scrollTop;
  const nearEnd = (tailEl.scrollHeight - prevTop - tailEl.clientHeight) < 40;
  const nextTail = d.tail || '(no output yet)';
  if (tailEl.textContent !== nextTail) {
    tailEl.textContent = nextTail;
    if (scrollToEnd || nearEnd) tailEl.scrollTop = tailEl.scrollHeight;
    else tailEl.scrollTop = prevTop;
  } else if (scrollToEnd) {
    tailEl.scrollTop = tailEl.scrollHeight;
  }
}

let lastUserInteractionAt = Date.now();
for (const ev of ['pointerdown', 'keydown', 'touchstart', 'wheel', 'input']) {
  window.addEventListener(ev, () => { lastUserInteractionAt = Date.now(); }, { passive: true, capture: true });
}
function activeHeaders() {
  return (document.visibilityState === 'visible' && Date.now() - lastUserInteractionAt < 120_000)
    ? { 'X-Board-Active': '1' }
    : {};
}

async function refreshActive() {
  if (!LIVE || simqUi.busy) return;
  const epoch = simqUi.epoch;
  const r = await fetch('/api/workers', { headers: activeHeaders() }).catch(() => null);
  if (!r || !r.ok) return;
  const d = await r.json().catch(() => null);
  if (!d || simqUi.busy || simqUi.epoch !== epoch) return;
  if (Array.isArray(d.workers)) DATA.workers = d.workers;
  if (d.active_work) DATA.active_work = d.active_work;
  if (Array.isArray(d.orders)) DATA.orders = d.orders;
  if (Array.isArray(d.hosts)) DATA.hosts = d.hosts;
  if (simqIsInteracting()) return;
  renderWorkers();
}

function openActive({ push = true } = {}) {
  state.view = 'active';
  state.side = 'active';
  state.worker = '';
  state.workerHost = '';
  state.replyTo = null;
  state.replyCleared = false;
  if (state.query) {
    $('search').value = state.query = '';
    $('search').parentElement.classList.remove('open');
  }
  syncHash('active', { push });
  render(false);
  const av = $('active-view');
  if (av) av.scrollTop = 0;
  refreshActive();
}

const ciUi = {
  expanded: new Set(),
  busy: false,
  notice: '',
  error: '',
};

const CI_STAGE_SHORT = { a: 'a · 30s', b: 'b · song', c: 'c · record' };

async function refreshCi() {
  if (!LIVE) return;
  const r = await fetch('/api/ci').catch(() => null);
  if (!r || !r.ok) return;
  const d = await r.json().catch(() => null);
  if (!d || typeof d !== 'object') return;
  DATA.ci = d;
  renderCi();
}

async function ciPost(endpoint, payload, okMsg = '') {
  if (!LIVE || ciUi.busy) return;
  ciUi.busy = true;
  ciUi.error = '';
  ciUi.notice = '';
  renderCi();
  try {
    const r = await fetch(`/api/ci/${endpoint}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload || {}),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      ciUi.error = d.error || `CI ${endpoint} failed (${r.status})`;
    } else {
      if (d.ci) DATA.ci = d.ci;
      if (endpoint === 'fix' && d.order_id) {
        ciUi.notice = d.already_dispatched ? `Fix already tracked in Order #${d.order_id}` : `Opened fix Order #${d.order_id}`;
      } else if (endpoint === 'sweep' && d.sweep) {
        const nDisp = (d.sweep.dispatched || []).length;
        const nDef = (d.sweep.deferred || []).length;
        const nSkipAtt = (d.sweep.skipped_already_attempted || []).length;
        ciUi.notice = nDisp > 0
          ? `Dispatched ${nDisp} fix order${nDisp === 1 ? '' : 's'}${nDef ? ` (${nDef} deferred by concurrency cap)` : ''}`
          : (nDef ? `${nDef} failure${nDef === 1 ? '' : 's'} deferred by concurrency cap`
            : (nSkipAtt ? `${nSkipAtt} failure${nSkipAtt === 1 ? '' : 's'} already attempted on this cno build` : 'All red failures already have active owners'));
      } else if (okMsg) {
        ciUi.notice = okMsg;
      }
      if (r.status === 202) setTimeout(refreshCi, 2500);
    }
  } catch (err) {
    ciUi.error = String(err?.message || err || 'Request failed');
  } finally {
    ciUi.busy = false;
    renderCi();
  }
}

function openCi({ push = true, restoreScroll = false } = {}) {
  const wasCi = WIDE_2_MQ.matches ? (state.side !== 'active' && !state.worker) : (state.view === 'ci' && !state.worker);
  state.view = 'ci';
  state.side = 'ci';
  state.worker = '';
  state.workerHost = '';
  state.replyTo = null;
  state.replyCleared = false;
  if (state.query) {
    $('search').value = state.query = '';
    $('search').parentElement.classList.remove('open');
  }
  syncHash('ci', { push });
  render(false);
  const cv = $('ci-view');
  if (cv && !wasCi) cv.scrollTop = restoreScroll ? (state.ciScrollTop || 0) : 0;
  refreshCi();
}

function ciAudioExcerptLabel(p) {
  const audioStage = p.audio_stage || p.stage || 'a';
  const excerptName = audioStage === 'a' ? p.stage_a_region : (audioStage === 'b' ? p.stage_b_region : p.stage_c_sequence);
  const excerptRange = audioStage === 'a' && p.stage_a_from_s != null && p.stage_a_to_s != null
    ? `${Math.round(p.stage_a_from_s)}–${Math.round(p.stage_a_to_s)}s`
    : '';
  return [excerptName || p.sequence || `Stage ${audioStage}`, excerptRange].filter(Boolean).join(' · ');
}

function ensureCiShell(host) {
  if (host._ciShell) return host._ciShell;
  host.innerHTML = `<header class="ci-head" data-ci-part="head"></header>`
    + `<div class="ci-notice" data-ci-part="notice" hidden></div>`
    + `<div class="ci-col-head" data-ci-part="col-head" hidden><span>Project</span><span>Stage</span><span class="ci-col-num">Status</span></div>`
    + `<ul class="ci-list" data-ci-part="list" hidden></ul>`
    + `<div class="ci-empty" data-ci-part="empty" hidden></div>`;
  host._ciShell = {
    head: host.querySelector('[data-ci-part="head"]'),
    notice: host.querySelector('[data-ci-part="notice"]'),
    colHead: host.querySelector('[data-ci-part="col-head"]'),
    list: host.querySelector('[data-ci-part="list"]'),
    empty: host.querySelector('[data-ci-part="empty"]'),
  };
  return host._ciShell;
}

function setHtmlIfChanged(el, html) {
  if (el._html !== html) {
    el.innerHTML = html;
    el._html = html;
  }
}

function ciSentinelLabelParts(s, isMultiMix) {
  const mix = String(s.mix_name || s.sequence_name || '').trim();
  const excerpt = String(s.excerpt_title || '').trim();
  const rangeTxt = s.from_s != null && s.to_s != null ? `${Math.round(s.from_s)}–${Math.round(s.to_s)}s` : '';
  if (isMultiMix) {
    const primary = mix || excerpt || 'Mix';
    const secondary = [excerpt && excerpt.toLowerCase() !== primary.toLowerCase() ? excerpt : '', rangeTxt].filter(Boolean).join(' · ');
    return { primary, secondary };
  }
  const primary = excerpt || mix || 'Preview';
  const secondary = [mix && mix.toLowerCase() !== primary.toLowerCase() && !/^mix$/i.test(mix) ? mix : '', rangeTxt].filter(Boolean).join(' · ');
  return { primary, secondary };
}

function renderCiSentinelsSlot(slot, p) {
  const sentinels = Array.isArray(p.sentinels) ? p.sentinels : [];
  if (!sentinels.length || p.status === 'pending-remote') {
    slot.hidden = true;
    if (slot.childElementCount) slot.innerHTML = '';
    return;
  }
  slot.hidden = false;
  const isMultiMix = sentinels.length > 1;
  const existing = new Map([...slot.children].map((el) => [el.dataset.ciSentinelKey, el]));
  const nextEls = [];

  for (const s of sentinels) {
    const sKey = `${p.slug}|${s.mix_key}`;
    const { primary, secondary } = ciSentinelLabelParts(s, isMultiMix);
    const sStatus = String(s.status || 'pending');
    const ageTxt = s.rendered_at ? `${fmtAgo(s.rendered_at)} ago` : '';
    const ageTip = s.rendered_at ? `Rendered ${s.rendered_at}` : '';
    const statusHtml = sStatus === 'fail'
      ? '<span class="ci-sentinel-status fail">Fail</span>'
      : (sStatus === 'running' ? '<span class="ci-sentinel-status running">Running</span>' : '');
    const approved = Boolean(s.approved);
    const approveHtml = LIVE && s.has_audio
      ? `<button type="button" class="ci-sentinel-approve${approved ? ' is-approved' : ''}" data-ci-approve-slug="${esc(p.slug)}" data-ci-approve-mix="${esc(s.mix_key)}" data-ci-approved="${approved ? '1' : '0'}" aria-pressed="${approved ? 'true' : 'false'}"${ciUi.busy ? ' disabled' : ''}>${approved ? '✓ Approved' : 'Approve'}</button>`
      : '';

    const tracks = [];
    if (s.audio_url) {
      tracks.push({ label: 'Mix', url: s.audio_url });
      if (s.stem_lead_url) tracks.push({ label: 'Solo', url: s.stem_lead_url });
      if (s.stem_residual_url) tracks.push({ label: 'Residual', url: s.stem_residual_url });
      if (s.baseline_audio_url && s.baseline_audio_url !== s.audio_url) {
        const bTag = s.baseline_audio_cno_build ? ` (${s.baseline_audio_cno_build.split(' ')[1] || s.baseline_audio_cno_build})` : '';
        tracks.push({ label: `Baseline${bTag}`, url: s.baseline_audio_url });
      }
    }
    const audioSig = tracks.map((t) => `${t.label}=${t.url}`).join('|');

    let row = existing.get(sKey);
    if (!row) {
      row = document.createElement('div');
      row.className = 'ci-sentinel-row';
      row.dataset.ciSentinelKey = sKey;
      row.dataset.ciProjectSlug = p.slug;
      row.dataset.ciMixKey = s.mix_key;
      row.innerHTML = '<div class="ci-sentinel-head"></div><div class="ci-sentinel-player"></div>';
    }

    const headEl = row.querySelector(':scope > .ci-sentinel-head');
    const headHtml = `<span class="ci-sentinel-labels"><span class="ci-sentinel-name" title="${esc(primary)}">${esc(primary)}</span>${secondary ? `<span class="ci-sentinel-sep" aria-hidden="true">·</span><span class="ci-sentinel-excerpt" title="${esc(secondary)}">${esc(secondary)}</span>` : ''}</span>`
      + `<span class="ci-sentinel-right">${statusHtml}${ageTxt ? `<span class="ci-sentinel-age" title="${esc(ageTip)}">${esc(ageTxt)}</span>` : ''}${approveHtml}</span>`;
    setHtmlIfChanged(headEl, headHtml);

    const playerEl = row.querySelector(':scope > .ci-sentinel-player');
    const isPlaying = [...playerEl.querySelectorAll('audio')].some((a) => !a.paused);
    if (!tracks.length) {
      if (!isPlaying) {
        playerEl.dataset.ciAudioSig = '';
        setHtmlIfChanged(playerEl, `<span class="ci-sentinel-pending">${sStatus === 'running' ? 'Rendering…' : 'Pending'}</span>`);
      }
    } else if (playerEl.dataset.ciAudioSig !== audioSig && !isPlaying) {
      const takesHtml = tracks.length > 1
        ? `<div class="mix-takes">${tracks.map((t, i) => `<button type="button" class="mix-take${i === 0 ? ' on' : ''}" data-take="${i}"><span>${esc(t.label)}</span></button>`).join('')}</div>`
        : '';
      const audioEls = tracks.map((t) => `<audio preload="none" src="${esc(t.url)}"></audio>`).join('');
      const playerHtml = `<div class="mix ci-mix" data-on="0">${takesHtml}<div class="mix-bar"><button type="button" class="mix-play" aria-label="Play ${esc(primary)}"><span></span></button><input class="mix-seek" type="range" min="0" max="1000" value="0" aria-label="Seek ${esc(primary)}"><span class="mix-time">0:00</span></div>${audioEls}</div>`;
      playerEl.dataset.ciAudioSig = audioSig;
      setHtmlIfChanged(playerEl, playerHtml);
    }

    nextEls.push(row);
  }

  const keep = new Set(nextEls);
  for (const ch of [...slot.children]) if (!keep.has(ch)) ch.remove();
  let at = slot.firstElementChild;
  for (const el of nextEls) {
    if (el === at) at = at.nextElementSibling;
    else slot.insertBefore(el, at);
  }
}

function renderCi() {
  const ci = DATA.ci || { cno: {}, counts: {}, projects: [], runs: [] };
  const counts = ci.counts || {};
  const projects = ci.projects || [];
  const runsByUid = new Map((ci.runs || []).map((r) => [r.uid, r]));
  const cno = ci.cno || {};

  const tab = $('ci-tab');
  const dot = $('ci-dot');
  const cnt = $('ci-count');
  const failN = Number(counts.fail) || 0;
  const runN = Number(counts.running) || 0;
  const passN = Number(counts.pass) || 0;
  if (tab) {
    const ciOn = WIDE_2_MQ.matches
      ? (state.side !== 'active' && !state.worker)
      : (state.view === 'ci' || (!!state.worker && state.workerReturn === 'ci'));
    tab.classList.toggle('active', ciOn);
    const tone = failN > 0 ? 'bad' : (runN > 0 ? 'warn' : (passN > 0 ? 'ok' : ''));
    if (dot) {
      dot.hidden = !tone;
      dot.className = `ci-dot${tone ? ` ${tone}` : ''}`;
    }
    if (cnt) {
      cnt.hidden = failN <= 0;
      cnt.textContent = failN > 0 ? String(failN) : '';
    }
    const tabAria = failN > 0 ? `Mix CI (${failN} failing)` : (passN > 0 ? `Mix CI (${passN} passing)` : 'Mix CI');
    if (tab.getAttribute('aria-label') !== tabAria) tab.setAttribute('aria-label', tabAria);
  }

  const host = $('ci-view');
  if (!host) return;

  const prevScrollTop = host.scrollTop;
  const prevWinY = window.scrollY;
  const shell = ensureCiShell(host);

  const installedBuild = cno.installed_build || (cno.installed_sha ? `cno ${cno.installed_sha.slice(0, 7)}` : 'cno');
  const originShort = cno.origin_short || (cno.origin_sha ? cno.origin_sha.slice(0, 7) : '');
  const buildState = cno.up_to_date === true
    ? '<span class="ci-stat-ok">current</span>'
    : (cno.up_to_date === false && originShort ? `<span class="ci-stat-warn">behind ${esc(originShort)}</span>` : '');

  const unownedFailN = Number(counts.unowned_fail) || 0;
  const statParts = [];
  if (counts.active) statParts.push(`<span>${counts.active} active</span>`);
  if (passN) statParts.push(`<span class="ci-stat-ok">${passN} pass</span>`);
  if (failN) statParts.push(`<span class="ci-stat-bad">${failN} fail${unownedFailN ? ` (${unownedFailN} unowned)` : ''}</span>`);
  if (runN) statParts.push(`<span class="ci-stat-warn">${runN} running</span>`);
  if (counts.pending_remote) statParts.push(`<span>${counts.pending_remote} pending remote</span>`);
  if (!statParts.length) statParts.push('<span>No projects registered</span>');

  const headActions = LIVE
    ? `<div class="ci-head-actions">
        ${unownedFailN > 0 ? `<button type="button" class="simq-btn simq-danger" id="ci-sweep-btn"${ciUi.busy ? ' disabled' : ''}>Sweep fixes (${unownedFailN})</button>` : ''}
        <button type="button" class="simq-btn" id="ci-tick-btn"${ciUi.busy || !counts.active ? ' disabled' : ''}>Tick</button>
        <button type="button" class="simq-btn" id="ci-seed-btn"${ciUi.busy ? ' disabled' : ''}>Seed</button>
      </div>`
    : '';
  const headHtml = `<div class="ci-head-meta"><div class="ci-head-build"><span>${esc(installedBuild)}</span>${buildState}</div><div class="ci-head-sub">${statParts.join('<span>·</span>')}</div></div>${headActions}`;
  setHtmlIfChanged(shell.head, headHtml);

  const noticeMsg = ciUi.error || ciUi.notice || '';
  shell.notice.hidden = !noticeMsg;
  if (noticeMsg) {
    shell.notice.className = ciUi.error ? 'ci-notice bad' : 'ci-notice';
    shell.notice.setAttribute('role', ciUi.error ? 'alert' : 'status');
    if (shell.notice.textContent !== noticeMsg) shell.notice.textContent = noticeMsg;
  }

  if (!projects.length) {
    shell.colHead.hidden = true;
    shell.list.hidden = true;
    shell.empty.hidden = false;
    setHtmlIfChanged(
      shell.empty,
      `<div>No Mix CI projects seeded yet.</div>${LIVE ? `<button type="button" class="simq-btn simq-primary" id="ci-seed-empty-btn"${ciUi.busy ? ' disabled' : ''}>Seed active projects</button>` : ''}`,
    );
    return;
  }

  shell.empty.hidden = true;
  shell.colHead.hidden = false;
  shell.list.hidden = false;

  // Reconcile project rows in place keyed by slug so neither scroll position nor playing <audio> nodes are ever disrupted.
  const existingRows = new Map([...shell.list.children].map((li) => [li.dataset.ciSlug, li]));
  const nextRows = [];

  for (const p of projects) {
    const slug = p.slug;
    const expanded = ciUi.expanded.has(slug);
    const isPending = p.status === 'pending-remote';
    const st = isPending ? 'pending' : (p.last_status || 'never');
    const dotCls = st === 'pass' ? 'ok' : (st === 'fail' ? 'bad' : (st === 'running' ? 'warn' : ''));
    const stLabel = isPending ? 'Pending' : (st === 'pass' ? 'Pass' : (st === 'fail' ? 'Fail' : (st === 'running' ? 'Running' : 'Idle')));
    const stageTxt = CI_STAGE_SHORT[p.stage] || p.stage || 'a';
    const owner = p.owner || null;
    const excerptLabel = ciAudioExcerptLabel(p);

    let subHtml = '';
    let subTip = '';
    let subCls = 'ci-proj-sub';
    let subAttr = '';
    if (isPending) {
      subTip = 'No GitHub repo yet (auto-activates on push)';
      subHtml = esc(subTip);
    } else if (st === 'fail') {
      if (owner && owner.worker_short) {
        const prefix = owner.parked ? 'Parked' : (owner.kind === 'shared_fix' ? 'Shared fix' : 'Fixing');
        const etaMs = owner.eta_at ? Date.parse(owner.eta_at) : NaN;
        const etaRemSec = Number.isFinite(etaMs) ? Math.round((etaMs - Date.now()) / 1000) : -1;
        const etaBit = etaRemSec > 0 ? `<span class="ci-owner-eta"> · ETA ${esc(fmtCountdown(etaRemSec))}</span>` : '';
        const baseTxt = `${prefix}: ${owner.worker} (#${owner.order_id})`;
        subTip = [baseTxt, p.failure_reason || ''].filter(Boolean).join(' · ');
        subHtml = `${esc(baseTxt)}${etaBit}`;
      } else if (owner && owner.order_id) {
        const prefix = owner.status === 'blocked' ? 'Blocked' : 'Queued';
        subTip = `${prefix}: #${owner.order_id}${p.failure_reason ? ` · ${p.failure_reason}` : ''}`;
        subHtml = esc(subTip);
      } else {
        subCls = 'ci-proj-sub bad';
        subAttr = ` data-ci-unowned="${esc(slug)}"`;
        subTip = p.failure_reason ? `Unowned · ${p.failure_reason}` : 'Unowned · no active fixer';
        subHtml = esc(subTip);
      }
    } else if (st === 'running') {
      subTip = 'Running checks…';
      subHtml = esc(subTip);
    } else {
      subTip = p.last_summary || `${p.stage_a_region || p.sequence || 'Not run yet'}`;
      subHtml = esc(subTip);
    }

    let li = existingRows.get(slug);
    if (!li) {
      li = document.createElement('li');
      li.className = 'ci-row';
      li.dataset.ciSlug = slug;
      const sumBtn = document.createElement('button');
      sumBtn.type = 'button';
      sumBtn.className = 'ci-summary';
      sumBtn.dataset.ciToggle = slug;
      const sentSlot = document.createElement('div');
      sentSlot.className = 'ci-sentinels';
      sentSlot.dataset.ciSlot = 'sentinels';
      li.append(sumBtn, sentSlot);
    }

    const sumBtn = li.querySelector(':scope > .ci-summary');
    const expStr = expanded ? 'true' : 'false';
    if (sumBtn.getAttribute('aria-expanded') !== expStr) sumBtn.setAttribute('aria-expanded', expStr);
    const summaryInner = `<span class="ci-col-proj"><span class="ci-proj-top"><span class="ci-dot${dotCls ? ` ${dotCls}` : ''}"></span><span class="ci-proj-name" title="${esc(p.name)}">${esc(p.name)}</span></span><span class="${subCls}"${subAttr} title="${esc(subTip)}">${subHtml}</span></span>`
      + `<span class="ci-col-stage">${esc(stageTxt)}</span>`
      + `<span class="ci-col-state ${esc(st)}">${esc(stLabel)}</span>`;
    setHtmlIfChanged(sumBtn, summaryInner);

    let sentSlot = li.querySelector(':scope > .ci-sentinels');
    if (!sentSlot) {
      sentSlot = document.createElement('div');
      sentSlot.className = 'ci-sentinels';
      sentSlot.dataset.ciSlot = 'sentinels';
      sumBtn.after(sentSlot);
    }
    renderCiSentinelsSlot(sentSlot, p);

    let detailEl = li.querySelector(':scope > .ci-detail');
    if (!expanded) {
      if (detailEl) detailEl.remove();
    } else {
      if (!detailEl) {
        detailEl = document.createElement('div');
        detailEl.className = 'ci-detail';
        detailEl.innerHTML = '<div class="ci-meta-grid" data-ci-slot="meta"></div><div class="ci-actions" data-ci-slot="actions" hidden></div><div data-ci-slot="asserts"></div>';
        li.appendChild(detailEl);
      }
      const metaSlot = detailEl.querySelector('[data-ci-slot="meta"]');
      const actionsSlot = detailEl.querySelector('[data-ci-slot="actions"]');
      const assertsSlot = detailEl.querySelector('[data-ci-slot="asserts"]');

      const latestRun = p.last_run_uid ? runsByUid.get(p.last_run_uid) : null;
      const assertions = p.latest_assertions || latestRun?.assertions || [];
      const nextStage = p.stage === 'a' ? 'b' : (p.stage === 'b' ? 'c' : '');
      const canAdvance = !isPending && st === 'pass' && !!nextStage;
      const canFix = !isPending && st === 'fail' && !!p.last_run_uid;
      const hasDeliver = !!(p.deliver_set || '').trim();
      const stageCGreen = p.stage === 'c' && latestRun?.stage === 'c' && latestRun?.status === 'pass';
      const canDeliver = !isPending && stageCGreen && hasDeliver;
      const spanBits = [p.sequence, p.stage === 'a' ? p.stage_a_region : (p.stage === 'b' ? p.stage_b_region : p.stage_c_sequence)].filter(Boolean).join(' · ');
      const rangeBit = p.stage === 'a' && p.stage_a_from_s != null && p.stage_a_to_s != null ? `${Math.round(p.stage_a_from_s)}–${Math.round(p.stage_a_to_s)}s` : '';
      const deltaObj = latestRun?.delta || {};
      const deltaBits = Object.entries(deltaObj)
        .filter(([, v]) => typeof v === 'number' && v !== 0)
        .slice(0, 4)
        .map(([k, v]) => `${k} ${v > 0 ? '+' : ''}${v}`)
        .join(', ');
      const deliverLabel = hasDeliver
        ? (p.deliver_share ? `continuo.fm/${p.deliver_share} (${p.deliver_set})` : `set ${p.deliver_set}`)
        : '';

      const fixOrderId = latestRun?.fix_order_id || owner?.order_id || null;
      const metaBits = [
        p.repo ? `<span><code>${esc(p.repo)}</code></span>` : '',
        spanBits ? `<span>${esc(spanBits)}${rangeBit ? ` (${esc(rangeBit)})` : ''}</span>` : '',
        p.last_cno_sha ? `<span>cno <code>${esc(p.last_cno_sha.slice(0, 7))}</code>${originShort ? ` / origin <code>${esc(originShort)}</code>` : ''}</span>` : '',
        latestRun?.runner_host ? `<span>runner <code>${esc(latestRun.runner_host)}</code></span>` : '',
        latestRun?.finished_at ? `<span>${esc(fmtAgo(latestRun.finished_at))} ago</span>` : '',
        deltaBits ? `<span>Δ ${esc(deltaBits)}</span>` : '',
        deliverLabel ? `<span>Stage c → ${p.last_delivered_url ? `<a href="${esc(p.last_delivered_url)}" target="_blank" rel="noopener">${esc(deliverLabel)}</a>` : esc(deliverLabel)}${p.last_delivered_at ? ` · delivered ${esc(fmtAgo(p.last_delivered_at))} ago` : ''}</span>` : '',
        latestRun?.ab_share_post_id ? `<span>A/B #${latestRun.ab_share_post_id}</span>` : '',
        fixOrderId ? `<span>Fix Order #${fixOrderId}${owner?.worker ? ` (${esc(owner.worker)})` : ''}</span>` : '',
      ].filter(Boolean).join('');
      setHtmlIfChanged(metaSlot, metaBits);

      const audioUrl = p.audio_url || '';

      if (LIVE) {
        actionsSlot.hidden = false;
        const ownerBtnHtml = (!isPending && st === 'fail' && owner && owner.worker_short)
          ? `<button type="button" class="simq-btn" data-ci-owner="${esc(slug)}" data-worker="${esc(owner.worker_short)}" data-host="${esc(owner.host || '')}">Open ${esc(owner.worker)} →</button>`
          : ((!isPending && st === 'fail' && owner && owner.order_id)
            ? `<button type="button" class="simq-btn" data-ci-owner="${esc(slug)}" data-ci-open-order="${esc(owner.order_id)}">Order #${esc(owner.order_id)} →</button>`
            : '');
        const reviewBase = String(DATA.continuo_review_url || '').trim();
        const reviewCiBtn = (reviewBase && audioUrl)
          ? `<a class="simq-btn" href="${esc(`${reviewBase}?source=${encodeURIComponent(`mix-ci:${slug}`)}`)}" target="_blank" rel="noopener noreferrer">Review on Continuo ↗</a>`
          : '';
        const actionsInner = `<button type="button" class="simq-btn" data-ci-run="${esc(slug)}" data-ci-stage="${esc(p.stage)}"${ciUi.busy || isPending || st === 'running' ? ' disabled' : ''}>Run stage ${esc(p.stage)}</button>`
          + (nextStage ? `<button type="button" class="simq-btn" data-ci-advance="${esc(slug)}" data-ci-to="${esc(nextStage)}"${ciUi.busy || !canAdvance ? ' disabled' : ''}>Promote → ${esc(nextStage)}</button>` : '')
          + reviewCiBtn
          + (p.stage === 'c' && hasDeliver ? `<button type="button" class="simq-btn simq-primary" data-ci-deliver="${esc(slug)}"${ciUi.busy || !canDeliver ? ' disabled' : ''}>Deliver → continuo.fm</button>` : '')
          + ownerBtnHtml
          + (canFix && !latestRun?.fix_order_id ? `<button type="button" class="simq-btn simq-danger" data-ci-fix="${esc(p.last_run_uid)}"${ciUi.busy ? ' disabled' : ''}>Dispatch fix</button>` : '');
        setHtmlIfChanged(actionsSlot, actionsInner);
      } else {
        actionsSlot.hidden = true;
      }

      const assertHtml = assertions.length
        ? `<ul class="ci-assert-list">${assertions.map((a) => {
          const ok = !!a.ok;
          const meas = a.measured != null ? `${a.measured}${a.unit ? ` ${a.unit}` : ''}` : '';
          const vs = [meas, a.threshold].filter(Boolean).join(' / ');
          return `<li class="ci-assert-item${ok ? '' : ' fail'}"><div class="ci-assert-top"><span class="ci-assert-mark ${ok ? 'ok' : 'bad'}">${ok ? '✓' : '✕'}</span><span class="ci-assert-id">${esc(a.assertion_id)}</span>${vs ? `<span class="ci-assert-val">${esc(vs)}</span>` : ''}</div>${!ok && a.detail ? `<div class="ci-assert-detail">${esc(a.detail)}</div>` : ''}${!ok && a.fix_cmd ? `<div class="ci-assert-fix">${esc(a.fix_cmd)}</div>` : ''}</li>`;
        }).join('')}</ul>`
        : `<div class="ci-meta-grid"><span>${isPending ? 'Push this project to GitHub to enable CI runs.' : 'No assertions recorded yet.'}</span></div>`;
      setHtmlIfChanged(assertsSlot, assertHtml);
    }

    nextRows.push(li);
  }

  const keepRows = new Set(nextRows);
  for (const child of [...shell.list.children]) if (!keepRows.has(child)) child.remove();
  let at = shell.list.firstElementChild;
  for (const li of nextRows) {
    if (li === at) at = at.nextElementSibling;
    else shell.list.insertBefore(li, at);
  }

  if (Math.abs(host.scrollTop - prevScrollTop) > 1) host.scrollTop = prevScrollTop;
  if (Math.abs(window.scrollY - prevWinY) > 1) window.scrollTo(window.scrollX, prevWinY);
}

function openWorker(name, host = '', { push = true, from = '' } = {}) {
  const origin = from || (state.view === 'ci' ? 'ci' : (state.worker ? state.workerReturn : 'active'));
  if (origin === 'ci') {
    const cv = $('ci-view');
    if (cv) state.ciScrollTop = cv.scrollTop;
  }
  state.workerReturn = origin;
  state.view = 'active';
  state.side = 'active';
  state.worker = name;
  const found = (DATA.workers || []).find((w) => w.name === name && (!host || w.host === host));
  state.workerHost = host || found?.host || '';
  state.replyTo = null;
  state.replyCleared = false;
  syncHash(`w-${name}`, { push });
  render(false);
  refreshWorkerTail(true);
  if (workerPoll) clearInterval(workerPoll);
  workerPoll = setInterval(() => { if (state.worker && document.visibilityState === 'visible') refreshWorkerTail(false); }, 2000);
  if (LIVE && !isMobileDevice()) $('msg-input').focus({ preventScroll: true });
}

const WIDE_2_MQ = matchMedia('(min-width: 1100px)');
