// The one way a test opens Chrome. Chrome plays to a sound device of its own: a check of a page must pass on a Mac
// whose sound service is stuck, and must never make a sound. Muting alone still opens the Mac's device.
const puppeteer = require('puppeteer');
const fs = require('fs');
const os = require('os');
const path = require('path');
const QUIET = ['--disable-audio-output', '--disable-features=WebUSB,WebHID,UsbDeviceDetection'];
// Chrome with no screen on Linux says its pointer is none and it cannot hover; a Mac's says mouse. Say mouse there too.
const MOUSE = process.platform === 'linux' ? ['--blink-settings=primaryPointerType=4,availablePointerTypes=4,primaryHoverType=2,availableHoverTypes=2'] : [];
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
// Where Chrome is: the one Puppeteer installed, or else a Chromium of the computer itself (ops has only a snap one).
// A snap Chromium cannot use Puppeteer's headless shell mode, nor a profile in /tmp or a hidden folder: it gets one in a plain folder of home.
function findChrome() {
  if (process.env.PUPPETEER_EXECUTABLE_PATH) return {};
  try { if (fs.existsSync(puppeteer.executablePath())) return {}; } catch (e) { /* not installed: look further */ }
  for (const exe of ['/usr/bin/chromium-browser', '/usr/bin/chromium', '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable']) {
    if (!fs.existsSync(exe)) continue;
    const base = path.join(os.homedir(), 'chromium-test-profiles');
    fs.mkdirSync(base, { recursive: true });
    for (const old of fs.readdirSync(base)) { // what an interrupted run left, over an hour old
      try { if (Date.now() - fs.statSync(path.join(base, old)).mtimeMs > 3600e3) fs.rmSync(path.join(base, old), { recursive: true, force: true }); } catch (e) { /* in use */ }
    }
    return { executablePath: exe, headless: true, userDataDir: fs.mkdtempSync(path.join(base, 'p-')) };
  }
  return {};
}
exports.launch = async ({ args = [], ...options } = {}) => {
  const found = findChrome();
  const browser = await puppeteer.launch({
    headless: 'shell', ...found, ...options, args: [...QUIET, ...MOUSE, ...(process.env.BOARD_TEST_NO_SANDBOX ? ['--no-sandbox'] : []), ...args],
  });
  // Gone when Chrome's process is: removing it while Chrome still writes leaves a few files.
  if (found.userDataDir) browser.process()?.once('exit', () => { try { fs.rmSync(found.userDataDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }); } catch (e) { /* swept at the next launch */ } });
  // Full headless Chrome (the snap Chromium on ops) can wait forever to capture a tab that is not in front while other
  // tabs paint: one capture at a time, of the tab brought to front.
  let capturing = Promise.resolve();
  const frontShot = (page) => {
    const screenshot = page.screenshot.bind(page);
    page.screenshot = (...a) => { const shot = capturing.then(() => page.bringToFront()).then(() => screenshot(...a)); capturing = shot.catch(() => {}); return shot; };
    return page;
  };
  const newPage = browser.newPage.bind(browser);
  browser.newPage = async (...a) => frontShot(pressWhatIsThere(await newPage(...a)));
  return browser;
};
