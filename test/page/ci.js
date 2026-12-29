const puppeteer = require('puppeteer');
let failed = 0;
const check = (what, ok, detail) => {
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`);
  if (!ok) failed = 1;
};

(async () => {
  const browser = await puppeteer.launch({ headless: 'shell', args: ['--autoplay-policy=no-user-gesture-required', '--mute-audio'] });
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
        rightTabsAboveRightPane: activeR.left >= ciR.left - 1 && ciTabR.left >= activeR.right - 1 && Math.abs(activeR.top - ciTabR.top) <= 1,
        noTalkGraph: !document.getElementById('talk'),
        overflow: document.documentElement.scrollWidth > innerWidth,
      };
    });
    check('desktop 1280px opens with 50/50 split, symmetric chat padding (<=48px right, zero excess), single-row Active+CI in right header, no comm graph, and zero overflow (#6840/#6872)',
      !split2.streamHidden && !split2.ciHidden && split2.activeHidden
      && split2.split5050 && Math.abs(split2.leftPadPx - split2.rightPadPx) <= 2 && split2.rightPadPx <= 48
      && split2.rightHeaderAligned && split2.activeInRightHead && split2.rightTabsAboveRightPane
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
      leftBorders: [...document.querySelectorAll('#ci-view .ci-row, #ci-view .ci-detail, #ci-view .ci-assert-item')]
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
        headH: Math.round(cv.querySelector('.ci-head').getBoundingClientRect().height),
        hasRunners: !!document.querySelector('#ci-runners, .ci-runner-row'),
        ownerRowCount: cv.querySelectorAll('.ci-owner-row').length,
        sumHs: [...cv.querySelectorAll('.ci-row > .ci-summary')].map((r) => Math.round(r.getBoundingClientRect().height)),
        rowHs: [...cv.querySelectorAll('.ci-row')].map((r) => Math.round(r.getBoundingClientRect().height)),
        maxLinesPerRow: Math.max(...[...cv.querySelectorAll('.ci-row .ci-summary')].map((btn) => {
          const topR = btn.querySelector('.ci-proj-top').getBoundingClientRect();
          const subR = btn.querySelector('.ci-proj-sub').getBoundingClientRect();
          const lh = parseFloat(getComputedStyle(btn.querySelector('.ci-proj-top')).lineHeight) || 20;
          return Math.round(topR.height / lh) + Math.round(subR.height / lh);
        })),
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
    const allSame = (arr) => arr.length > 0 && arr.every((v) => v === arr[0]);
    check('desktop CI omits hardware runners list, caps every collapsed summary row to <=2 lines (<=54px) with 0 px shift on long text and status flips (#6172, #6870)',
      !desktopStability.before.hasRunners
      && desktopStability.before.ownerRowCount === 0
      && desktopStability.before.maxLinesPerRow <= 2
      && desktopStability.afterLong.maxLinesPerRow <= 2
      && allSame(desktopStability.before.sumHs) && desktopStability.before.sumHs[0] <= 54
      && desktopStability.before.headH === desktopStability.afterLong.headH
      && JSON.stringify(desktopStability.before.sumHs) === JSON.stringify(desktopStability.afterLong.sumHs)
      && JSON.stringify(desktopStability.before.sumHs) === JSON.stringify(desktopStability.afterFlip.sumHs)
      && JSON.stringify(desktopStability.before.rowHs) === JSON.stringify(desktopStability.afterLong.rowHs)
      && JSON.stringify(desktopStability.before.rowHs) === JSON.stringify(desktopStability.afterFlip.rowHs),
      desktopStability);

    // 2. Expand green project (demo-guitar), verify assertions + inline sentinel audio player + Promote -> b -> c works live
    await page.evaluate(() => document.querySelector('#ci-view .ci-summary[data-ci-toggle="demo-guitar"]')?.click());
    await page.waitForSelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-detail');
    const demo_guitarBefore = await page.evaluate(() => {
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"]');
      const adv = row.querySelector('[data-ci-advance="demo-guitar"]');
      const asserts = [...row.querySelectorAll('.ci-assert-id')].map((el) => el.textContent.trim());
      const audioEl = row.querySelector('.ci-sentinel-player audio');
      const audioBox = row.querySelector('.ci-sentinel-row');
      return {
        stage: row.querySelector('.ci-col-stage').textContent.trim(),
        advEnabled: !!adv && !adv.disabled,
        advTo: adv?.dataset.ciTo || '',
        asserts,
        detailLeftBorder: getComputedStyle(row.querySelector('.ci-detail')).borderLeftWidth,
        audioSrc: audioEl?.getAttribute('src') || '',
        audioCount: row.querySelectorAll('.ci-sentinel-player audio').length,
        audioLeftBorder: audioBox ? getComputedStyle(audioBox).borderLeftWidth : '',
      };
    });
    check('expanding green project shows inline CI audio player, assertions, zero left border, and enables Promote -> b (#6036)',
      demo_guitarBefore.stage === 'a · 30s' && demo_guitarBefore.advEnabled && demo_guitarBefore.advTo === 'b'
      && demo_guitarBefore.asserts.includes('true_peak_ceiling') && demo_guitarBefore.detailLeftBorder === '0px'
      && demo_guitarBefore.audioSrc === '/api/ci/audio/ci-demo-guitar-a-pass1' && demo_guitarBefore.audioCount === 1
      && demo_guitarBefore.audioLeftBorder === '0px',
      demo_guitarBefore);

    // Scroll #ci-view down, tap Play via real pointer click, run live poll ticks, and verify 0 px scroll jump + uninterrupted audio (#6172)
    await page.evaluate(() => {
      const cv = document.getElementById('ci-view');
      const row = cv.querySelector('.ci-row[data-ci-slug="demo-guitar"]');
      const btn = row.querySelector('.ci-sentinel-player .mix-play');
      const maxScroll = Math.max(0, cv.scrollHeight - cv.clientHeight);
      cv.scrollTop = Math.min(maxScroll, Math.max(60, btn.offsetTop - 40));
      window._ciTestAudio = row.querySelector('.ci-sentinel-player audio');
      window._ciScrollBeforePlay = cv.scrollTop;
      window._ciAudioBoxHBefore = Math.round(row.querySelector('.ci-sentinel-row').getBoundingClientRect().height);
    });
    const playBox = await page.evaluate(() => {
      const btn = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player .mix-play');
      const r = btn.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    await page.mouse.click(playBox.x, playBox.y);
    await new Promise((r) => setTimeout(r, 450));
    const afterPlayAndPoll = await page.evaluate(async () => {
      const cv = document.getElementById('ci-view');
      const row = cv.querySelector('.ci-row[data-ci-slug="demo-guitar"]');
      const scrollAfterPlay = cv.scrollTop;
      const a1 = row.querySelector('.ci-sentinel-player audio');
      const t1 = a1 ? a1.currentTime : 0;
      // Trigger live poll tick with changing runner/summary text while playing
      if (DATA.ci.runners && DATA.ci.runners.length) DATA.ci.runners[0].reason = `tick ${Date.now()} `.repeat(6);
      const brian = DATA.ci.projects.find((p) => p.slug === 'demo-piano');
      if (brian) brian.failure_reason = `live poll failure update ${Date.now()} `.repeat(5);
      renderCi();
      await refreshCi();
      await new Promise((r) => setTimeout(r, 350));
      const a2 = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player audio');
      return {
        scrollBeforePlay: window._ciScrollBeforePlay,
        scrollAfterPlay,
        scrollAfterPoll: cv.scrollTop,
        winY: window.scrollY,
        sameNode: a2 === window._ciTestAudio && !!a2?.isConnected,
        paused: a2 ? a2.paused : true,
        t1,
        t2: a2 ? a2.currentTime : 0,
        dur: a2 ? a2.duration : 0,
        audioBoxHBefore: window._ciAudioBoxHBefore,
        audioBoxHAfter: Math.round(document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-row').getBoundingClientRect().height),
      };
    });
    check('tapping Play while scrolled down keeps scroll position fixed, keeps audio box height invariant, and survives live /api/ci polls without pausing (#6036, #6172)',
      afterPlayAndPoll.scrollBeforePlay > 50
      && Math.abs(afterPlayAndPoll.scrollAfterPlay - afterPlayAndPoll.scrollBeforePlay) <= 1
      && Math.abs(afterPlayAndPoll.scrollAfterPoll - afterPlayAndPoll.scrollBeforePlay) <= 1
      && afterPlayAndPoll.winY === 0
      && afterPlayAndPoll.sameNode
      && !afterPlayAndPoll.paused
      && afterPlayAndPoll.t1 > 0.05 && afterPlayAndPoll.t2 > afterPlayAndPoll.t1 && afterPlayAndPoll.dur > 1.0
      && afterPlayAndPoll.audioBoxHBefore === afterPlayAndPoll.audioBoxHAfter,
      afterPlayAndPoll);
    await page.evaluate(() => document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player .mix-play')?.click());

    await page.evaluate(() => document.querySelector('#ci-view [data-ci-advance="demo-guitar"]')?.click());
    await page.waitForFunction(() => {
      const el = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-col-stage');
      const btn = document.querySelector('#ci-view [data-ci-advance="demo-guitar"]');
      return el && el.textContent.trim() === 'b · song' && btn && !btn.disabled;
    });
    check('Promote button advances green project from stage a to stage b live', true);

    await page.evaluate(() => document.querySelector('#ci-view [data-ci-advance="demo-guitar"]')?.click());
    await page.waitForFunction(() => {
      const el = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-col-stage');
      return el && el.textContent.trim() === 'c · record';
    });
    const demo_guitarStageC = await page.evaluate(() => {
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-guitar"]');
      const del = row.querySelector('[data-ci-deliver="demo-guitar"]');
      const meta = row.querySelector('.ci-meta-grid')?.innerText || '';
      return { exists: !!del, disabled: !!del && del.disabled, txt: del?.textContent.trim() || '', meta };
    });
    check('Stage c promotion surfaces continuo.fm delivery target and keeps Deliver disabled until Stage c passes',
      demo_guitarStageC.exists && demo_guitarStageC.disabled && demo_guitarStageC.txt.includes('continuo.fm') && demo_guitarStageC.meta.includes('continuo.fm/demo-guitar'),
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
    const brianBefore = await page.evaluate(() => {
      const row = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-piano"]');
      const adv = row.querySelector('[data-ci-advance="demo-piano"]');
      const fix = row.querySelector('[data-ci-fix]');
      const failText = row.querySelector('.ci-assert-item.fail')?.innerText || '';
      const audioSrcs = [...row.querySelectorAll('.ci-sentinel-player audio')].map((a) => a.getAttribute('src'));
      const takes = [...row.querySelectorAll('.ci-sentinel-player .mix-take')].map((b) => b.textContent.trim());
      return {
        advDisabled: !!adv && adv.disabled,
        hasFix: !!fix && !fix.disabled,
        failText,
        audioSrcs,
        takes,
      };
    });
    check('red project disables Promote, shows failing assertion details, offers Dispatch fix, and renders Mix vs Baseline A/B audio (#6036)',
      brianBefore.advDisabled && brianBefore.hasFix
      && brianBefore.failText.includes('verify_coverage_low') && brianBefore.failText.includes('cno mix')
      && JSON.stringify(brianBefore.audioSrcs) === JSON.stringify(['/api/ci/audio/ci-demo-piano-a-fail1', '/api/ci/audio/ci-demo-piano-a-base0'])
      && brianBefore.takes.length === 2 && brianBefore.takes[0] === 'Mix' && brianBefore.takes[1].startsWith('Baseline'),
      brianBefore);

    await page.evaluate(() => document.querySelector('#ci-view .ci-row[data-ci-slug="demo-piano"] [data-ci-fix]')?.click());
    await page.waitForFunction(() => {
      const txt = document.querySelector('#ci-view .ci-row[data-ci-slug="demo-piano"] .ci-detail')?.innerText || '';
      return /Fix Order #\d+/.test(txt);
    });
    const brianOwnedAfter = await page.evaluate(() => ({
      hasOwnerPill: !!document.querySelector('#ci-view [data-ci-owner="demo-piano"]'),
      hasUnownedPill: !!document.querySelector('#ci-view [data-ci-unowned="demo-piano"]'),
      hasSweepBtn: !!document.getElementById('ci-sweep-btn'),
    }));
    check('Dispatch fix opens bugfix Order, links Fix Order #N in drawer, and flips red project from Unowned to clickable owner pill',
      brianOwnedAfter.hasOwnerPill && !brianOwnedAfter.hasUnownedPill && !brianOwnedAfter.hasSweepBtn,
      brianOwnedAfter);

    // 4. Mobile 390x844 viewport check: touch targets >= 44px, zero horizontal overflow, clean 3-col 2-line-max rows, zero runners strip
    await page.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    const mobile = await page.evaluate(() => {
      const view = document.getElementById('ci-view');
      const collapsedRowHs = [...view.querySelectorAll('.ci-row')]
        .filter((r) => !r.querySelector('.ci-detail'))
        .map((r) => Math.round(r.querySelector(':scope > .ci-summary').getBoundingClientRect().height));
      const hasRunners = !!document.querySelector('#ci-runners, .ci-runner-row');
      const btns = [...view.querySelectorAll('button:not([disabled])')].map((b) => {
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
        collapsedRowHs,
        btns,
        topTabs,
      };
    });
    check('mobile 390px CI view has zero overflow, zero runners list, uniform 2-line-max row heights (<=58px), and keeps all interactive targets >= 44px (#6870)',
      !mobile.overflow && !mobile.hasRunners
      && allSame(mobile.collapsedRowHs) && mobile.collapsedRowHs[0] <= 58
      && mobile.topTabs.every((t) => t.h >= 44 && t.right <= 390)
      && mobile.btns.length > 0 && mobile.btns.every((b) => b.h >= 44 && b.right <= 390),
      mobile);

    // Mobile scroll + Play + live refresh stability (#6172)
    await page.waitForSelector('#ci-view .ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player .mix-play');
    const mobilePlayScroll = await page.evaluate(async () => {
      const cv = document.getElementById('ci-view');
      cv.scrollTop = Math.max(0, cv.scrollHeight - cv.clientHeight);
      const beforeTop = cv.scrollTop;
      const playBtn = cv.querySelector('.ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player .mix-play');
      const playRect = playBtn.getBoundingClientRect();
      const a0 = cv.querySelector('.ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player audio');
      playBtn.click();
      await new Promise((r) => setTimeout(r, 350));
      const afterPlayTop = cv.scrollTop;
      await refreshCi();
      await new Promise((r) => setTimeout(r, 250));
      const afterPollTop = cv.scrollTop;
      const a1 = cv.querySelector('.ci-row[data-ci-slug="demo-guitar"] .ci-sentinel-player audio');
      const playing = !!a1 && !a1.paused;
      playBtn.click();
      return {
        beforeTop,
        afterPlayTop,
        afterPollTop,
        playH: Math.round(playRect.height),
        playW: Math.round(playRect.width),
        sameAudio: a0 === a1,
        playing,
        winY: window.scrollY,
      };
    });
    check('mobile 390px tapping Play while scrolled down keeps scroll position locked, >=44px play target, and audio playing across live /api/ci refresh (#6172)',
      mobilePlayScroll.beforeTop > 100
      && mobilePlayScroll.playH >= 44 && mobilePlayScroll.playW >= 44
      && Math.abs(mobilePlayScroll.afterPlayTop - mobilePlayScroll.beforeTop) <= 1
      && Math.abs(mobilePlayScroll.afterPollTop - mobilePlayScroll.beforeTop) <= 1
      && mobilePlayScroll.sameAudio && mobilePlayScroll.playing && mobilePlayScroll.winY === 0,
      mobilePlayScroll);

    // 5. Two-font-size audit across entire page (chat, CI, Active, Rooms) + grey ETA check on desktop 1440x900 and mobile 390x844 (#6208, #6266)
    const auditFontSizes = async (label, viewport, primaryPx, compactPx) => {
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
          [...document.querySelectorAll('#ci-view .ci-proj-name, #ci-view .ci-proj-sub, #ci-view .ci-col-stage, #ci-view .ci-col-state')]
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
        const clipped = [...document.querySelectorAll('#ci-view .ci-head, #ci-view .ci-summary, #ci-view .ci-proj-top, #ci-view .ci-proj-sub')]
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
      const expectedSet = new Set([primaryPx, compactPx]);
      check(`${label}: strictly 2 font sizes total (${primaryPx} primary, ${compactPx} compact for CI), CI strictly smaller than chat, mobile inputs >=16px, zero CI clipping (#6266)`,
        allSizes.length === 2
        && allSizes.every((s) => expectedSet.has(s))
        && ciRes.ciSizes.length === 1 && ciRes.ciSizes[0] === compactPx
        && chatSizes.length === 1 && chatSizes[0] === primaryPx
        && parseFloat(compactPx) < parseFloat(primaryPx)
        && inputsSafe
        && allClipped.length === 0,
        { allSizes, ciSizes: ciRes.ciSizes, chatSizes, allTextInputs, allClipped });
    };
    await auditFontSizes('desktop 1440x900', { width: 1440, height: 900, hasTouch: false, isMobile: false }, '14px', '12px');
    await auditFontSizes('mobile 390x844', { width: 390, height: 844, hasTouch: true, isMobile: true }, '16px', '13px');

    // 6. Bidirectional ETA grey color audit (header #next-eta, Workers/Tasks .simq-col-eta, CI owner ETA .ci-owner-eta) (#6266)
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
      const ciOwnerEtaEl = document.querySelector('#ci-view .ci-owner-eta');
      const ciOwnerEtaColor = ciOwnerEtaEl ? getComputedStyle(ciOwnerEtaEl).color : '';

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
    check('mobile 390px CI -> Worker Terminal has >=44px < CI back button, compact single-line meta, smooth 13px terminal without poll scroll-jump, and returns directly to CI with preserved scroll (#6548)',
      !ciTermNav.opened.workerHidden && ciTermNav.opened.ciHidden
      && ciTermNav.opened.backText === 'CI' && ciTermNav.opened.backW >= 44 && ciTermNav.opened.backH >= 44
      && ciTermNav.opened.ciTabActive && !ciTermNav.opened.activeTabActive
      && ciTermNav.opened.metaH <= 44 && ciTermNav.opened.tailH >= 300
      && ciTermNav.opened.tailFont === '13px'
      && ciTermNav.opened.tailOverscroll === 'contain' && ciTermNav.opened.tailTouchAction === 'pan-y'
      && !ciTermNav.opened.docOverflow
      && ciTermNav.opened.scrollBeforePoll === 40 && ciTermNav.opened.scrollAfterPoll === 40
      && ciTermNav.returned.workerHidden && !ciTermNav.returned.ciHidden && ciTermNav.returned.activeHidden
      && Math.abs(ciTermNav.returned.restoredScroll - ciTermNav.returned.savedScroll) <= 2,
      ciTermNav);
  } finally {
    await browser.close();
  }
  process.exit(failed);
})();
