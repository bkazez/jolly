const { launch } = require('../quiet-chrome');
const { execFileSync } = require('child_process');
let failed = 0;
const check = (what, ok, detail) => {
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`);
  if (!ok) failed = 1;
};

(async () => {
  const browser = await launch({ args: ['--autoplay-policy=no-user-gesture-required'] });
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    const url = process.argv[2];

    // 1. Desktop viewport (1280x800): 50/50 split with symmetric chat padding (excess right padding removed, #6840) and clean single-row top-right nav (#6872)
    await page.setViewport({ width: 1280, height: 800 });
    await page.goto(url);
    await page.waitForSelector('#ci-tab');
    await page.waitForFunction(() => !document.getElementById('ci-view').hidden && document.querySelectorAll('#ci-view .ci-row').length === 17, { timeout: 5000 });
    const split2 = await page.evaluate(() => {
      const chatR = document.getElementById('chat-pane').getBoundingClientRect();
      const ciR = document.getElementById('ci-pane').getBoundingClientRect();
      const topLeftR = document.querySelector('.topbar-left').getBoundingClientRect();
      const topRightR = document.querySelector('.topbar-right').getBoundingClientRect();
      const msgBodyR = document.querySelector('#msgs .msg-body')?.getBoundingClientRect();
      const streamCS = getComputedStyle(document.getElementById('stream'));
      const msgCS = document.querySelector('#msgs .msg') ? getComputedStyle(document.querySelector('#msgs .msg')) : null;
      const leftPadPx = msgBodyR ? Math.round(msgBodyR.left - chatR.left) : Math.round((parseFloat(streamCS.paddingLeft) || 0) + (parseFloat(msgCS?.paddingLeft) || 12));
      const rightPadPx = msgBodyR ? Math.round(chatR.right - msgBodyR.right) : Math.round((parseFloat(streamCS.paddingRight) || 0) + (parseFloat(msgCS?.paddingRight) || 12));
      const activeR = document.getElementById('active-tab').getBoundingClientRect();
      const ciTabR = document.getElementById('ci-tab').getBoundingClientRect();
      return {
        streamHidden: document.getElementById('stream').hidden,
        ciHidden: document.getElementById('ci-view').hidden,
        activeHidden: document.getElementById('active-pane').hidden,
        chatW: Math.round(chatR.width),
        ciW: Math.round(ciR.width),
        split5050: Math.abs(chatR.width - ciR.width) <= 2 && Math.abs(chatR.right - ciR.left) <= 1,
        leftPadPx,
        rightPadPx,
        rightHeaderAligned: Math.abs(topRightR.left - ciR.left) <= 1 && Math.abs(topLeftR.width - topRightR.width) <= 2,
        activeInRightHead: document.querySelector('.topbar-right').contains(document.getElementById('active-tab'))
          && document.querySelector('.topbar-right').contains(document.getElementById('ci-tab'))
          && !document.querySelector('.topbar-left').contains(document.getElementById('active-tab'))
          && !document.querySelector('.topbar-left').contains(document.getElementById('ci-tab')),
        tabsInOneRow: ciTabR.left >= activeR.right - 1 && Math.abs(activeR.top - ciTabR.top) <= 1,
        noTalkGraph: !document.getElementById('talk'),
        overflow: document.documentElement.scrollWidth > innerWidth,
      };
    });
    check('desktop 1280px opens with 50/50 split, symmetric chat padding (<=48px right, zero excess), single-row Active+CI in right header, no comm graph, and zero overflow (#6840/#6872)',
      !split2.streamHidden && !split2.ciHidden && split2.activeHidden
      && split2.split5050 && Math.abs(split2.leftPadPx - split2.rightPadPx) <= 2 && split2.rightPadPx <= 48
      && split2.tabsInOneRow
      && split2.noTalkGraph && !split2.overflow,
      split2);

    // Wide desktop (1600x900): stays clean 50/50 split with symmetric chat padding (<=48px right, #6840)
    await page.setViewport({ width: 1600, height: 900 });
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    const splitWide = await page.evaluate(() => {
      const c = document.getElementById('chat-pane').getBoundingClientRect();
      const i = document.getElementById('ci-pane').getBoundingClientRect();
      const msgBodyR = document.querySelector('#msgs .msg-body')?.getBoundingClientRect();
      const streamCS = getComputedStyle(document.getElementById('stream'));
      const msgCS = document.querySelector('#msgs .msg') ? getComputedStyle(document.querySelector('#msgs .msg')) : null;
      const leftPadPx = msgBodyR ? Math.round(msgBodyR.left - c.left) : Math.round((parseFloat(streamCS.paddingLeft) || 0) + (parseFloat(msgCS?.paddingLeft) || 12));
      const rightPadPx = msgBodyR ? Math.round(c.right - msgBodyR.right) : Math.round((parseFloat(streamCS.paddingRight) || 0) + (parseFloat(msgCS?.paddingRight) || 12));
      return {
        chatW: Math.round(c.width),
        ciW: Math.round(i.width),
        activeHidden: document.getElementById('active-pane').hidden,
        split5050: !document.getElementById('chat-pane').hidden && !document.getElementById('ci-pane').hidden
          && Math.abs(c.width - i.width) <= 2 && Math.abs(c.right - i.left) <= 1,
        leftPadPx,
        rightPadPx,
        overflow: document.documentElement.scrollWidth > innerWidth,
      };
    });
    check('wide desktop 1600px stays 50/50 split with symmetric chat padding (<=48px right) and zero overflow (#6840)',
      splitWide.split5050 && splitWide.activeHidden && Math.abs(splitWide.leftPadPx - splitWide.rightPadPx) <= 2 && splitWide.rightPadPx <= 48 && !splitWide.overflow,
      splitWide);

    await page.setViewport({ width: 1000, height: 800 });
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    const gutterScroll = await page.evaluate(() => {
      const leftEl = document.elementFromPoint(10, 400);
      const rightEl = document.elementFromPoint(990, 400);
      const stream = document.getElementById('stream');
      return {
        leftInStream: !!(leftEl && (leftEl === stream || stream.contains(leftEl))),
        rightInStream: !!(rightEl && (rightEl === stream || stream.contains(rightEl))),
        streamW: Math.round(stream.getBoundingClientRect().width),
      };
    });
    check('single-col desktop 1000px makes left/right gutters part of scrollable #stream so mouse wheel works everywhere (#5904)',
      gutterScroll.leftInStream && gutterScroll.rightInStream && gutterScroll.streamW >= 995,
      gutterScroll);

    await page.setViewport({ width: 1280, height: 800 });
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    await page.click('#ci-tab');
    await page.waitForFunction(() => !document.getElementById('ci-view').hidden);

    const initDesktop = await page.evaluate(() => ({
      hash: location.hash,
      tabActive: document.getElementById('ci-tab').classList.contains('active'),
      streamHidden: document.getElementById('stream').hidden,
      activeHidden: document.getElementById('active-view').hidden,
      rows: document.querySelectorAll('#ci-view .ci-row').length,
      failBadge: document.getElementById('ci-count').textContent.trim(),
      overflow: document.documentElement.scrollWidth > innerWidth,
      leftBorders: [...document.querySelectorAll('#ci-view .ci-row, #ci-view .ci-detail, #ci-view .ci-check')]
        .map((el) => getComputedStyle(el).borderLeftWidth),
    }));
    check('CI tab opens cleanly on desktop with seeded rows, fail badge, zero overflow, and zero left accent bars',
      initDesktop.hash === '#ci' && initDesktop.tabActive && !initDesktop.streamHidden && initDesktop.activeHidden
      && initDesktop.rows === 17 && initDesktop.failBadge === '1' && !initDesktop.overflow
      && initDesktop.leftBorders.every((w) => w === '0px'),
      initDesktop);

    // 1b. Barren 2-line-max fixed row heights, zero hardware runners list, and 0 px shift on long text/status flips (#6172, #6870)
    const desktopStability = await page.evaluate(() => {
      const cv = document.getElementById('ci-view');
      const snap = () => ({
        hasRunners: !!document.querySelector('#ci-runners, .ci-runner-row'),
        ownerRowCount: cv.querySelectorAll('.ci-owner-row').length,
        others: [...cv.querySelectorAll('.ci-row')].filter((r) => !/^demo-(guitar|piano)$/.test(r.dataset.ciSlug))
          .map((r) => [r.dataset.ciSlug, r.getBoundingClientRect().height, r.querySelector('.ci-summary').getBoundingClientRect().height].join()).sort(),
        // A closed row is its project's name and at most one line under it.
        maxLines: Math.max(...[...cv.querySelectorAll('.ci-summary .ci-name')].map((n) => Math.round(n.getBoundingClientRect().height / parseFloat(getComputedStyle(n).lineHeight)))),
        guitarUnder: [...cv.querySelectorAll('.ci-list > li')].reduce((a, li) => (li.matches('.simq-col-head') ? { ...a, head: li.textContent } : li.dataset.ciSlug === 'demo-guitar' ? { ...a, at: a.head } : a), {}).at,
      });
      const before = snap();
      const origProjs = structuredClone(DATA.ci.projects || []);
      const demo_guitar = DATA.ci.projects.find((p) => p.slug === 'demo-guitar');
      const brian = DATA.ci.projects.find((p) => p.slug === 'demo-piano');
      if (demo_guitar) demo_guitar.last_summary = 'PASS 17/17 with a super long summary line '.repeat(8);
      if (brian) brian.failure_reason = 'verify_balance_miss: super long failure message with stack trace and arguments '.repeat(8);
      renderCi();
      const afterLong = snap();
      if (demo_guitar) demo_guitar.last_status = 'fail';
      renderCi();
      const afterFlip = snap();
      DATA.ci.projects = origProjs;
      renderCi();
      return { before, afterLong, afterFlip };
    });
    const same = (x, y) => x.length === 15 && JSON.stringify(x) === JSON.stringify(y);
    check('desktop CI omits hardware runners list, keeps closed rows to two lines however long a summary or failure reason is, moves a project to the section its status names, and leaves every other row\'s height alone (#6172, #6870, #339, #401)',
      !desktopStability.before.hasRunners
      && desktopStability.before.ownerRowCount === 0
      && [desktopStability.before, desktopStability.afterLong, desktopStability.afterFlip].every((s) => s.maxLines <= 2)
      && /^To approve/.test(desktopStability.before.guitarUnder) && /^Failing/.test(desktopStability.afterFlip.guitarUnder)
      && same(desktopStability.before.others, desktopStability.afterLong.others)
      && same(desktopStability.before.others, desktopStability.afterFlip.others),
      desktopStability);

    // 2. Expand green project (demo-guitar): assertions + Jolly's own native Listen player over /api/ci (no continuo.fm iframe, #342) + Promote -> b -> c works live
    await page.evaluate(() => document.querySelector('#ci-view .ci-summary[data-ci-toggle="demo-guitar"]')?.click());
    await page.waitForSelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-detail');
    const helpers = () => {
      window.seenText = (el) => [...(el?.querySelectorAll('.one-of > *') || [])].filter((x) => getComputedStyle(x).visibility === 'visible').map((x) => x.textContent).join(' ');
      // Where everything on the page stands, but for what the press is meant to show in the row itself.
      window.places = () => new Map([...document.querySelectorAll('body *')].filter((el) => el.getClientRects().length && !el.closest('audio, .mix-time, svg, .ci-takes'))
        .map((el) => { const b = el.getBoundingClientRect(); return [el, [b.x, b.y, b.width, b.height].map((n) => Math.round(n * 10) / 10).join()]; }));
      window.movedSince = (was) => { const now = places(); return [...now].filter(([el, at]) => was.get(el) !== at).map(([el, at]) => `${el.tagName}.${el.className} ${was.get(el)} -> ${at}`).slice(0, 8); };
    };
    await page.evaluate(helpers);
    await page.evaluateOnNewDocument(helpers); // the phone half loads the page again
    const demo_guitarBefore = await page.evaluate(() => {
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"]');
      const adv = row.querySelector('[data-ci-advance="demo-guitar"]');
      const audioBox = row.querySelector('.ci-sentinel-row');
      const listen = row.querySelector('.ci-sentinel-row [data-ci-listen]');
      const player = row.querySelector('.ci-sentinel-row .ci-sentinel-player');
      return {
        stage: row.querySelector('.ci-facts').textContent.trim(),
        checks: row.querySelectorAll('.ci-check').length,
        words: row.innerText,
        advEnabled: !!adv && !adv.disabled,
        advTo: adv?.dataset.ciTo || '',
        detailLeftBorder: getComputedStyle(row.querySelector('.ci-detail')).borderLeftWidth,
        listenText: seenText(listen),
        playerH: player.getBoundingClientRect().height,
        loaded: [...row.querySelectorAll('audio')].map((a) => a.preload + a.networkState + a.readyState).filter((a) => !/^none[01]0$/.test(a)),
        iframesInPage: document.querySelectorAll('iframe').length,
        embedMarkup: !!document.querySelector('.ci-sentinel-embed, [src*="continuo.fm"], [href*="continuo.fm/embed"]'),
        audioLeftBorder: audioBox ? getComputedStyle(audioBox).borderLeftWidth : '',
      };
    });
    check('expanding green project shows a quiet Listen pill (no player panel, nothing loaded), zero iframes and no continuo.fm embed anywhere, no word of any check that passed, zero left border, and enables Promote -> b (#6036, #342)',
      demo_guitarBefore.stage.startsWith('Checked on 30 seconds') && demo_guitarBefore.checks === 0 && !/peak|passed|PASS|details/i.test(demo_guitarBefore.words) && demo_guitarBefore.advEnabled && demo_guitarBefore.advTo === 'b'
      && demo_guitarBefore.detailLeftBorder === '0px'
      && demo_guitarBefore.listenText === 'Listen'
      && demo_guitarBefore.playerH === 0 && demo_guitarBefore.loaded.length === 0
      && demo_guitarBefore.iframesInPage === 0 && !demo_guitarBefore.embedMarkup
      && demo_guitarBefore.audioLeftBorder === '0px',
      demo_guitarBefore);

    // Listen opens the native player over Jolly's own /api/ci audio endpoint; the file is really served, loads and plays (no iframe, no continuo.fm share)
    const audioReqs = [];
    const onReq = (r) => { if (/\/api\/ci\/(audio|sentinels)\b/.test(r.url()) && /audio/.test(r.url())) audioReqs.push(r.url()); };
    page.on('request', onReq);
    // Three takes, as most real mixes have; the press, the sound, the pause and another take must each leave every other thing where it was.
    const inlineRow = (size) => page.evaluate(async () => {
      // A live refresh would put the real single take back in the middle of the measurement.
      await refreshCi();
      const live = [refresh, refreshCi, fmtAgo], ages = new Map();
      refresh = refreshCi = async () => {};
      // An age that counts seconds redraws its row at every render, and a redrawn row reads as one that moved.
      fmtAgo = (iso) => { if (!ages.has(iso)) ages.set(iso, live[2](iso)); return ages.get(iso); };
      const p = DATA.ci.projects.find((x) => x.slug === 'demo-guitar'), s0 = p.sentinels[0];
      s0.stem_lead_url = `${s0.audio_url}?solo`; s0.stem_residual_url = `${s0.audio_url}?rest`;
      renderCi();
      const wait = (ok) => new Promise((done) => { const t0 = Date.now(), t = setInterval(() => { if (ok() || Date.now() - t0 > 8000) { clearInterval(t); done(ok()); } }, 30); });
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-row');
      const all = [...row.querySelectorAll('audio')], btn = row.querySelector('[data-ci-listen]');
      all.forEach((a) => { a.loop = true; }); // the 2 s tone would end by itself on a busy machine
      await document.fonts.ready;
      const was = places(), out = { takes: all.length, was: seenText(btn) };
      btn.click();
      out.inPress = all.map((a) => !a.paused);
      out.heard = await wait(() => all[0].currentTime > 0 && row.querySelector('.mix-time').textContent);
      out.whilePlaying = seenText(btn); out.movedByPlay = movedSince(was);
      out.seek = getComputedStyle(row.querySelector('.mix-seek')).visibility;
      renderCi();
      out.same = row.isConnected && !all[0].paused && seenText(row.querySelector('[data-ci-listen]')) === 'Pause';
      const menu = row.querySelector('.ci-takes'), open = row.querySelector('.ci-takes-open');
      out.menuShut = !menu.matches(':popover-open');
      open.click();
      const m = menu.getBoundingClientRect(), o = open.getBoundingClientRect();
      out.menu = { open: menu.matches(':popover-open'), by: Math.round(Math.min(Math.abs(m.top - o.bottom), Math.abs(o.top - m.bottom))), inside: m.left >= 0 && m.right <= innerWidth && m.bottom <= innerHeight, words: menu.innerText.split(/\s+/).filter(Boolean).join(' ') };
      out.movedByMenu = movedSince(was);
      menu.querySelectorAll('.mix-take')[1].click();
      out.secondTake = await wait(() => !all[1].paused && all[0].paused && !all[1].muted);
      out.take = seenText(open); out.menuGone = !menu.matches(':popover-open'); out.movedByTake = movedSince(was);
      row.querySelector('[data-ci-listen]').click();
      out.paused = all.every((a) => a.paused);
      await wait(() => seenText(row.querySelector('[data-ci-listen]')) === 'Listen');
      out.after = seenText(row.querySelector('[data-ci-listen]')); out.movedByPause = movedSince(was);
      const at = all[1].currentTime;
      row.querySelector('[data-ci-listen]').click();
      out.resumes = !all[1].paused && all[1].currentTime >= at;
      row.querySelector('[data-ci-listen]').click();
      [refresh, refreshCi, fmtAgo] = live;
      return out;
    }).then((o) => {
      check(`${size}: one press of Listen plays the first take in its own row, inside that press, and the same button pauses it and goes on from there (#416, #420)`,
        o.takes === 3 && o.was === 'Listen' && o.inPress.join() === 'true,false,false' && o.heard && o.whilePlaying === 'Pause' && o.seek === 'visible' && o.same
        && o.paused && o.after === 'Listen' && o.resumes, o);
      check(`${size}: playing, pausing and choosing a take move nothing on the page (#420)`,
        [o.movedByPlay, o.movedByMenu, o.movedByTake, o.movedByPause].every((m) => m.length === 0), o);
      check(`${size}: the other takes open only when asked for, beside their button, and a choice is heard at once (#420)`,
        o.menuShut && o.menu.open && o.menu.by <= 8 && o.menu.inside && o.menu.words === 'Mix Solo Residual' && o.secondTake && o.take === 'Solo' && o.menuGone, o);
    });
    await inlineRow('desktop');
    await page.evaluate(async () => { await refreshCi(); document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] [data-ci-listen]').click(); });
    await page.waitForSelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player audio', { timeout: 3000 });
    const listenOpen = await page.evaluate(async () => {
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"]');
      const player = row.querySelector('.ci-sentinel-player');
      const audio = player.querySelector('audio');
      const src = audio.getAttribute('src');
      const res = await fetch(src, { headers: { Range: 'bytes=0-1023' } });
      const buf = await res.arrayBuffer();
      return {
        src,
        preload: audio.getAttribute('preload'),
        hasSeek: !!player.querySelector('.mix-seek'),
        iframes: document.querySelectorAll('iframe').length,
        status: res.status,
        type: res.headers.get('content-type') || '',
        bytes: buf.byteLength,
      };
    });
    check('Listen is Jolly\'s native player (with a seek line) whose <audio> points at /api/ci audio that really serves audio bytes; zero iframes (#342)',
      /^\/api\/ci\/(sentinels\/demo-guitar\/voice-guitar\/audio|audio\/ci-demo-guitar-a-pass1)/.test(listenOpen.src)
      && listenOpen.preload === 'none' && listenOpen.hasSeek && listenOpen.iframes === 0
      && (listenOpen.status === 200 || listenOpen.status === 206) && /^audio\//.test(listenOpen.type) && listenOpen.bytes > 0,
      listenOpen);
    await page.waitForFunction(() => {
      const a = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player audio');
      return a && !a.paused && a.readyState >= 2 && a.currentTime > 0;
    }, { timeout: 8000 });
    const playing = await page.evaluate(() => {
      const a = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player audio');
      return { err: a.error ? a.error.code : 0, dur: Math.round(a.duration), t: a.currentTime, requested: true };
    });
    page.off('request', onReq);
    check('Play loads and plays the CI audio natively (decodes, no media error, ~2s tone) with the request going to /api/ci, never to continuo.fm (#342)',
      playing.err === 0 && playing.dur === 2 && playing.t > 0
      && audioReqs.length > 0 && audioReqs.every((u) => new URL(u).origin === new URL(url).origin),
      { playing, audioReqs });

    // The playing native player stays mounted (same <audio> node, still playing, same height) across live /api/ci polls, with no scroll jump (#342)
    await page.evaluate(() => {
      const cv = document.getElementById('ci-view');
      const row = cv.querySelector('.ci-row[data-ci-slug="demo-guitar"]');
      const pl = row.querySelector('.ci-sentinel-player');
      const maxScroll = Math.max(0, cv.scrollHeight - cv.clientHeight);
      cv.scrollTop = Math.min(maxScroll, Math.max(60, pl.parentElement.offsetTop - 40));
      window._ciTestAudio = pl.querySelector('audio');
      window._ciTestAudio.currentTime = 0;
      window._ciTestAudio.loop = true; // the 2 s tone would end by itself on a busy machine
      window._ciTestPlayer = pl;
      window._ciScrollBefore = cv.scrollTop;
      window._ciPlayerHBefore = Math.round(pl.parentElement.getBoundingClientRect().height);
    });
    const afterPoll = await page.evaluate(async () => {
      const cv = document.getElementById('ci-view');
      if (DATA.ci.runners && DATA.ci.runners.length) DATA.ci.runners[0].reason = `tick ${Date.now()} `.repeat(6);
      renderCi();
      await refreshCi();
      await new Promise((r) => setTimeout(r, 350));
      const pl = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player');
      const au = pl.querySelector('audio');
      const rowEl = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-row');
      const pl_r = pl.querySelector('.mix-seek').getBoundingClientRect();
      const row_r = rowEl.getBoundingClientRect();
      return {
        scrollBefore: window._ciScrollBefore,
        scrollAfter: cv.scrollTop,
        sameNode: au === window._ciTestAudio && pl === window._ciTestPlayer && au.isConnected,
        stillPlaying: !au.paused && au.currentTime > 0,
        hBefore: window._ciPlayerHBefore,
        hAfter: Math.round(row_r.height),
        inside: pl_r.left >= row_r.left - 1 && pl_r.right <= row_r.right + 1,
        iframes: document.querySelectorAll('iframe').length,
        winY: window.scrollY,
      };
    });
    check('live /api/ci polls keep the playing native player mounted (same <audio>, still playing, same height), inside its row, with 0 px scroll jump and zero iframes (#342)',
      afterPoll.scrollBefore > 50 && Math.abs(afterPoll.scrollAfter - afterPoll.scrollBefore) <= 1
      && afterPoll.sameNode && afterPoll.stillPlaying && afterPoll.hBefore === afterPoll.hAfter && afterPoll.hAfter >= 20 && afterPoll.hAfter <= 130
      && afterPoll.inside && afterPoll.iframes === 0 && afterPoll.winY === 0,
      afterPoll);
    await page.evaluate(() => { const a = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player audio'); if (a) a.pause(); });

    await page.evaluate(() => document.querySelector('#ci-view [data-ci-advance="demo-guitar"]')?.click());
    await page.waitForFunction(() => {
      const el = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-facts');
      const btn = document.querySelector('#ci-view [data-ci-advance="demo-guitar"]');
      return el && el.textContent.startsWith('Checked on the whole song') && btn && !btn.disabled;
    });
    check('Promote button advances green project from stage a to stage b live', true);

    await page.evaluate(() => document.querySelector('#ci-view [data-ci-advance="demo-guitar"]')?.click());
    await page.waitForFunction(() => {
      const el = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-facts');
      return el && el.textContent.startsWith('Checked on the whole record');
    });
    const demo_guitarStageC = await page.evaluate(() => {
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"]');
      const del = row.querySelector('[data-ci-deliver="demo-guitar"]');
      return { offered: !!del, meta: row.querySelector('.ci-facts').innerText };
    });
    check('Stage c promotion surfaces continuo.fm delivery target and offers Deliver only once Stage c passes',
      !demo_guitarStageC.offered && demo_guitarStageC.meta.includes('continuo.fm/demo-guitar'),
      demo_guitarStageC);

    // 3. Expand red project (brian), verify zero runners strip + unowned status + Sweep button + failing assertion detail + Dispatch fix creates Order & adds owner action
    const brianUnowned = await page.evaluate(() => ({
      hasUnownedSub: !!document.querySelector('#ci-view [data-ci-unowned="demo-piano"]'),
      hasSweepBtn: !!document.getElementById('ci-sweep-btn'),
      hasRunnersStrip: !!document.querySelector('#ci-runners, .ci-runner-row'),
    }));
    check('CI view omits hardware runners list, marks unowned red project inline, and offers Sweep fixes button (#6870)',
      brianUnowned.hasUnownedSub && brianUnowned.hasSweepBtn && !brianUnowned.hasRunnersStrip,
      brianUnowned);

    await page.evaluate(() => document.querySelector('#ci-view .ci-summary[data-ci-toggle="demo-piano"]')?.click());
    await page.waitForSelector('#ci-view .ci-row[data-ci-slug="demo-piano"] .ci-detail');
    await page.waitForFunction(() => !ciUi.busy); // every action is disabled until the Promote above has finished refreshing
    const brianBefore = await page.evaluate(() => {
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-piano"]');
      const adv = row.querySelector('[data-ci-advance="demo-piano"]');
      const fix = row.querySelector('[data-ci-fix]');
      const failText = row.querySelector('.ci-check')?.innerText || '';
      return {
        advOffered: !!adv,
        checks: row.querySelectorAll('.ci-check').length,
        failing: DATA.ci.projects.find((p) => p.slug === 'demo-piano').latest_assertions.filter((a) => !a.ok).length,
        words: row.innerText,
        hasFix: !!fix && !fix.disabled,
        failText,
        listen: row.querySelector('.ci-sentinel-row [data-ci-listen]')?.textContent.trim() || '',
        approve: row.querySelectorAll('[data-ci-approve-slug]').length,
        gem: row.querySelector('.ci-sentinel-head .dot')?.className || '',
        why: row.querySelector('.ci-sentinel-head .dot')?.getAttribute('aria-label') || '',
        frames: document.querySelectorAll('iframe').length,
        localAudio: row.querySelectorAll('audio').length,
        syncingText: /continuo\.fm/i.test(row.querySelector('.ci-sentinels')?.innerText || ''),
      };
    });
    check('red project does not offer Promote, lists the checks that failed and nothing else, offers Start a fix, and repeats no mix under them, with no Listen or Approve pill (no iframe, no "Syncing to continuo.fm", no audio loaded while closed) (#6036, #342)',
      !brianBefore.advOffered && brianBefore.hasFix
      && brianBefore.checks === brianBefore.failing && brianBefore.checks > 0 && !/passed|cno mix|details/i.test(brianBefore.words) && brianBefore.failText.includes('Verify coverage low') && brianBefore.failText.includes('judged 2.8 s')
      && brianBefore.listen === '' && brianBefore.approve === 0 && brianBefore.why === '' && brianBefore.gem === ''
      && brianBefore.frames === 0 && brianBefore.localAudio === 0 && !brianBefore.syncingText,
      brianBefore);

    await page.evaluate(() => document.querySelector('#ci-view .ci-row[data-ci-slug="demo-piano"] [data-ci-fix]')?.click());
    await page.waitForFunction(() => /^Open order #\d+$|^Open w-/.test(document.querySelector('#ci-view [data-ci-owner="demo-piano"]')?.textContent || ''));
    const brianOwnedAfter = await page.evaluate(() => ({
      hasOwnerPill: !!document.querySelector('#ci-view [data-ci-owner="demo-piano"]'),
      hasUnownedPill: !!document.querySelector('#ci-view [data-ci-unowned="demo-piano"]'),
      hasSweepBtn: !!document.getElementById('ci-sweep-btn'),
    }));
    check('Dispatch fix opens bugfix Order, and flips red project from Unowned to clickable owner pill',
      brianOwnedAfter.hasOwnerPill && !brianOwnedAfter.hasUnownedPill && !brianOwnedAfter.hasSweepBtn,
      brianOwnedAfter);

    // 3a. Every status on the CI page is the Jobs page's own gem: same element, size, colours and place before the title (#414)
    const gems = () => page.evaluate(() => {
      const saved = { orders: DATA.orders, workers: DATA.workers, expanded: [...ciUi.expanded], ci: DATA.ci };
      const look = (title) => {
        const row = title.closest('li'), gem = row.querySelector('.dot');
        if (!gem) return null;
        const g = gem.getBoundingClientRect(), range = document.createRange();
        range.selectNodeContents(title);
        const t = range.getClientRects()[0], cs = getComputedStyle(gem);
        return { tag: gem.className, w: g.width, h: g.height, color: cs.backgroundColor, opacity: cs.opacity, radius: cs.borderRadius, gap: Math.round(t.left - g.right), mid: Math.round((g.top + g.height / 2) - (t.top + t.height / 2)) };
      };
      try {
        const ci = DATA.ci = structuredClone(saved.ci);
        ['pass', 'fail', 'running', 'skipped'].forEach((st, i) => { ci.projects[i].last_status = st; });
        renderCi();
        const onCi = Object.fromEntries([...document.querySelectorAll('#ci-view .ci-row')].filter((r) => r.querySelector('.ci-proj-name').getClientRects().length)
          .map((r) => [DATA.ci.projects.find((p) => p.slug === r.dataset.ciSlug).last_status, look(r.querySelector('.ci-proj-name'))]));
        const strange = [...document.querySelectorAll('#ci-view *')].filter((el) => /^[✓✕✗●]$/.test(el.textContent.trim()) || /ci-dot|assert-mark|sentinel-status/.test(el.className)).map((el) => el.className);
        document.getElementById('active-tab').click();
        const order = (id, status) => ({ id, title: `Gem ${status}`, status, room: 'team', worker: '', created_at: new Date().toISOString(), started_at: new Date().toISOString(), priority: 'normal' });
        DATA.orders = [order(9001, 'running'), order(9002, 'blocked'), order(9003, 'delivered')];
        renderWorkers();
        const onJobs = Object.fromEntries([...document.querySelectorAll('#active-tasks .simq-summary-title')].filter((t) => /^Gem /.test(t.textContent)).map((t) => [t.textContent.slice(4).trim(), look(t)]));
        return { onCi, onJobs, strange };
      } finally {
        DATA.orders = saved.orders; DATA.ci = saved.ci; renderWorkers(); document.getElementById('ci-tab').click(); renderCi();
      }
    });
    const sameGems = (g) => ['running', 'pass'].every((st) => JSON.stringify(g.onCi[st]) === JSON.stringify(g.onJobs.running))
      && JSON.stringify(g.onCi.fail) === JSON.stringify(g.onJobs.blocked) && !!g.onJobs.running && !!g.onJobs.blocked
      && g.onCi.skipped?.tag === 'dot ' && g.strange.length === 0;
    const wideGems = await gems();
    check('desktop: each CI status is the Jobs page\'s gem, same size, colour and place, and no other status mark is left (#414)', sameGems(wideGems), wideGems);

    // 3b. Listen, Approve and Review are offered only for a project's newest run, and only once it has passed (#400)
    const setRuns = (status, newest, mixRun) => execFileSync('python3', ['-c', `
import os, sqlite3, sys
c = sqlite3.connect(os.environ["BOARD_DB"], timeout=20)
c.execute("UPDATE ci_projects SET last_status=?, last_run_uid=? WHERE slug='demo-guitar'", sys.argv[1:3])
c.execute("UPDATE ci_mix_sentinels SET run_uid=? WHERE project_slug='demo-guitar'", sys.argv[3:4])
c.commit()`, status, newest, mixRun]);
    const guitar = () => page.evaluate(async () => {
      await refreshCi();
      DATA.continuo_review_url = 'https://review.test/'; // after the wait, where a poll may replace DATA
      renderCi();
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"]');
      return {
        shown: ['[data-ci-listen]', 'audio', '[data-ci-approve-slug]', '.ci-actions a'].filter((q) => row.querySelector(q)).join(' '),
        line: row.querySelector('.ci-sentinel-head .dot')?.getAttribute('aria-label') || '',
        read: [...row.querySelectorAll('.ci-sentinel-excerpt')].map((el) => el.textContent.trim()),
      };
    });
    const pass1 = 'ci-demo-guitar-a-pass1', newer = 'ci-demo-guitar-a-newer';
    const cases = {};
    for (const [name, ...runs] of [
      ['failed', 'fail', newer, pass1], ['stopped', 'never', '', pass1], ['skipped', 'skipped', newer, pass1],
      ['running', 'running', newer, pass1], ['older', 'pass', newer, pass1], ['newest', 'pass', pass1, pass1],
    ]) { setRuns(...runs); cases[name] = await guitar(); }
    // Under a failed run only the failed checks stand; a mix with nothing to hear for any other reason says why in words.
    const none = (c, line) => c.shown === '' && c.line === line && (line ? c.read.includes(line) : c.read.length === 0);
    check('a failed, stopped, skipped, running or older run offers no Listen, Approve or Review, and all but the failed say why; the newest passing run offers all three (#400)',
      none(cases.failed, '') && none(cases.stopped, 'Not run yet') && none(cases.skipped, 'The newest run was skipped')
      && none(cases.running, 'Rendering…') && none(cases.older, 'Not in the newest run')
      && cases.newest.shown === '[data-ci-listen] audio [data-ci-approve-slug] .ci-actions a',
      cases);

    // A mix being listened to is not cut off by a newer run; it goes once it stops
    const guitarAudio = (act) => page.evaluate((act) => { const a = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] audio'); a.loop = true; return a[act](); }, act);
    await guitarAudio('play');
    setRuns('fail', newer, pass1);
    const whilePlaying = await guitar();
    await guitarAudio('pause');
    const afterStop = await guitar();
    setRuns('pass', pass1, pass1);
    await guitar();
    check('a mix that is playing when a newer run fails plays on, and its player goes once it stops (#400)',
      whilePlaying.shown === '[data-ci-listen] audio' && none(afterStop, ''), { whilePlaying, afterStop });

    // 4. Mobile 390x844: closed rows are a name and one status; touch targets >= 44px, zero horizontal overflow (#376)
    await page.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
    await page.waitForSelector('#ci-view .ci-summary[data-ci-toggle="demo-guitar"]'); // becoming a phone reloads the page, with every row closed
    await page.evaluate(() => { if (!ciUi.expanded.has('demo-guitar')) document.querySelector('#ci-view .ci-summary[data-ci-toggle="demo-guitar"]').click(); });
    await page.waitForSelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-detail');
    const mobile = await page.evaluate(() => {
      const view = document.getElementById('ci-view');
      const shown = (el) => el.getClientRects().length > 0;
      const ownText = (el) => [...el.childNodes].some((n) => n.nodeType === 3 && n.nodeValue.trim());
      const closed = [...view.querySelectorAll('.ci-row')].filter((r) => !r.querySelector('.ci-detail'))
        .map((r) => [...r.querySelectorAll('*')].filter((el) => ownText(el) && shown(el)).map((el) => el.className.split(' ')[0]).join(' '));
      const openRow = view.querySelector('.ci-row:has(.ci-detail)');
      const openShows = !!openRow && ['.ci-facts', '.ci-sentinel-row'].every((q) => shown(openRow.querySelector(q)));
      const mixer = [...view.querySelectorAll('.is-cno')].filter(shown).length;
      const first = [...view.querySelectorAll('.ci-list > li, button')].filter(shown).slice(0, 2).map((el) => el.className.split(' ')[0]);
      const hasRunners = !!document.querySelector('#ci-runners, .ci-runner-row');
      // With nobody on the failing one, its heading offers to start the fix.
      Object.assign(DATA.ci.projects.find((p) => p.slug === 'demo-piano'), { owner: null });
      renderCi();
      const btns = [...view.querySelectorAll('button:not([disabled]), summary')].filter(shown).map((b) => {
        const r = b.getBoundingClientRect();
        return { txt: b.textContent.trim().slice(0, 24), w: Math.round(r.width), h: Math.round(r.height), right: Math.round(r.right) };
      });
      const topTabs = [...document.querySelectorAll('.topbar .nav-tab')].map((b) => {
        const r = b.getBoundingClientRect();
        return { id: b.id, h: Math.round(r.height), right: Math.round(r.right) };
      });
      return {
        overflow: document.documentElement.scrollWidth > innerWidth || view.scrollWidth > view.clientWidth + 1,
        hasRunners,
        closed,
        openShows,
        mixer,
        first,
        btns,
        topTabs,
      };
    });
    check('mobile 390px CI list shows only each closed project\'s name and its age, with no status while a fix is under way, under its section\'s heading, with nothing above and no Mixer row; an open project shows its mixes and details; zero overflow and all targets >= 44px (#376)',
      !mobile.overflow && !mobile.hasRunners && mobile.mixer === 0 && mobile.first.join() === 'simq-col-head,ci-row' && mobile.openShows
      && mobile.closed.length > 0 && mobile.closed.every((c) => /^ci-proj-name (ci-proj-sub )?ci-when$/.test(c)) && mobile.closed.every((c) => !/sub/.test(c))
      && mobile.topTabs.every((t) => t.h >= 44 && t.right <= 390)
      && mobile.btns.some((b) => b.txt === 'Start 1 fix') && mobile.btns.every((b) => b.h >= 44 && b.right <= 390),
      mobile);

    const approving = await page.evaluate(() => {
      const mixes = DATA.ci.projects.flatMap((p) => p.sentinels || []).filter((m) => m.playable);
      const was = mixes.map((m) => m.approved);
      const places = (on) => {
        mixes.forEach((m) => { m.approved = on; });
        renderCi();
        return [...document.querySelectorAll('#ci-view .ci-sentinel-right button')].filter((b) => b.getClientRects().length)
          .map((b) => { const r = b.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.width), b.scrollWidth <= b.clientWidth].join(); });
      };
      const before = places(false), after = places(true);
      const fits = Math.min(...[...document.querySelectorAll('#ci-view .ci-sentinel-approve.is-approved')].filter((b) => b.getClientRects().length)
        .map((b) => { const t = document.createRange(); t.selectNodeContents(b); return Math.round((b.getBoundingClientRect().width - t.getBoundingClientRect().width) / 2); }));
      mixes.forEach((m, i) => { m.approved = was[i]; });
      renderCi();
      return { before, after, fits };
    });
    check('phone: approving a mix moves none of its buttons, and "✓ Approved" keeps its margins (#401)',
      approving.before.length > 0 && approving.before.join() === approving.after.join() && approving.fits >= 10 && approving.fits < 100, approving);

    const phoneGems = await gems();
    check('phone: each CI status is the Jobs page\'s gem, same size, colour and place, and no other status mark is left (#414)', sameGems(phoneGems), phoneGems);

    // Mobile: the native player fits the 390px viewport with zero horizontal overflow and zero iframes, and survives a live refresh (#342)
    await inlineRow('phone');
    await page.evaluate(async () => { await refreshCi(); document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] [data-ci-listen]').click(); });
    await page.waitForSelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player audio');
    const mobileEmbed = await page.evaluate(async () => {
      const cv = document.getElementById('ci-view');
      const pl0 = cv.querySelector('.ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player');
      const au0 = pl0.querySelector('audio');
      pl0.parentElement.scrollIntoView({ block: 'center' });
      const before = cv.scrollTop;
      await refreshCi();
      await new Promise((r) => setTimeout(r, 250));
      const pl1 = cv.querySelector('.ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player');
      const r = pl1.parentElement.getBoundingClientRect();
      const bar = pl1.querySelector('.mix-seek')?.getBoundingClientRect();
      const play = pl1.parentElement.querySelector('[data-ci-listen]')?.getBoundingClientRect();
      return {
        sameNode: pl0 === pl1 && au0 === pl1.querySelector('audio'),
        right: Math.round(r.right),
        width: Math.round(r.width),
        height: Math.round(r.height),
        barRight: bar ? Math.round(bar.right) : 999,
        playH: play ? Math.round(play.height) : 0,
        iframes: document.querySelectorAll('iframe').length,
        overflow: document.documentElement.scrollWidth > innerWidth || cv.scrollWidth > cv.clientWidth + 1,
        scrollDelta: Math.abs(cv.scrollTop - before),
        winY: window.scrollY,
      };
    });
    check('mobile 390px native CI player fits the viewport (no horizontal overflow, no iframe), keeps a compact height with a >=44px play target, and stays mounted across live /api/ci refresh (#342)',
      mobileEmbed.sameNode && mobileEmbed.right <= 390 && mobileEmbed.barRight <= 390 && mobileEmbed.width >= 200
      && mobileEmbed.height >= 20 && mobileEmbed.height <= 130 && mobileEmbed.playH >= 44 && mobileEmbed.iframes === 0 && !mobileEmbed.overflow
      && mobileEmbed.scrollDelta <= 1 && mobileEmbed.winY === 0,
      mobileEmbed);

    // 5. Two-font-size audit across entire page (chat, CI, Active, Rooms) + grey ETA check on desktop 1440x900 and mobile 390x844 (#6208, #6266)
    const auditFontSizes = async (label, viewport, primaryPx, allowedPx) => {
      await page.setViewport(viewport);
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      const sample = () => page.evaluate(() => {
        const sizes = new Map();
        const isVisible = (el) => {
          const st = getComputedStyle(el);
          if (st.display === 'none' || st.visibility === 'hidden') return false;
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0;
        };
        const hasOwnText = (el) => [...el.childNodes].some((n) => n.nodeType === 3 && n.nodeValue.trim().length > 0);
        for (const el of document.querySelectorAll('*')) {
          if (el.closest('svg') || el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
          if (!isVisible(el)) continue;
          const isControl = /^(INPUT|TEXTAREA|SELECT|BUTTON|H1|H2|H3|CODE|PRE)$/.test(el.tagName);
          if (!isControl && !hasOwnText(el)) continue;
          const fs = getComputedStyle(el).fontSize;
          if (!sizes.has(fs)) sizes.set(fs, []);
          const arr = sizes.get(fs);
          if (arr.length < 4) arr.push(`${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}${el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.') : ''}`);
        }
        const ciSizes = [...new Set(
          [...document.querySelectorAll('#ci-view .ci-proj-name, #ci-view .ci-proj-sub, #ci-view .ci-row .ci-when')]
            .filter(isVisible)
            .map((el) => getComputedStyle(el).fontSize)
        )];
        const chatBodySizes = [...new Set(
          [...document.querySelectorAll('#msgs .msg-body')]
            .filter(isVisible)
            .map((el) => getComputedStyle(el).fontSize)
        )];
        const textInputSizes = [...document.querySelectorAll('input:not([type="range"]), textarea, select')]
          .filter(isVisible)
          .map((el) => parseFloat(getComputedStyle(el).fontSize));
        const clipped = [...document.querySelectorAll('#ci-view .simq-col-head, #ci-view .ci-summary, #ci-view .ci-name, #ci-view .ci-proj-sub')]
          .filter(isVisible)
          .filter((el) => el.scrollHeight > el.clientHeight + 2)
          .map((el) => ({ cls: el.className, sh: el.scrollHeight, ch: el.clientHeight }));
        return { sizes: Object.fromEntries(sizes), ciSizes, chatBodySizes, textInputSizes, clipped };
      });
      // Check CI + Chat (split on desktop, CI on mobile)
      await page.click('#ci-tab');
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      const ciRes = await sample();
      // Switch to Active tab and check
      await page.click('#active-tab');
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      const actRes = await sample();
      // Open Rooms popover and check
      await page.click('#rooms-trigger');
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      const roomsRes = await sample();
      await page.keyboard.press('Escape');
      // On mobile, also check Chat view explicitly
      let chatRes = { sizes: {}, ciSizes: [], chatBodySizes: [], textInputSizes: [], clipped: [] };
      if (viewport.width <= 780) {
        await page.evaluate(() => { location.hash = '#team'; });
        await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
        chatRes = await sample();
      }
      const allSizes = [...new Set([
        ...Object.keys(ciRes.sizes),
        ...Object.keys(actRes.sizes),
        ...Object.keys(roomsRes.sizes),
        ...Object.keys(chatRes.sizes),
      ])];
      const chatSizes = viewport.width <= 780 ? chatRes.chatBodySizes : ciRes.chatBodySizes;
      const allTextInputs = [...ciRes.textInputSizes, ...actRes.textInputSizes, ...roomsRes.textInputSizes, ...chatRes.textInputSizes];
      const inputsSafe = viewport.width <= 780 ? allTextInputs.every((px) => px >= 16) : true;
      const allClipped = [...ciRes.clipped];
      const allowedSet = new Set(allowedPx);
      check(`${label}: consistent font tokens (${allowedPx.join('/')} allowed, ${primaryPx} for CI & chat, mobile inputs >=16px, zero CI clipping) (#6266, #8846, #8876, #8886)`,
        allSizes.length >= 1
        && allSizes.every((s) => allowedSet.has(s))
        && ciRes.ciSizes.length === 1 && ciRes.ciSizes[0] === primaryPx
        && chatSizes.length === 1 && chatSizes[0] === primaryPx
        && inputsSafe
        && allClipped.length === 0,
        { allSizes, ciSizes: ciRes.ciSizes, chatSizes, allTextInputs, allClipped });
    };
    await auditFontSizes('desktop 1440x900', { width: 1440, height: 900, hasTouch: false, isMobile: false }, '14px', ['14px', '17px', '11px', '28px']);
    await auditFontSizes('mobile 390x844', { width: 390, height: 844, hasTouch: true, isMobile: true }, '14px', ['14px', '16px', '17px', '11px', '28px']);

    // 6. Bidirectional ETA grey color audit (header #next-eta, Workers/Tasks .simq-col-eta, CI fix ETA under its project's name) (#6266)
    await page.setViewport({ width: 1280, height: 800, hasTouch: false, isMobile: false });
    await page.click('#ci-tab');
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    const etaAudit = await page.evaluate(() => {
      const origOrders = structuredClone(DATA.orders || []);
      const origProjs = structuredClone(DATA.ci?.projects || []);
      const soonIso = new Date(Date.now() + 600_000).toISOString();
      DATA.orders = [{ id: 952, title: 'ETA grey check', status: 'running', eta_at: soonIso, host: 'homebase' }];
      renderNextEta(Date.now());
      const brian = (DATA.ci?.projects || []).find((p) => p.slug === 'demo-piano');
      if (brian) {
        brian.last_status = 'fail';
        brian.owner = { order_id: 952, worker: 'w-brian-fix', worker_short: 'brian-fix', host: 'homebase', eta_at: soonIso, kind: 'fix', summary: 'Fix brian' };
        renderCi();
      }
      // Resolve muted grey (--dim) via a temporary probe using color: var(--dim)
      const probe = document.createElement('span');
      probe.style.color = 'var(--dim)';
      document.body.appendChild(probe);
      const dimRgb = getComputedStyle(probe).color;
      probe.style.color = 'var(--acc)';
      const accRgb = getComputedStyle(probe).color;
      probe.remove();

      const lblColor = getComputedStyle(document.querySelector('#next-eta .next-eta-lbl')).color;
      const valColor = getComputedStyle(document.getElementById('next-eta-val')).color;
      const ciOwnerEtaEl = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-piano"] .ci-proj-sub');
      const ciOwnerEtaColor = /^Being fixed, .+ left$/.test(ciOwnerEtaEl?.textContent || '') ? getComputedStyle(ciOwnerEtaEl).color : '';

      // Planted negative control: accent color on #next-eta-val must fail equality with dimRgb
      const valEl = document.getElementById('next-eta-val');
      valEl.style.color = 'var(--acc)';
      const plantedValColor = getComputedStyle(valEl).color;
      valEl.style.color = '';

      // Check .simq-col-eta even with urgent/soon classes applied
      const etaProbe = document.createElement('span');
      etaProbe.className = 'simq-col-eta overdue soon';
      document.body.appendChild(etaProbe);
      const simqEtaColor = getComputedStyle(etaProbe).color;
      etaProbe.remove();

      // Restore
      DATA.orders = origOrders;
      if (DATA.ci) DATA.ci.projects = origProjs;
      renderNextEta(Date.now());
      renderCi();
      return { dimRgb, accRgb, lblColor, valColor, ciOwnerEtaColor, simqEtaColor, plantedValColor };
    });
    check('header ETA, CI owner ETA, and worker/queue ETA render in muted grey var(--dim) matching surrounding metadata text (bidirectional #6266)',
      etaAudit.dimRgb !== etaAudit.accRgb
      && etaAudit.lblColor === etaAudit.dimRgb
      && etaAudit.valColor === etaAudit.dimRgb
      && etaAudit.ciOwnerEtaColor === etaAudit.dimRgb
      && etaAudit.simqEtaColor === etaAudit.dimRgb
      && etaAudit.plantedValColor === etaAudit.accRgb
      && etaAudit.plantedValColor !== etaAudit.dimRgb,
      etaAudit);

    // 7. Mobile 390x844 CI -> Worker Terminal navigation: < CI back button restores CI + scroll position, compact meta & readable terminal (#6548)
    await page.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
    await page.click('#ci-tab');
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    const ciTermNav = await page.evaluate(async () => {
      const origWorkers = structuredClone(DATA.workers || []);
      const origProjs = structuredClone(DATA.ci?.projects || []);
      const origFetch = window.fetch;
      const longTail = Array.from({ length: 60 }, (_, i) => `[line ${String(i + 1).padStart(2, '0')}] cno mix checking balance and room reflections across takes...`).join('\n');
      window.fetch = async (u, opts) => {
        if (String(u).includes('/api/workers/brian-fix/tail')) {
          return new Response(JSON.stringify({ ok: true, host: 'homebase', tail: longTail }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return origFetch(u, opts);
      };
      try {
        DATA.workers = [...origWorkers, {
          name: 'brian-fix', session: 'w-brian-fix', host: 'homebase', cwd: '/Users/demo/Projects/continuo',
          order: { id: 952, title: 'Very long order title that previously wrapped across five lines on mobile and squeezed the terminal pane into a tiny unusable box on iPhone Safari', room: 'continuo-mix' },
        }];
        const brian = (DATA.ci?.projects || []).find((p) => p.slug === 'demo-piano');
        if (brian) {
          brian.last_status = 'fail';
          brian.owner = { order_id: 952, worker: 'w-brian-fix', worker_short: 'brian-fix', host: 'homebase', kind: 'fix', summary: 'Fix brian' };
        }
        ciUi.expanded.add('demo-piano');
        renderCi();
        const cv = document.getElementById('ci-view');
        cv.scrollTop = 160;
        const savedScroll = cv.scrollTop;
        const ownerBtn = document.querySelector('#ci-view [data-ci-owner="demo-piano"][data-worker="brian-fix"]');
        ownerBtn.click();
        await new Promise((r) => setTimeout(r, 80));
        const backBtn = document.getElementById('worker-back');
        const backR = backBtn.getBoundingClientRect();
        const metaR = document.getElementById('worker-meta').getBoundingClientRect();
        const tailEl = document.getElementById('worker-tail');
        const tailR = tailEl.getBoundingClientRect();
        const tailStyle = getComputedStyle(tailEl);
        // Scroll up inside terminal, then trigger refreshWorkerTail(false) with identical text -> scrollTop MUST NOT jump
        tailEl.scrollTop = 40;
        const scrollBeforePoll = tailEl.scrollTop;
        await refreshWorkerTail(false);
        const scrollAfterPoll = tailEl.scrollTop;
        const opened = {
          workerHidden: document.getElementById('worker-view').hidden,
          ciHidden: document.getElementById('ci-view').hidden,
          backText: backBtn.textContent.trim(),
          backW: Math.round(backR.width),
          backH: Math.round(backR.height),
          ciTabActive: document.getElementById('ci-tab').classList.contains('active'),
          activeTabActive: document.getElementById('active-tab').classList.contains('active'),
          metaH: Math.round(metaR.height),
          tailH: Math.round(tailR.height),
          tailFont: tailStyle.fontSize,
          tailOverscroll: tailStyle.overscrollBehaviorY || tailStyle.overscrollBehavior,
          tailTouchAction: tailStyle.touchAction,
          docOverflow: document.documentElement.scrollWidth > window.innerWidth + 1,
          scrollBeforePoll,
          scrollAfterPoll,
        };
        // Tap Back -> returns straight to CI (not Active!) and restores CI scroll position
        backBtn.click();
        await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
        const returned = {
          workerHidden: document.getElementById('worker-view').hidden,
          ciHidden: document.getElementById('ci-view').hidden,
          activeHidden: document.getElementById('active-view').hidden,
          restoredScroll: cv.scrollTop,
          savedScroll,
        };
        return { opened, returned };
      } finally {
        window.fetch = origFetch;
        DATA.workers = origWorkers;
        if (DATA.ci) DATA.ci.projects = origProjs;
        openCi({ push: false });
      }
    });
    check('mobile 390px CI -> Worker Terminal has >=44px < CI back button, compact single-line meta, smooth 14px terminal without poll scroll-jump, and returns directly to CI with preserved scroll (#6548)',
      !ciTermNav.opened.workerHidden && ciTermNav.opened.ciHidden
      && ciTermNav.opened.backText === 'CI' && ciTermNav.opened.backW >= 44 && ciTermNav.opened.backH >= 44
      && ciTermNav.opened.ciTabActive && !ciTermNav.opened.activeTabActive
      && ciTermNav.opened.metaH <= 44 && ciTermNav.opened.tailH >= 300
      && ciTermNav.opened.tailFont === '14px'
      && ciTermNav.opened.tailOverscroll === 'contain' && ciTermNav.opened.tailTouchAction === 'pan-y'
      && !ciTermNav.opened.docOverflow
      && ciTermNav.opened.scrollBeforePoll === 40 && ciTermNav.opened.scrollAfterPoll === 40
      && ciTermNav.returned.workerHidden && !ciTermNav.returned.ciHidden && ciTermNav.returned.activeHidden
      && Math.abs(ciTermNav.returned.restoredScroll - ciTermNav.returned.savedScroll) <= 2,
      ciTermNav);

    // 6. #339: CI + Active compact utility scale, zero text cutoff, clean layout, desktop 1280 and phone 375
    for (const [label, vp] of [['desktop 1280x900', { width: 1280, height: 900, hasTouch: false, isMobile: false }], ['phone 375x812', { width: 375, height: 812, hasTouch: true, isMobile: true }]]) {
      await page.setViewport(vp);
      for (const [view, tab, sel] of [['CI', '#ci-tab', '#ci-view'], ['Active', '#active-tab', '#active-view']]) {
        await page.click(tab);
        await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
        const m = await page.evaluate((sel) => {
          const root = document.querySelector(sel);
          const sizes = new Set();
          const clipped = [];
          const ellipsis = [];
          const small = [];
          const isMobile = innerWidth <= 780;
          for (const el of root.querySelectorAll('*')) {
            if (el.closest('svg')) continue;
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            if (!r.width || !r.height || cs.display === 'none' || cs.visibility === 'hidden') continue;
            const ownText = [...el.childNodes].some((n) => n.nodeType === 3 && n.nodeValue.trim());
            if (ownText) {
              sizes.add(cs.fontSize);
              const name = `${el.tagName.toLowerCase()}.${String(el.className).split(/\s+/)[0]}:${el.textContent.trim().slice(0, 24)}`;
              if (el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1) clipped.push(name);
              if (cs.textOverflow === 'ellipsis' && cs.overflow !== 'visible') ellipsis.push(name);
              if (r.right > root.getBoundingClientRect().right + 1 || r.left < root.getBoundingClientRect().left - 1) clipped.push('outside:' + name);
            }
            if (isMobile && (el.tagName === 'BUTTON' || el.tagName === 'SELECT' || el.tagName === 'INPUT') && (r.height < 43.5 || r.width < 43.5) && el.type !== 'hidden' && !el.closest('.mix')) {
              small.push(`${el.tagName}.${String(el.className).split(/\s+/)[0]}:${Math.round(r.width)}x${Math.round(r.height)}`);
            }
          }
          const containers = [root, ...root.querySelectorAll('.simq-col-head, .ci-summary, .ci-name, .ci-sentinel-head, .simq-summary, .order-summary, .worker-summary, .act-sec')];
          const boxClip = containers.filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => String(el.className).split(/\s+/)[0]);
          const bg = (el) => getComputedStyle(el).backgroundColor !== 'rgba(0, 0, 0, 0)';
          const nestedBoxes = [...root.querySelectorAll('.ci-detail > *, .ci-sentinel-row, .ci-check')].filter(bg).map((el) => el.className);
          const stripes = [...root.querySelectorAll('*')].filter((el) => parseFloat(getComputedStyle(el).borderLeftWidth) > 0 && getComputedStyle(el).borderLeftStyle !== 'none' && el.getBoundingClientRect().height > 12 && !/^(INPUT|SELECT|BUTTON|TEXTAREA)$/.test(el.tagName)).map((el) => el.className);
          return {
            sizes: [...sizes], clipped: clipped.slice(0, 8), ellipsis: ellipsis.slice(0, 8), small: small.slice(0, 8), boxClip, nestedBoxes, stripes,
            fontPx: parseFloat(getComputedStyle(root).fontSize),
            docOverflow: document.documentElement.scrollWidth > innerWidth + 1,
            rootOverflow: root.scrollWidth > root.clientWidth + 1,
            hasText: sizes.size > 0,
            rows: root.querySelectorAll('.ci-row, .act-item').length,
          };
        }, sel);
        const text = m.sizes.filter((x) => view !== 'Active' || x !== '28px'); // the health numbers
        check(`#339 ${label} ${view}: compact scale (14px, 11px for badges, 28px for the health numbers), zero clipped/ellipsised text, no horizontal overflow, no nested boxes or left stripes${vp.width <= 780 ? ', all buttons >=44px' : ''}`,
          m.hasText && m.rows > 0 && text.length <= 2 && m.fontPx === 14 && text.every((x) => x === '14px' || x === '11px')
          && !m.clipped.length && !m.ellipsis.length && !m.small.length && !m.boxClip.length && !m.nestedBoxes.length && !m.stripes.length
          && !m.docOverflow && !m.rootOverflow,
          m);
      }
    }

    // An age in a row is the Jobs page's short one ("5m"), a date in a sentence is as a person says it ("5 min ago"); an old one is its date in both, never "Dec 29 ago"
    const dates = await page.evaluate(() => {
      const saved = DATA.ci, open = [...ciUi.expanded];
      const at = (sec) => new Date(Date.now() - sec * 1000).toISOString();
      const read = (sec) => {
        DATA.ci = structuredClone(saved);
        for (const r of DATA.ci.runs) r.finished_at = at(sec);
        for (const p of DATA.ci.projects) { p.last_delivered_at = at(sec); for (const m of p.sentinels || []) m.rendered_at = at(sec); }
        ciUi.expanded.add('demo-guitar');
        renderCi();
        const row = document.querySelector('.ci-row[data-ci-slug="demo-guitar"]');
        return [row.querySelector('.ci-summary > .ci-when').textContent, row.querySelector('.ci-facts').textContent.split('sent ')[1]].join('|');
      };
      try {
        return { min: read(300), hour: read(3700), hours: read(3 * 3600), old: read(3 * 86400), day: new Date(Date.now() - 3 * 86400e3).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) };
      } finally { DATA.ci = saved; ciUi.expanded = new Set(open); renderCi(); }
    });
    const oldRun = await page.evaluate(() => {
      const saved = DATA.ci;
      try {
        DATA.ci = structuredClone(saved);
        const p = DATA.ci.projects.find((x) => x.slug === 'demo-piano');
        DATA.ci.runs = [];
        p.latest_assertions.forEach((a) => { a.created_at = new Date(Date.now() - 3600e3 * 2.1).toISOString(); });
        for (const m of p.sentinels || []) m.rendered_at = new Date(Date.now() - 86400e3 * 9).toISOString();
        renderCi();
        return document.querySelector('.ci-row[data-ci-slug="demo-piano"] .ci-when').textContent;
      } finally { DATA.ci = saved; renderCi(); }
    });
    check('a project whose newest run is no longer in the list of runs is dated by that run\'s checks, not by an older render (#401)', oldRun === '2h', oldRun);
    check('CI dates read naturally: 5m, 1h and 3h in the rows, "5 min ago", "1 hour ago" and "3 hours ago" in a sentence, then the plain date in both',
      dates.min === '5m|5 min ago' && dates.hour === '1h|1 hour ago' && dates.hours === '3h|3 hours ago'
      && dates.old === [dates.day, dates.day].join('|'), dates);
  } finally {
    await browser.close();
  }
  process.exit(failed);
})();
