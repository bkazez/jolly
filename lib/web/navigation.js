function openRoom(name, { type = true, push = true } = {}) {
  const menu = $('rooms-menu');
  if (menu && menu.matches(':popover-open')) {
    try { menu.hidePopover(); } catch {}
  }
  state.view = 'room';
  state.worker = '';
  state.room = name;
  state.person = '';
  state.roomQuery = '';
  state.replyTo = null;
  state.replyCleared = false;
  syncRoomSearch();
  syncHash(name === FOR_YOU ? '' : name, { push });
  render(true);
  if (LIVE && type && !isMobileDevice()) $('msg-input').focus({ preventScroll: true });
}

let dropSwipe = () => {};
// A swipe across the chat goes to the room beside it in the row, which follows the finger in.
{
  const stream = $('stream');
  let swipe = null;
  let pinchUntil = 0;
  const PINCH_COOLDOWN_MS = 450;
  const isZoomed = () => (window.visualViewport?.scale || 1) > 1.02;
  const markPinch = () => { pinchUntil = Math.max(pinchUntil, Date.now() + PINCH_COOLDOWN_MS); };
  const scrollsAcross = (el) => {
    for (let n = el && el.nodeType === 1 ? el : el?.parentElement; n && n !== stream; n = n.parentElement) {
      if (n.matches('input, textarea, select, video, audio, .mix-bar')
        || (n.scrollWidth > n.clientWidth + 1 && /auto|scroll/.test(getComputedStyle(n).overflowX))) return true;
    }
    return false;
  };
  const beside = (step) => {
    const rooms = getRooms(activePosts()), at = rooms.findIndex((r) => r.name === state.room);
    return at < 0 ? '' : rooms[at + step]?.name || '';
  };
  const place = (x, ease) => {
    for (const [el, from] of [[stream, 0], [swipe.next, swipe.step * swipe.width]]) {
      if (!el) continue;
      el.style.transition = ease ? 'transform .22s cubic-bezier(.2, .8, .3, 1)' : 'none';
      el.style.transform = `translateX(${from + x}px)`;
    }
  };
  const showNext = (step) => {
    swipe.next?.remove();
    Object.assign(swipe, { step, room: beside(step), next: null });
    if (!swipe.room) return;
    const box = stream.getBoundingClientRect(), next = swipe.next = document.createElement('div');
    next.className = 'stream next-room';
    next.style.cssText = `left:${box.left}px;top:${box.top}px;width:${box.width}px;height:${box.height}px`;
    next.innerHTML = `<ul class="msgs">${roomMessages(activePosts(), swipe.room, '', 20).join('') || NO_MESSAGES}</ul>`;
    stream.after(next);
    next.scrollTop = next.scrollHeight;
  };
  const drop = () => {
    swipe?.next?.remove();
    stream.style.transition = stream.style.transform = '';
    swipe = null;
  };
  dropSwipe = drop;
  const syncZoom = () => {
    const zoomed = isZoomed();
    stream.classList.toggle('zoomed', zoomed);
    if (zoomed && swipe && !swipe.leaving) drop();
  };
  syncZoom();
  if (window.visualViewport) {
    for (const on of ['resize', 'scroll']) window.visualViewport.addEventListener(on, syncZoom);
  }
  const abortPinch = () => {
    markPinch();
    if (swipe && !swipe.leaving) drop();
  };
  for (const on of ['touchstart', 'touchmove']) {
    document.addEventListener(on, (e) => { if (e.touches.length > 1) abortPinch(); }, { passive: true });
  }
  for (const on of ['gesturestart', 'gesturechange']) {
    document.addEventListener(on, abortPinch, { passive: true });
  }
  stream.addEventListener('touchstart', (e) => {
    if (e.touches.length > 1) { abortPinch(); return; }
    if (swipe) { if (!swipe.leaving) drop(); return; }
    syncZoom();
    if (state.view !== 'room' || isZoomed() || Date.now() < pinchUntil) return;
    const t = e.touches[0], { clientX: x, clientY: y } = t;
    // The screen's own edges are the browser's way back.
    if (x < 20 || x > innerWidth - 20 || scrollsAcross(e.target)) return;
    swipe = { id: t.identifier, x, y, width: stream.clientWidth, scrollTop: stream.scrollTop, step: 0, across: false, trail: [] };
  }, { passive: true });
  stream.addEventListener('touchmove', (e) => {
    if (!swipe || swipe.leaving) return;
    if (e.touches.length > 1) { abortPinch(); return; }
    if (isZoomed() || Date.now() < pinchUntil || !e.touches.length || e.touches[0].identifier !== swipe.id) { drop(); return; }
    const dx = e.touches[0].clientX - swipe.x, dy = e.touches[0].clientY - swipe.y;
    if (!swipe.across) {
      if (Math.abs(dy) > 14 || Math.abs(stream.scrollTop - swipe.scrollTop) > 4) { swipe = null; return; }
      if (Math.abs(dx) < 24) return;
      if (Math.abs(dx) < Math.abs(dy) * 2.2) { swipe = null; return; }
      swipe.across = true;
    }
    if (e.cancelable) e.preventDefault();
    const step = dx < 0 ? 1 : -1;
    if (step !== swipe.step) showNext(step);
    swipe.trail = [...swipe.trail, [e.timeStamp, dx]].slice(-5);
    place(swipe.room ? dx : dx / 4);
  }, { passive: false });
  const end = (cancelled) => {
    if (!swipe || swipe.leaving) return;
    if (!swipe.across || !swipe.trail.length) { drop(); return; }
    const [[t0, x0], [t1, x1]] = [swipe.trail[0], swipe.trail.at(-1)];
    const toward = -swipe.step * x1, speed = -swipe.step * (x1 - x0) / Math.max(1, t1 - t0);
    const minFlick = Math.max(64, swipe.width * 0.22);
    const go = !cancelled && !isZoomed() && Date.now() >= pinchUntil && swipe.room
      && ((toward > swipe.width * 0.42 && speed > -0.1) || (toward > minFlick && speed > 0.45));
    swipe.leaving = true;
    place(go ? -swipe.step * swipe.width : 0, true);
    const { room } = swipe;
    setTimeout(() => {
      if (!go) return drop();
      openRoom(room, { type: false });
      // The room that slid in covers the chat until the chat shows it too, scrolled to its end.
      stream.style.transition = stream.style.transform = '';
      requestAnimationFrame(() => requestAnimationFrame(drop));
    }, 230);
  };
  stream.addEventListener('touchend', (e) => {
    if (e.touches && e.touches.length > 0) { abortPinch(); return; }
    end(false);
  });
  stream.addEventListener('touchcancel', () => end(true));
}

document.addEventListener('click', async (e) => {
  if (e.target.closest('#rooms-close')) {
    const m = $('rooms-menu');
    if (m && m.matches(':popover-open')) { try { m.hidePopover(); } catch {} }
    return;
  }
  const taskSort = e.target.closest('[data-task-sort]');
  if (taskSort) {
    const col = String(taskSort.dataset.taskSort || '');
    if (simqUi.taskSortCol === col) {
      simqUi.taskSortDir = simqUi.taskSortDir === 'asc' ? 'desc' : 'asc';
    } else {
      simqUi.taskSortCol = col;
      simqUi.taskSortDir = col === 'elapsed' ? 'desc' : 'asc';
    }
    renderWorkers();
    return;
  }
  const workerSort = e.target.closest('[data-worker-sort]');
  if (workerSort) {
    const col = String(workerSort.dataset.workerSort || '');
    if (simqUi.workerSortCol === col) {
      simqUi.workerSortDir = simqUi.workerSortDir === 'asc' ? 'desc' : 'asc';
    } else {
      simqUi.workerSortCol = col;
      simqUi.workerSortDir = col === 'elapsed' ? 'desc' : 'asc';
    }
    renderWorkers();
    return;
  }
  const simqToggle = e.target.closest('[data-simq-toggle]');
  if (simqToggle) {
    const id = String(simqToggle.dataset.simqToggle || '');
    if (simqUi.expanded.has(id)) {
      simqUi.expanded.delete(id);
      if (simqUi.dueEditId === id) {
        simqUi.dueEditId = '';
        simqUi.dueDraft = '';
      }
    } else {
      simqUi.expanded.add(id);
    }
    renderWorkers();
    return;
  }
  const orderToggle = e.target.closest('[data-order-toggle]');
  if (orderToggle) {
    const id = String(orderToggle.dataset.orderToggle || '');
    if (simqUi.expandedOrders.has(id)) simqUi.expandedOrders.delete(id);
    else simqUi.expandedOrders.add(id);
    renderWorkers();
    return;
  }
  const bumpBtn = e.target.closest('[data-simq-bump]');
  if (bumpBtn && LIVE && bumpBtn.dataset.nextPrio) {
    simqPost('priority', { id: Number(bumpBtn.dataset.simqBump), priority: bumpBtn.dataset.nextPrio, host: bumpBtn.dataset.host || '' });
    return;
  }
  const dueEditBtn = e.target.closest('[data-simq-due-edit]');
  if (dueEditBtn && LIVE) {
    simqUi.dueEditId = dueEditBtn.dataset.simqDueEdit;
    simqUi.dueDraft = dueEditBtn.dataset.dueCurrent || '';
    simqUi.error = '';
    renderWorkers();
    const inp = document.querySelector('#active-tasks .simq-due-input');
    if (inp) { inp.focus(); inp.select(); }
    return;
  }
  if (e.target.closest('[data-simq-due-cancel]')) {
    simqUi.dueEditId = '';
    simqUi.dueDraft = '';
    simqUi.error = '';
    renderWorkers();
    return;
  }
  const dueClearBtn = e.target.closest('[data-simq-due-clear]');
  if (dueClearBtn && LIVE) {
    simqPost('due', { id: Number(dueClearBtn.dataset.simqDueClear), clear: true, host: dueClearBtn.dataset.host || '' });
    return;
  }
  const simqRmBtn = e.target.closest('[data-simq-rm]');
  if (simqRmBtn && LIVE) {
    simqPost('rm', { id: Number(simqRmBtn.dataset.simqRm), host: simqRmBtn.dataset.host || '' });
    return;
  }
  if (e.target.closest('#ben-waiting-strip')) {
    state.benFilter = 'needs-reply';
    openRoom(FOR_YOU, { type: false });
    return;
  }
  if (e.target.closest('#worker-back')) {
    if (state.workerReturn === 'ci') openCi({ restoreScroll: true });
    else openActive();
    return;
  }
  if (e.target.closest('[data-view="active"]')) {
    openActive();
    return;
  }
  if (e.target.closest('[data-view="ci"]')) {
    openCi();
    return;
  }
  const ciToggle = e.target.closest('[data-ci-toggle]');
  if (ciToggle) {
    const slug = ciToggle.dataset.ciToggle;
    if (ciUi.expanded.has(slug)) ciUi.expanded.delete(slug);
    else ciUi.expanded.add(slug);
    renderCi();
    return;
  }
  if (e.target.closest('#ci-sweep-btn')) {
    ciPost('sweep', { stage: 'a', max_fixers: 2 });
    return;
  }
  const ciOpenOrd = e.target.closest('[data-ci-open-order]');
  if (ciOpenOrd) {
    const oid = String(ciOpenOrd.dataset.ciOpenOrder || '');
    if (oid) simqUi.expandedOrders.add(oid);
    openActive();
    return;
  }
  if (e.target.closest('#ci-tick-btn')) {
    ciPost('tick', {}, 'Incremental CI tick started');
    return;
  }
  if (e.target.closest('#ci-seed-btn') || e.target.closest('#ci-seed-empty-btn')) {
    ciPost('seed', {}, 'Seeded active projects');
    return;
  }
  const ciRunBtn = e.target.closest('[data-ci-run]');
  if (ciRunBtn) {
    const slug = ciRunBtn.dataset.ciRun;
    const stage = ciRunBtn.dataset.ciStage || 'a';
    ciPost('run', { slug, stage }, `Started stage ${stage} run for ${slug}`);
    return;
  }
  const ciAdvBtn = e.target.closest('[data-ci-advance]');
  if (ciAdvBtn) {
    const slug = ciAdvBtn.dataset.ciAdvance;
    const to = ciAdvBtn.dataset.ciTo;
    ciPost('promote', { slug, to }, `Promoted ${slug} to stage ${to}`);
    return;
  }
  const ciFixBtn = e.target.closest('[data-ci-fix]');
  if (ciFixBtn) {
    ciPost('fix', { run_uid: ciFixBtn.dataset.ciFix });
    return;
  }
  const ciDelBtn = e.target.closest('[data-ci-deliver]');
  if (ciDelBtn) {
    const slug = ciDelBtn.dataset.ciDeliver;
    ciPost('deliver', { slug }, `Started continuo.fm delivery for ${slug}`);
    return;
  }
  const ciApproveBtn = e.target.closest('[data-ci-approve-slug]');
  if (ciApproveBtn) {
    const slug = ciApproveBtn.dataset.ciApproveSlug;
    const mixKey = ciApproveBtn.dataset.ciApproveMix;
    const nextApproved = ciApproveBtn.dataset.ciApproved !== '1';
    ciPost('sentinels/approve', { slug, mix_key: mixKey, approved: nextApproved }, nextApproved ? `Approved ${mixKey}` : `Unapproved ${mixKey}`);
    return;
  }
  if (e.target.closest('#clear-person')) {
    state.person = '';
    render(false);
    return;
  }
  const omove = e.target.closest('[data-order-move]');
  if (omove && LIVE && !omove.disabled) {
    moveOrderByStep(Number(omove.dataset.orderMove), omove.dataset.dir || '');
    return;
  }
  const wbtn = e.target.closest('[data-worker]');
  if (wbtn) {
    openWorker(wbtn.dataset.worker, wbtn.dataset.host || '', { from: wbtn.closest('#ci-view') ? 'ci' : 'active' });
    return;
  }
  const swRoom = e.target.closest('[data-switch-room]');
  if (swRoom) {
    openRoom(swRoom.dataset.switchRoom);
    return;
  }
  const rbtn = e.target.closest('[data-room]');
  if (rbtn) {
    openRoom(rbtn.dataset.room);
    return;
  }
  const repBtn = e.target.closest('[data-reply-id]');
  if (repBtn && LIVE) {
    startReply(repBtn.dataset.replyId, repBtn.dataset.replyAuthor, { fromBottom: repBtn.classList.contains('msg-reply-bottom') });
    return;
  }
  const mention = e.target.closest('[data-mention]');
  if (mention) {
    e.preventDefault();
    const who = mention.dataset.mention;
    state.person = state.person.toLowerCase() === who.toLowerCase() ? '' : who;
    render(false);
    return;
  }
  const abtn = e.target.closest('[data-agent]');
  if (abtn) {
    const who = abtn.dataset.agent;
    if (LIVE) {
      const ta = $('msg-input');
      const pad = ta.value && !/\s$/.test(ta.value) ? ' ' : '';
      ta.value += `${pad}@${who} `;
      ta.dispatchEvent(new Event('input', { bubbles: true }));
      ta.focus({ preventScroll: true });
    } else {
      state.person = state.person.toLowerCase() === who.toLowerCase() ? '' : who;
      render(false);
    }
    return;
  }
  const copyBtn = e.target.closest('[data-copy-path]');
  if (copyBtn) {
    const p = copyBtn.dataset.copyPath;
    if (navigator.clipboard) navigator.clipboard.writeText(p).catch(() => {});
    const prev = copyBtn.textContent;
    copyBtn.textContent = 'Copied';
    setTimeout(() => { copyBtn.textContent = prev; }, 1200);
    return;
  }
  const openFinder = e.target.closest('[data-open-finder]');
  if (openFinder && LIVE) {
    const prev = openFinder.dataset.origLabel || openFinder.textContent;
    openFinder.dataset.origLabel = prev;
    try {
      const r = await fetch('/api/open-finder', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rel_path: openFinder.dataset.openFinder }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || !d.ok) {
        openFinder.textContent = 'Unavailable';
        openFinder.title = d.error || `Finder failed (${r.status})`;
        setTimeout(() => { openFinder.textContent = prev; }, 2500);
      } else {
        openFinder.textContent = 'Opened';
        openFinder.title = d.path || '';
        setTimeout(() => { openFinder.textContent = prev; }, 1200);
      }
    } catch (err) {
      openFinder.textContent = 'Unavailable';
      openFinder.title = String(err?.message || err || 'Finder failed');
      setTimeout(() => { openFinder.textContent = prev; }, 2500);
    }
    return;
  }
});

document.addEventListener('dragstart', (e) => {
  const row = e.target.closest('#active-tasks .simq-row[draggable="true"]');
  if (row) {
    simqDrag.id = String(row.dataset.simq || '');
    simqDrag.host = String(row.dataset.host || '');
    row.classList.add('is-dragging');
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', simqDrag.id);
    }
    return;
  }
  const orow = e.target.closest('#active-tasks .order-row[draggable="true"]');
  if (orow) {
    orderDrag.id = String(orow.dataset.order || '');
    orow.classList.add('is-dragging');
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', orderDrag.id);
    }
  }
});
document.addEventListener('dragover', (e) => {
  if (simqDrag.id) {
    const row = e.target.closest('#active-tasks .simq-row[data-state="waiting"]');
    if (!row || String(row.dataset.simq || '') === simqDrag.id) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
    const r = row.getBoundingClientRect();
    const pos = (e.clientY - r.top) < r.height / 2 ? 'before' : 'after';
    for (const el of document.querySelectorAll('#active-tasks .simq-row.simq-drop-before, #active-tasks .simq-row.simq-drop-after')) {
      if (el !== row) el.classList.remove('simq-drop-before', 'simq-drop-after');
    }
    row.classList.toggle('simq-drop-before', pos === 'before');
    row.classList.toggle('simq-drop-after', pos === 'after');
    return;
  }
  if (orderDrag.id) {
    const row = e.target.closest('#active-tasks .order-row[data-status="open"]');
    if (!row || String(row.dataset.order || '') === orderDrag.id) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
    const r = row.getBoundingClientRect();
    const pos = (e.clientY - r.top) < r.height / 2 ? 'before' : 'after';
    for (const el of document.querySelectorAll('#active-tasks .order-row.simq-drop-before, #active-tasks .order-row.simq-drop-after')) {
      if (el !== row) el.classList.remove('simq-drop-before', 'simq-drop-after');
    }
    row.classList.toggle('simq-drop-before', pos === 'before');
    row.classList.toggle('simq-drop-after', pos === 'after');
  }
});
document.addEventListener('drop', (e) => {
  if (simqDrag.id) {
    const row = e.target.closest('#active-tasks .simq-row[data-state="waiting"]');
    const dragId = simqDrag.id;
    simqDrag.id = '';
    simqDrag.host = '';
    const pos = row && row.classList.contains('simq-drop-after') ? 'after' : 'before';
    for (const el of document.querySelectorAll('#active-tasks .simq-row')) {
      el.classList.remove('is-dragging', 'simq-drop-before', 'simq-drop-after');
    }
    if (!row || String(row.dataset.simq || '') === dragId) return;
    e.preventDefault();
    reorderSimqByDrop(dragId, String(row.dataset.simq || ''), pos);
    return;
  }
  if (orderDrag.id) {
    const row = e.target.closest('#active-tasks .order-row[data-status="open"]');
    const dragId = orderDrag.id;
    orderDrag.id = '';
    const pos = row && row.classList.contains('simq-drop-after') ? 'after' : 'before';
    for (const el of document.querySelectorAll('#active-tasks .order-row')) {
      el.classList.remove('is-dragging', 'simq-drop-before', 'simq-drop-after');
    }
    if (!row || String(row.dataset.order || '') === dragId) return;
    e.preventDefault();
    reorderOrderByDrop(dragId, String(row.dataset.order || ''), pos);
  }
});
document.addEventListener('dragend', () => {
  simqDrag.id = '';
  simqDrag.host = '';
  orderDrag.id = '';
  for (const el of document.querySelectorAll('#active-tasks .simq-row, #active-tasks .order-row')) {
    el.classList.remove('is-dragging', 'simq-drop-before', 'simq-drop-after');
  }
});

$('active-view').addEventListener('change', (e) => {
  const sel = e.target.closest('select[data-simq-priority]');
  if (!sel || !LIVE) return;
  simqPost('priority', { id: Number(sel.dataset.simqPriority), priority: sel.value, host: sel.dataset.host || '' });
});
$('active-view').addEventListener('input', (e) => {
  if (e.target.matches('.simq-due-input')) simqUi.dueDraft = e.target.value;
});
$('active-view').addEventListener('submit', (e) => {
  const form = e.target.closest('form[data-simq-due-form]');
  if (!form || !LIVE) return;
  e.preventDefault();
  const val = (form.querySelector('.simq-due-input')?.value || '').trim();
  const id = Number(form.dataset.simqDueForm);
  const host = form.dataset.host || '';
  if (!val) simqPost('due', { id, clear: true, host });
  else simqPost('due', { id, due: val, host });
});
$('active-view').addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && e.target.matches('.simq-due-input')) {
    e.preventDefault();
    simqUi.dueEditId = '';
    simqUi.dueDraft = '';
    simqUi.error = '';
    renderWorkers();
  }
});

const searchBar = $('search').parentElement;
$('search').addEventListener('focus', () => searchBar.classList.add('open'));
// Not at once: a tap on @ben takes the focus first, and the button must still be there for it.
$('search').addEventListener('blur', () => setTimeout(() => {
  if (!state.query && document.activeElement !== $('search')) searchBar.classList.remove('open');
}, 250));
function endSearch() {
  searchBar.classList.remove('open');
  $('search').value = state.query = '';
  $('search').blur();
  render(true);
}
$('search-x').addEventListener('click', endSearch);
$('search').addEventListener('keydown', (e) => { if (e.key === 'Escape') endSearch(); });
$('search').addEventListener('input', (e) => {
  state.query = e.target.value;
  if (state.query && (state.view === 'active' || state.worker)) {
    state.worker = '';
    render(true);
    return;
  }
  renderChat(activePosts(), true);  // the newest find is the last one
});
$('search-scope').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (!b) return;
  state.everywhere = !!b.dataset.everywhere;
  renderChat(activePosts(), true);
});
$('ben-filter').addEventListener('click', (e) => {
  const b = e.target.closest('[data-ben-filter]');
  if (!b) return;
  const next = b.dataset.benFilter === 'needs-reply' ? 'needs-reply' : 'all';
  if (state.benFilter === next) return;
  state.benFilter = next;
  renderChat(activePosts(), true);
});
const pendingAttentionDone = new Map();
function applyAttentionState(incoming) {
  const list = Array.isArray(incoming) ? incoming : [];
  const now = Date.now();
  const liveUids = new Set(list.map((it) => it && it.uid).filter(Boolean));
  for (const [uid, until] of [...pendingAttentionDone.entries()]) {
    if (until <= now || !liveUids.has(uid)) pendingAttentionDone.delete(uid);
  }
  return list.filter((it) => it && !pendingAttentionDone.has(it.uid));
}
function flashAttentionStatus(msg) {
  const said = $('said');
  if (!said || !msg) return;
  said.textContent = msg;
  setTimeout(() => { if (said.textContent === msg) said.textContent = ''; }, 3500);
}
async function resolveAttentionItem(uid, { answer = '', choice = '' } = {}) {
  if (!LIVE || !uid) return;
  const prev = Array.isArray(DATA.attention) ? [...DATA.attention] : [];
  pendingAttentionDone.set(uid, Date.now() + 20000);
  DATA.attention = prev.filter((it) => it.uid !== uid);
  render(false);
  try {
    const r = await fetch(`/api/attention/${encodeURIComponent(uid)}/resolve`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ answer, choice }),
    });
    if (!r.ok) {
      const errBody = await r.json().catch(() => null);
      throw new Error(errBody?.error || `HTTP ${r.status}`);
    }
    const res = await r.json().catch(() => null);
    if (res?.reply_post) {
      state.forYouSent.add(res.reply_post.id);
      DATA.posts = mergePosts(DATA.posts || [], [res.reply_post]);
      render(false);
    }
    flashAttentionStatus(choice ? `Saved: ${choice}` : 'Reply saved');
    refresh(false);
  } catch (err) {
    pendingAttentionDone.delete(uid);
    DATA.attention = prev;
    render(false);
    flashAttentionStatus(`Could not save reply${err?.message ? `: ${err.message}` : ''}`);
  }
}

async function dismissAttentionItem(uid) {
  if (!LIVE || !uid) return;
  const prev = Array.isArray(DATA.attention) ? [...DATA.attention] : [];
  pendingAttentionDone.set(uid, Date.now() + 20000);
  DATA.attention = prev.filter((it) => it.uid !== uid);
  render(false);
  try {
    const r = await fetch(`/api/attention/${encodeURIComponent(uid)}/dismiss`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: 'dismissed' }),
    });
    if (!r.ok) {
      const errBody = await r.json().catch(() => null);
      throw new Error(errBody?.error || `HTTP ${r.status}`);
    }
    flashAttentionStatus('Dismissed');
    refresh(false);
  } catch (err) {
    pendingAttentionDone.delete(uid);
    DATA.attention = prev;
    render(false);
    flashAttentionStatus(`Could not dismiss item${err?.message ? `: ${err.message}` : ''}`);
  }
}

$('msgs').addEventListener('click', (e) => {
  if (e.target.closest('a[href="#waiting"]')) {
    e.preventDefault();
    endSearch();
    openRoom(FOR_YOU, { type: false });
    return;
  }
  const choiceBtn = e.target.closest('[data-att-choice]');
  if (choiceBtn) {
    e.preventDefault();
    resolveAttentionItem(choiceBtn.dataset.attUid, { choice: choiceBtn.dataset.attChoice });
    return;
  }
  const toggleBtn = e.target.closest('[data-att-reply-toggle]');
  if (toggleBtn) {
    e.preventDefault();
    const uid = toggleBtn.dataset.attReplyToggle;
    const form = $('msgs').querySelector(`.att-reply-form[data-att-reply-form="${CSS.escape(uid)}"]`);
    if (form) {
      form.hidden = !form.hidden;
      if (!form.hidden) form.querySelector('.att-reply-input')?.focus();
    }
    return;
  }
  const cancelBtn = e.target.closest('[data-att-reply-cancel]');
  if (cancelBtn) {
    e.preventDefault();
    const uid = cancelBtn.dataset.attReplyCancel;
    const form = $('msgs').querySelector(`.att-reply-form[data-att-reply-form="${CSS.escape(uid)}"]`);
    if (form) form.hidden = true;
    return;
  }
  const dismissBtn = e.target.closest('[data-att-dismiss]');
  if (dismissBtn) {
    e.preventDefault();
    dismissAttentionItem(dismissBtn.dataset.attDismiss);
    return;
  }
  const id = e.target.closest('[data-go]')?.dataset.go, room = e.target.closest('[data-room-link]')?.dataset.roomLink;
  if (!id && !room) return;
  e.preventDefault();
  if (room) return openRoom(room, { type: false });
  goTo(Number(id));
});
$('msgs').addEventListener('submit', (e) => {
  const form = e.target.closest('.att-reply-form');
  if (!form) return;
  e.preventDefault();
  const uid = form.dataset.attReplyForm;
  const input = form.querySelector('.att-reply-input');
  const answer = (input?.value || '').trim();
  if (!answer) {
    input?.focus();
    return;
  }
  resolveAttentionItem(uid, { answer });
});
function goTo(id) {
  const posts = activePosts(), post = posts.find((p) => p.id === id);
  if (!post) return;
  state.view = 'room';
  state.worker = '';
  state.room = post.channel;
  state.person = '';
  syncHash(post.channel);
  endSearch();
  shown = Math.max(shown, posts.filter((p) => p.channel === post.channel && p.id >= id).length + 10);
  renderChat(posts, false);
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const target = document.querySelector(`#msgs [data-id="${id}"]`);
    if (!target) return;
    target.scrollIntoView({ block: 'center' });
    target.classList.remove('jump-flash');
    void target.offsetWidth;
    target.classList.add('jump-flash');
  }));
}
$('stream').addEventListener('scroll', () => { if ($('stream').scrollTop < 800) showEarlier(); }, { passive: true });
