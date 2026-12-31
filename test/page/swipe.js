// The swipe between tabs (@, #, Jobs, CI) must stay out of the way of pinch-zoom, zoomed panning, diagonal scroll, jitter,
// and scrollable media, while still switching cleanly on a deliberate unzoomed single-finger swipe.
const puppeteer = require('puppeteer');
const fs = require('fs');
const path = require('path');
const base = process.argv[2];
let failed = 0;
const check = (what, ok, detail) => {
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`);
  if (!ok) failed = 1;
};
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

(async () => {
  const browser = await puppeteer.launch({ headless: 'shell' });
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
    await page.goto(base, { waitUntil: 'load' });

    // Install touch & visualViewport.scale helpers inside the page.
    await page.evaluate(() => {
      let scale = 1;
      const vv = window.visualViewport;
      if (vv) {
        Object.defineProperty(vv, 'scale', { get: () => scale, configurable: true });
      }
      window.__setZoom = (s, fire = true) => {
        scale = s;
        if (fire && window.visualViewport) window.visualViewport.dispatchEvent(new Event('resize'));
      };
      window.__touch = (target, type, active, changed) => {
        const mk = (t) => new Touch({
          identifier: t.id ?? 1,
          target: t.target || target,
          clientX: t.x,
          clientY: t.y,
          pageX: t.x,
          pageY: t.y,
        });
        const tActive = active.map(mk);
        const tChanged = (changed || active).map(mk);
        const ev = new TouchEvent(type, {
          touches: tActive,
          targetTouches: tActive.filter((t) => t.target === target || target.contains(t.target)),
          changedTouches: tChanged,
          bubbles: true,
          cancelable: true,
        });
        target.dispatchEvent(ev);
        return {
          defaultPrevented: ev.defaultPrevented,
          hasNext: !!document.querySelector('.next-tab'),
          room: state.room,
        };
      };
    });

    const curRoom = () => page.evaluate(() => state.room);
    const nextRoom = () => page.evaluate(() => {
      const rooms = getRooms(activePosts());
      const at = rooms.findIndex((r) => r.name === state.room);
      return rooms[at + 1]?.name || '';
    });

    const drag = async (steps, targetSel = '#stream') => {
      let prevented = 0;
      let sawNext = false;
      for (let i = 0; i < steps.length; i++) {
        const s = steps[i];
        if (s.wait) await pause(s.wait);
        const r = await page.evaluate((sel, step) => {
          const el = document.querySelector(sel);
          return window.__touch(el, step.type, step.touches, step.changed);
        }, targetSel, s);
        if (r.defaultPrevented) prevented++;
        if (r.hasNext) sawNext = true;
      }
      await pause(350);
      await page.waitForFunction(() => !document.querySelector('.next-tab'), { timeout: 2000 }).catch(() => {});
      return { prevented, sawNext, room: await curRoom() };
    };

    const startRoom = await curRoom();
    const adjacentRoom = await nextRoom();
    check('test starts on a room with an adjacent room to swipe into', !!startRoom && !!adjacentRoom, { startRoom, adjacentRoom });

    const reset = async (scale = 1) => {
      await page.evaluate((r, s) => {
        window.__setZoom(s);
        openRoom(r, { type: false });
      }, startRoom, scale);
    };

    // 1. Zoomed page (visualViewport.scale = 2): horizontal pan must NOT switch rooms or call preventDefault().
    await reset(2);
    const zoomedAction = await page.evaluate(() => getComputedStyle(document.querySelector('#stream')).touchAction);
    const zoomedPan = await drag([
      { type: 'touchstart', touches: [{ id: 1, x: 320, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 260, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 180, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 100, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 50, y: 320 }] },
      { wait: 16, type: 'touchend', touches: [], changed: [{ id: 1, x: 50, y: 320 }] },
    ]);
    check('zoomed page (scale=2) pan does not switch rooms, never calls preventDefault, and restores native touch-action',
      zoomedPan.room === startRoom && zoomedPan.prevented === 0 && !zoomedPan.sawNext && zoomedAction === 'auto',
      { startRoom, zoomedPan, zoomedAction });

    // 2. Zoom occurring mid-gesture immediately aborts an engaged swipe without switching rooms.
    await reset(1);
    await pause(50);
    await page.evaluate(() => {
      const s = document.querySelector('#stream');
      window.__touch(s, 'touchstart', [{ id: 1, x: 320, y: 320 }]);
      window.__touch(s, 'touchmove', [{ id: 1, x: 265, y: 320 }]);
    });
    const engagedBeforeZoom = await page.evaluate(() => !!document.querySelector('.next-tab'));
    await page.evaluate(() => window.__setZoom(1.6));
    const afterMidZoom = await page.evaluate(() => {
      const s = document.querySelector('#stream');
      const hasNextAfterResize = !!document.querySelector('.next-tab');
      const mv = window.__touch(s, 'touchmove', [{ id: 1, x: 70, y: 320 }]);
      const end = window.__touch(s, 'touchend', [], [{ id: 1, x: 70, y: 320 }]);
      return { hasNextAfterResize, mv, end };
    });
    await pause(350);
    check('zooming in mid-swipe immediately drops the preview and never switches rooms',
      engagedBeforeZoom && !afterMidZoom.hasNextAfterResize && !afterMidZoom.mv.defaultPrevented && (await curRoom()) === startRoom,
      { engagedBeforeZoom, afterMidZoom, room: await curRoom(), startRoom });

    // 3. Multi-touch pinch after swipe engages + residual single-finger drag + post-pinch cooldown.
    await reset(1);
    await pause(50);
    const pinchRes = await drag([
      { type: 'touchstart', touches: [{ id: 1, x: 320, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 265, y: 320 }] }, // engages swipe.across
      // Second finger lands for pinch
      { wait: 16, type: 'touchstart', touches: [{ id: 1, x: 265, y: 320 }, { id: 2, x: 120, y: 320 }], changed: [{ id: 2, x: 120, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 290, y: 320 }, { id: 2, x: 90, y: 320 }] },
      // Second finger lifts first; first finger keeps dragging across screen
      { wait: 16, type: 'touchend', touches: [{ id: 1, x: 290, y: 320 }], changed: [{ id: 2, x: 90, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 160, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 60, y: 320 }] },
      { wait: 16, type: 'touchend', touches: [], changed: [{ id: 1, x: 60, y: 320 }] },
    ]);
    check('multi-touch pinch aborts engaged swipe and residual single-finger drag does not switch rooms',
      pinchRes.room === startRoom, { startRoom, pinchRes });

    // Also test second finger landing directly in touchmove (e.g., if finger 2 landed outside #stream)
    // followed immediately (<450ms) by a new single-finger drag (post-pinch cooldown).
    const pinchMoveRes = await page.evaluate(() => {
      const s = document.querySelector('#stream');
      window.__touch(s, 'touchstart', [{ id: 1, x: 320, y: 320 }]);
      window.__touch(s, 'touchmove', [{ id: 1, x: 265, y: 320 }]);
      const mv2 = window.__touch(s, 'touchmove', [{ id: 1, x: 240, y: 320 }, { id: 2, x: 100, y: 320 }]);
      const up1 = window.__touch(s, 'touchend', [{ id: 1, x: 240, y: 320 }], [{ id: 2, x: 100, y: 320 }]);
      const up2 = window.__touch(s, 'touchend', [], [{ id: 1, x: 240, y: 320 }]);
      return { mv2, up1, up2 };
    });
    const duringCooldown = await drag([
      { type: 'touchstart', touches: [{ id: 3, x: 330, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 3, x: 200, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 3, x: 70, y: 320 }] },
      { wait: 16, type: 'touchend', touches: [], changed: [{ id: 3, x: 70, y: 320 }] },
    ]);
    check('2-finger touchmove drops swipe without preventDefault and post-pinch cooldown blocks immediate room switch',
      !pinchMoveRes.mv2.defaultPrevented && !pinchMoveRes.mv2.hasNext && duringCooldown.room === startRoom && !duringCooldown.sawNext,
      { pinchMoveRes, duringCooldown, startRoom });

    // Wait for post-pinch cooldown to expire before testing single-finger gestures.
    await pause(500);

    // 4. Diagonal scroll (dx=-30, dy=20 continuing diagonally) must NOT switch rooms or hijack scroll.
    await reset(1);
    const diagRes = await drag([
      { type: 'touchstart', touches: [{ id: 1, x: 300, y: 250 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 270, y: 270 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 210, y: 310 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 120, y: 370 }] },
      { wait: 16, type: 'touchend', touches: [], changed: [{ id: 1, x: 120, y: 370 }] },
    ]);
    check('diagonal scroll (dx=30, dy=20) never engages swipe or switches rooms',
      diagRes.room === startRoom && diagRes.prevented === 0 && !diagRes.sawNext, { startRoom, diagRes });

    // 5. Tiny jitter flick (dx=25 fast, and dx=55 fast) must NOT switch rooms.
    await reset(1);
    const jitter25 = await drag([
      { type: 'touchstart', touches: [{ id: 1, x: 250, y: 320 }] },
      { wait: 8, type: 'touchmove', touches: [{ id: 1, x: 235, y: 320 }] },
      { wait: 8, type: 'touchmove', touches: [{ id: 1, x: 225, y: 320 }] },
      { wait: 8, type: 'touchend', touches: [], changed: [{ id: 1, x: 225, y: 320 }] },
    ]);
    const jitter55 = await drag([
      { type: 'touchstart', touches: [{ id: 1, x: 250, y: 320 }] },
      { wait: 8, type: 'touchmove', touches: [{ id: 1, x: 220, y: 320 }] },
      { wait: 8, type: 'touchmove', touches: [{ id: 1, x: 195, y: 320 }] },
      { wait: 8, type: 'touchend', touches: [], changed: [{ id: 1, x: 195, y: 320 }] },
    ]);
    check('tiny jitter flicks (25px and 55px) do not switch rooms',
      jitter25.room === startRoom && jitter55.room === startRoom, { startRoom, jitter25, jitter55 });

    // 6. Scrollable horizontal media/table inside #stream must NOT hijack into room swipe.
    await reset(1);
    await page.evaluate(() => {
      const box = document.createElement('div');
      box.id = 'test-wide-table';
      box.className = 'md-table';
      box.style.cssText = 'overflow-x:auto;width:300px;';
      box.innerHTML = '<div style="width:900px;height:40px;">wide table content</div>';
      document.querySelector('#msgs').appendChild(box);
    });
    const tablePan = await drag([
      { type: 'touchstart', touches: [{ id: 1, x: 280, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 180, y: 320 }] },
      { wait: 16, type: 'touchmove', touches: [{ id: 1, x: 60, y: 320 }] },
      { wait: 16, type: 'touchend', touches: [], changed: [{ id: 1, x: 60, y: 320 }] },
    ], '#test-wide-table');
    await page.evaluate(() => document.querySelector('#test-wide-table')?.remove());
    check('horizontal drag inside a scrollable table does not switch rooms or call preventDefault',
      tablePan.room === startRoom && tablePan.prevented === 0 && !tablePan.sawNext, { startRoom, tablePan });

    // 7. Deliberate unzoomed single-finger horizontal swipe (>45% width) STILL switches rooms both ways.
    await reset(1);
    const swipeLeft = await drag([
      { type: 'touchstart', touches: [{ id: 1, x: 330, y: 320 }] },
      { wait: 20, type: 'touchmove', touches: [{ id: 1, x: 280, y: 322 }] },
      { wait: 20, type: 'touchmove', touches: [{ id: 1, x: 210, y: 324 }] },
      { wait: 20, type: 'touchmove', touches: [{ id: 1, x: 120, y: 326 }] },
      { wait: 20, type: 'touchend', touches: [], changed: [{ id: 1, x: 120, y: 326 }] },
    ]);
    check('deliberate unzoomed single-finger swipe left switches to the next room',
      swipeLeft.room === adjacentRoom && swipeLeft.sawNext, { startRoom, adjacentRoom, swipeLeft });

    const swipeRight = await drag([
      { type: 'touchstart', touches: [{ id: 1, x: 60, y: 320 }] },
      { wait: 20, type: 'touchmove', touches: [{ id: 1, x: 110, y: 322 }] },
      { wait: 20, type: 'touchmove', touches: [{ id: 1, x: 190, y: 324 }] },
      { wait: 20, type: 'touchmove', touches: [{ id: 1, x: 270, y: 326 }] },
      { wait: 20, type: 'touchend', touches: [], changed: [{ id: 1, x: 270, y: 326 }] },
    ]);
    check('deliberate unzoomed single-finger swipe right switches back to the previous room',
      swipeRight.room === startRoom && swipeRight.sawNext, { startRoom, adjacentRoom, swipeRight });

    // The walk through all four tabs, by finger and trackpad, on a phone and with two panes side by side.
    const tabs = fs.readFileSync(path.join(__dirname, 'webkit-tabs.js'), 'utf8');
    for (const viewport of [{ width: 390, height: 844, hasTouch: true, isMobile: true }, { width: 1280, height: 800 }]) {
      const p = await browser.newPage();
      p.on('pageerror', (e) => check('no script error', false, e.message));
      await p.setViewport(viewport);
      await p.goto(base, { waitUntil: 'load' });
      for (const [what, ok, detail] of await p.evaluate(`(async () => {${tabs}\n})()`)) check(what, ok, detail);
      await p.close();
    }
    await page.bringToFront();

    // 8. Portrait <-> Landscape rotation stability (#5212): no text-size inflation, no stale portrait --screen-height,
    // phone layout stays active in landscape (844x390), and pinch-zoom remains enabled after rotating.
    const textAdjust = await page.evaluate(() => {
      const cs = getComputedStyle(document.documentElement);
      return { webkit: cs.webkitTextSizeAdjust || '', std: cs.textSizeAdjust || '' };
    });
    check('html disables iOS rotation text inflation (text-size-adjust: 100%)',
      textAdjust.webkit === '100%' || textAdjust.std === '100%', textAdjust);

    // Seed stale portrait --screen-height + zoomed scale, then rotate portrait (390x844) -> landscape (844x390).
    await page.evaluate(() => {
      document.documentElement.style.setProperty('--screen-height', '844px');
      document.documentElement.style.setProperty('--screen-top', '24px');
      window.__setZoom(1.8, false);
    });
    await page.setViewport({ width: 844, height: 390, hasTouch: true, isMobile: true });
    await page.evaluate(() => window.dispatchEvent(new Event('orientationchange')));
    await pause(100);
    await page.evaluate(() => window.__setZoom(1));
    await pause(350);
    const landscape = await page.evaluate(() => {
      const rootStyle = document.documentElement.style;
      const layout = document.querySelector('.layout').getBoundingClientRect();
      const vp = document.querySelector('meta[name="viewport"]')?.getAttribute('content') || '';
      const search = document.querySelector('#search').getBoundingClientRect();
      return {
        screenH: rootStyle.getPropertyValue('--screen-height'),
        screenTop: rootStyle.getPropertyValue('--screen-top'),
        layoutH: Math.round(layout.height),
        layoutW: Math.round(layout.width),
        innerW: window.innerWidth,
        innerH: window.innerHeight,
        overflowX: document.documentElement.scrollWidth > window.innerWidth,
        searchW: Math.round(search.width),
        vp,
      };
    });
    check('rotating portrait->landscape clears stale --screen-height/--screen-top, keeps compact phone layout, zero overflow, and keeps pinch-zoom enabled',
      !landscape.screenH && !landscape.screenTop
      && Math.abs(landscape.layoutH - landscape.innerH) <= 2
      && !landscape.overflowX
      && landscape.searchW <= 48
      && !/maximum-scale|user-scalable=no/.test(landscape.vp),
      landscape);

    // Rotate back landscape (844x390) -> portrait (390x844) and verify clean portrait geometry.
    await page.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
    await page.evaluate(() => window.dispatchEvent(new Event('orientationchange')));
    await pause(350);
    const backPortrait = await page.evaluate(() => {
      const rootStyle = document.documentElement.style;
      const layout = document.querySelector('.layout').getBoundingClientRect();
      return {
        screenH: rootStyle.getPropertyValue('--screen-height'),
        layoutH: Math.round(layout.height),
        innerH: window.innerHeight,
        overflowX: document.documentElement.scrollWidth > window.innerWidth,
      };
    });
    check('rotating landscape->portrait restores full portrait height with zero overflow',
      !backPortrait.screenH && Math.abs(backPortrait.layoutH - backPortrait.innerH) <= 2 && !backPortrait.overflowX,
      backPortrait);

    // 9. Opening the iPhone keyboard shrinks height below width (e.g. 390x334) without changing width:
    // must NOT be mistaken for landscape rotation, and must keep #msg-input visible above the keyboard (#5230).
    await page.evaluate(() => {
      // Simulate iOS Safari keyboard opening: visualViewport.height drops to 334 while innerWidth stays 390.
      const vv = window.visualViewport;
      if (vv) {
        let vh = 844, vt = 0;
        Object.defineProperty(vv, 'height', { get: () => vh, configurable: true });
        Object.defineProperty(vv, 'offsetTop', { get: () => vt, configurable: true });
        window.__setVV = (h, top = 0) => { vh = h; vt = top; vv.dispatchEvent(new Event('resize')); };
      }
      fitScreen();
      window.__setVV(334, 0);
    });
    await pause(50);
    const kbState1 = await page.evaluate(() => {
      const r = document.querySelector('#msg-input').getBoundingClientRect();
      return {
        screenH: document.documentElement.style.getPropertyValue('--screen-height'),
        foot: document.documentElement.style.getPropertyValue('--foot'),
        inputTop: Math.round(r.top),
        inputBottom: Math.round(r.bottom),
      };
    });
    // Also test when window.innerHeight itself drops below innerWidth (390x334) — must NOT trigger onRotate()!
    await page.setViewport({ width: 390, height: 334, hasTouch: true, isMobile: true });
    await page.evaluate(() => { window.__setVV(334, 0); });
    await pause(350);
    const kbState2 = await page.evaluate(() => {
      const r = document.querySelector('#msg-input').getBoundingClientRect();
      return {
        screenH: document.documentElement.style.getPropertyValue('--screen-height'),
        foot: document.documentElement.style.getPropertyValue('--foot'),
        inputTop: Math.round(r.top),
        inputBottom: Math.round(r.bottom),
      };
    });
    check('opening iPhone keyboard (height < width, same width) keeps compose input visible above keyboard and never triggers false rotation',
      kbState1.screenH === '334px' && kbState1.foot === '0px' && kbState1.inputTop >= 0 && kbState1.inputBottom <= 334
      && kbState2.screenH === '334px' && kbState2.foot === '0px' && kbState2.inputTop >= 0 && kbState2.inputBottom <= 334,
      { kbState1, kbState2 });
  } finally {
    await browser.close();
  }
  process.exit(failed);
})();
