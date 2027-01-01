// webkit-code.js in Chrome: phone and desktop, light and dark.
const fs = require('fs'), path = require('path');
const puppeteer = require('puppeteer');
const body = fs.readFileSync(path.join(__dirname, 'webkit-code.js'), 'utf8');

(async () => {
  let failed = 0;
  const browser = await puppeteer.launch({ headless: 'shell', args: ['--disable-features=WebUSB,WebHID,UsbDeviceDetection'] });
  try {
    for (const [width, height, phone] of [[390, 844, true], [1440, 900, false]]) for (const value of ['light', 'dark']) {
      const page = await browser.newPage();
      page.on('pageerror', (e) => { failed = 1; console.log(`FAIL no script error: ${e.message}`); });
      await page.setViewport({ width, height, isMobile: phone, hasTouch: phone });
      await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value }]);
      await page.goto(process.argv[2], { waitUntil: 'load' });
      for (const [what, ok, detail] of await page.evaluate(`(async () => {${body}\n})()`)) {
        console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${detail})`}`);
        if (!ok) failed = 1;
      }
      await page.close();
    }
  } finally { await browser.close(); }
  process.exit(failed);
})();
