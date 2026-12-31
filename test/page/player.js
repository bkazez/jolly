const puppeteer = require('puppeteer');
let failed = 0;
const check = (what, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`); if (!ok) failed = 1; };
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
(async () => {
  // BROWSER=firefox runs the one Ben has, in a profile of its own.
  const browser = await puppeteer.launch(process.env.BROWSER === 'firefox'
    ? { browser: 'firefox', headless: true, executablePath: '/Applications/Firefox.app/Contents/MacOS/firefox', extraPrefsFirefox: { 'media.autoplay.default': 0, 'media.volume_scale': '0.0' } }
    : { headless: 'shell', args: ['--autoplay-policy=no-user-gesture-required', '--mute-audio', '--disable-features=WebUSB,WebHID,UsbDeviceDetection'] });
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport({ width: 390, height: 844, ...(process.env.BROWSER === 'firefox' ? {} : { hasTouch: true, isMobile: true }) });
    await page.goto(process.argv[2]);
    const seen = await page.evaluate(() => ({
      mixes: [...document.querySelectorAll('.mix')].map((m) => ({
        ask: m.querySelector('.mix-ask span')?.textContent || '', takes: [...m.querySelectorAll('.mix-take')].map((b) => b.textContent),
        small: [...m.querySelectorAll('button:not(.mix-at), input')].filter((b) => {
          b.scrollIntoView({ block: 'center' });
          const r = b.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
          return Array.from({ length: 81 }, (_, i) => y - 40 + i).filter((at) => b.contains(document.elementFromPoint(x, at))).length < 44;
        }).map((b) => b.className + b.textContent), tall: m.offsetHeight })),
      body: document.querySelector('.msg-body').textContent, wide: [...document.querySelectorAll('.stream *')].filter((e) => { const r = e.getBoundingClientRect(); return r.width && r.right > innerWidth + 1; }).map((e) => e.className || e.tagName),
    }));
    check('the question stands beside its two files, and files of one performance play as one', JSON.stringify(seen.mixes.map((m) => [m.ask, m.takes])) === JSON.stringify([
      ['Song one: which one, and is 0:30 clean?', ['01 your earlier one', '02 more room']], ['Song two in the longer hall with the doors open: which of these should be the one that goes out to everybody?', ['03 small hall', '04 big hall']], ['', ['05 Something else']]]), seen.mixes);
    check('the rest of the message stays, the question is not said twice',
      /two pairs/.test(seen.body) && /tick at 1:34/.test(seen.body) && /9 lives/.test(seen.body) && !/which one/.test(seen.body), seen.body);
    console.log('     players are', seen.mixes.map((m) => m.tall).join(', '), 'px tall');
    check('everything to tap is big enough and fits the screen', !seen.wide.length && seen.mixes.every((m) => !m.small.length), seen);

    const now = () => page.evaluate(() => [...document.querySelectorAll('.mix')].map((m) => [...m.querySelectorAll('audio')].map((a) => ({ on: !a.paused && !a.muted, running: !a.paused, at: a.currentTime }))));
    const tap = (sel) => page.evaluate((s) => document.querySelector(s).click(), sel);
    await tap('.mix-at'); await wait(1500);
    let [one] = await now();
    check('a time in the question plays from just before it', one[0].on && one[0].at > 28 && one[0].at < 31, one);

    // Every 5 ms: how many takes sound, and how far apart the two stood, read together, just before they traded.
    await page.evaluate(() => {
      const [a, b] = document.querySelectorAll('.mix audio'), log = window.trade = { silent: 0, apart: [], last: a };
      setInterval(() => {
        const on = [a, b].filter((x) => !x.paused && !x.muted);
        if (!on.length) log.silent += 1;
        if (!a.paused && !b.paused && !a.seeking && !b.seeking) log.both = Math.round(1000 * ((log.last === a ? b : a).currentTime - log.last.currentTime));
        if (on.length === 1 && on[0] !== log.last) log.apart.push(log.both);
        if (on.length === 1) log.last = on[0];
      }, 5);
    });
    for (const n of [2, 1, 2]) { await tap(`[data-take="${n - 1}"]`); await wait(1800); }
    const trade = await page.evaluate(() => ({ silent: window.trade.silent, apart: window.trade.apart }));
    console.log('     takes apart when they trade, ms:', trade.apart.join(', '), '| moments of silence:', trade.silent);
    check('a switch while playing goes on at the same moment, with no gap', trade.apart.length === 3 && trade.apart.every((x) => Math.abs(x) <= 30) && !trade.silent, trade);
    for (const n of [1, 2, 1, 2, 1]) { await tap(`[data-take="${n - 1}"]`); await wait(60); }
    await wait(2000); [one] = await now();
    check('tapping back and forth quickly leaves one take playing, the last one chosen', one[0].on && !one[1].running, one);

    await tap('.mix-play'); [one] = await now();
    await tap('[data-take="1"]'); await wait(600);
    const paused = (await now())[0];
    check('switching while paused keeps the place and stays quiet', !paused[0].running && !paused[1].running && Math.abs(paused[1].at - one[0].at) < 0.05, [one, paused]);
    await tap('.mix-play'); await tap('.mix:nth-child(2) .mix-play'); await wait(900);
    const both = await now();
    check('starting another player stops the first', !both[0].some((a) => a.running) && both[1][0].on, both);

    // Transient fetch error recovery: (1) single 503 auto-retries and plays, (2) hard 404 shows status and recovers when Play is tapped again.
    if (process.env.BROWSER !== 'firefox') {
      await page.setRequestInterception(true);
      let failTake2 = 1;
      let failMix3 = true;
      const onReq = (req) => {
        const u = req.url();
        if (failTake2 > 0 && /04%20Song%20two/i.test(u)) {
          failTake2 -= 1;
          return req.respond({ status: 503, headers: { 'Cache-Control': 'no-store' }, contentType: 'text/plain', body: 'syncing' });
        }
        if (failMix3 && /05%20Something%20else/i.test(u)) {
          return req.respond({ status: 404, headers: { 'Cache-Control': 'no-store' }, contentType: 'text/plain', body: 'not yet' });
        }
        req.continue();
      };
      page.on('request', onReq);

      // Pause mix 2 at 0:00, switch to unplayed take 1 (04 big hall), tap Play -> hits 503 once -> auto-retries ~1.5s later and plays!
      await page.evaluate(() => { const a = document.querySelector('.mix:nth-child(2) audio'); a.pause(); a.currentTime = 0; });
      await tap('.mix:nth-child(2) [data-take="1"]');
      await wait(150);
      await tap('.mix:nth-child(2) .mix-play');
      await wait(2400);
      const afterAuto = (await now())[1];
      check('a single transient 503 auto-retries and plays without another tap', afterAuto[1].on && afterAuto[1].at > 0.05, afterAuto);

      // Mix 3 (05 Something else): fails with 404 (both initial and retry), shows error status, then recovers cleanly when Play is tapped after file arrives.
      await tap('.mix:nth-child(3) .mix-play');
      await wait(2300);
      const stuck = await page.evaluate(() => {
        const m = document.querySelector('.mix:nth-child(3)'), a = m.querySelector('audio');
        return { paused: a.paused, hasError: !!a.error || a.networkState === 3, label: m.querySelector('.mix-time').textContent };
      });
      check('persistent 404 shows status in .mix-time instead of silent dead controls', stuck.paused && stuck.hasError && stuck.label.length > 0, stuck);
      failMix3 = false;
      await tap('.mix:nth-child(3) .mix-play');
      await wait(1200);
      const recovered = (await now())[2];
      check('tapping Play after a transient 404 reloads and plays cleanly', recovered[0].on && recovered[0].at > 0.05, recovered);
      page.off('request', onReq);
      await page.setRequestInterception(false);
    }

    await tap('[data-answer]');
    check('Answer starts a reply that says which files it is about', await page.evaluate(() => document.querySelector('#msg-input').value === '01/02: ' && !!state.replyTo));

    // Second post (#cues): bolded bullet cue, fractional timestamp 0:04.5, underscore/kebab plain-English labels,
    // no hijacking of numbered prose list ("1. How it works"), and clean title on uncued pair.
    await page.goto(process.argv[2] + '#cues');
    await wait(300);
    const cues = await page.evaluate(() => ({
      mixes: [...document.querySelectorAll('.mix')].map((m) => ({
        ask: m.querySelector('.mix-ask span')?.textContent || '',
        askAt: [...m.querySelectorAll('.mix-at')].map((b) => [b.textContent, b.dataset.at]),
        title: m.querySelector('.mix-title')?.textContent || '',
        takes: [...m.querySelectorAll('.mix-take')].map((b) => b.textContent),
      })),
      body: document.querySelector('.msg-body')?.textContent || '',
    }));
    check('bolded bullet cues, fractional timestamps, clean labels, uncued pair title, and prose lists stay separate',
      JSON.stringify(cues.mixes) === JSON.stringify([
        { ask: 'Cathedral hall cut (at 0:04.5): listen for whether the room rings cleanly.', askAt: [['0:04.5', '4.5']], title: '', takes: ['01 before', '02 after'] },
        { ask: '', askAt: [], title: 'organ chord', takes: ['03 before', '04 after'] },
      ]) && /How it works/.test(cues.body) && !/Cathedral hall cut/.test(cues.body), cues);

    // Video room (#vidroom): .web.mp4 preview with playsinline + <source type="video/mp4">, no duplicate raw .mov <video>,
    // master download link, Finder hidden on mobile (replaced by Download) and visible+working on local desktop (#6030).
    await page.goto(process.argv[2] + '#vidroom');
    await wait(400);
    const vidMobile = await page.evaluate(() => {
      const vids = [...document.querySelectorAll('video.att-video')];
      const srcEl = vids[0]?.querySelector('source');
      const actions = document.querySelector('.att-actions');
      const dl = actions?.querySelector('a[download]');
      const finder = actions?.querySelector('[data-open-finder]');
      const footDl = document.querySelector('.att-video-foot a[download]');
      return {
        videoCount: vids.length,
        playsinline: !!vids[0]?.hasAttribute('playsinline'),
        preload: vids[0]?.getAttribute('preload') || '',
        sourceSrc: srcEl?.getAttribute('src') || '',
        sourceType: srcEl?.getAttribute('type') || '',
        hasFinder: !!finder,
        hasDownload: !!dl && dl.textContent.trim() === 'Download',
        hasMasterLink: !!footDl && /Fauré — Test\.mov/.test(footDl.textContent || ''),
      };
    });
    check('mobile video share renders single playsinline .web.mp4 <source type=video/mp4>, master download link, and hides Finder in favor of Download (#6030)',
      vidMobile.videoCount === 1 && vidMobile.playsinline && vidMobile.preload === 'metadata'
      && /\.web\.mp4$/i.test(decodeURIComponent(vidMobile.sourceSrc)) && vidMobile.sourceType === 'video/mp4'
      && !vidMobile.hasFinder && vidMobile.hasDownload && vidMobile.hasMasterLink,
      vidMobile);

    // Deterministic real playback verification in headless browser: .web.mp4 decodes frames and advances currentTime on play() (#6432).
    const playVideoCheck = async () => page.evaluate(async () => {
      const v = document.querySelector('video.att-video');
      if (!v) return { ok: false, reason: 'missing video' };
      v.muted = true;
      const waitEvent = (ev, ms) => new Promise((res) => {
        const t = setTimeout(() => res(false), ms);
        v.addEventListener(ev, () => { clearTimeout(t); res(true); }, { once: true });
      });
      if (v.readyState < 2) {
        v.load();
        await Promise.race([waitEvent('canplay', 6000), waitEvent('error', 6000)]);
      }
      let playErr = null;
      try { await v.play(); } catch (e) { playErr = String(e); }
      const t0 = v.currentTime;
      const deadline = Date.now() + 3000;
      while (v.currentTime <= t0 + 0.15 && Date.now() < deadline && !v.error) {
        await new Promise((r) => setTimeout(r, 50));
      }
      const t1 = v.currentTime;
      v.pause();
      return {
        readyState: v.readyState,
        videoWidth: v.videoWidth,
        videoHeight: v.videoHeight,
        duration: v.duration,
        error: v.error ? { code: v.error.code, msg: v.error.message } : null,
        playErr,
        t0,
        t1,
      };
    });
    const vidPlay = await playVideoCheck();
    check('shared .mov (.web.mp4 preview) actually decodes and advances playback in headless browser (#6432)',
      vidPlay.error === null && vidPlay.playErr === null && vidPlay.readyState >= 2
      && vidPlay.videoWidth > 0 && vidPlay.videoHeight > 0 && vidPlay.duration > 0
      && vidPlay.t1 > vidPlay.t0 + 0.1,
      vidPlay);

    // Historical #5027-style .mov (NO sibling .web.mp4): served via ?web=1 on-demand, plays cleanly & exposes Download master link (#6432)
    await page.goto(process.argv[2] + '#vidold');
    await wait(400);
    const legDom = await page.evaluate(() => {
      const v = document.querySelector('video.att-video');
      const srcEl = v?.querySelector('source');
      const footDl = document.querySelector('.att-video-foot a[download]');
      return {
        sourceSrc: srcEl?.getAttribute('src') || '',
        sourceType: srcEl?.getAttribute('type') || '',
        hasMasterLink: !!footDl && /Fauré — Legacy\.mov/.test(footDl.textContent || ''),
      };
    });
    const legPlay = await playVideoCheck();
    check('historical .mov without .web.mp4 plays cleanly via ?web=1 on-demand and keeps Download master link (#6432)',
      /\?web=1$/.test(legDom.sourceSrc) && legDom.sourceType === 'video/mp4' && legDom.hasMasterLink
      && legPlay.error === null && legPlay.playErr === null && legPlay.readyState >= 2
      && legPlay.videoWidth > 0 && legPlay.videoHeight > 0 && legPlay.duration > 0
      && legPlay.t1 > legPlay.t0 + 0.1,
      { legDom, legPlay });

    // Blind A/B room (#blindab): segmented A | B control, hidden labels before vote, no auto-advance on ended,
    // one-tap vote posts revealed pick to thread and persists reveal across reload.
    await page.setViewport({ width: 390, height: 844, ...(process.env.BROWSER === 'firefox' ? {} : { hasTouch: true, isMobile: true }) });
    await page.goto(process.argv[2] + '#blindab');
    await wait(400);
    const blindBefore = await page.evaluate(() => {
      const m = document.querySelector('.mix.is-blind');
      if (!m) return null;
      const seg = m.querySelector('.mix-takes.is-ab[role="tablist"]');
      const tabs = [...m.querySelectorAll('.mix-take[role="tab"]')];
      const votes = [...m.querySelectorAll('.mix-vote')];
      const audios = [...m.querySelectorAll('audio')];
      const small = [...m.querySelectorAll('button, input')].filter((b) => {
        b.scrollIntoView({ block: 'center' });
        const r = b.getBoundingClientRect();
        return r.width < 43.5 || r.height < 43.5;
      }).map((b) => `${b.className}:${b.textContent.trim()}(${Math.round(b.getBoundingClientRect().width)}x${Math.round(b.getBoundingClientRect().height)})`);
      const wide = [...document.querySelectorAll('.stream *')].filter((e) => {
        const r = e.getBoundingClientRect();
        return r.width && r.right > innerWidth + 1;
      }).map((e) => e.className || e.tagName);
      return {
        hasSeg: !!seg,
        tabLabels: tabs.map((b) => b.textContent.trim()),
        tabSelected: tabs.map((b) => b.getAttribute('aria-selected')),
        prompt: m.querySelector('.mix-blind-prompt')?.textContent.trim() || '',
        voteLabels: votes.map((b) => b.textContent.trim()),
        domHtml: m.outerHTML,
        cardText: document.querySelector('.msg')?.innerText || '',
        audioSrcs: audios.map((a) => a.getAttribute('src') || ''),
        small,
        wide,
      };
    });
    check('blind A/B renders segmented A | B control, neutral prompt, 44px+ vote buttons, and leaks zero real identities before vote',
      blindBefore
      && blindBefore.hasSeg
      && JSON.stringify(blindBefore.tabLabels) === JSON.stringify(['A', 'B'])
      && JSON.stringify(blindBefore.tabSelected) === JSON.stringify(['true', 'false'])
      && blindBefore.prompt === 'Which sounds better?'
      && JSON.stringify(blindBefore.voteLabels) === JSON.stringify(['Prefer A', 'Prefer B', 'Same'])
      && !/secret|warm|bright/i.test(blindBefore.domHtml)
      && !/secret|warm|bright/i.test(blindBefore.cardText)
      && !blindBefore.small.length && !blindBefore.wide.length,
      blindBefore);

    // Toggle segmented A -> B and verify aria-selected + time-aligned switch, then play to end and assert NO auto-advance.
    await tap('.mix.is-blind .mix-play');
    await wait(500);
    await tap('.mix.is-blind [data-take="1"]');
    await wait(1400);
    const afterSwitch = await page.evaluate(() => {
      const m = document.querySelector('.mix.is-blind');
      const tabs = [...m.querySelectorAll('.mix-take[role="tab"]')];
      const audios = [...m.querySelectorAll('audio')];
      return {
        on: m.dataset.on,
        selected: tabs.map((b) => b.getAttribute('aria-selected')),
        aPaused: audios[0].paused,
        bRunning: !audios[1].paused && !audios[1].muted,
        bTime: audios[1].currentTime,
      };
    });
    check('blind segmented A -> B toggles aria-selected and switches playback cleanly at timestamp',
      afterSwitch.on === '1'
      && JSON.stringify(afterSwitch.selected) === JSON.stringify(['false', 'true'])
      && afterSwitch.aPaused && afterSwitch.bRunning && afterSwitch.bTime > 0.4,
      afterSwitch);

    // Seek near end of 4.5s clip and wait past EOF: must stop cleanly with ZERO auto-advance to A or any other player.
    await page.evaluate(() => {
      const audios = [...document.querySelectorAll('.mix.is-blind audio')];
      audios[1].currentTime = Math.max(0, (audios[1].duration || 4.5) - 0.15);
    });
    await wait(650);
    const afterEnd = await page.evaluate(() => {
      const all = [...document.querySelectorAll('audio')];
      return {
        anyPlaying: all.some((a) => !a.paused),
        endedB: document.querySelectorAll('.mix.is-blind audio')[1].ended,
        aTime: document.querySelectorAll('.mix.is-blind audio')[0].currentTime,
        on: document.querySelector('.mix.is-blind').dataset.on,
      };
    });
    check('blind A/B stops at clip end with zero auto-advance to next track',
      !afterEnd.anyPlaying && afterEnd.endedB && afterEnd.on === '1',
      afterEnd);

    // Click Prefer A -> posts revealed pick straight to thread, shows inline reveal, persists across reload.
    await tap('.mix.is-blind [data-blind-vote="Prefer A"]');
    await wait(600);
    const afterVote = await page.evaluate(() => {
      const m = document.querySelector('.mix.is-blind');
      const reveal = m.querySelector('.mix-reveal')?.textContent || '';
      const hasVotes = !!m.querySelector('.mix-votes');
      const msgs = [...document.querySelectorAll('.msg .msg-body')].map((el) => el.textContent.trim());
      return { reveal, hasVotes, msgs };
    });
    check('tapping Prefer A posts revealed pick to thread and reveals A/B identities inline',
      !afterVote.hasVotes
      && /Prefer A/.test(afterVote.reveal)
      && /secret warm/i.test(afterVote.reveal)
      && /secret bright/i.test(afterVote.reveal)
      && afterVote.msgs.some((t) => /Prefer A/.test(t) && /secret warm/i.test(t)),
      afterVote);

    await page.reload({ waitUntil: 'networkidle0' });
    await wait(350);
    const afterReload = await page.evaluate(() => {
      const m = document.querySelector('.mix.is-blind');
      return {
        hasVotes: !!m?.querySelector('.mix-votes'),
        reveal: m?.querySelector('.mix-reveal')?.textContent || '',
      };
    });
    check('blind A/B reveal persists cleanly across page reload',
      !afterReload.hasVotes && /Prefer A/.test(afterReload.reveal) && /secret warm/i.test(afterReload.reveal),
      afterReload);

    // Desktop local (1280x800, fine pointer, 127.0.0.1): Finder IS visible and succeeds on Unicode path via /api/open-finder
    await page.setViewport({ width: 1280, height: 800, ...(process.env.BROWSER === 'firefox' ? {} : { hasTouch: false, isMobile: false }) });
    await page.goto(process.argv[2] + '#vidroom');
    await wait(400);
    const hasFinderDesktop = await page.evaluate(() => !!document.querySelector('[data-open-finder]'));
    let finderOpened = false;
    if (hasFinderDesktop) {
      await page.evaluate(() => document.querySelector('[data-open-finder]').click());
      await wait(400);
      finderOpened = await page.evaluate(() => document.querySelector('[data-open-finder]')?.textContent.trim() === 'Opened');
    }
    check('local desktop 127.0.0.1 shows Finder button and /api/open-finder opens Unicode path cleanly (#6030)',
      // Finder only exists on macOS: elsewhere the server answers 400, so only the button's presence is checked.
      hasFinderDesktop && (finderOpened || process.platform !== 'darwin'), { hasFinderDesktop, finderOpened });
  } finally { await browser.close(); }
  process.exit(failed);
})();
