// The one way a test opens Chrome. Chrome plays to a sound device of its own: a check of a page must pass on a Mac
// whose sound service is stuck, and must never make a sound. Muting alone still opens the Mac's device.
const puppeteer = require('puppeteer');
const QUIET = ['--disable-audio-output', '--disable-features=WebUSB,WebHID,UsbDeviceDetection'];
exports.launch = ({ args = [], ...options } = {}) => puppeteer.launch({
  headless: 'shell', ...options, args: [...QUIET, ...(process.env.BOARD_TEST_NO_SANDBOX ? ['--no-sandbox'] : []), ...args],
});
