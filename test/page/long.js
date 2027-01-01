// A long room draws its newest messages only, more as he scrolls up, and post numbers are links that say where.
const { launch } = require('../quiet-chrome');
const base = process.argv[2];
let failed = 0;
const check = (label, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${label}${ok ? '' : `: ${JSON.stringify(detail)}`}`); if (!ok) failed = 1; };
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

(async () => {
  const browser = await launch();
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
        // A question for Ben is replied to in its answer row, which is always there (#531).
        const foot = li?.querySelector('.msg-foot, .att-answer');
        const btn = foot?.querySelector('[data-reply-id]');
        const body = li?.querySelector('.msg-body');
        const last = li?.querySelector('.att-list') || body;
        const br = btn ? btn.getBoundingClientRect() : null;
        const lr = last ? last.getBoundingClientRect() : null;
        const lir = li ? li.getBoundingClientRect() : null;
        const icon = btn?.querySelector('.reply-icon, svg')?.getBoundingClientRect();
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
    // Long text folds under #327 (Read more) and hides bottom Reply until expanded; tall share cards keep bottom Reply visible.
    const mobFolded = await inspectBottomReply(ids);
    const mobFoldedMore = await page.evaluate(({ longId }) => {
      const btn = document.querySelector(`#msgs [data-id="${longId}"] .msg-more`);
      return btn ? btn.textContent.trim() : '';
    }, ids);
    check('mobile 390px: folded long message shows Read more and hides bottom Reply while tall share card keeps bottom Reply (#327, #6246)',
      mobFolded.short.hidden && mobFolded.long.hidden && mobFoldedMore === 'Read more'
      && (!mobFolded.share || (!mobFolded.share.hidden && mobFolded.share.h >= 44 && mobFolded.share.gapAbove >= 16)),
      { mobFolded, mobFoldedMore });

    // Expand folded medium/long posts via Read more, then verify bottom Reply on mobile and ResizeObserver hide on desktop.
    await page.evaluate(({ medId, longId }) => {
      for (const id of [medId, longId]) {
        const btn = document.querySelector(`#msgs [data-id="${id}"] .msg-more`);
        if (btn && btn.getAttribute('aria-expanded') === 'false') btn.click();
      }
    }, ids);
    await pause(120);
    const mobReply = await inspectBottomReply(ids);
    check('mobile 390px: short message hides bottom Reply; expanded long message and share card show >=44px single-font-size bottom Reply with >=16px clearance and zero overflow (#6246)',
      mobReply.short.hidden && mobReply.short.h === 0
      && !mobReply.long.hidden && mobReply.long.w >= 44 && mobReply.long.h >= 44
      && mobReply.long.fontSize === '14px' && mobReply.long.borderLeft === '0px'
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
    // Changing isMobile in Puppeteer reloads the page; expand the long post on desktop to test its bottom Reply.
    await page.evaluate(({ longId }) => {
      const btn = document.querySelector(`#msgs [data-id="${longId}"] .msg-more`);
      if (btn && btn.getAttribute('aria-expanded') === 'false') btn.click();
    }, ids);
    await pause(120);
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

    // Order #197 / #6738: compact single-line reply bar + write reply while reading/scrolling parent post (desktop + mobile)
    const replyUxPosts = await page.evaluate(async () => {
      const post = async (author, body) => {
        const r = await fetch('/api/posts', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ board: 'team', author, body }),
        });
        return (await r.json()).id;
      };
      const longBody = Array.from({ length: 24 }, (_, i) => `Section ${i + 1}: detailed acoustic notes about fortepiano clarity, room decay, and balance checks so this post spans multiple screens.`).join('\n\n');
      const parentId = await post('continuo-reset-provenance-6476/resume-order', `@ben ${longBody}`);
      const newer1 = await post('overlord', 'Newer status note 1 after the long post.');
      const newer2 = await post('overlord', 'Newer status note 2 after the long post.');
      await refresh(false);
      openRoom('team', { type: false });
      return { parentId, newer1, newer2 };
    });

    const verifyReplyUx = async (label, viewport, mobile) => {
      await page.setViewport(viewport);
      await pause(120);
      await page.evaluate(() => {
        state.replyTo = null; state.replyCleared = false; renderReplyBanner();
        const ta = document.getElementById('msg-input');
        ta.value = ''; ta.dispatchEvent(new Event('input', { bubbles: true })); ta.blur();
        openRoom('team', { type: false });
      });
      await pause(150);

      // Scroll to top of the long parent post (not the bottom of the room), click Reply, verify NO jump & compact single-line bar
      const onReply = await page.evaluate((pid) => {
        const stream = document.getElementById('stream');
        const li = document.querySelector(`#msgs > .msg[data-id="${pid}"]`);
        const sr = stream.getBoundingClientRect();
        stream.scrollTop += (li.getBoundingClientRect().top - sr.top) - 8;
        notePlace();
        const beforeTop = Math.round(stream.scrollTop);
        li.querySelector('.msg-reply-btn').click();
        const afterTop = Math.round(stream.scrollTop);
        const rb = document.getElementById('reply-bar');
        const jump = document.getElementById('reply-jump');
        const cancel = document.getElementById('cancel-reply');
        const micOrSend = document.querySelector('#compose-bar #mic:not([hidden]), #compose-bar .send-btn:not([hidden])');
        const rbr = rb.getBoundingClientRect();
        const jr = jump.getBoundingClientRect();
        const cr = cancel.getBoundingClientRect();
        const mr = micOrSend ? micOrSend.getBoundingClientRect() : null;
        const liCS = getComputedStyle(li);
        return {
          beforeTop,
          afterTop,
          delta: Math.abs(afterTop - beforeTop),
          focused: document.activeElement?.id || '',
          bannerText: rb.innerText.trim(),
          hasVerbose: /Replying to/i.test(rb.innerText),
          rbH: Math.round(rbr.height),
          jumpH: Math.round(jr.height),
          cancelW: Math.round(cr.width),
          cancelH: Math.round(cr.height),
          horizGap: Math.round(cr.left - jr.right),
          vertGap: mr ? Math.round(mr.top - cr.bottom) : null,
          rbOverflow: rb.scrollWidth > rb.clientWidth + 1,
          isReplying: li.classList.contains('is-replying'),
          borderLeft: liCS.borderLeftWidth,
          boxShadow: liCS.boxShadow,
        };
      }, replyUxPosts.parentId);

      check(`${label}: tapping Reply on long post keeps reading position, highlights parent flush without left bar, and shows compact single-line indicator (#6738)`,
        onReply.delta <= 2
        && onReply.focused === 'msg-input'
        && !onReply.hasVerbose
        && onReply.bannerText.includes(`#${replyUxPosts.parentId}`)
        && !onReply.rbOverflow
        && onReply.rbH <= (mobile ? 46 : 36)
        && (!mobile || (onReply.jumpH >= 44 && onReply.cancelW >= 44 && onReply.cancelH >= 44 && onReply.horizGap >= 16 && onReply.vertGap >= 16))
        && onReply.isReplying && onReply.borderLeft === '0px' && onReply.boxShadow === 'none',
        onReply);

      // Scroll inside parent post while typing multi-line reply + incoming message arrives: position stays put!
      const whileTyping = await page.evaluate(async (pid) => {
        const stream = document.getElementById('stream');
        stream.scrollTop += 260;
        notePlace();
        const midTop = Math.round(stream.scrollTop);
        const ta = document.getElementById('msg-input');
        ta.value = 'Point 1: piano clarity sounds better.\nPoint 2: keep the hall decay.\nPoint 3: voice balance is right.';
        ta.dispatchEvent(new Event('input', { bubbles: true }));
        await new Promise((r) => setTimeout(r, 150));
        const afterTypeTop = Math.round(stream.scrollTop);
        // Simulate an incoming message from another agent while composing an explicit reply
        const nextId = Math.max(...DATA.posts.map((p) => p.id)) + 1;
        DATA.posts.push({
          id: nextId, arrived: nextId, author: 'overlord', to_agent: '', channel: 'team',
          tags: '', created_at: new Date().toISOString(), title: '', status: 'open',
          parent_id: null, body: 'Background agent update while Ben is replying.',
        });
        renderChat(activePosts(), false);
        await new Promise((r) => setTimeout(r, 120));
        const afterIncomingTop = Math.round(stream.scrollTop);
        // Scroll far away, then click #reply-jump -> returns to parent post WITHOUT blurring #msg-input
        stream.scrollTop = stream.scrollHeight;
        notePlace();
        document.getElementById('reply-jump').dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
        document.getElementById('reply-jump').click();
        const sr = stream.getBoundingClientRect();
        const lr = document.querySelector(`#msgs > .msg[data-id="${pid}"]`).getBoundingClientRect();
        const jumpVisible = lr.bottom > sr.top + 40 && lr.top < sr.bottom - 40;
        const stillFocused = document.activeElement?.id === 'msg-input';
        return { midTop, afterTypeTop, afterIncomingTop, jumpVisible, stillFocused };
      }, replyUxPosts.parentId);

      check(`${label}: scrolling parent post while typing + incoming message keeps scroll steady, and #reply-jump returns to parent without blurring composer (#6738)`,
        Math.abs(whileTyping.afterTypeTop - whileTyping.midTop) <= 2
        && Math.abs(whileTyping.afterIncomingTop - whileTyping.midTop) <= 2
        && whileTyping.jumpVisible && whileTyping.stillFocused,
        whileTyping);

      // Mobile keyboard-open viewport check (real 844->420 shrink): kb-open activates automatically on first open, waiting strip hides, textarea caps cleanly, and parent stream stays >=150px scrollable
      if (mobile) {
        await page.setViewport({ width: 390, height: 420, isMobile: true, hasTouch: true });
        await page.waitForFunction(() => document.documentElement.classList.contains('kb-open'), { timeout: 5000 }).catch(() => {});
        const kbState = await page.evaluate(() => {
          const ta = document.getElementById('msg-input');
          ta.value = Array.from({ length: 10 }, (_, i) => `Reply line ${i + 1} referencing the parent post above.`).join('\n');
          ta.dispatchEvent(new Event('input', { bubbles: true }));
          const stream = document.getElementById('stream');
          const ws = document.getElementById('ben-waiting-strip');
          return {
            kbOpen: document.documentElement.classList.contains('kb-open'),
            taH: Math.round(ta.getBoundingClientRect().height),
            streamH: stream.clientHeight,
            wsH: ws ? Math.round(ws.getBoundingClientRect().height) : 0,
            canScroll: stream.scrollHeight > stream.clientHeight + 40,
          };
        });
        await page.setViewport(viewport);
        await pause(120);
        check(`${label}: with keyboard open (420px) and 10-line reply, kb-open triggers automatically, textarea caps cleanly, waiting strip hides, and parent stream stays >=150px scrollable (#6738)`,
          kbState.kbOpen && kbState.wsH === 0 && kbState.taH <= 130 && kbState.streamH >= 150 && kbState.canScroll,
          kbState);
      }

      // Cancel reply clears indicator & highlight
      const afterCancel = await page.evaluate((pid) => {
        document.getElementById('cancel-reply').click();
        return {
          hidden: document.getElementById('reply-bar').hidden,
          stillReplying: !!document.querySelector(`#msgs > .msg[data-id="${pid}"]`)?.classList.contains('is-replying'),
        };
      }, replyUxPosts.parentId);
      check(`${label}: clicking × cancels reply and clears parent highlight (#6738)`,
        afterCancel.hidden && !afterCancel.stillReplying, afterCancel);
    };

    await verifyReplyUx('desktop 1280px', { width: 1280, height: 900, isMobile: false, hasTouch: false }, false);
    await verifyReplyUx('mobile 390px', { width: 390, height: 844, isMobile: true, hasTouch: true }, true);
  } finally { await browser.close(); }
  process.exit(failed);
})();
