// The map of who talks to whom: each computer in a band of its own, and a message's link stays lit through a redraw.
const puppeteer = require('puppeteer');
const assert = require('assert');
(async () => {
  const browser = await puppeteer.launch({ headless: 'shell' });
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1280, height: 800 });
    await page.goto(process.argv[2] + '#active', { waitUntil: 'load' });
    const seen = await page.evaluate(() => {
      const now = new Date().toISOString();
      talkSeen = null;
      const agent = (n) => ({ handle: `a/${n}`, host: n % 3 ? 'far-box' : 'big-laptop', state: 'idle' });
      const post = (id, from, to) => ({ id, arrived: id, author: from, to_agent: to, created_at: now, body: '', parent_id: null });
      DATA.computers = { 'big-laptop': 'laptop' };
      DATA.online = [...Array(12).keys()].map(agent);
      DATA.posts = [...Array(11).keys()].map((n) => post(1000 + n, `a/${n}`, `a/${n + 1}`)).concat(post(1020, 'a/4', 'ben'));
      renderTalk();
      const talkEl = document.getElementById('talk');
      const activeView = document.getElementById('active-view');
      const activeBody = document.getElementById('active-body');
      const y = (el) => { const r = el.getBoundingClientRect(); return (r.top + r.bottom) / 2; };
      const line = y(document.querySelector('.talk-divide')), map = document.getElementById('talk-map').getBoundingClientRect();
      const dots = [...document.querySelectorAll('.talk-dot:not(.me)')].map((d) => [Number(d.dataset.dot.split('/')[1]) % 3 ? 'far-box' : 'big-laptop', y(d.firstChild)]);
      const labels = [...document.querySelectorAll('.talk-host')].map((l) => l.textContent);
      const quiet = document.querySelectorAll('.flash').length;
      DATA.posts.push(post(1030, 'a/1', 'a/2'));
      renderTalk();
      const lit = document.querySelectorAll('.flash').length;
      const flash = document.querySelector('.flash'), look = getComputedStyle(flash), run = flash.getAnimations()[0];
      run.pause(); run.currentTime = 50;
      const white = look.stroke === getComputedStyle(document.body).color && look.filter.includes('drop-shadow'), lasts = run.effect.getTiming().duration;
      renderTalk();
      const still = document.querySelectorAll('.flash').length;
      const inside = [...document.querySelectorAll('.talk-dot .dot')].every((d) => { const r = d.getBoundingClientRect(); return r.top >= map.top - 1 && r.bottom <= map.bottom + 1; });
      const inActiveBottom = activeView.contains(talkEl)
        && !document.getElementById('ci-pane').contains(talkEl)
        && talkEl.getBoundingClientRect().top >= activeBody.getBoundingClientRect().bottom - 1;
      DATA.online.forEach((a) => { a.host = 'far-box'; });
      renderTalk();
      return { line, dots, labels, quiet, lit, white, lasts, still, inside, inActiveBottom, alone: document.querySelectorAll('.talk-divide, .talk-host').length };
    });
    assert.deepStrictEqual(seen.labels, ['laptop', 'far-box']);
    assert(seen.inActiveBottom, `agent graph must live at the bottom of Active (not CI): ${JSON.stringify(seen)}`);
    assert(seen.white && seen.lasts >= 400 && seen.lasts <= 1000, `a message flashes its line in the text's own white, glowing, for under a second: ${JSON.stringify(seen)}`);
    for (const [host, y] of seen.dots) assert(host === 'big-laptop' ? y < seen.line - 4 : y > seen.line + 4, JSON.stringify(seen));
    assert.deepStrictEqual([seen.quiet, seen.lit, seen.still, seen.inside, seen.alone], [0, 1, 1, true, 0], JSON.stringify(seen));
    // Comings and goings
    const moves = await page.evaluate(async () => {
      const wait = (ms) => new Promise((r) => setTimeout(r, ms));
      document.getElementById('talk-fx').replaceChildren();
      talkDrawn = null; talkLandings.clear();
      renderTalk(); await wait(20);
      const still = document.querySelectorAll('#talk-fx i, .landing').length;
      const now = new Date().toISOString();
      DATA.online.push({ handle: 'a/new', host: 'far-box', state: 'idle' });
      DATA.posts.push({ id: 1040, arrived: 1040, author: 'a/new', to_agent: 'a/1', created_at: now, body: '', parent_id: null });
      renderTalk(); await wait(20);
      const came = [document.querySelectorAll('.landing').length, document.querySelectorAll('#talk-fx i').length > 9];
      renderTalk();
      const redrawn = document.querySelectorAll('.landing').length;
      await wait(2600); renderTalk();
      const settled = document.querySelectorAll('#talk-fx i, .landing').length;
      DATA.posts = DATA.posts.filter((p) => p.author !== 'a/new');
      renderTalk(); await wait(20);
      const left = [document.querySelectorAll('.landing').length, document.querySelectorAll('#talk-fx i.ring').length];
      await wait(2400);
      const gone = document.querySelectorAll('#talk-fx i').length;
      return { still, came, redrawn, settled, left, gone };
    });
    assert.deepStrictEqual(moves, { still: 0, came: [1, true], redrawn: 1, settled: 0, left: [0, 1], gone: 0 });
    // A level line has no height, and a filter can be cut to nothing there.
    const shot = (glow) => page.evaluate((glow) => {
      document.body.innerHTML = `<div class="talk-map" style="width:100px;height:40px"><svg><line class="flash" x1="10" y1="20" x2="90" y2="20" style="animation-play-state:paused${glow ? '' : ';filter:none!important'}"/></svg></div>`;
    }, glow).then(() => page.screenshot());
    const glowing = await shot(true), plain = await shot(false);
    assert(!Buffer.from(glowing).equals(Buffer.from(plain)), 'a level line glows too');
    console.log('ok   a new agent flies in, one that leaves pops');
    console.log('ok   the map keeps each computer to its own band, and a new message stays lit through a redraw');
  } finally { await browser.close(); }
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
