document.addEventListener('play', (e) => {
  const mix = e.target.closest('.mix');
  document.querySelectorAll('audio, video').forEach((el) => {
    // Two takes of one mix overlap for a moment while one hands over to the other.
    if (el !== e.target && !el.paused && !(mix && el.closest('.mix') === mix)) el.pause();
  });
  document.querySelectorAll('.mix').forEach((m) => { if (m !== mix) cancelMixRetry(m); });
}, true);

// Takes of one performance play as one: the open take is `data-on`, and `heard` is the one sounding now.
const mixTakes = (mix) => [...mix.querySelectorAll('audio')];
const heard = (mix) => mix._heard || mixTakes(mix)[mix.dataset.on];
const clock = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
const once = (el, event, most = 4000) => new Promise((done) => {
  const t = setTimeout(done, most);
  el.addEventListener(event, () => { clearTimeout(t); done(); }, { once: true });
});

function paintMix(mix) {
  const a = heard(mix);
  mix.classList.toggle('playing', !a.paused);
  if (!a.duration) return;
  mix.querySelector('.mix-seek').value = 1000 * a.currentTime / a.duration;
  mix.querySelector('.mix-time').textContent = `${clock(a.currentTime)} / ${clock(a.duration)}`;
}
for (const on of ['play', 'pause', 'ended', 'timeupdate', 'loadedmetadata']) {
  document.addEventListener(on, (e) => { const mix = e.target.closest?.('.mix'); if (mix) paintMix(mix); }, true);
}
document.addEventListener('error', (e) => {
  const mix = e.target.closest?.('.mix');
  if (mix && e.target === heard(mix) && mix._playWant) handleMixError(mix, e.target, mix._playWant);
}, true);

// `place` turns the length into seconds, for a take whose length is not known yet.
async function seekMix(a, place) {
  if (a.readyState < 1) {
    if (a.paused) { a.preload = 'metadata'; a.load(); }
    await once(a, 'loadedmetadata', 20000);
  }
  if (a.duration) a.currentTime = Math.min(place(a.duration), a.duration - 0.05);
}

function cancelMixRetry(mix) {
  mix._playWant = null;
  if (mix._retryTimer) { clearTimeout(mix._retryTimer); mix._retryTimer = null; }
}

function handleMixError(mix, a, want) {
  if (mix._playWant !== want || heard(mix) !== a || want.handled) return;
  want.handled = true;
  const timeEl = mix.querySelector('.mix-time');
  if (!want.retried) {
    if (timeEl && !a.duration) timeEl.textContent = 'Retrying…';
    mix._retryTimer = setTimeout(() => {
      mix._retryTimer = null;
      if (mix._playWant !== want || heard(mix) !== a) return;
      const next = mix._playWant = { retried: true, handled: false };
      a.muted = false;
      a.load();
      a.play().catch((err) => {
        if (err?.name !== 'AbortError' || a.error) handleMixError(mix, a, next);
      });
    }, 1500);
    return;
  }
  mix._playWant = null;
  mix.classList.remove('playing');
  if (timeEl) timeEl.textContent = 'Audio error — tap Play to retry';
}

function playMix(mix) {
  const a = heard(mix);
  cancelMixRetry(mix);
  const want = mix._playWant = { retried: false, handled: false };
  a.muted = false;
  if (a.error || a.networkState === HTMLMediaElement.NETWORK_NO_SOURCE) {
    const timeEl = mix.querySelector('.mix-time');
    if (timeEl && !a.duration) timeEl.textContent = 'Loading…';
    a.load();
  }
  a.play().catch((err) => {
    if (err?.name !== 'AbortError' || a.error) handleMixError(mix, a, want);
  });
}

function pauseMix(mix) {
  const at = heard(mix).currentTime;
  mix._turn = null;
  cancelMixRetry(mix);
  for (const a of mixTakes(mix)) a.pause();
  const open = mixTakes(mix)[mix.dataset.on];
  if (heard(mix) !== open) { mix._heard = open; seekMix(open, () => at); }
  const timeEl = mix.querySelector('.mix-time');
  if (timeEl && !heard(mix).duration) timeEl.textContent = '';
}

// The take in the ear goes on until the other runs beside it, silent and at the same moment. Then they trade.
async function openTake(mix, n) {
  if (Number(mix.dataset.on) === n) return;
  const from = heard(mix), to = mixTakes(mix)[n], turn = mix._turn = {};
  cancelMixRetry(mix);
  mix.dataset.on = n;
  mix.querySelectorAll('.mix-take').forEach((b, i) => b.classList.toggle('on', i === n));
  mix._heard = from;
  if (from === to) { for (const a of mixTakes(mix)) if (a !== to) a.pause(); return; }
  if (from.paused) {
    const at = from.currentTime;
    mix._heard = to;
    if (at || to.readyState) await seekMix(to, () => at);
    return paintMix(mix);
  }
  to.muted = true;
  if (to.error || to.networkState === HTMLMediaElement.NETWORK_NO_SOURCE) to.load();
  to.play().catch(() => {});  // now, inside the tap: later an iPhone refuses
  let lead = 0.05;
  for (let i = 0; i < 5; i++) {
    const sought = once(to, 'seeked', 20000);
    await seekMix(to, () => from.currentTime + lead);
    await sought;
    await new Promise((done) => setTimeout(done, 120));
    if (mix._turn !== turn || from.paused) break;
    const off = to.currentTime - from.currentTime;
    if (Math.abs(off) < 0.012) break;
    lead -= off;
  }
  if (mix._turn !== turn) { if (mixTakes(mix)[mix.dataset.on] !== to && heard(mix) !== to) to.pause(); return; }
  mix._turn = null;
  mix._heard = to;
  if (from.paused) { to.pause(); to.muted = false; return paintMix(mix); }
  to.muted = false;
  from.pause();
  paintMix(mix);
}

document.addEventListener('input', (e) => {
  const mix = e.target.matches('.mix-seek') && e.target.closest('.mix');
  if (mix) seekMix(heard(mix), (length) => length * e.target.value / 1000);
});

document.addEventListener('mousedown', (e) => {
  // Prevent pointer clicks on Play / A-B take buttons from triggering focus-induced scroll jumps.
  if (e.target.closest('.mix-play, .mix-take')) e.preventDefault();
});

document.addEventListener('click', (e) => {
  const mix = e.target.closest('.mix');
  if (!mix) return;
  const take = e.target.closest('.mix-take'), playBtn = e.target.closest('.mix-play'), at = e.target.closest('.mix-at'), answer = e.target.closest('[data-answer]');
  if (take || playBtn) {
    e.preventDefault();
    e.stopPropagation();
    const scroller = mix.closest('.ci-view, .stream');
    const savedTop = scroller ? scroller.scrollTop : null;
    const savedWinY = window.scrollY;
    if (take) openTake(mix, Number(take.dataset.take));
    else if (heard(mix).paused) playMix(mix);
    else pauseMix(mix);
    const keepScroll = () => {
      if (scroller && savedTop != null && Math.abs(scroller.scrollTop - savedTop) > 1) scroller.scrollTop = savedTop;
      if (Math.abs(window.scrollY - savedWinY) > 1) window.scrollTo(window.scrollX, savedWinY);
    };
    keepScroll();
    requestAnimationFrame(keepScroll);
  }
  else if (at) { e.preventDefault(); playMix(mix); seekMix(heard(mix), () => Math.max(0, at.dataset.at - 2)); }
  else if (answer) {
    const post = DATA.posts.find((p) => p.id === Number(answer.dataset.answerId)), ta = $('msg-input');
    startReply(post.id, post.author);
    ta.value = `${ta.value.trim() ? `${ta.value.trimEnd()}\n` : ''}${answer.dataset.answer}: `;
    ta.dispatchEvent(new Event('input', { bubbles: true }));
    ta.focus({ preventScroll: true });
  }
});
