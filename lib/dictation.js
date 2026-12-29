// Dictation: whisper on our own Mac hears everything said so far, again and again while Ben
// talks, so the words appear as he speaks; stopping runs the last pass.
const dictation = { on: false, state: 'idle', finish: async () => {} };
const _TRANSIENT_HTTP = new Set([502, 503, 520, 521, 522, 523, 530]);
function _isHtmlPayload(ct, raw) {
  if (/html/i.test(ct || '')) return true;
  return /^\s*(?:<!doctype\b|<html\b|<head\b|<body\b|<title\b|<meta\b)/i.test(raw || '');
}
function _friendlyHttpError(status) {
  if (status === 504 || status === 524) return 'Whisper timed out — try again.';
  if (_TRANSIENT_HTTP.has(status)) return 'Board server reconnecting — try again.';
  if (status === 413) return 'Recording too long — try a shorter clip.';
  if (status === 401 || status === 403) return 'Session expired — reload the board.';
  return 'Whisper could not transcribe that.';
}
async function _sleepAbortable(ms, signal) {
  if (!ms || ms <= 0) return;
  await new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(signal.reason || new DOMException('Aborted', 'AbortError')); return; }
    const timer = setTimeout(() => {
      signal?.removeEventListener?.('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal.reason || new DOMException('Aborted', 'AbortError'));
    };
    signal?.addEventListener?.('abort', onAbort, { once: true });
  });
}
async function hear(url, chunks, kind, externalSignal, retry = false) {
  const mime = kind || 'application/octet-stream';
  const maxAttempts = retry ? 2 : 1;
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    const timeout = AbortSignal.timeout(90000);
    const signal = externalSignal && typeof AbortSignal.any === 'function'
      ? AbortSignal.any([externalSignal, timeout])
      : (externalSignal || timeout);
    let r;
    try {
      r = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': mime },
        body: new Blob(chunks, { type: mime }),
        signal,
      });
    } catch (err) {
      if (externalSignal?.aborted) throw err;
      if (err?.name === 'TimeoutError' || timeout.aborted) {
        throw new Error('Whisper timed out — try again.');
      }
      if (attempt + 1 < maxAttempts) {
        await _sleepAbortable(500, externalSignal);
        continue;
      }
      throw new Error('Could not reach Whisper.');
    }
    if (!r.ok) {
      if (_TRANSIENT_HTTP.has(r.status) && attempt + 1 < maxAttempts && !externalSignal?.aborted) {
        try { await r.text(); } catch {}
        await _sleepAbortable(500, externalSignal);
        continue;
      }
      if (r.status === 504 || r.status === 524) throw new Error(_friendlyHttpError(r.status));
      let detail = '';
      let isHtml = false;
      try {
        const ct = r.headers?.get?.('Content-Type') || '';
        if (ct.includes('json')) {
          const parsed = await r.json();
          const errStr = typeof parsed?.error === 'string' ? parsed.error.trim() : '';
          if (errStr && !_isHtmlPayload('', errStr)) detail = errStr.slice(0, 160);
        } else {
          const raw = (await r.text()).trim();
          if (_isHtmlPayload(ct, raw)) isHtml = true;
          else detail = raw.slice(0, 160);
        }
      } catch {}
      if (isHtml || !detail) throw new Error(_friendlyHttpError(r.status));
      throw new Error(`Whisper error: ${detail}`);
    }
    const ct = r.headers?.get?.('Content-Type') || '';
    const text = (await r.text()).trim();
    if (_isHtmlPayload(ct, text)) {
      if (attempt + 1 < maxAttempts && !externalSignal?.aborted) {
        await _sleepAbortable(500, externalSignal);
        continue;
      }
      throw new Error('Board server reconnecting — try again.');
    }
    const status = r.headers?.get?.('X-Dictation-Status') || '';
    return { text, status };
  }
  throw new Error('Whisper could not transcribe that.');
}
async function dictate(button, field, { url, say, onState, recLabel } = {}) {
  if (dictation.on) return dictation.finish();
  const notify = (s) => { dictation.state = s; onState?.(s); };
  let cancelBeforeStart = false;
  dictation.on = true;
  dictation.finish = async () => { cancelBeforeStart = true; };
  button.classList.add('starting');
  button.setAttribute('aria-pressed', 'true');
  notify('starting');
  const prevAudioSession = navigator.audioSession?.type;
  const setAudioSession = (type) => {
    if (navigator.audioSession && type) {
      try { navigator.audioSession.type = type; } catch {}
    }
  };
  let stream, rec;
  try {
    // On Safari/WebKit, request play-and-record so prior media playback cannot leave the mic muted.
    setAudioSession('play-and-record');
    // The filters browsers use for calls swallow short words: "ask not what" came out as "not what".
    // Keep autoGainControl on so quiet mobile mics stay audible; fall back to default constraints if muted.
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: true },
      });
    } catch (err) {
      if (err?.name === 'OverconstrainedError' || err?.name === 'NotSupportedError') {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      } else {
        throw err;
      }
    }
    const track = stream.getAudioTracks?.()[0];
    if (track && track.readyState !== 'live') {
      stream.getTracks().forEach((t) => t.stop());
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } else if (track && track.muted) {
      // Safari/iOS tracks can report muted briefly while AVAudioSession finishes routing; wait for unmute before re-acquiring.
      const unmuted = await new Promise((resolve) => {
        if (!track.muted) { resolve(true); return; }
        let done = false;
        const finish = (ok) => {
          if (done) return;
          done = true;
          clearTimeout(timer);
          track.removeEventListener?.('unmute', onUnmute);
          resolve(ok);
        };
        const onUnmute = () => finish(true);
        const timer = setTimeout(() => finish(!track.muted), 180);
        track.addEventListener?.('unmute', onUnmute, { once: true });
      });
      if (!unmuted && track.muted && !cancelBeforeStart) {
        stream.getTracks().forEach((t) => t.stop());
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      }
    }
    if (cancelBeforeStart) {
      stream.getTracks().forEach((t) => t.stop());
      if (prevAudioSession) setAudioSession(prevAudioSession);
      button.classList.remove('starting');
      button.removeAttribute('aria-pressed');
      dictation.on = false;
      dictation.finish = async () => {};
      notify('idle');
      return;
    }
    rec = new MediaRecorder(stream);
  } catch {
    stream?.getTracks().forEach((t) => t.stop());
    if (prevAudioSession) setAudioSession(prevAudioSession);
    button.classList.remove('starting');
    button.removeAttribute('aria-pressed');
    dictation.on = false;
    notify('idle');
    say?.('The browser did not allow the microphone.');
    return;
  }
  const idleLabel = button.getAttribute('aria-label') || 'Dictate';
  let spanStart = field.selectionStart ?? field.value.length;
  let spanEnd = field.selectionEnd ?? spanStart;
  let lastVal = field.value;
  let internal = false;
  let heardAny = false;
  // Track edits outside the dictated span so the field never needs readOnly (which breaks iOS Safari keyboard focus).
  const onUserEdit = () => {
    if (internal) return;
    const cur = field.value, prev = lastVal;
    if (cur === prev) return;
    let p = 0;
    const minLen = Math.min(prev.length, cur.length);
    while (p < minLen && prev[p] === cur[p]) p++;
    let s = 0;
    while (s < minLen - p && prev[prev.length - 1 - s] === cur[cur.length - 1 - s]) s++;
    const editStart = p, oldEnd = prev.length - s, newEnd = cur.length - s, delta = newEnd - oldEnd;
    if (oldEnd <= spanStart) {
      spanStart += delta;
      spanEnd += delta;
    } else if (editStart < spanEnd) {
      if (editStart < spanStart) spanStart = editStart;
      spanEnd = Math.max(spanStart, oldEnd > spanEnd ? newEnd : spanEnd + delta);
    }
    spanStart = Math.max(0, Math.min(spanStart, cur.length));
    spanEnd = Math.max(spanStart, Math.min(spanEnd, cur.length));
    lastVal = cur;
  };
  field.addEventListener('input', onUserEdit);
  const show = (words) => {
    if (!words) return;
    heardAny = true;
    const cur = field.value;
    const start = Math.max(0, Math.min(spanStart, cur.length));
    const end = Math.max(start, Math.min(spanEnd, cur.length));
    const before = cur.slice(0, start), after = cur.slice(end);
    const lead = before && !/\s$/.test(before) ? ' ' : '';
    const trail = after && !/^\s/.test(after) ? ' ' : '';
    const inserted = lead + words + trail;
    const focused = document.activeElement === field;
    const selStart = focused ? field.selectionStart : null;
    const selEnd = focused ? field.selectionEnd : null;
    const shift = inserted.length - (end - start);
    internal = true;
    try {
      field.value = before + inserted + after;
      spanStart = start;
      spanEnd = start + inserted.length;
      lastVal = field.value;
      if (focused && selStart !== null && selEnd !== null) {
        const mapSel = (pos) => (pos <= start ? pos : pos >= end ? pos + shift : spanEnd);
        field.setSelectionRange(mapSel(selStart), mapSel(selEnd));
      }
      field.dispatchEvent(new Event('input', { bubbles: true }));
    } finally {
      internal = false;
    }
    const scrollBottom = () => { field.scrollTop = field.scrollHeight; };
    if (!focused || field.selectionEnd >= spanStart) {
      scrollBottom();
      requestAnimationFrame(() => {
        if (document.activeElement !== field || field.selectionEnd >= spanStart) scrollBottom();
      });
    }
  };
  const chunks = [];
  let kind = rec.mimeType || '';
  const currentMime = () => kind || rec.mimeType || chunks.find((c) => c?.type)?.type || 'application/octet-stream';
  let liveBusy = false, liveAbort = null, heard = 0, settled = false;
  const runLive = () => {
    if (liveBusy || settled || rec.state !== 'recording' || chunks.length < 2 || chunks.length === heard) return;
    liveBusy = true;
    heard = chunks.length;
    const ac = new AbortController();
    liveAbort = ac;
    const snap = chunks.slice();
    const mime = currentMime();
    hear(url, snap, mime, ac.signal)
      .then(({ text }) => { if (!settled && text) show(text); })
      .catch(() => {})
      .finally(() => {
        if (liveAbort === ac) liveAbort = null;
        liveBusy = false;
        runLive();
      });
  };
  rec.ondataavailable = (e) => {
    if (e.data && e.data.size > 0) {
      if (!kind && e.data.type) kind = e.data.type;
      chunks.push(e.data);
    }
    if (!kind && rec.mimeType) kind = rec.mimeType;
    runLive();
  };
  let resolveDone;
  const done = new Promise((finished) => { resolveDone = finished; });
  const finalize = async (stopErr) => {
    if (settled) return;
    settled = true;
    if (liveAbort) {
      liveAbort.abort();
      liveAbort = null;
    }
    stream.getTracks().forEach((t) => t.stop());
    if (prevAudioSession) setAudioSession(prevAudioSession);
    button.classList.remove('starting', 'rec');
    button.classList.add('finishing');
    button.disabled = true;
    button.setAttribute('aria-label', 'Transcribing…');
    notify('finishing');
    say?.('');
    try {
      if (stopErr) throw stopErr;
      const res = chunks.length ? await hear(url, chunks, currentMime(), null, true) : { text: '', status: 'too-short' };
      show(res.text);
      if (res.text || heardAny) {
        say?.('');
      } else if (res.status === 'silent-mic') {
        say?.('Microphone sent silence — check mic/Bluetooth or tap again.');
      } else {
        say?.('Whisper heard nothing.');
      }
    } catch (err) {
      say?.(err?.message || 'Whisper could not transcribe that.');
    } finally {
      field.removeEventListener('input', onUserEdit);
      button.classList.remove('starting', 'rec', 'finishing');
      button.disabled = false;
      button.setAttribute('aria-label', idleLabel);
      button.removeAttribute('aria-pressed');
      dictation.on = false;
      dictation.finish = async () => {};
      notify('idle');
      // On a phone, focus would bring up the keyboard he is dictating to avoid.
      if (matchMedia('(pointer: fine)').matches && document.activeElement !== field) field.focus({ preventScroll: true });
      resolveDone();
    }
  };
  rec.onstop = () => finalize(null);
  rec.onerror = (ev) => {
    const err = ev?.error || new Error('Recording error.');
    if (rec.state !== 'inactive') {
      try { rec.stop(); return; } catch {}
    }
    finalize(err);
  };
  dictation.finish = () => {
    if (rec.state !== 'inactive') {
      try { rec.stop(); } catch (err) { finalize(err); }
    } else if (!settled) {
      finalize(null);
    }
    return done;
  };
  try {
    rec.start(500);
    if (!kind && rec.mimeType) kind = rec.mimeType;
  } catch {
    stream.getTracks().forEach((t) => t.stop());
    if (prevAudioSession) setAudioSession(prevAudioSession);
    field.removeEventListener('input', onUserEdit);
    button.classList.remove('starting');
    button.removeAttribute('aria-pressed');
    dictation.on = false;
    dictation.finish = async () => {};
    notify('idle');
    say?.('Could not start recording.');
    return;
  }
  button.classList.remove('starting', 'finishing');
  button.classList.add('rec');
  button.setAttribute('aria-label', recLabel || 'Stop dictation');
  button.setAttribute('aria-pressed', 'true');
  notify('recording');
  say?.('');
}
