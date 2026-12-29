// The latest arrival. Not the highest number: a post from another Mac can arrive after a higher one.
function lastArrived(posts) {
  return Math.max(0, ...(posts || []).filter((p) => !p._optimistic).map((p) => p.arrived));
}
let highestSeen = lastArrived(DATA.posts);

let dingCtx = null;
let lastDingAt = 0;
function ensureDingCtx() {
  if (!dingCtx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (AC) dingCtx = new AC();
  }
  if (dingCtx && dingCtx.state === 'suspended') dingCtx.resume().catch(() => {});
  return dingCtx;
}
function unlockDing() {
  try { ensureDingCtx(); } catch {}
}
document.addEventListener('pointerdown', unlockDing, { passive: true });
document.addEventListener('keydown', unlockDing, { passive: true });

function playDing() {
  const nowMs = Date.now();
  if (nowMs - lastDingAt < 400) return;
  lastDingAt = nowMs;
  try {
    const ctx = ensureDingCtx();
    if (!ctx) return;
    const t = ctx.currentTime + 0.005;
    for (const [freq, peak, dur] of [[880, 0.09, 0.28], [1318.5, 0.038, 0.2]]) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(freq, t);
      gain.gain.setValueAtTime(0.0001, t);
      gain.gain.linearRampToValueAtTime(peak, t + 0.008);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + dur);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(t);
      osc.stop(t + dur + 0.02);
    }
  } catch {}
}

function isMediaPlaying() {
  for (const el of document.querySelectorAll('audio, video')) {
    if (!el.paused) return true;
  }
  return false;
}

// The page this tab is running. A home-screen app has no reload button, so a newer one loads itself.
const PAGE = DATA.page;
// While a finger or its momentum moves the chat, nothing else may.
let touching = false, movedAt = 0;
const scrolling = () => touching || Date.now() - movedAt < 250;
let replyKeepVisible = null;
function clearReplyVisibility() {
  if (replyKeepVisible?.timer) clearTimeout(replyKeepVisible.timer);
  replyKeepVisible = null;
}
function armReplyVisibility(id, fromBottom = false) {
  clearReplyVisibility();
  replyKeepVisible = {
    id: Number(id),
    fromBottom: !!fromBottom,
    timer: setTimeout(clearReplyVisibility, 700),
  };
}
function ensureReplyVisible() {
  if (!replyKeepVisible || touching || !state.replyTo || state.replyTo.id !== replyKeepVisible.id) return false;
  const stream = $('stream');
  const li = document.querySelector(`#msgs > .msg[data-id="${replyKeepVisible.id}"]`);
  if (!stream || !li || !stream.clientHeight) return false;
  const sr = stream.getBoundingClientRect();
  const lr = li.getBoundingClientRect();
  const visTop = Math.max(lr.top, sr.top);
  const visBottom = Math.min(lr.bottom, sr.bottom);
  const visH = Math.max(0, visBottom - visTop);
  const needed = Math.min(80, Math.max(24, lr.height * 0.5));
  if (visH >= needed) return false;
  if (lr.height <= sr.height - 16) {
    if (lr.bottom > sr.bottom) stream.scrollTop += (lr.bottom - sr.bottom) + 12;
    else if (lr.top < sr.top) stream.scrollTop += (lr.top - sr.top) - 8;
  } else if (replyKeepVisible.fromBottom) {
    if (lr.bottom > sr.bottom || lr.bottom < sr.top + needed) stream.scrollTop += (lr.bottom - sr.bottom) + 12;
  } else {
    stream.scrollTop += (lr.top - sr.top) - 8;
  }
  notePlace();
  return true;
}
function startReply(id, author, { fromBottom = false } = {}) {
  notePlace();
  state.replyTo = { id: Number(id), author, auto: false };
  state.replyCleared = false;
  renderReplyBanner();
  armReplyVisibility(id, fromBottom);
  $('msg-input').focus({ preventScroll: true });
  ensureReplyVisible();
  requestAnimationFrame(() => ensureReplyVisible());
}

$('stream').addEventListener('touchstart', () => { touching = true; clearReplyVisibility(); cancelGoingToEnd(); }, { passive: true });
$('stream').addEventListener('wheel', () => { clearReplyVisibility(); cancelGoingToEnd(); }, { passive: true });
for (const end of ['touchend', 'touchcancel']) $('stream').addEventListener(end, () => { touching = false; movedAt = Date.now(); }, { passive: true });
$('stream').addEventListener('scroll', () => { movedAt = Date.now(); }, { passive: true });

// Whatever makes the list taller or shorter (the text box, the reply line, the keyboard), its end stays in view, and a line he scrolled back to stays put.
const place = { top: 0, height: 0, scrollHeight: 0 };
function notePlace() {
  const stream = $('stream');
  if (!stream || !stream.clientHeight) return;
  Object.assign(place, { top: stream.scrollTop, height: stream.clientHeight, scrollHeight: stream.scrollHeight });
}
function holdPlace() {
  const stream = $('stream');
  if (!stream.clientHeight) return;
  const w = stream.clientWidth;
  if (w > 0 && w !== lastStreamWidth) syncLongMessages();
  if (replyKeepVisible && !touching && ensureReplyVisible()) return;
  const replyEl = (state.replyTo && !state.replyTo.auto) ? document.querySelector(`#msgs > .msg[data-id="${state.replyTo.id}"]`) : null;
  const holdReply = !!(replyEl && replyEl !== $('msgs')?.lastElementChild);
  const refScrollHeight = place.scrollHeight || stream.scrollHeight;
  const atEnd = goingToEnd || (!holdReply && place.height > 0 && (refScrollHeight - place.top - place.height) < 30);
  if (place.height && !touching) stream.scrollTop = atEnd ? stream.scrollHeight : place.top;
  notePlace();
}
// A list that just grew is moved to its new end before holdPlace hears of it; that is not him scrolling.
$('stream').addEventListener('scroll', () => {
  const stream = $('stream');
  if (!stream.clientHeight) return;
  if (!place.height || stream.clientHeight === place.height) {
    notePlace();
    return;
  }
  const clampedAtEnd = stream.clientHeight > place.height
    && (stream.scrollHeight - stream.scrollTop - stream.clientHeight) < 2
    && stream.scrollTop <= place.top;
  if (!clampedAtEnd && Math.abs(stream.scrollTop - place.top) > 1) {
    notePlace();
  }
}, { passive: true });
for (const [ev, tag] of [['load', 'IMG'], ['loadedmetadata', 'VIDEO']]) {
  $('msgs').addEventListener(ev, (e) => {
    if (e.target?.tagName !== tag) return;
    const li = e.target.closest?.('.msg');
    if (li) syncLongMessages(li);
  }, true);
}
new ResizeObserver(holdPlace).observe($('stream'));
// Against the tallest this screen has been: on an iPhone innerHeight shrinks with the keyboard too.
let tallest = { width: 0, height: 0 };
function keyboardOpen() {
  const v = window.visualViewport;
  if (!v || v.scale > 1.02) return false;
  if (Math.abs(v.width - tallest.width) > 1) tallest = { width: v.width, height: 0 };
  tallest.height = Math.max(tallest.height, v.height);
  return tallest.height - v.height > 120;
}

const readingBack = () => $('stream').scrollHeight - $('stream').scrollTop - $('stream').clientHeight > 80;
const midAction = () => dictation.on || $('msg-input').value || keyboardOpen() || scrolling() || readingBack() || state.query || state.roomQuery || state.replyTo || !$('room-form').hidden
  || $('rooms-menu')?.matches(':popover-open') || $('settings')?.matches(':popover-open')
  || DATA.posts.some((p) => p._optimistic) || isMediaPlaying();

// A message still on its way stays on screen until the board has it.
function mergePosts(have, changed) {
  const byId = new Map(have.map((p) => [p.id, p]));
  const samePost = (a, b) => a.body === b.body && (a.channel === b.channel || (!a.parent_id && !b.parent_id));
  for (const p of changed) {
    if (p.status === 'archived') { byId.delete(p.id); continue; }
    if (p._optimistic) {
      const real = [...byId.values()].find((o) => !o._optimistic && (o.author || '').toLowerCase() === ME_LOWER && samePost(o, p));
      if (real) continue;
    } else if (!byId.has(p.id) && (p.author || '').toLowerCase() === ME_LOWER) {
      const sent = have.find((o) => o._optimistic && byId.has(o.id) && o.channel === p.channel && o.body === p.body)
        || have.find((o) => o._optimistic && byId.has(o.id) && !o.parent_id && !p.parent_id && o.body === p.body);
      if (sent) {
        if (state.forYouSent.has(sent.id)) {
          state.forYouSent.delete(sent.id);
          state.forYouSent.add(p.id);
        }
        byId.delete(sent.id);
      }
    }
    byId.set(p.id, p);
  }
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

async function refresh(sync = false) {
  if (!LIVE || simqUi.busy) return;
  const epoch = simqUi.epoch;
  const have = new URLSearchParams({ after: lastArrived(DATA.posts), since: DATA.generated_at || '' });
  if (sync) have.set('sync', '1');
  const r = await fetch(`/api/state?${have}`).catch(() => null);
  if (r && r.ok) {
    const next = await r.json();
    if (simqUi.busy || simqUi.epoch !== epoch) return;
    const nextPosts = next.posts || [];
    const hasIncoming = nextPosts.some((p) => !p._optimistic && p.arrived > highestSeen && asksBen(p));
    highestSeen = Math.max(highestSeen, lastArrived(nextPosts));
    const mergedAttention = Array.isArray(next.attention) ? applyAttentionState(next.attention) : DATA.attention;
    DATA = { ...next, posts: mergePosts(DATA.posts || [], nextPosts), attention: mergedAttention };
    lastVersion = DATA.version || lastVersion;
    if (DATA.page !== PAGE && !midAction()) {
      sessionStorage.setItem('room', state.room);
      location.reload();
      return;
    }
    render(false);
    if (hasIncoming && !isMediaPlaying()) playDing();
  }
}

async function checkVersion() {
  if (!LIVE) return;
  const now = Date.now();
  if (document.visibilityState !== 'visible' && now - lastVersionCheckAt < 9500) return;
  lastVersionCheckAt = now;
  const r = await fetch('/api/version', { headers: activeHeaders() }).catch(() => null);
  if (!r || !r.ok) return;
  const { v } = await r.json();
  if (v && v !== lastVersion) {
    lastVersion = v;
    await refresh(false);
  }
}
