// The one way a test opens Chrome. Chrome plays to a sound device of its own: a check of a page must pass on a Mac
// whose sound service is stuck, and must never make a sound. Muting alone still opens the Mac's device.
const puppeteer = require('puppeteer');
const QUIET = ['--disable-audio-output', '--disable-features=WebUSB,WebHID,UsbDeviceDetection'];
// The page draws parts of itself again on every live poll. A press that found its button just before that goes to the new
// one; the error comes before the mouse goes down, so nothing is pressed twice. A button that stays unpressable still fails.
const REPLACED = /detached|No element found|not clickable/;
function pressWhatIsThere(page) {
  const click = page.click.bind(page);
  page.click = async (...args) => {
    for (let tries = 5; ; tries--) {
      try { return await click(...args); } catch (e) { if (!tries || !REPLACED.test(e.message)) throw e; }
      await new Promise((again) => setTimeout(again, 50));
    }
  };
  return page;
}
exports.launch = async ({ args = [], ...options } = {}) => {
  const browser = await puppeteer.launch({
    headless: 'shell', ...options, args: [...QUIET, ...(process.env.BOARD_TEST_NO_SANDBOX ? ['--no-sandbox'] : []), ...args],
  });
  const newPage = browser.newPage.bind(browser);
  browser.newPage = async (...a) => pressWhatIsThere(await newPage(...a));
  return browser;
};
