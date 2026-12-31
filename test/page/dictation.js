const puppeteer = require('puppeteer');
let failed = 0;
const check = (what, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`); if (!ok) failed = 1; };
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
(async () => {
  const browser = await puppeteer.launch({ headless: 'shell', args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
    await page.goto(process.argv[2]);
    const topCheck = await page.evaluate(() => {
      const bar = document.querySelector('.topbar');
      const tabs = [...document.querySelectorAll('.topbar .nav-tab')]
        .filter((b) => !b.hidden && getComputedStyle(b).display !== 'none')
        .map((b) => {
          const r = b.getBoundingClientRect();
          return { id: b.id, left: Math.round(r.left), h: Math.round(r.height), right: Math.round(r.right) };
        })
        .sort((a, b) => a.left - b.left);
      return { overflow: bar.scrollWidth > innerWidth, tabs };
    });
    check('top bar stays single-row on phone with @ben and Rooms at left, Active and CI beside them, 44px non-overlapping targets, and zero horizontal overflow (#331)',
      !topCheck.overflow
      && JSON.stringify(topCheck.tabs.map((t) => t.id)) === JSON.stringify(['ben-tab', 'rooms-trigger', 'active-tab', 'ci-tab'])
      && topCheck.tabs.every((t) => t.h >= 44 && t.right <= 390)
      && topCheck.tabs.every((t, i) => i === 0 || t.left >= topCheck.tabs[i - 1].right), topCheck);

    const initMobileFocus = await page.evaluate(() => document.activeElement?.id || '');
    check('mobile load does not autofocus the reply box (#5452)', initMobileFocus !== 'msg-input', { initMobileFocus });
    await page.evaluate(() => openRoom('team'));
    const roomMobileFocus = await page.evaluate(() => document.activeElement?.id || '');
    check('switching rooms on mobile does not autofocus the reply box (#5452)', roomMobileFocus !== 'msg-input', { roomMobileFocus });
    await page.click('#msgs .msg-reply-btn');
    const replyClickMobile = await page.evaluate(() => ({
      bannerHidden: document.querySelector('#reply-bar').hidden,
      focused: document.activeElement?.id || '',
    }));
    check('tapping reply icon on mobile sets reply target AND focuses the reply box (#5572)',
      !replyClickMobile.bannerHidden && replyClickMobile.focused === 'msg-input', replyClickMobile);
    await page.evaluate(() => { state.replyTo = null; state.replyCleared = false; renderReplyBanner(); document.querySelector('#msg-input').blur(); });
    const look = () => page.evaluate(() => {
      const ta = document.querySelector('#msg-input');
      const mic = document.querySelector('#mic');
      const stop = document.querySelector('#mic-stop');
      const send = document.querySelector('#compose-bar [type=submit]');
      const micBtnStyle = getComputedStyle(mic.querySelector('.btn'));
      const micSendIcon = mic.querySelector('svg.ic-send');
      const micMicIcon = mic.querySelector('svg.ic-mic');
      const micR = mic.getBoundingClientRect();
      const stopR = stop ? stop.getBoundingClientRect() : null;
      return {
        text: ta.value,
        readOnly: ta.readOnly,
        on: dictation.on,
        state: dictation.state,
        said: document.querySelector('#said').innerText,
        rec: mic.classList.contains('rec'),
        finishing: mic.classList.contains('finishing'),
        micLabel: mic.getAttribute('aria-label'),
        micVisible: !mic.hidden && mic.offsetWidth > 0,
        micShowsSend: micSendIcon ? getComputedStyle(micSendIcon).display !== 'none' : false,
        micShowsMic: micMicIcon ? getComputedStyle(micMicIcon).display !== 'none' : false,
        micBlinkAnim: micBtnStyle.animationName || '',
        stopVisible: !!stop && !stop.hidden && stop.offsetWidth > 0,
        stopSize: stop ? [stop.offsetWidth, stop.offsetHeight] : [0, 0],
        stopAboveGap: stop && !stop.hidden ? Math.round(micR.top - stopR.bottom) : null,
        stopAlignedX: stop && !stop.hidden ? Math.abs((stopR.left + stopR.right) / 2 - (micR.left + micR.right) / 2) <= 1 : null,
        sendVisible: !send.hidden && send.offsetWidth > 0,
        typing: document.activeElement.id === 'msg-input',
        size: [mic.offsetWidth, mic.offsetHeight],
        sendSize: [send.offsetWidth, send.offsetHeight],
        wide: document.querySelector('#compose-bar').scrollWidth > innerWidth,
        scrollTop: ta.scrollTop,
        clientHeight: ta.clientHeight,
        scrollHeight: ta.scrollHeight,
      };
    });

    const appFeel = await page.evaluate(() => ({
      statusMeta: document.querySelector('meta[name="apple-mobile-web-app-status-bar-style"]')?.content || '',
      themeColors: document.querySelectorAll('meta[name="theme-color"]').length,
      taRadius: parseFloat(getComputedStyle(document.querySelector('#msg-input')).borderTopLeftRadius) || 0,
      micRadius: parseFloat(getComputedStyle(document.querySelector('#mic .btn')).borderTopLeftRadius) || 0,
      sendRadius: parseFloat(getComputedStyle(document.querySelector('#compose-bar [type=submit] .btn')).borderTopLeftRadius) || 0,
      topbarSelect: getComputedStyle(document.querySelector('.topbar')).userSelect || getComputedStyle(document.querySelector('.topbar')).webkitUserSelect || '',
    }));
    check('mobile board carries native iOS app feel (translucent status bar, theme-color, capsule input, circular icons, non-selectable topbar, #5458)',
      appFeel.statusMeta === 'black-translucent' && appFeel.themeColors >= 2
      && appFeel.taRadius >= 16 && appFeel.micRadius >= 18 && appFeel.sendRadius >= 18
      && appFeel.topbarSelect === 'none', appFeel);

    // (a) WhatsApp flow when empty vs typing vs cleared
    const init = await look();
    check('when empty, only Mic is visible, Stop-only and Send are hidden', init.micVisible && !init.stopVisible && !init.sendVisible && !init.readOnly && !init.said, init);
    const micBar = await page.evaluate(() => ['#msg-input', '#mic .btn'].map((q) => { const r = document.querySelector(q).getBoundingClientRect(); return [r.top, r.bottom]; }));
    check('the field and the microphone are one height, in line', Math.abs(micBar[0][0] - micBar[1][0]) < 0.6 && Math.abs(micBar[0][1] - micBar[1][1]) < 0.6, micBar);
    await page.type('#msg-input', 'Hello');
    const typed = await look();
    const sendIcon = await page.evaluate(() => {
      const btn = document.querySelector('#compose-bar [type=submit]');
      return {
        aria: btn.getAttribute('aria-label') || '',
        text: btn.textContent.trim(),
        hasSvg: !!btn.querySelector('svg.ic-send'),
      };
    });
    check('typing switches cleanly to Send icon only (Mic hidden, #5449)',
      !typed.micVisible && typed.sendVisible && Math.min(...typed.sendSize) >= 44
      && sendIcon.hasSvg && sendIcon.text === '' && sendIcon.aria === 'Send', { typed, sendIcon });
    const sendBar = await page.evaluate(() => ['#msg-input', '#compose-bar [type=submit] .btn'].map((q) => { const r = document.querySelector(q).getBoundingClientRect(); return [r.top, r.bottom]; }));
    check('the field and Send are one height, in line', Math.abs(sendBar[0][0] - sendBar[1][0]) < 0.6 && Math.abs(sendBar[0][1] - sendBar[1][1]) < 0.6, sendBar);
    await page.evaluate(() => { const ta = document.querySelector('#msg-input'); ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true })); ta.blur(); });
    const cleared = await look();
    check('clearing text returns cleanly to Mic only', cleared.micVisible && !cleared.sendVisible, cleared);

    // (b) Recording: primary button becomes blinking Send icon; Stop-only button appears directly above it (#5556)
    await page.click('#mic'); await wait(3600);
    const during = await look();
    check('during dictation, primary button becomes blinking Send icon, Stop-only button appears directly above it (>=44px, >=16px gap), and input stays editable (#5556)',
      during.rec && /Send/.test(during.micLabel || '') && during.micShowsSend && !during.micShowsMic
      && during.micBlinkAnim === 'mic-send-blink'
      && during.stopVisible && Math.min(...during.stopSize) >= 44 && during.stopAboveGap >= 16 && during.stopAlignedX
      && /^la/.test(during.text) && !during.said && during.micVisible && !during.sendVisible && !during.readOnly, during);
    check('the button is big enough and nothing sticks out', Math.min(...during.size) >= 44 && !during.wide, during);

    // Bidirectional geometry check: Stop-only button also clears #reply-bar (#cancel-reply) by >=16px while recording
    await page.click('#msgs .msg-reply-btn');
    const replyGapRec = await page.evaluate(() => {
      const cancel = document.querySelector('#cancel-reply')?.getBoundingClientRect();
      const stop = document.querySelector('#mic-stop')?.getBoundingClientRect();
      return { gap: cancel && stop ? Math.round(stop.top - cancel.bottom) : null };
    });
    check('Stop-only button clears #reply-bar Cancel button by >=16px while recording',
      replyGapRec.gap !== null && replyGapRec.gap >= 16, replyGapRec);
    await page.evaluate(() => { state.replyTo = null; state.replyCleared = false; renderReplyBanner(); document.querySelector('#msg-input').blur(); });

    // Stop-only button (#mic-stop) -> stops into composer WITHOUT sending, hides Stop-only, flips to Send, no keyboard on phone
    let stopSentPost = false;
    const onStopReq = (req) => { if (req.url().endsWith('/api/posts') && req.method() === 'POST') stopSentPost = true; };
    page.on('request', onStopReq);
    await page.click('#mic-stop');
    await page.waitForFunction(() => !document.querySelector('#mic').disabled && !dictation.on);
    await wait(150);
    page.off('request', onStopReq);
    const after = await look();
    check('tapping Stop-only button finishes with every word WITHOUT auto-sending, hides Stop-only, flips to Send, and pops no keyboard on phone (#5556)',
      !stopSentPost && !after.rec && !after.finishing && !after.stopVisible && !after.said
      && after.text.length >= during.text.length && !after.micVisible && after.sendVisible && !after.typing && !after.readOnly, { stopSentPost, after });

    // (d) Tapping #msg-input right after stopping dictation focuses immediately and accepts typed edits (#5248)
    await page.click('#msg-input');
    await page.keyboard.type(' extra words');
    const edited = await look();
    check('tapping #msg-input after dictation focuses it and accepts typed edits without losing dictated words',
      edited.typing && !edited.readOnly && edited.text.endsWith(' extra words') && edited.text.startsWith(after.text), edited);

    // Send clears box and returns cleanly to Mic only
    const [sent1] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#compose-bar [type=submit]')]);
    const post1 = await sent1.json();
    const afterSend1 = await look();
    check('sending posts combined dictated + typed words and returns cleanly to Mic only',
      post1.body === edited.text.trim() && !afterSend1.text && afterSend1.micVisible && !afterSend1.stopVisible && !afterSend1.sendVisible, { post1, afterSend1 });

    // (b2) One-tap Send while recording: tapping primary blinking Send (#mic) stops, finishes transcription, and sends directly (#5556)
    await page.evaluate(() => document.querySelector('#msg-input').blur());
    await page.click('#mic'); await wait(2600);
    const midOneTap = await look();
    const [sentOneTap] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#mic')]);
    const postOneTap = await sentOneTap.json();
    await page.waitForFunction(() => !dictation.on);
    const afterOneTap = await look();
    check('tapping primary blinking Send while recording stops, finishes transcription, posts in one tap, hides Stop-only, returns to Mic, and pops no keyboard on phone (#5556)',
      midOneTap.rec && midOneTap.micShowsSend && midOneTap.stopVisible
      && /^la/.test(postOneTap.body) && postOneTap.body.length >= midOneTap.text.length
      && !afterOneTap.text && afterOneTap.micVisible && !afterOneTap.stopVisible && !afterOneTap.sendVisible && !afterOneTap.typing,
      { midOneTap, postOneTap, afterOneTap });

    // (c) Multi-line dictated text grows #msg-input and auto-scrolls to the bottom throughout dictation (#5252)
    // Also test tapping & typing into #msg-input DURING the async final Whisper pass (#5248) without clobbering either side
    await page.evaluate(() => {
      const origFetch = window.fetch;
      const line = Array.from({ length: 18 }, (_, i) => `Line ${i + 1} of spoken dictation text here.`).join('\n');
      window.__restoreFetch = () => { window.fetch = origFetch; };
      window.__delayFinal = false;
      window.fetch = async (url, opts) => {
        if (String(url).includes('/api/transcribe')) {
          if (window.__delayFinal) {
            window.__delayFinal = false;
            await new Promise((r) => { window.__releaseFinal = r; });
            return new Response(line + '\nFinal spoken line.', { status: 200 });
          }
          return new Response(line, { status: 200 });
        }
        return origFetch(url, opts);
      };
    });
    await page.evaluate(() => document.querySelector('#msg-input').blur());
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#msg-input').value.includes('Line 18'));
    await wait(60); // let requestAnimationFrame auto-scroll settle
    const tall = await look();
    check('multi-line dictation overflows textarea and auto-scrolls to the bottom',
      tall.scrollHeight > tall.clientHeight && tall.scrollTop + tall.clientHeight >= tall.scrollHeight - 2 && !tall.said, tall);

    // Tap Stop-only, immediately verify finishing state has empty #said, Stop-only hidden & readOnly===false, then tap & type BEFORE final Whisper resolves
    await page.evaluate(() => { window.__delayFinal = true; });
    await page.click('#mic-stop');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('finishing'));
    const midFinish = await look();
    check('while finishing, #said stays empty, Stop-only and Send stay hidden, and #msg-input is never readOnly',
      midFinish.finishing && !midFinish.said && midFinish.micVisible && !midFinish.stopVisible && !midFinish.sendVisible && !midFinish.readOnly, midFinish);
    await page.click('#msg-input');
    await page.evaluate(() => { const ta = document.querySelector('#msg-input'); ta.setSelectionRange(ta.value.length, ta.value.length); });
    await page.keyboard.type(' + typed mid-finish');
    await page.evaluate(() => window.__releaseFinal && window.__releaseFinal());
    await page.waitForFunction(() => !dictation.on);
    const merged = await look();
    check('typing during final transcription keeps both final Whisper words and typed text, then flips to Send',
      merged.text.includes('Final spoken line.') && merged.text.endsWith(' + typed mid-finish') && !merged.micVisible && merged.sendVisible && !merged.readOnly, merged);

    // Empty transcription via blinking Send does NOT post empty message and returns cleanly to Mic only
    await page.evaluate(() => {
      window.__delayFinal = false;
      const orig = window.fetch;
      window.fetch = async (url, opts) => String(url).includes('/api/transcribe') ? new Response('', { status: 200 }) : orig(url, opts);
      const ta = document.querySelector('#msg-input');
      ta.value = '';
      ta.dispatchEvent(new Event('input', { bubbles: true }));
      ta.blur();
    });
    let emptySentPost = false;
    const onEmptyReq = (req) => { if (req.url().endsWith('/api/posts') && req.method() === 'POST') emptySentPost = true; };
    page.on('request', onEmptyReq);
    await page.click('#mic'); await wait(400);
    await page.click('#mic');
    await page.waitForFunction(() => !dictation.on);
    await wait(120);
    page.off('request', onEmptyReq);
    const emptyEnd = await look();
    check('empty dictation via blinking Send posts nothing and finishes cleanly back to Mic only',
      !emptySentPost && !emptyEnd.text && emptyEnd.micVisible && !emptyEnd.stopVisible && !emptyEnd.sendVisible && !emptyEnd.rec && !emptyEnd.finishing, { emptySentPost, emptyEnd });

    // (e) iOS Safari empty rec.mimeType + 0-byte chunk + silent-mic + 504 timeout + aborting stale live pass on Stop
    await page.evaluate(() => {
      window.__restoreFetch();
      const origFetch = window.fetch;
      const OrigMR = window.MediaRecorder;
      window.__restoreAll = () => { window.fetch = origFetch; window.MediaRecorder = OrigMR; };
      window.__seenPosts = [];
      window.__abortedLive = false;
      window.__mode = 'ios-abort';
      // Fake MediaRecorder mimicking iOS Safari: mimeType === "" before start(), emits a 0-byte blob then audio/mp4 blobs
      window.MediaRecorder = class FakeIOSRecorder {
        constructor(stream) {
          this.stream = stream;
          this.mimeType = '';
          this.state = 'inactive';
        }
        start() {
          this.state = 'recording';
          setTimeout(() => {
            if (this.state !== 'recording') return;
            this.ondataavailable?.({ data: new Blob([], { type: '' }) });
            this.ondataavailable?.({ data: new Blob(['chunk1'], { type: 'audio/mp4' }) });
            this.ondataavailable?.({ data: new Blob(['chunk2'], { type: 'audio/mp4' }) });
          }, 30);
        }
        stop() {
          if (this.state === 'inactive') return;
          this.state = 'inactive';
          this.ondataavailable?.({ data: new Blob(['chunk3'], { type: 'audio/mp4' }) });
          this.onstop?.();
        }
      };
      window.fetch = async (url, opts = {}) => {
        if (!String(url).includes('/api/transcribe')) return origFetch(url, opts);
        const bodyText = opts.body ? await opts.body.text() : '';
        window.__seenPosts.push({ ct: opts.headers?.['Content-Type'] || '', len: bodyText.length, body: bodyText });
        if (window.__mode === 'ios-abort') {
          if (window.__seenPosts.length === 1) {
            // Live pass stalls indefinitely until aborted by Stop
            return await new Promise((_, reject) => {
              opts.signal?.addEventListener('abort', () => { window.__abortedLive = true; reject(new DOMException('Aborted', 'AbortError')); });
            });
          }
          return new Response('recovered ios words', { status: 200, headers: { 'X-Dictation-Status': 'ok' } });
        }
        if (window.__mode === 'silent-mic') {
          return new Response('', { status: 200, headers: { 'X-Dictation-Status': 'silent-mic' } });
        }
        if (window.__mode === 'timeout-504') {
          return new Response(JSON.stringify({ error: 'homebase has not answered' }), { status: 504, headers: { 'Content-Type': 'application/json' } });
        }
        if (window.__mode === 'error-500') {
          return new Response(JSON.stringify({ error: 'ffmpeg decode failed' }), { status: 500, headers: { 'Content-Type': 'application/json' } });
        }
        if (window.__mode === 'error-500-plain') {
          return new Response('Silent mic', { status: 500, headers: { 'Content-Type': 'text/plain' } });
        }
        if (window.__mode === 'html-502') {
          return new Response('<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body><h1>502 Bad Gateway</h1></body></html>', { status: 502, headers: { 'Content-Type': 'text/html; charset=utf-8' } });
        }
        if (window.__mode === 'html-502-then-ok') {
          window.__retryCount = (window.__retryCount || 0) + 1;
          if (window.__retryCount === 1) {
            return new Response('<!DOCTYPE html><html><title>502 Bad Gateway</title></html>', { status: 502, headers: { 'Content-Type': 'text/html' } });
          }
          return new Response('recovered after reconnect', { status: 200, headers: { 'Content-Type': 'text/plain; charset=utf-8', 'X-Dictation-Status': 'ok' } });
        }
        if (window.__mode === 'html-403') {
          return new Response("<!doctype html><meta name=viewport content='width=device-width'><title>Board</title><p>Open the board once</p>", { status: 403, headers: { 'Content-Type': 'text/html; charset=utf-8' } });
        }
        if (window.__mode === 'html-413') {
          return new Response('<html><body>413 Request Entity Too Large</body></html>', { status: 413, headers: { 'Content-Type': 'text/html' } });
        }
        if (window.__mode === 'html-200') {
          return new Response('<!DOCTYPE html><html><head><title>Sign in</title></head><body>Portal</body></html>', { status: 200, headers: { 'Content-Type': 'text/html' } });
        }
        return new Response('', { status: 200 });
      };
      const ta = document.querySelector('#msg-input');
      ta.value = '';
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await page.click('#mic');
    await page.waitForFunction(() => window.__seenPosts.length === 1);
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const iosRes = await page.evaluate(() => ({
      text: document.querySelector('#msg-input').value,
      said: document.querySelector('#said').innerText,
      abortedLive: window.__abortedLive,
      posts: window.__seenPosts,
    }));
    check('iOS empty rec.mimeType falls back to e.data.type (audio/mp4), skips 0-byte chunks, and Stop aborts stale live pass immediately',
      iosRes.abortedLive && iosRes.text === 'recovered ios words' && !iosRes.said
      && iosRes.posts.length === 2
      && iosRes.posts.every((p) => p.ct === 'audio/mp4')
      && iosRes.posts[1].body === 'chunk1chunk2chunk3', iosRes);

    // silent-mic surfaces clear mic guidance instead of "Whisper heard nothing."
    await page.evaluate(() => {
      window.__mode = 'silent-mic';
      const ta = document.querySelector('#msg-input');
      ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const silLook = await look();
    check('X-Dictation-Status: silent-mic shows clear microphone silence guidance',
      /Microphone sent silence/.test(silLook.said) && !/Whisper heard nothing/.test(silLook.said), silLook);

    // 504 timeout shows timeout error instead of masking as "Whisper heard nothing."
    await page.evaluate(() => { window.__mode = 'timeout-504'; });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const t504Look = await look();
    check('HTTP 504 timeout surfaces timeout message instead of "Whisper heard nothing."',
      /timed out/i.test(t504Look.said) && !/Whisper heard nothing/.test(t504Look.said), t504Look);

    // 500 JSON error surfaces server detail
    await page.evaluate(() => { window.__mode = 'error-500'; });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const e500Look = await look();
    check('HTTP 500 JSON error surfaces server error detail',
      /ffmpeg decode failed/.test(e500Look.said), e500Look);

    // 500 plain-text (non-HTML) error still surfaces clean text (bidirectional control)
    await page.evaluate(() => { window.__mode = 'error-500-plain'; });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const e500PlainLook = await look();
    check('HTTP 500 plain-text error still surfaces clean non-HTML message',
      /Silent mic/.test(e500PlainLook.said) && !/doctype|<html/i.test(e500PlainLook.said), e500PlainLook);

    // 502 HTML error (Cloudflare/proxy) retries once and never shows raw <!DOCTYPE html> (#7186)
    await page.evaluate(() => { window.__mode = 'html-502'; window.__seenPosts = []; });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const h502Look = await look();
    const h502Posts = await page.evaluate(() => window.__seenPosts.length);
    check('HTTP 502 raw HTML retries once and shows plain-English reconnect message (never <!DOCTYPE html>)',
      /reconnecting/i.test(h502Look.said) && !/doctype|<html|<title/i.test(h502Look.said) && h502Posts >= 2,
      { h502Look, h502Posts });

    // Transient 502 HTML on attempt 1 -> 200 on automatic retry recovers Ben's spoken audio seamlessly (#7186)
    await page.evaluate(() => {
      window.__mode = 'html-502-then-ok';
      window.__retryCount = 0;
      const ta = document.querySelector('#msg-input');
      ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const retryOkLook = await look();
    check('transient 502 HTML recovers automatically on 1-time retry without losing recorded audio',
      retryOkLook.text === 'recovered after reconnect' && !retryOkLook.said, retryOkLook);

    // 403 HTML (front.py refuse / proxy) shows plain-English reload message without <!doctype html>
    await page.evaluate(() => {
      window.__mode = 'html-403';
      const ta = document.querySelector('#msg-input');
      ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const h403Look = await look();
    check('HTTP 403 raw HTML shows session-expired guidance without raw HTML',
      /session expired|reload/i.test(h403Look.said) && !/doctype|<meta|<title/i.test(h403Look.said), h403Look);

    // 413 HTML shows recording-too-long guidance without raw HTML
    await page.evaluate(() => { window.__mode = 'html-413'; });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const h413Look = await look();
    check('HTTP 413 raw HTML shows recording-too-long guidance without raw HTML',
      /too long|shorter clip/i.test(h413Look.said) && !/<html|<body/i.test(h413Look.said), h413Look);

    // 200 HTML (captive portal/proxy glitch) never dumps HTML into textarea
    await page.evaluate(() => {
      window.__mode = 'html-200';
      const ta = document.querySelector('#msg-input');
      ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await page.click('#mic');
    await page.waitForFunction(() => document.querySelector('#mic').classList.contains('rec'));
    await page.click('#mic-stop');
    await page.waitForFunction(() => !dictation.on);
    const h200Look = await look();
    check('HTTP 200 HTML response never inserts HTML into #msg-input and shows clean reconnect error',
      h200Look.text === '' && /reconnecting/i.test(h200Look.said) && !/doctype|<html/i.test(h200Look.said), h200Look);

    await page.evaluate(() => { window.__restoreAll(); });

    // (e2) Instantaneous tap activation: .starting + red visual feedback applies synchronously (0ms) before getUserMedia resolves,
    // and a Safari-style transiently muted track that unmutes in 40ms does NOT trigger a slow second getUserMedia() call (#6548)
    const instantRes = await page.evaluate(async () => {
      const origGum = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
      const OrigMR = window.MediaRecorder;
      let gumCalls = 0;
      let releaseGum = null;
      const fakeTrack = {
        readyState: 'live',
        muted: true,
        _listeners: [],
        addEventListener(ev, fn) { if (ev === 'unmute') this._listeners.push(fn); },
        removeEventListener(ev, fn) { this._listeners = this._listeners.filter((f) => f !== fn); },
        stop() { this.readyState = 'ended'; },
      };
      const fakeStream = { getAudioTracks: () => [fakeTrack], getTracks: () => [fakeTrack] };
      navigator.mediaDevices.getUserMedia = () => {
        gumCalls += 1;
        return new Promise((resolve) => { releaseGum = () => resolve(fakeStream); });
      };
      window.MediaRecorder = class InstantFakeMR {
        constructor(s) { this.stream = s; this.mimeType = 'audio/mp4'; this.state = 'inactive'; }
        start(ms) { this.state = 'recording'; this.timeslice = ms; window.__lastTimeslice = ms; }
        stop() { this.state = 'inactive'; this.onstop?.(); }
      };
      try {
        const mic = document.querySelector('#mic');
        const touchAction = getComputedStyle(mic).touchAction;
        mic.click();
        // Synchronous check right after click (0ms, while getUserMedia is still pending!)
        const syncStarting = mic.classList.contains('starting');
        const syncPressed = mic.getAttribute('aria-pressed');
        const syncBg = getComputedStyle(mic.querySelector('.btn')).backgroundColor;
        const syncState = dictation.state;
        // Release getUserMedia, then fire unmute 40ms later -> must NOT call getUserMedia a 2nd time!
        releaseGum();
        setTimeout(() => {
          fakeTrack.muted = false;
          for (const fn of [...fakeTrack._listeners]) fn();
        }, 40);
        const deadline = Date.now() + 1500;
        while (!mic.classList.contains('rec') && Date.now() < deadline) {
          await new Promise((r) => setTimeout(r, 15));
        }
        const recActive = mic.classList.contains('rec') && !mic.classList.contains('starting');
        const timeslice = window.__lastTimeslice;
        await dictation.finish();
        return { touchAction, syncStarting, syncPressed, syncBg, syncState, recActive, gumCalls, timeslice };
      } finally {
        navigator.mediaDevices.getUserMedia = origGum;
        window.MediaRecorder = OrigMR;
      }
    });
    check('mic button activates synchronously (0ms red .starting feedback, touch-action: manipulation) and avoids double getUserMedia on transient Safari mute (#6548)',
      instantRes.touchAction === 'manipulation'
      && instantRes.syncStarting && instantRes.syncPressed === 'true' && instantRes.syncState === 'starting'
      && /rgb\(209,\s*36,\s*47\)/.test(instantRes.syncBg)
      && instantRes.recActive && instantRes.gumCalls === 1 && instantRes.timeslice === 500,
      instantRes);

    // Coarse pointer / mobile Return inserts a newline instead of prematurely sending (#5262/#5264)
    await page.evaluate(() => {
      const ta = document.querySelector('#msg-input');
      ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true }));
    });
    let mobileSentOnEnter = false;
    const onReq = (req) => { if (req.url().endsWith('/api/posts') && req.method() === 'POST') mobileSentOnEnter = true; };
    page.on('request', onReq);
    await page.click('#msg-input');
    await page.keyboard.type('- first item');
    await page.keyboard.press('Enter');
    await page.keyboard.type('- second item');
    await wait(250);
    page.off('request', onReq);
    const mobileNewline = await look();
    check('on mobile (coarse pointer), Enter inserts a newline instead of sending',
      !mobileSentOnEnter && mobileNewline.text === '- first item\n- second item' && mobileNewline.sendVisible && !mobileNewline.micVisible,
      { mobileSentOnEnter, mobileNewline });

    // Desktop (fine pointer) Enter-to-send while still recording waits for dictation.finish() and posts
    const desk = await browser.newPage();
    desk.on('pageerror', (e) => check('no script error on desktop', false, e.message));
    await desk.setViewport({ width: 1280, height: 800, hasTouch: false, isMobile: false });
    await desk.goto(process.argv[2]);
    const initDeskFocus = await desk.evaluate(() => document.activeElement?.id || '');
    check('desktop load keeps reply box autofocused (bidirectional #5452)', initDeskFocus === 'msg-input', { initDeskFocus });
    await desk.evaluate(() => openRoom('team', { type: false }));
    await desk.click('#mic'); await wait(2500);
    await desk.focus('#msg-input');
    const [sent2] = await Promise.all([desk.waitForResponse((r) => r.url().endsWith('/api/posts')), desk.keyboard.press('Enter')]);
    const post2 = await sent2.json();
    const afterEnter = await desk.evaluate(() => ({
      text: document.querySelector('#msg-input').value,
      on: dictation.on,
      micVisible: !document.querySelector('#mic').hidden && document.querySelector('#mic').offsetWidth > 0,
      sendVisible: !document.querySelector('#compose-bar [type=submit]').hidden && document.querySelector('#compose-bar [type=submit]').offsetWidth > 0,
    }));
    check('on desktop (fine pointer), Enter while still recording waits for the last words, posts, and returns to Mic only',
      post2.body.split('la').length >= 3 && !afterEnter.text && afterEnter.micVisible && !afterEnter.sendVisible && !afterEnter.on, { post2, afterEnter });
    await desk.close();
  } finally { await browser.close(); }
  process.exit(failed);
})();
