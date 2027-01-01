// sticky-checks.js in Chrome, phone and desktop; webkit-run.swift runs the same file in WebKit.
const { launch } = require('../quiet-chrome');
const fs = require('fs');
const path = require('path');
(async () => {
  const body = fs.readFileSync(path.join(__dirname, 'sticky-checks.js'), 'utf8');
  const browser = await launch();
  let failed = 0;
  try {
    const sizes = [{ width: 390, height: 844, hasTouch: true, isMobile: true }, { width: 1280, height: 800 }, { width: 900, height: 700 }];
    await Promise.all(['light', 'dark'].map(async (scheme) => { for (const viewport of sizes) {
      const page = await browser.newPage();
      await page.setViewport(viewport);
      await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: scheme }]);
      await page.goto(process.argv[2], { waitUntil: 'load' });
      for (const [what, ok, detail] of await page.evaluate(`(async () => {${body}\n})()`)) {
        console.log(`${ok ? 'ok  ' : 'FAIL'} ${scheme}, ${what}${ok ? '' : ` (${detail})`}`);
        if (!ok) failed = 1;
      }
      if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/ci-${scheme}-${viewport.width}.png` });
      if (process.env.SHOTS) {
        await page.evaluate(() => { openActive(); $('active-view').scrollTop = 900; });
        await page.screenshot({ path: `${process.env.SHOTS}/jobs-${scheme}-${viewport.width}.png` });
      }
      await page.close();
    } }));
  } finally { await browser.close(); }
  process.exit(failed);
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
