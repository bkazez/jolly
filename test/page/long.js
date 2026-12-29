// A long room draws its newest messages only, more as he scrolls up, and post numbers are links that say where.
const puppeteer = require('puppeteer');
const base = process.argv[2];
let failed = 0;
const check = (label, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${label}${ok ? '' : `: ${JSON.stringify(detail)}`}`); if (!ok) failed = 1; };
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

(async () => {
  const browser = await puppeteer.launch({ headless: 'shell' });
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport({ width: 390, height: 844, isMobile: true, hasTouch: true });
    await page.goto(base, { waitUntil: 'load' });
    const look = () => page.evaluate(() => ({
      open: state.room, drawn: document.querySelectorAll('#msgs > li').length, last: document.querySelector('#msgs > li:last-child').textContent,
      top: document.querySelector('#msgs > li').dataset.id }));
    await page.evaluate(() => openRoom('long', { type: false })); await pause(400);
    const first = await look();
    check('a long room opens on its newest sixty', first.drawn === 60 && /line 150/.test(first.last), first);
    const where = (id) => page.evaluate((i) => Math.round(document.querySelector(`#msgs [data-id="${i}"]`).getBoundingClientRect().top), id);
    await page.evaluate(() => { document.querySelector('#stream').scrollTop = 1200; }); await pause(300);
    const before = await where(first.top);
    await page.evaluate(() => { document.querySelector('#stream').scrollTop -= 500; }); await pause(500);
    const more = await look(), after = await where(first.top);
    check('scrolling up brings earlier ones, and what he reads stays put', more.drawn > 60 && Math.abs(after - before - 500) < 3, { more, before, after });
    await page.evaluate(() => openRoom('team', { type: false })); await pause(300);
    const links = await page.evaluate(() => [...document.querySelectorAll('#msgs [data-go], #msgs [data-room-link]')].map((a) => a.textContent));
    check('a post number names its room and time, a room is a link, a ticket is left alone',
      links.some((t) => /^#long \d\d:\d\d$/.test(t)) && links.includes('#hall') && /arc#7 and #99999/.test(await page.evaluate(() => document.querySelector('#msgs').textContent)), links);
    await page.evaluate(() => [...document.querySelectorAll('#msgs [data-go]')].find((a) => /^#long/.test(a.textContent)).click()); await pause(600);
    const there = await page.evaluate(() => { const li = [...document.querySelectorAll('#msgs > li')].find((l) => /line 5\b/.test(l.textContent)), b = li && li.getBoundingClientRect(); return { open: state.room, seen: !!b && b.top >= 0 && b.top < innerHeight }; });
    check('the link opens that room at that message, however far back', there.open === 'long' && there.seen, there);
    await page.evaluate(() => { state.room = 'long'; shownIn = ''; const t = performance.now(); render(false); window.took = performance.now() - t; });
    check('leaving and coming back starts from the newest again', (await look()).drawn === 60, await look());
    // Backticked `#<id>` and `#room` become clickable links, while `Order `#53`` stays code, and delivered posts render the .delivered-gem badge (#5666)
    const gemAndRefs = await page.evaluate(() => {
      const target = DATA.posts.find((p) => p.channel === 'long' && /line 5\b/.test(p.body));
      const nextId = Math.max(...DATA.posts.map((p) => p.id)) + 1;
      const at = new Date().toISOString();
      DATA.posts.push(
        { id: nextId, arrived: nextId, author: 'worker/a', to_agent: 'ben', channel: 'team', tags: 'delivered', delivered_orders: [{ id: 81, title: 'Honest ETA' }], created_at: at, title: '', status: 'open', parent_id: null, body: `Finished: see \`#${target.id}\` in \`#long\` (Order \`#53\`, \`arc#7\`).` },
        { id: nextId + 1, arrived: nextId + 1, author: 'worker/a', to_agent: 'ben', channel: 'team', tags: '', created_at: at, title: '', status: 'open', parent_id: null, body: 'Regular chat reply.' },
      );
      openRoom('team', { type: false });
      const delivLi = document.querySelector(`#msgs [data-id="${nextId}"]`);
      const chatLi = document.querySelector(`#msgs [data-id="${nextId + 1}"]`);
      const delivCS = delivLi ? getComputedStyle(delivLi) : null;
      const delivRect = delivLi ? delivLi.getBoundingClientRect() : null;
      const chatRect = chatLi ? chatLi.getBoundingClientRect() : null;
      return {
        targetId: target.id,
        delivHasClass: !!delivLi?.classList.contains('is-delivered'),
        delivHasGem: !!delivLi?.querySelector('.delivered-gem'),
        chatHasGem: !!chatLi?.querySelector('.delivered-gem'),
        delivBoxShadow: delivCS?.boxShadow || '',
        delivBorderLeftWidth: delivCS?.borderLeftWidth || '',
        delivBg: delivCS?.backgroundColor || '',
        delivMatchesHruleWidth: !!(delivRect && chatRect
          && Math.abs(delivRect.left - chatRect.left) < 0.5
          && Math.abs(delivRect.right - chatRect.right) < 0.5),
        backtickPostLink: !!delivLi?.querySelector(`[data-go="${target.id}"]`),
        backtickRoomLink: !!delivLi?.querySelector('[data-room-link="long"]'),
        orderCodeKept: [...(delivLi?.querySelectorAll('code') || [])].map((c) => c.textContent),
      };
    });
    check('backticked post/room refs are clickable while Order #53 stays code, and delivered posts show the Done gem (bidirectional)',
      gemAndRefs.delivHasClass && gemAndRefs.delivHasGem && !gemAndRefs.chatHasGem
      && gemAndRefs.backtickPostLink && gemAndRefs.backtickRoomLink
      && gemAndRefs.orderCodeKept.includes('#53') && gemAndRefs.orderCodeKept.includes('arc#7'),
      gemAndRefs);
    check('delivered post uses a subtle bg fill flush with the hrule (zero left accent bar or horizontal overhang)',
      gemAndRefs.delivBoxShadow === 'none'
      && gemAndRefs.delivBorderLeftWidth === '0px'
      && gemAndRefs.delivBg !== 'rgba(0, 0, 0, 0)' && gemAndRefs.delivBg !== 'transparent'
      && gemAndRefs.delivMatchesHruleWidth,
      gemAndRefs);
    await page.setViewport({ width: 1280, height: 900 });
    const desktopDeliv = await page.evaluate(() => {
      const nextId = Math.max(...DATA.posts.map((p) => p.id)) + 1;
      if (!document.querySelector('#msgs > li.is-delivered')) {
        const at = new Date().toISOString();
        DATA.posts.push(
          { id: nextId, arrived: nextId, author: 'worker/a', to_agent: 'ben', channel: 'team', tags: 'delivered', delivered_orders: [{ id: 81, title: 'Honest ETA' }], created_at: at, title: '', status: 'open', parent_id: null, body: 'Finished on desktop.' },
          { id: nextId + 1, arrived: nextId + 1, author: 'worker/a', to_agent: 'ben', channel: 'team', tags: '', created_at: at, title: '', status: 'open', parent_id: null, body: 'Regular desktop reply.' },
        );
        openRoom('team', { type: false });
      }
      const delivLi = document.querySelector('#msgs > li.is-delivered');
      const chatLi = document.querySelector('#msgs > li:not(.is-delivered)');
      const d = delivLi?.getBoundingClientRect();
      const c = chatLi?.getBoundingClientRect();
      const cs = delivLi ? getComputedStyle(delivLi) : null;
      return {
        boxShadow: cs?.boxShadow || '',
        borderLeftWidth: cs?.borderLeftWidth || '',
        padLeft: cs ? parseFloat(cs.paddingLeft) : 0,
        padRight: cs ? parseFloat(cs.paddingRight) : 0,
        leftDiff: d && c ? Math.abs(d.left - c.left) : 999,
        rightDiff: d && c ? Math.abs(d.right - c.right) : 999,
      };
    });
    check('delivered post stays flush with hrule on desktop with clean horizontal inset so times never touch edge',
      desktopDeliv.boxShadow === 'none' && desktopDeliv.borderLeftWidth === '0px'
      && desktopDeliv.padLeft >= 10 && desktopDeliv.padRight >= 10
      && desktopDeliv.leftDiff < 0.5 && desktopDeliv.rightDiff < 0.5,
      desktopDeliv);

    // Mobile 390x844: message header stays inline horizontal (never column/block stacked) and Done pill fits content with tight balanced padding (#5810)
    await page.setViewport({ width: 390, height: 844 });
    const mobileHeader = await page.evaluate(() => {
      const parentPost = DATA.posts.find((p) => p.channel === 'team') || DATA.posts[0];
      const nextId = Math.max(...DATA.posts.map((p) => p.id)) + 1;
      const at = new Date().toISOString();
      DATA.posts.push(
        { id: nextId, arrived: nextId, author: 'fix-tab', to_agent: 'ben', channel: 'team', tags: 'delivered', delivered_orders: [{ id: 102, title: 'Mobile header' }], created_at: at, title: '', status: 'open', parent_id: parentPost.id, body: 'Delivered reply on mobile.' },
        { id: nextId + 1, arrived: nextId + 1, author: 'absurdlyoptimized/super-long-worker-handle', to_agent: 'ben', channel: 'team', tags: 'delivered', delivered_orders: [{ id: 103, title: 'Long name' }], created_at: at, title: '', status: 'open', parent_id: parentPost.id, body: 'Long author name wraps cleanly.' },
      );
      openRoom('team', { type: false });
      const measure = (id) => {
        const li = document.querySelector(`#msgs [data-id="${id}"]`);
        const head = li.querySelector('.msg-head');
        const who = li.querySelector('.msg-who');
        const author = li.querySelector('.msg-author');
        const gem = li.querySelector('.delivered-gem');
        const gemSvg = gem.querySelector('svg');
        const gemTxt = gem.querySelector('span');
        const reEl = li.querySelector('.msg-re');
        const whoCS = getComputedStyle(who);
        const ar = author.getBoundingClientRect();
        const gr = gem.getBoundingClientRect();
        const sr = gemSvg.getBoundingClientRect();
        const tr = gemTxt.getBoundingClientRect();
        const rr = reEl.getBoundingClientRect();
        const midY = (r) => (r.top + r.bottom) / 2;
        return {
          flexDirection: whoCS.flexDirection,
          flexWrap: whoCS.flexWrap,
          sameLineAuthorGem: Math.abs(midY(ar) - midY(gr)) <= 4 && gr.left >= ar.right - 1,
          sameLineGemRe: Math.abs(midY(gr) - midY(rr)) <= 4 && rr.left >= gr.right - 1,
          gemW: Math.round(gr.width),
          gemLeftGap: Math.round((sr.left - gr.left) * 10) / 10,
          gemRightGap: Math.round((gr.right - tr.right) * 10) / 10,
          headOverflow: head.scrollWidth > head.clientWidth + 1,
          liOverflow: li.scrollWidth > li.clientWidth + 1,
        };
      };
      return {
        normal: measure(nextId),
        long: measure(nextId + 1),
        docOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
      };
    });
    check('mobile 390px message header stays horizontal inline (not stacked column) with compact, balanced Done pill (#5810)',
      mobileHeader.normal.flexDirection === 'row'
      && mobileHeader.normal.flexWrap === 'wrap'
      && mobileHeader.normal.sameLineAuthorGem
      && mobileHeader.normal.sameLineGemRe
      && mobileHeader.normal.gemW <= 76
      && mobileHeader.normal.gemRightGap >= 4 && mobileHeader.normal.gemRightGap <= 10
      && Math.abs(mobileHeader.normal.gemRightGap - mobileHeader.normal.gemLeftGap) <= 3
      && !mobileHeader.normal.headOverflow && !mobileHeader.normal.liOverflow
      && mobileHeader.long.gemW <= 76
      && mobileHeader.long.gemRightGap <= 10
      && !mobileHeader.long.headOverflow && !mobileHeader.long.liOverflow
      && !mobileHeader.docOverflow,
      mobileHeader);

    // Bottom Reply button on long messages only (bidirectional across short/long/share/responsive width, desktop + mobile, #6246)
    const ids = await page.evaluate(async () => {
      const post = async (author, body) => {
        const r = await fetch('/api/posts', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ board: 'team', author, body }),
        });
        return (await r.json()).id;
      };
      const shortBody = 'Short two-word note.';
      const mediumBody = 'Medium paragraph that wraps into enough lines on a narrow phone screen to cross the long-message height threshold, while remaining compact and under the threshold on a wide desktop viewport. '.repeat(3).trim();
      const longBody = Array.from({ length: 16 }, (_, i) => `Paragraph ${i + 1}: detailed status update covering verification metrics, room acoustics, and delivery checks.`).join('\n\n');
      const shortId = await post('worker/short', shortBody);
      const medId = await post('worker/med', mediumBody);
      const longId = await post('worker/long', longBody);
      await refresh(false);
      openRoom('team', { type: false });
      const sharePost = DATA.posts.find((p) => p.channel === 'team' && (p.attachments || []).length > 0);
      return { shortId, medId, longId, shareId: sharePost?.id || null };
    });

    const inspectBottomReply = (idsObj) => page.evaluate(({ shortId, medId, longId, shareId }) => {
      const read = (id) => {
        const li = document.querySelector(`#msgs [data-id="${id}"]`);
        const foot = li?.querySelector('.msg-foot');
        const btn = foot?.querySelector('.msg-reply-bottom');
        const body = li?.querySelector('.msg-body');
        const last = li?.querySelector('.att-list') || body;
        const br = btn ? btn.getBoundingClientRect() : null;
        const lr = last ? last.getBoundingClientRect() : null;
        const lir = li ? li.getBoundingClientRect() : null;
        const icon = btn?.querySelector('.reply-icon')?.getBoundingClientRect();
        const label = btn?.querySelector('span:last-child')?.getBoundingClientRect();
        const cs = btn ? getComputedStyle(btn) : null;
        return {
          hidden: foot ? foot.hidden : true,
          w: br ? Math.round(br.width) : 0,
          h: br ? Math.round(br.height) : 0,
          gapAbove: br && lr ? Math.round(br.top - lr.bottom) : null,
          rightOverflow: br ? br.right > innerWidth + 0.5 : false,
          insideMsg: br && lir ? br.right <= lir.right + 0.5 : false,
          fontSize: cs?.fontSize || '',
          borderLeft: cs?.borderLeftWidth || '',
          iconLabelAligned: icon && label ? Math.abs(((icon.top + icon.bottom) / 2) - ((label.top + label.bottom) / 2)) <= 2 : false,
          contentH: body && lr ? Math.round(lr.bottom - body.getBoundingClientRect().top) : 0,
        };
      };
      return {
        short: read(shortId),
        med: read(medId),
        long: read(longId),
        share: shareId ? read(shareId) : null,
        docOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
      };
    }, ids);

    // Mobile 390x844
    await page.setViewport({ width: 390, height: 844, isMobile: true, hasTouch: true });
    await pause(120);
    const mobReply = await inspectBottomReply(ids);
    check('mobile 390px: short message hides bottom Reply; long message and share card show >=44px single-font-size bottom Reply with >=16px clearance and zero overflow (#6246)',
      mobReply.short.hidden && mobReply.short.h === 0
      && !mobReply.long.hidden && mobReply.long.w >= 44 && mobReply.long.h >= 44
      && mobReply.long.fontSize === '16px' && mobReply.long.borderLeft === '0px'
      && mobReply.long.gapAbove >= 16 && !mobReply.long.rightOverflow && mobReply.long.iconLabelAligned
      && (!mobReply.share || (!mobReply.share.hidden && mobReply.share.h >= 44 && mobReply.share.gapAbove >= 16))
      && !mobReply.docOverflow,
      mobReply);

    await page.evaluate((id) => {
      state.replyTo = null; state.replyCleared = false; renderReplyBanner();
      const btn = document.querySelector(`#msgs [data-id="${id}"] .msg-reply-bottom`);
      btn.scrollIntoView({ block: 'center' });
      btn.click();
    }, ids.longId);
    const mobClick = await page.evaluate(() => ({
      replyTo: state.replyTo,
      bannerHidden: document.getElementById('reply-bar').hidden,
      bannerText: document.getElementById('reply-bar').innerText,
      focused: document.activeElement?.id || '',
    }));
    check('mobile 390px: clicking bottom Reply targets that exact post, opens #reply-bar, and focuses #msg-input (#6246)',
      mobClick.replyTo?.id === ids.longId && mobClick.replyTo?.author === 'worker/long'
      && !mobClick.bannerHidden && mobClick.bannerText.includes(`#${ids.longId}`)
      && mobClick.focused === 'msg-input',
      mobClick);

    // Desktop 1280x900 (also verifies ResizeObserver hides bottom Reply on medium message that becomes short on wide viewport)
    await page.evaluate(() => { state.replyTo = null; state.replyCleared = false; renderReplyBanner(); document.getElementById('msg-input').blur(); });
    await page.setViewport({ width: 1280, height: 900, isMobile: false, hasTouch: false });
    await pause(150);
    const deskReply = await inspectBottomReply(ids);
    check('desktop 1280px: short & now-short medium messages hide bottom Reply; long message shows 14px bottom Reply with zero left border and clean alignment (#6246)',
      deskReply.short.hidden && deskReply.short.h === 0
      && !mobReply.med.hidden && deskReply.med.hidden
      && !deskReply.long.hidden && deskReply.long.h > 0
      && deskReply.long.fontSize === '14px' && deskReply.long.borderLeft === '0px'
      && deskReply.long.insideMsg && deskReply.long.iconLabelAligned
      && (!deskReply.share || !deskReply.share.hidden)
      && !deskReply.docOverflow,
      { mobMedHidden: mobReply.med.hidden, deskReply });

    await page.evaluate((id) => {
      const btn = document.querySelector(`#msgs [data-id="${id}"] .msg-reply-bottom`);
      btn.scrollIntoView({ block: 'center' });
      btn.click();
    }, ids.longId);
    const deskClick = await page.evaluate(() => ({
      replyTo: state.replyTo,
      bannerHidden: document.getElementById('reply-bar').hidden,
      bannerText: document.getElementById('reply-bar').innerText,
      focused: document.activeElement?.id || '',
    }));
    check('desktop 1280px: clicking bottom Reply targets that exact post, opens #reply-bar, and focuses #msg-input (#6246)',
      deskClick.replyTo?.id === ids.longId && deskClick.replyTo?.author === 'worker/long'
      && !deskClick.bannerHidden && deskClick.bannerText.includes(`#${ids.longId}`)
      && deskClick.focused === 'msg-input',
      deskClick);
  } finally { await browser.close(); }
  process.exit(failed);
})();
