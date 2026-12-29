// The gear: names for computers and the limits agents work under, saved as he changes them.
const puppeteer = require('puppeteer');
const assert = require('assert');
(async () => {
  const browser = await puppeteer.launch({ headless: 'shell' });
  try {
    for (const width of [1280, 390]) {
      const page = await browser.newPage();
      await page.setViewport({ width, height: 800, isMobile: width < 700, hasTouch: width < 700 });
      await page.goto(process.argv[2], { waitUntil: 'load' });
      const put = async (key, text) => {
        const saved = page.waitForResponse((r) => r.url().endsWith('/api/settings'));
        const refreshed = page.waitForResponse((r) => r.url().includes('/api/state') && r.status() === 200).catch(() => null);
        await page.$eval(`[data-key="${key}"]`, (el) => { el.focus(); el.select(); });
        await page.keyboard.press('Backspace');
        await page.keyboard.type(text);
        await page.keyboard.press('Tab');
        const r = await saved;
        if (r.ok()) await refreshed;
        await new Promise((res) => setTimeout(res, 150));
      };
      await page.click('#gear');
      const seen = await page.evaluate(() => {
        const box = $('settings').getBoundingClientRect(), g = $('gear').getBoundingClientRect(), s = $('search').getBoundingClientRect();
        return { fits: box.left >= 0 && box.right <= innerWidth && box.bottom <= innerHeight && $('settings').scrollWidth <= $('settings').clientWidth,
          whole: [...document.querySelectorAll('#settings label > span:first-child')].every((l) => l.scrollWidth <= l.clientWidth),
          level: innerWidth >= 1100
            ? Math.abs(box.right - g.right) <= 6
            : Math.abs($('gear').firstElementChild.getBoundingClientRect().right - document.querySelector('#compose-bar button:not([hidden])').getBoundingClientRect().right) <= 1,
          clear: g.left >= s.right - 1 && g.right <= innerWidth, tall: g.height, odd: /undefined|NaN/.test($('settings').innerHTML),
          computer: document.querySelector('#settings [data-key^="computer:"]').dataset.key, limits: document.querySelectorAll('#settings [type=number]').length, all: Object.keys(DATA.limits).length };
      });
      assert(seen.fits && seen.whole && seen.level && seen.clear && !seen.odd && seen.limits === seen.all && (width > 700 || seen.tall >= 44), JSON.stringify(seen));
      await put(seen.computer, 'laptop');
      await put('team', '4');
      const saved = await page.evaluate((key) => [computerName(key.slice(9)), DATA.limits.team.value, document.querySelector('.settings .wrong')], seen.computer);
      assert.deepStrictEqual(saved, ['laptop', 4, null]);
      await put('team', '99');
      assert.deepStrictEqual(await page.evaluate(() => [DATA.limits.team.value, document.querySelector('.settings .wrong').textContent]), [4, 'Between 1 and 10']);
      await put('team', '');
      await put(seen.computer, '');
      const back = await page.evaluate((key) => [computerName(key.slice(9)) === key.slice(9), DATA.limits.team.value, document.querySelector('[data-key=team]').value], seen.computer);
      assert.deepStrictEqual(back, [true, 3, '3']);
      await page.close();
    }
    console.log('ok   the gear names computers and changes limits, refuses a bad number, and an empty box brings the original back');
  } finally { await browser.close(); }
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
