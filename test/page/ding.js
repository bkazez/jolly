// The ding for a new message: no press and no ding may wait for the sound device on the page's own thread (#432).
const { launch } = require('../quiet-chrome');
let failed = 0;
const check = (what, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`); if (!ok) failed = 1; };
(async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport({ width: 375, height: 812, hasTouch: true, isMobile: true });
    await page.evaluateOnNewDocument(() => {
      window.contexts = 0;
      for (const name of ['AudioContext', 'webkitAudioContext']) window[name] = class { constructor() { window.contexts++; } };
    });
    await page.goto(process.argv[2]);
    await page.keyboard.press('Escape');
    check('Escape, which no browser takes as a press, leaves the ding for a real one', await page.evaluate(() => ding === null));
    await page.click('#active-tab');
    const pressed = await page.evaluate(() => ({ contexts: window.contexts, silent: !ding || ding.paused }));
    check('a press opens no sound device and makes no sound', pressed.contexts === 0 && pressed.silent, pressed);
    const rang = await page.evaluate(async () => {
      const ended = new Promise((res) => { ding.addEventListener('ended', () => res(true)); setTimeout(() => res(false), 8000); });
      await playDing();
      const started = !ding.paused;
      return { started, ended: await ended, seconds: ding.duration, contexts: window.contexts };
    });
    check('a ding after it plays to its end, still with no device opened by the page', rang.started && rang.ended && rang.contexts === 0 && Math.abs(rang.seconds - 0.3) < 0.01, rang);
    const sound = await page.evaluate(async () => {
      const v = new DataView(await (await fetch(ding.src)).arrayBuffer());
      const at = (from, to) => { let m = 0; for (let i = Math.round(from * 44100); i < to * 44100; i++) m = Math.max(m, Math.abs(v.getInt16(44 + i * 2, true)) / 32768); return m; };
      return { start: at(0, 0.0005), loudest: at(0, 0.3), end: at(0.285, 0.3) };
    });
    check('it swells from silence, stays quiet, and dies away without a click', sound.start < 0.02 && sound.loudest > 0.08 && sound.loudest < 0.13 && sound.end < 0.001, sound);
  } finally {
    await browser.close();
  }
  process.exit(failed);
})().catch((err) => { console.error(err); process.exit(1); });
