// However the text box, the reply line or the keyboard changes the list's height, the newest message stays in view, and a line he scrolled back to does not move.
const puppeteer = require('puppeteer');
const base = process.argv[2];
let failed = 0;
const check = (label, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${label}${ok ? '' : `: ${JSON.stringify(detail)}`}`); if (!ok) failed = 1; };
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

(async () => {
  const browser = await puppeteer.launch({ headless: 'shell' });
  const run = async (screen, viewport) => {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport(viewport);
    await page.goto(base, { waitUntil: 'load' });
    const at = () => page.evaluate(() => { const s = document.querySelector('#stream'); return { gap: Math.round(s.scrollHeight - s.scrollTop - s.clientHeight), top: Math.round(s.scrollTop), height: s.clientHeight }; });
    const lines = async (n) => { for (let i = 0; i < n; i++) { await page.keyboard.type('more words'); await page.keyboard.down('Shift'); await page.keyboard.press('Enter'); await page.keyboard.up('Shift'); await pause(40); } await pause(150); };
    const empty = async () => { await page.evaluate(() => { const ta = document.querySelector('#msg-input'); ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true })); }); await pause(400); };
    const back = async (px) => { await page.evaluate((d) => { const s = document.querySelector('#stream'); s.scrollTop = s.scrollHeight - s.clientHeight - d; }, px); await pause(400); };
    await page.evaluate(() => openRoom('long', { type: false })); await pause(500);
    await page.focus('#msg-input');
    const start = await at(); await lines(6); const tall = await at();
    check(`${screen}: the list stays at the end while the text box grows`, start.gap < 3 && tall.height < start.height - 40 && tall.gap < 3, { start, tall });
    await empty(); const short = await at();
    check(`${screen}: and when it shrinks again`, short.height === start.height && short.gap < 3, { start, short });
    for (const px of [900, 60]) {
      await back(px); const before = await at(); await lines(6); const after = await at();
      check(`${screen}: ${px} px back, what he reads does not move`, after.height < before.height - 40 && Math.abs(after.top - before.top) < 2, { before, after });
      await empty();
    }
    await back(0); const plain = await at();
    await page.evaluate(() => { const p = DATA.posts.find((x) => x.channel === 'long'); state.replyTo = { id: p.id, author: p.author }; renderReplyBanner(); }); await pause(200);
    const reply = await at();
    check(`${screen}: the reply line keeps the end in view too`, reply.height < plain.height && reply.gap < 3, { plain, reply });
    await page.evaluate(() => { state.replyTo = null; state.replyCleared = false; renderReplyBanner(); }); await pause(200);

    // Order #231 (#7174): bidirectional scroll-on-write & scroll-on-send checks (scrolled up vs at bottom)
    // 1. Stale place.height === 0 while scrolled up: focusing + typing multi-line + @mention + sending must NEVER jump to bottom.
    await page.evaluate(() => { place.height = 0; place.top = 0; place.scrollHeight = 0; });
    await back(850);
    const beforeUp = await at();
    await page.evaluate(() => { document.getElementById('msg-input').blur(); });
    await pause(60);
    await page.click('#msg-input');
    await pause(80);
    const afterFocus = await at();
    check(`${screen}: focusing composer while scrolled up (even with uninitialized place) does not jump`, Math.abs(afterFocus.top - beforeUp.top) <= 2 && afterFocus.gap > 500, { beforeUp, afterFocus });

    // Type an @mention, pick from autocomplete menu, add multi-line text
    await page.keyboard.type('@te');
    await pause(120);
    const mentionPicked = await page.evaluate(() => {
      const opt = document.querySelector('#mention-menu [data-pick-mention]');
      if (!opt) return false;
      opt.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
      return document.getElementById('msg-input').value.includes('@');
    });
    await pause(80);
    await lines(4);
    const beforeSendUp = await at();
    check(`${screen}: picking @mention and typing multi-line while scrolled up stays put`, mentionPicked && Math.abs(beforeSendUp.top - beforeUp.top) <= 2 && beforeSendUp.gap > 500, { mentionPicked, beforeUp, beforeSendUp });

    // Submit message while scrolled up (note: @team cross-channel mention or normal room post)
    const msgUp = `scrolled-up-${screen}-${Date.now()}`;
    await page.evaluate((txt) => {
      const ta = document.getElementById('msg-input');
      ta.value = `Line 1\nLine 2\nLine 3\n${txt}`;
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    }, msgUp);
    await pause(120);
    const preSubmitUp = await at();
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/posts') && r.request().method() === 'POST' && r.ok()),
      page.evaluate(() => document.getElementById('compose-bar').requestSubmit()),
    ]);
    await pause(250);
    const afterSendUp = await at();
    const sentUpStored = await page.evaluate((txt) => DATA.posts.some((p) => p.body.includes(txt)), msgUp);
    check(`${screen}: sending a multi-line message while scrolled up never jumps to bottom`,
      sentUpStored && Math.abs(afterSendUp.top - preSubmitUp.top) <= 2 && afterSendUp.gap > 500,
      { sentUpStored, preSubmitUp, afterSendUp });

    // 2. Subtle edge case: scrolled up only 45px with #reply-bar open -> submitting hides #reply-bar & clears textarea, still must NOT jump to bottom
    await page.evaluate(() => {
      const p = DATA.posts.find((x) => x.channel === 'long');
      state.replyTo = { id: p.id, author: p.author, auto: false };
      renderReplyBanner();
    });
    await pause(150);
    await back(45);
    const preReplySend = await at();
    const msgReplyUp = `reply-45px-up-${screen}-${Date.now()}`;
    await page.evaluate((txt) => {
      const ta = document.getElementById('msg-input');
      ta.value = txt;
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    }, msgReplyUp);
    await pause(100);
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/posts') && r.request().method() === 'POST' && r.ok()),
      page.evaluate(() => document.getElementById('compose-bar').requestSubmit()),
    ]);
    await pause(250);
    const afterReplySend = await at();
    check(`${screen}: sending 45px scrolled up with reply bar open never flips to bottom`,
      Math.abs(afterReplySend.top - preReplySend.top) <= 2 && afterReplySend.gap >= 30,
      { preReplySend, afterReplySend });

    // 3. Clicking an author [data-agent] tag while scrolled up must NOT jump to bottom
    await back(700);
    const beforeAgentClick = await at();
    await page.evaluate(() => {
      const btn = document.querySelector('#msgs [data-agent]');
      if (btn) btn.click();
    });
    await pause(120);
    const afterAgentClick = await at();
    check(`${screen}: clicking author tag to mention while scrolled up stays put`,
      Math.abs(afterAgentClick.top - beforeAgentClick.top) <= 2 && afterAgentClick.gap > 400,
      { beforeAgentClick, afterAgentClick });
    await empty();

    // 4. Opposite direction (at bottom): typing and sending DOES follow to bottom so the new message is visible
    await back(0);
    const beforeSendBottom = await at();
    const msgBottom = `at-bottom-${screen}-${Date.now()}`;
    await page.evaluate((txt) => {
      const ta = document.getElementById('msg-input');
      ta.value = `Bottom line 1\nBottom line 2\n${txt}`;
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    }, msgBottom);
    await pause(150);
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/posts') && r.request().method() === 'POST' && r.ok()),
      page.evaluate(() => document.getElementById('compose-bar').requestSubmit()),
    ]);
    await pause(250);
    const afterSendBottom = await at();
    const lastBody = await page.evaluate(() => document.querySelector('#msgs > li:last-child')?.textContent || '');
    check(`${screen}: sending a message while already at bottom follows to bottom`,
      beforeSendBottom.gap < 3 && afterSendBottom.gap < 3 && lastBody.includes(msgBottom),
      { beforeSendBottom, afterSendBottom, lastBody: lastBody.slice(-80) });

    // A request the phone drops is sent again: the box stays empty and the board holds the message once.
    for (const lost of ['before the board has it', 'after the board has it']) {
      const words = `dropped ${lost} ${screen} ${Date.now()}`;
      const got = await page.evaluate(async (txt, reaches) => {
        const real = window.fetch; let tries = 0;
        window.fetch = async (url, how) => {
          if (url !== '/api/posts' || ++tries > 1) return real(url, how);
          if (reaches) await real(url, how);
          throw new TypeError('Load failed');
        };
        const ta = document.getElementById('msg-input');
        ta.value = txt; ta.dispatchEvent(new Event('input', { bubbles: true }));
        document.getElementById('compose-bar').requestSubmit();
        await new Promise((done) => setTimeout(done, 1500));
        window.fetch = real;
        const all = await (await real('/api/state')).json();
        return { tries, box: ta.value, onBoard: all.posts.filter((p) => p.body === txt).length, onPage: DATA.posts.filter((p) => p.body === txt).length };
      }, words, lost.startsWith('after'));
      check(`${screen}: a message whose request is lost ${lost} is sent again, once`, got.tries === 2 && !got.box && got.onBoard === 1 && got.onPage === 1, got);
      await empty();
    }

    // 5. Shorter window (e.g. mobile keyboard opening) keeps end when at bottom AND stays put when scrolled up
    await back(750);
    const beforeKbUp = await at();
    await page.setViewport({ ...viewport, height: viewport.height - 200 }); await pause(350);
    const afterKbUp = await at();
    check(`${screen}: shorter window while scrolled up keeps reading position`,
      Math.abs(afterKbUp.top - beforeKbUp.top) <= 2 && afterKbUp.gap > 400,
      { beforeKbUp, afterKbUp });
    await page.setViewport(viewport); await pause(350);
    await back(0);
    await page.setViewport({ ...viewport, height: viewport.height - 200 }); await pause(350);
    check(`${screen}: shorter window while at bottom keeps end in view`, (await at()).gap < 3, await at());
    await page.close();
  };
  try {
    await run('desktop', { width: 1280, height: 800 });
    await run('phone', { width: 390, height: 844, isMobile: true, hasTouch: true });
  } finally { await browser.close(); }
  process.exit(failed);
})();
