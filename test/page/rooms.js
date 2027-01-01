const { launch } = require('../quiet-chrome');
let failed = 0;
const check = (what, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}${ok ? '' : ` (${JSON.stringify(detail)})`}`); if (!ok) failed = 1; };
(async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
    await page.goto(process.argv[2]);
    const look = () => page.evaluate(() => {
      const visibleTabs = [...document.querySelectorAll('.topbar .nav-tab')]
        .filter((b) => !b.hidden && getComputedStyle(b).display !== 'none')
        .map((b) => ({ id: b.id, left: Math.round(b.getBoundingClientRect().left), height: Math.round(b.getBoundingClientRect().height) }))
        .sort((a, b) => a.left - b.left);
      return {
        topTabs: visibleTabs.map((t) => t.id),
        topTabGeom: visibleTabs,
        benTabHidden: !document.querySelector('#ben-tab') || document.querySelector('#ben-tab').hidden || getComputedStyle(document.querySelector('#ben-tab')).display === 'none',
        menuFirstRoom: document.querySelector('#rooms-list .room-btn[data-room]')?.dataset.room || '',
        rooms: [...document.querySelectorAll('.room-btn[data-room]')].map((b) => ({
          room: b.dataset.room,
          label: b.querySelector('.room-name')?.textContent.trim() || b.textContent.trim(),
          unread: b.querySelector('.unread')?.textContent.trim() || '',
        })),
        trigger: document.querySelector('#rooms-label').textContent.trim(),
        open: document.querySelector('#ben-tab')?.classList.contains('active')
          ? 'For you'
          : (document.querySelector('.room-btn.active')?.dataset.room || ''),
        text: document.querySelector('#msgs').innerText,
        banner: document.querySelector('#reply-bar').innerText,
        said: document.querySelector('#said').innerText,
        saidGo: document.querySelector('#said a[data-go]')?.dataset.go || '',
      };
    });
    const open = async (room) => {
      if (room === 'For you') {
        await page.click('#ben-tab');
        return;
      }
      await page.click('#rooms-trigger');
      await page.waitForFunction(() => document.querySelector('#rooms-menu').matches(':popover-open'));
      await page.click(`#rooms-menu .room-btn[data-room="${room}"]`);
    };
    let at = await look();
    check('mobile top bar puts @ben beside Rooms, Active, and CI and excludes @ben from Rooms picker (#331, #332)',
      !at.benTabHidden && JSON.stringify(at.topTabs) === JSON.stringify(['ben-tab', 'rooms-trigger', 'active-tab', 'ci-tab'])
      && at.topTabGeom.every((t) => t.height >= 44)
      && at.topTabGeom[0].left < at.topTabGeom[1].left && at.topTabGeom[1].left < at.topTabGeom[2].left && at.topTabGeom[2].left < at.topTabGeom[3].left
      && at.trigger === 'Rooms' && !at.rooms.some((r) => r.room === 'For you'), at);
    check('@ben is the view a new visit opens', at.open === 'For you', at);
    // Unread dot (same size as toolbar #active-dot) appears left of timestamp on unread messages on initial visit
    const initDots = await page.evaluate(() => {
      const tb = document.querySelector('#active-dot').getBoundingClientRect();
      const rows = [...document.querySelectorAll('#msgs .msg')].map((li) => {
        const d = li.querySelector('.unread-dot');
        const t = li.querySelector('.msg-time');
        const dr = d ? d.getBoundingClientRect() : null;
        const tr = t ? t.getBoundingClientRect() : null;
        return {
          id: li.dataset.id,
          hasDot: !!d,
          sameSize: !!dr && Math.abs(dr.width - tb.width) < 0.5 && Math.abs(dr.height - tb.height) < 0.5 && dr.width >= 6,
          leftOfTime: !!dr && !!tr && dr.right <= tr.left && Math.abs((dr.top + dr.bottom) / 2 - (tr.top + tr.bottom) / 2) <= 4,
        };
      });
      return { tbW: tb.width, tbH: tb.height, rows };
    });
    check('unread messages show an unread dot matching toolbar dot size to the left of the timestamp',
      initDots.rows.length >= 2 && initDots.rows.some((r) => r.hasDot && r.sameSize && r.leftOfTime),
      initDots);
    check('it holds what tags Ben in every room, says which room, and nothing between agents',
      /two pairs/.test(at.text) && /which hall/.test(at.text) && /#hall/.test(at.text) && !/bridge is yours|ours to settle/.test(at.text), at.text);
    check('what was read there is read in its room', at.rooms.every((r) => !r.unread), at.rooms);
    await open('team'); at = await look();
    check('opening a room via Rooms picker shows everything said in it and updates the trigger label',
      at.trigger === '#team' && /two pairs/.test(at.text) && /bridge is yours/.test(at.text) && !/which hall/.test(at.text), at);
    await open('For you');
    const homeRoomInit = await page.evaluate(() => DATA.home);
    // Typing in @ben WITHOUT clicking Reply must NEVER hijack parent_id onto an older unanswered/needs-reply post (#6746/#6748)
    await page.type('#msg-input', 'Fresh note without clicking reply');
    at = await look();
    const noAutoState = await page.evaluate(() => ({ replyTo: state.replyTo }));
    check('typing in @ben without clicking Reply previews Posting to home room and NEVER auto-targets an older needs-reply post (#6746/#6748)',
      noAutoState.replyTo === null && at.banner.includes(`Posting to #${homeRoomInit}`) && !/cy/.test(at.banner) && !/#hall/.test(at.banner),
      { noAutoState, banner: at.banner, homeRoomInit });
    const [sentFresh] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#compose-bar [type=submit]')]);
    const freshPost = await sentFresh.json();
    check('sending from @ben without clicking Reply creates a clean root post (parent_id null) in home room (#6746/#6748)',
      freshPost.channel === homeRoomInit && !freshPost.parent_id, freshPost);

    // Explicit Reply click on "which hall?" targets that exact post, routes to #hall, and threads cleanly
    const hallAskId = await page.evaluate(() => {
      const p = activePosts().find((x) => /which hall/.test(x.body));
      document.querySelector(`#msgs [data-id="${p.id}"] [data-reply-id]`).click();
      return p.id;
    });
    at = await look();
    check('clicking Reply in @ben shows compact indicator with post id, author, and room',
      at.banner.includes(`#${hallAskId}`) && /cy/.test(at.banner) && /#hall/.test(at.banner) && !/Replying to/i.test(at.banner), at.banner);
    await page.type('#msg-input', 'The big one');
    const [sent] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#compose-bar [type=submit]')]);
    const post = await sent.json(); at = await look();
    check('answering in @ben routes to that room, keeps the replied-to post visible in @ben (#5930), shows his reply like a normal message with #room link, and never flashes #said',
      post.channel === 'hall' && post.parent_id === hallAskId && at.open === 'For you' && /The big one/.test(at.text) && /which hall/.test(at.text)
      && !at.said && !!await page.$(`#msgs [data-id="${post.id}"] [data-go="${post.id}"]`), { post, at });

    // Explicit @room mention from @ben routes to that room as a root post instead of hijacking an unrelated unanswered thread (#4998).
    await page.type('#msg-input', '@hall check the room acoustics');
    at = await look();
    check('explicit @room mention in @ben previews Posting to #room',
      /Posting to #hall/.test(at.banner) && !/ann/.test(at.banner), at.banner);
    const [sentMention] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#compose-bar [type=submit]')]);
    const mentionPost = await sentMention.json(); at = await look();
    check('explicit @room mention from @ben posts as a root in #hall, keeps it visible in @ben like a normal message without flashing #said',
      mentionPost.channel === 'hall' && !mentionPost.parent_id && /two pairs/.test(at.text) && /check the room acoustics/.test(at.text) && !at.said
      && !!await page.$(`#msgs [data-id="${mentionPost.id}"] [data-go="${mentionPost.id}"]`),
      { mentionPost, at });
    await page.click(`#msgs [data-id="${mentionPost.id}"] [data-go="${mentionPost.id}"]`);
    at = await look();
    check('clicking the #room button on a sent message in @ben jumps straight to his post in that room',
      at.open === 'hall' && at.trigger === '#hall' && /check the room acoustics/.test(at.text) && !at.said, at);

    // Posting directly inside a normal room without clicking Reply creates a clean root post (never hijacking an older thread, #6746) and persists through refresh.
    await page.type('#msg-input', 'normal room direct post stays put');
    const [sentNormal] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#compose-bar [type=submit]')]);
    const normalPost = await sentNormal.json();
    await page.evaluate(() => refresh(false));
    at = await look();
    check('posting inside a normal room without clicking Reply creates a clean root post and stays visible after save and refresh (#6746)',
      normalPost.channel === 'hall' && !normalPost.parent_id && at.open === 'hall' && /normal room direct post stays put/.test(at.text) && !at.said, { normalPost, at });

    // Empty @ben: explicitly answering the last ask and posting twice keeps messages visible as normal messages without flashing #said (#5180, #5232).
    await open('For you');
    const teamAskId = await page.evaluate(() => {
      const p = activePosts().find((x) => /two pairs/.test(x.body));
      document.querySelector(`#msgs [data-id="${p.id}"] [data-reply-id]`).click();
      return p.id;
    });
    await page.type('#msg-input', 'Closing the last ask');
    const [sentLast] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#compose-bar [type=submit]')]);
    const lastPost = await sentLast.json(); at = await look();
    check('answering the last ask in @ben keeps it visible (#5930) and shows his message like a normal message with its room button',
      lastPost.channel === 'team' && lastPost.parent_id === teamAskId && !/No messages here yet\./.test(at.text) && /two pairs/.test(at.text)
      && /Closing the last ask/.test(at.text) && /#team/.test(at.text) && !at.said && !!await page.$(`#msgs [data-id="${lastPost.id}"] [data-go="${lastPost.id}"]`),
      { lastPost, at });

    await page.type('#msg-input', 'First standalone post from empty @ben');
    at = await look();
    const homeRoom = await page.evaluate(() => DATA.home);
    check('typing in empty @ben previews Posting to home room without flashing #said',
      at.banner.includes(`Posting to #${homeRoom}`) && !at.said, { homeRoom, at });
    const [sentEmpty1] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#compose-bar [type=submit]')]);
    const emptyPost1 = await sentEmpty1.json();

    await page.type('#msg-input', '@hall Second post from empty @ben');
    const [sentEmpty2] = await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/posts')), page.click('#compose-bar [type=submit]')]);
    const emptyPost2 = await sentEmpty2.json();
    await page.evaluate(() => refresh(false));
    at = await look();
    check('posting twice from empty @ben keeps both messages visible through refresh as normal messages with clickable room links and no #said flash',
      emptyPost1.channel === homeRoom && emptyPost2.channel === 'hall'
      && !/No messages here yet\./.test(at.text)
      && /First standalone post from empty @ben/.test(at.text)
      && /Second post from empty @ben/.test(at.text)
      && !at.said
      && !!await page.$(`#msgs [data-id="${emptyPost1.id}"] [data-go="${emptyPost1.id}"]`)
      && !!await page.$(`#msgs [data-id="${emptyPost2.id}"] [data-go="${emptyPost2.id}"]`),
      { emptyPost1, emptyPost2, at });
    await page.click(`#msgs [data-id="${emptyPost1.id}"] [data-go="${emptyPost1.id}"]`);
    at = await look();
    check('clicking a sent message room link in empty @ben jumps straight to that post in its room',
      at.open === homeRoom && at.trigger === `#${homeRoom}` && /First standalone post from empty @ben/.test(at.text) && !at.said,
      { homeRoom, at });

    await page.goto(`${process.argv[2]}#hall`); at = await look();
    check('room deep link #hall opens that room directly with his reply visible',
      at.open === 'hall' && at.trigger === '#hall' && /The big one/.test(at.text), at);
    await page.click('#rooms-trigger');
    await page.waitForFunction(() => document.querySelector('#rooms-menu').matches(':popover-open'));
    const mobileMenuGeometry = await page.evaluate(() => {
      const menu = document.querySelector('#rooms-menu');
      const scroll = menu.querySelector('.rooms-scroll');
      const btns = [...menu.querySelectorAll('.room-btn[data-room]')];
      const sr = scroll.getBoundingClientRect();
      const mr = menu.getBoundingClientRect();
      const visible = btns.filter((b) => {
        const r = b.getBoundingClientRect();
        return r.height >= 40 && r.bottom > sr.top && r.top < sr.bottom;
      }).length;
      return { scrollHeight: sr.height, menuHeight: mr.height, menuTop: mr.top, menuBottom: mr.bottom, total: btns.length, visible };
    });
    check('mobile Rooms sheet gives .rooms-scroll real height and shows room buttons inside viewport',
      mobileMenuGeometry.total > 0 && mobileMenuGeometry.scrollHeight >= 44 && mobileMenuGeometry.visible > 0
      && mobileMenuGeometry.menuTop >= 0 && mobileMenuGeometry.menuBottom <= 845,
      mobileMenuGeometry);

    // Zero flashing during background polls/renders while Rooms popup is open:
    // DOM nodes stay identical (no innerHTML wipe), zero childList mutations, popover stays open, and midAction() blocks reload.
    const pollStability = await page.evaluate(async () => {
      const menu = document.querySelector('#rooms-menu');
      const list = document.querySelector('#rooms-list');
      const head = menu.querySelector('.rooms-sheet-head');
      const beforeLis = [...list.children];
      const beforeBtns = [...list.querySelectorAll('.room-btn[data-room]')];
      let childMutations = 0;
      let toggleEvents = 0;
      const obs = new MutationObserver((recs) => {
        for (const r of recs) {
          if (r.type === 'childList' && (r.addedNodes.length || r.removedNodes.length)) childMutations++;
        }
      });
      obs.observe(list, { childList: true });
      obs.observe(head, { childList: true });
      const onToggle = () => { toggleEvents++; };
      menu.addEventListener('beforetoggle', onToggle);
      try {
        render(false);
        await refresh(false);
        // Simulate a timestamp tick on an existing room so fmtAgo changes without replacing DOM nodes
        const teamPost = (DATA.posts || []).find((p) => p.channel === 'team');
        if (teamPost) teamPost.created_at = new Date(Date.now() - 120000).toISOString();
        render(false);
      } finally {
        obs.disconnect();
        menu.removeEventListener('beforetoggle', onToggle);
      }
      const afterLis = [...list.children];
      const afterBtns = [...list.querySelectorAll('.room-btn[data-room]')];
      return {
        stillOpen: menu.matches(':popover-open'),
        midActionBlocksReload: midAction(),
        toggleEvents,
        childMutations,
        sameLiCount: beforeLis.length === afterLis.length && beforeLis.length > 0,
        sameLiNodes: beforeLis.length === afterLis.length && beforeLis.every((n, i) => n === afterLis[i]),
        sameBtnNodes: beforeBtns.length === afterBtns.length && beforeBtns.every((n, i) => n === afterBtns[i]),
      };
    });
    check('open Rooms popup never flashes, closes, or replaces DOM nodes across background refresh/render ticks (and blocks auto-reload)',
      pollStability.stillOpen && pollStability.midActionBlocksReload && pollStability.toggleEvents === 0
      && pollStability.childMutations === 0 && pollStability.sameLiCount && pollStability.sameLiNodes && pollStability.sameBtnNodes,
      pollStability);

    // Mobile Rooms top row: NO "Rooms" title — single row with search bar + Done, >=44px targets, >=16px gaps, 16px no-zoom font.
    await page.evaluate(() => {
      const has = (n) => (DATA.boards || []).some((b) => b.name === n);
      if (!has('continuo')) DATA.boards.push({ name: 'continuo', title: '', description: 'Mastering and room reverb engine' });
      if (!has('legato')) DATA.boards.push({ name: 'legato', title: '', description: 'Transit trip planner' });
      render(false);
    });
    const searchInit = await page.evaluate(() => {
      const head = document.querySelector('#rooms-menu .rooms-sheet-head');
      const box = document.querySelector('#rooms-search-box');
      const inp = document.querySelector('#rooms-search');
      const clr = document.querySelector('#rooms-search-clear');
      const closeBtn = document.querySelector('#rooms-close');
      const firstRow = document.querySelector('#rooms-list .room-btn[data-room]');
      const hr = head.getBoundingClientRect();
      const br = box.getBoundingClientRect();
      const ir = inp.getBoundingClientRect();
      const cr = closeBtn.getBoundingClientRect();
      const rr = firstRow.getBoundingClientRect();
      const cs = getComputedStyle(inp);
      const headText = head.textContent.trim();
      const headingEls = [...document.querySelectorAll('#rooms-menu h1, #rooms-menu h2, #rooms-menu h3')].length;
      return {
        headText,
        headingEls,
        hasTitleRooms: /\bRooms\b/i.test(headText),
        sameRow: Math.abs(ir.top - cr.top) <= 2 && Math.abs(ir.bottom - cr.bottom) <= 2 && hr.height <= 68,
        visible: ir.width >= 150 && ir.height >= 44,
        fontSize: parseFloat(cs.fontSize),
        clearHidden: clr.hidden,
        closeH: cr.height,
        closeW: cr.width,
        searchToDoneGap: Math.round(cr.left - ir.right),
        boxToDoneGap: Math.round(cr.left - br.right),
        rowGapFromInput: Math.round(rr.top - ir.bottom),
        rowGapFromDone: Math.round(rr.top - cr.bottom),
        rooms: [...document.querySelectorAll('#rooms-list .room-btn[data-room]')].map((b) => b.dataset.room),
      };
    });
    check('mobile Rooms popup has NO title — single top row with search bar + Done aligned, >=44px targets, >=16px gaps, >=16px font',
      !searchInit.hasTitleRooms && searchInit.headText === 'Done' && searchInit.headingEls === 0
      && searchInit.sameRow && searchInit.visible && searchInit.fontSize >= 16 && searchInit.clearHidden
      && searchInit.closeH >= 44 && searchInit.closeW >= 44
      && searchInit.searchToDoneGap >= 16 && searchInit.boxToDoneGap >= 16
      && searchInit.rowGapFromInput >= 16 && searchInit.rowGapFromDone >= 16
      && searchInit.rooms.includes('continuo') && searchInit.rooms.includes('legato'),
      searchInit);

    // Filter by name (case-insensitive + whitespace-trimmed), preserving surviving room DOM node identity
    const legatoBtnBeforeFilter = await page.evaluateHandle(() => document.querySelector('#rooms-list .room-btn[data-room="legato"]'));
    await page.click('#rooms-search');
    await page.keyboard.type('  LEG  ');
    const byName = await page.evaluate((prevBtn) => {
      const inp = document.querySelector('#rooms-search');
      const clr = document.querySelector('#rooms-search-clear');
      const closeBtn = document.querySelector('#rooms-close');
      const ir = inp.getBoundingClientRect();
      const cr = clr.getBoundingClientRect();
      const dr = closeBtn.getBoundingClientRect();
      const curBtn = document.querySelector('#rooms-list .room-btn[data-room="legato"]');
      return {
        clearHidden: clr.hidden,
        clearW: cr.width,
        clearH: cr.height,
        clearGap: Math.round(cr.left - ir.right),
        clearToDoneGap: Math.round(dr.left - cr.right),
        keptNode: curBtn === prevBtn,
        rooms: [...document.querySelectorAll('#rooms-list .room-btn[data-room]')].map((b) => b.dataset.room),
        empty: document.querySelector('#rooms-list .rooms-empty')?.textContent || '',
      };
    }, legatoBtnBeforeFilter);
    await legatoBtnBeforeFilter.dispose();
    check('typing in mobile Rooms search filters live without recreating surviving room buttons, shows >=44px clear button with >=16px gaps to input and Done',
      !byName.clearHidden && byName.clearW >= 44 && byName.clearH >= 44 && byName.clearGap >= 16 && byName.clearToDoneGap >= 16
      && byName.keptNode && JSON.stringify(byName.rooms) === JSON.stringify(['legato']) && !byName.empty,
      byName);

    // Clear button restores full list and hides itself
    await page.click('#rooms-search-clear');
    const afterClear = await page.evaluate(() => ({
      val: document.querySelector('#rooms-search').value,
      clearHidden: document.querySelector('#rooms-search-clear').hidden,
      focused: document.activeElement?.id || '',
      rooms: [...document.querySelectorAll('#rooms-list .room-btn[data-room]')].map((b) => b.dataset.room),
    }));
    check('clear button resets search, hides itself, keeps input focused, and restores all rooms',
      afterClear.val === '' && afterClear.clearHidden && afterClear.focused === 'rooms-search' && afterClear.rooms.length === searchInit.rooms.length,
      afterClear);

    // Escape clears active search without closing the popup
    await page.keyboard.type('leg');
    await page.keyboard.press('Escape');
    const afterEsc = await page.evaluate(() => ({
      open: document.querySelector('#rooms-menu').matches(':popover-open'),
      val: document.querySelector('#rooms-search').value,
      rooms: [...document.querySelectorAll('#rooms-list .room-btn[data-room]')].map((b) => b.dataset.room),
    }));
    check('Escape clears non-empty search while keeping mobile Rooms sheet open',
      afterEsc.open && afterEsc.val === '' && afterEsc.rooms.length === searchInit.rooms.length,
      afterEsc);

    // Filter by purpose/description
    await page.keyboard.type('Reverb');
    const byPurpose = await page.evaluate(() => ({
      rooms: [...document.querySelectorAll('#rooms-list .room-btn[data-room]')].map((b) => b.dataset.room),
    }));
    check('mobile Rooms search matches room purpose/description case-insensitively',
      JSON.stringify(byPurpose.rooms) === JSON.stringify(['continuo']),
      byPurpose);

    // Empty state when no room matches
    await page.keyboard.type('zzzz-no-such-room');
    const emptyState = await page.evaluate(() => ({
      rooms: [...document.querySelectorAll('#rooms-list .room-btn[data-room]')].length,
      empty: document.querySelector('#rooms-list .rooms-empty')?.textContent.trim() || '',
    }));
    check('mobile Rooms search renders calm empty state when nothing matches',
      emptyState.rooms === 0 && /No matching rooms/.test(emptyState.empty),
      emptyState);

    // Keyboard-safe layout: simulated virtual keyboard shrinking --screen-height keeps .rooms-scroll usable
    await page.click('#rooms-search-clear');
    const kbLayout = await page.evaluate(() => {
      document.documentElement.style.setProperty('--screen-height', '340px');
      document.documentElement.style.setProperty('--foot', '0px');
      const menu = document.querySelector('#rooms-menu');
      const scroll = menu.querySelector('.rooms-scroll');
      const sr = scroll.getBoundingClientRect();
      const mr = menu.getBoundingClientRect();
      document.documentElement.style.removeProperty('--screen-height');
      document.documentElement.style.removeProperty('--foot');
      return { scrollHeight: Math.round(sr.height), menuHeight: Math.round(mr.height), overflowY: getComputedStyle(scroll).overflowY };
    });
    check('mobile Rooms sheet keeps .rooms-scroll scrollable and reachable when iPhone virtual keyboard shrinks viewport',
      kbLayout.scrollHeight >= 44 && kbLayout.menuHeight <= 340 && kbLayout.overflowY === 'auto',
      kbLayout);

    // Closing via Done does NOT flash-expand filtered list during beforetoggle, and resets search cleanly after close
    await page.keyboard.type('transit');
    await page.evaluate(() => {
      window.__roomsCountDuringBeforeClose = null;
      document.querySelector('#rooms-menu').addEventListener('beforetoggle', (e) => {
        if (e.newState === 'closed') {
          window.__roomsCountDuringBeforeClose = document.querySelectorAll('#rooms-list .room-btn[data-room]').length;
        }
      }, { once: true });
    });
    await page.click('#rooms-close');
    await page.waitForFunction(() => !document.querySelector('#rooms-menu').matches(':popover-open') && state.roomQuery === '');
    const closeNoFlash = await page.evaluate(() => ({
      countDuringBeforeClose: window.__roomsCountDuringBeforeClose,
      queryAfterClose: state.roomQuery,
      valAfterClose: document.querySelector('#rooms-search').value,
    }));
    check('closing filtered Rooms sheet does not flash-expand the list during beforetoggle and clears search after close',
      closeNoFlash.countDuringBeforeClose === 1 && closeNoFlash.queryAfterClose === '' && closeNoFlash.valAfterClose === '',
      closeNoFlash);
    await page.click('#rooms-trigger');
    await page.waitForFunction(() => document.querySelector('#rooms-menu').matches(':popover-open'));
    const afterReopen = await page.evaluate(() => ({
      val: document.querySelector('#rooms-search').value,
      clearHidden: document.querySelector('#rooms-search-clear').hidden,
      rooms: [...document.querySelectorAll('#rooms-list .room-btn[data-room]')].map((b) => b.dataset.room),
    }));
    check('closing and reopening mobile Rooms sheet resets the search box and restores all rooms',
      afterReopen.val === '' && afterReopen.clearHidden && afterReopen.rooms.length === searchInit.rooms.length,
      afterReopen);

    // Pressing Enter when a single room matches jumps straight to that room and closes the popup
    await page.click('#rooms-search');
    await page.keyboard.type('transit');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => !document.querySelector('#rooms-menu').matches(':popover-open'));
    at = await look();
    check('pressing Enter with a single filtered room switches to that room and closes the popup',
      at.open === 'legato' && at.trigger === '#legato',
      at);

    // Tapping a filtered room switches to that room and closes the popup
    await page.click('#rooms-trigger');
    await page.waitForFunction(() => document.querySelector('#rooms-menu').matches(':popover-open'));
    await page.click('#rooms-search');
    await page.keyboard.type('team');
    await page.click('#rooms-list .room-btn[data-room="team"]');
    await page.waitForFunction(() => !document.querySelector('#rooms-menu').matches(':popover-open'));
    at = await look();
    check('tapping a filtered room switches to that room and closes the popup',
      at.open === 'team' && at.trigger === '#team',
      at);

    // Reopen for smooth-corners fallback check and desktop hidden check
    await page.click('#rooms-trigger');
    await page.waitForFunction(() => document.querySelector('#rooms-menu').matches(':popover-open'));
    const fallbackBorders = await page.evaluate(() => {
      window.smoothCorners(false);
      const menu = document.querySelector('#rooms-menu');
      const btns = [...document.querySelectorAll('#rooms-menu .room-btn')];
      return {
        menuImg: getComputedStyle(menu).borderImageSource,
        menuBg: getComputedStyle(menu).backgroundColor,
        btnImgs: btns.map((b) => getComputedStyle(b).borderImageSource),
      };
    });
    check('Firefox/Safari smooth-corners fallback never paints border-image onto borderless room buttons or mobile top-only sheet',
      fallbackBorders.btnImgs.length > 0 && fallbackBorders.btnImgs.every((v) => v === 'none') && fallbackBorders.menuImg === 'none' && fallbackBorders.menuBg !== 'rgba(0, 0, 0, 0)',
      fallbackBorders);
    await page.setViewport({ width: 1280, height: 800 });
    await page.waitForFunction(() => getComputedStyle(document.querySelector('#rooms-menu .rooms-sheet-head')).display === 'none');
    const desktopBorders = await page.evaluate(() => {
      window.smoothCorners(false);
      const btns = [...document.querySelectorAll('#rooms-menu .room-btn')];
      const sheetHead = document.querySelector('#rooms-menu .rooms-sheet-head');
      const leftTabs = [...document.querySelectorAll('.topbar-left .nav-tab')]
        .filter((b) => !b.hidden && getComputedStyle(b).display !== 'none')
        .map((b) => b.id);
      const rightTabs = [...document.querySelectorAll('.topbar-right .nav-tab')]
        .filter((b) => !b.hidden && getComputedStyle(b).display !== 'none')
        .sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left)
        .map((b) => b.id);
      const topLeftR = document.querySelector('.topbar-left').getBoundingClientRect();
      const topRightR = document.querySelector('.topbar-right').getBoundingClientRect();
      const menuRooms = [...document.querySelectorAll('#rooms-list .room-btn[data-room]')].map((b) => b.dataset.room);
      return {
        btnImgs: btns.map((b) => getComputedStyle(b).borderImageSource),
        searchHiddenOnDesktop: getComputedStyle(sheetHead).display === 'none',
        hasBenTab: !!document.querySelector('#ben-tab'),
        leftTabs,
        rightTabs,
        split5050: Math.abs(topLeftR.width - topRightR.width) <= 2 && Math.abs(topLeftR.right - topRightR.left) <= 1,
        menuFirstRoom: menuRooms[0] || '',
        menuHasForYou: menuRooms.includes('For you'),
      };
    });
    check('desktop puts @ben and Rooms on left 50% header (no Active/CI in chat header), Active/ETA/CI on right 50% header, hides mobile search, omits @ben from Rooms picker, and keeps room buttons borderless (#331, #332)',
      desktopBorders.btnImgs.length > 0 && desktopBorders.btnImgs.every((v) => v === 'none') && desktopBorders.searchHiddenOnDesktop
      && desktopBorders.hasBenTab
      && JSON.stringify(desktopBorders.leftTabs.concat(desktopBorders.rightTabs)) === JSON.stringify(['ben-tab', 'rooms-trigger', 'active-tab', 'ci-tab'])
      && !desktopBorders.menuHasForYou,
      desktopBorders);

    // Clicking @ben header button opens @ben cleanly
    await page.click('#ben-tab');
    await page.waitForFunction(() => document.querySelector('#ben-tab').classList.contains('active'));

    // Zero width/position shift when toggling Active/CI on desktop: Active width, Rooms trigger left, and Rooms popup left stay locked
    const measureDesktop = async () => {
      const base = await page.evaluate(() => {
        const trig = document.querySelector('#rooms-trigger').getBoundingClientRect();
        const act = document.querySelector('#active-tab').getBoundingClientRect();
        return {
          activeOn: document.querySelector('#active-tab').classList.contains('active'),
          ciOn: document.querySelector('#ci-tab').classList.contains('active'),
          activeW: act.width,
          trigLeft: trig.left,
          trigLabel: document.querySelector('#rooms-label').textContent.trim(),
        };
      });
      await page.click('#rooms-trigger');
      await page.waitForFunction(() => document.querySelector('#rooms-menu').matches(':popover-open'));
      const menuLeft = await page.evaluate(() => document.querySelector('#rooms-menu').getBoundingClientRect().left);
      await page.click('#rooms-trigger');
      await page.waitForFunction(() => !document.querySelector('#rooms-menu').matches(':popover-open'));
      return { ...base, menuLeft };
    };
    const beforeAct = await measureDesktop();
    await page.click('#active-tab');
    await page.waitForFunction(() => document.querySelector('#active-tab').classList.contains('active'));
    const onAct = await measureDesktop();
    // Switch right pane back to CI and verify reverse direction too
    await page.click('#ci-tab');
    await page.waitForFunction(() => !document.querySelector('#active-tab').classList.contains('active') && document.querySelector('#ci-tab').classList.contains('active'));
    const backCi = await measureDesktop();
    check('toggling Active/CI on desktop right pane never changes Active width or slides Rooms trigger/popup (bidirectional)',
      !beforeAct.activeOn && beforeAct.ciOn && beforeAct.trigLabel === 'Rooms'
      && onAct.activeOn && !onAct.ciOn && onAct.trigLabel === 'Rooms'
      && !backCi.activeOn && backCi.ciOn && backCi.trigLabel === 'Rooms'
      && Math.abs(onAct.activeW - beforeAct.activeW) < 0.5
      && Math.abs(backCi.activeW - beforeAct.activeW) < 0.5
      && Math.abs(onAct.trigLeft - beforeAct.trigLeft) < 0.5
      && Math.abs(onAct.menuLeft - beforeAct.menuLeft) < 0.5
      && Math.abs(backCi.menuLeft - beforeAct.menuLeft) < 0.5,
      { beforeAct, onAct, backCi });

    // Bidirectional unread dot lifecycle in a room: new incoming agent post gets dot left of time; old & Ben posts do not; revisiting clears it
    await open('team');
    await open('For you');
    await page.evaluate(async () => {
      await fetch('/api/posts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ board: 'team', author: 'ann', body: 'Fresh unread update for team' }),
      });
      await fetch('/api/posts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ board: 'team', author: 'ben', body: 'Ben own message never unread' }),
      });
      await refresh(false);
    });
    await open('team');
    const unreadInTeam = await page.evaluate(() => {
      const tb = document.querySelector('#active-dot').getBoundingClientRect();
      return [...document.querySelectorAll('#msgs .msg')].map((li) => {
        const d = li.querySelector('.unread-dot');
        const t = li.querySelector('.msg-time');
        const dr = d ? d.getBoundingClientRect() : null;
        const tr = t ? t.getBoundingClientRect() : null;
        return {
          body: li.querySelector('.msg-body')?.textContent.trim() || '',
          hasDot: !!d,
          sameSize: !!dr && Math.abs(dr.width - tb.width) < 0.5 && Math.abs(dr.height - tb.height) < 0.5,
          leftOfTime: !!dr && !!tr && dr.right <= tr.left,
        };
      });
    });
    const freshRow = unreadInTeam.find((r) => r.body.includes('Fresh unread update for team'));
    const benRow = unreadInTeam.find((r) => r.body.includes('Ben own message never unread'));
    const oldRow = unreadInTeam.find((r) => r.body.includes('bridge is yours'));
    // Leave team and come back -> freshRow is now read and has NO unread dot
    await open('For you');
    await open('team');
    const afterRevisit = await page.evaluate(() => [...document.querySelectorAll('#msgs .msg .unread-dot')].length);
    check('unread dot shows left of time on newly arrived agent messages, never on old or Ben messages, and clears after reading (bidirectional)',
      !!freshRow && freshRow.hasDot && freshRow.sameSize && freshRow.leftOfTime
      && !!benRow && !benRow.hasDot
      && !!oldRow && !oldRow.hasDot
      && afterRevisit === 0,
      { freshRow, benRow, oldRow, afterRevisit });

    // #5936/#8906: one Needs reply switch in @ben (>=44px on a phone, lining figures, FYI and updates excluded, replied-to kept when it is off)
    const filterHiddenInRoom = await page.evaluate(() => document.getElementById('ben-filter').hidden);
    await open('For you');
    await page.evaluate(async () => {
      await fetch('/api/posts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ board: 'team', author: 'ann', to: 'ben', tags: 'fyi', body: '@ben Nightly backup finished (FYI)' }),
      });
      await fetch('/api/posts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ board: 'team', author: 'cy', to: 'ben', tags: 'needs-reply', body: '@ben Should we ship option A or B?' }),
      });
      await fetch('/api/posts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ board: 'team', author: 'cy', to: 'ben', tags: 'needs-reply', body: '@ben The hall render is done.' }),
      });
      await refresh(false);
    });
    const allView = await page.evaluate(() => ({
      filterHidden: document.getElementById('ben-filter').hidden,
      on: document.getElementById('ben-filter-reply').getAttribute('aria-checked'),
      controls: [...document.querySelectorAll('#ben-filter button')].map((b) => b.getAttribute('role')).join(),
      stripHiddenInBen: document.getElementById('ben-waiting-strip').hidden,
      count: document.getElementById('ben-filter-count').textContent.trim(),
      countFvn: getComputedStyle(document.getElementById('ben-filter-count')).fontVariantNumeric,
      text: document.getElementById('msgs').innerText,
      fyiMarks: document.querySelectorAll('#msgs .msg-fyi').length,
    }));
    // From another room (#team), Waiting-on-you strip surfaces unanswered decision and jumps straight into @ben > Needs reply (#6562)
    await open('team');
    const stripInRoom = await page.evaluate(() => {
      const s = document.getElementById('ben-waiting-strip');
      const r = s.getBoundingClientRect();
      return {
        hidden: s.hidden,
        lbl: document.getElementById('ben-waiting-lbl').textContent.trim(),
        preview: document.getElementById('ben-waiting-preview').textContent.trim(),
        leftBorder: getComputedStyle(s).borderLeftWidth,
        h: Math.round(r.height),
      };
    });
    await page.click('#ben-waiting-strip');
    const replyOnly = await page.evaluate(() => ({
      on: document.getElementById('ben-filter-reply').getAttribute('aria-checked'),
      stripHiddenAfterJump: document.getElementById('ben-waiting-strip').hidden,
      count: document.getElementById('ben-filter-count').textContent.trim(),
      text: document.getElementById('msgs').innerText,
      titles: document.querySelectorAll('#msgs .att-title').length,
    }));
    // Answer the --needs-reply item via inline Needs reply form -> count drops to 0 and shows calm empty state; switching it off keeps both the ask and Ben's reply visible (#5930/#6592)
    await page.click('#msgs .att-item [data-att-reply-toggle]');
    await page.type('#msgs .att-item .att-reply-input', 'Ship option A');
    const [ansNr] = await Promise.all([
      page.waitForResponse((r) => /\/api\/attention\/[^/]+\/resolve$/.test(r.url())),
      page.click('#msgs .att-item .att-reply-form [type=submit]'),
    ]);
    const ansJson = await ansNr.json();
    const afterReplyInFilter = await page.evaluate(() => ({
      countHidden: document.getElementById('ben-filter-count').hidden,
      text: document.getElementById('msgs').innerText,
    }));
    await page.click('#ben-filter-reply');
    const backToAll = await page.evaluate(() => ({
      on: document.getElementById('ben-filter-reply').getAttribute('aria-checked'),
      text: document.getElementById('msgs').innerText,
    }));
    // Mobile 390x844 touch targets & spacing on #ben-filter
    await page.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
    const mobFilter = await page.evaluate(() => {
      const r = document.getElementById('ben-filter-reply').getBoundingClientRect();
      const bar = document.getElementById('ben-filter');
      return { rW: r.width, rH: r.height, fromRight: bar.getBoundingClientRect().right - r.right, overflow: bar.scrollWidth > bar.clientWidth + 1 };
    });
    check('@ben Needs reply switch + Waiting-on-you strip exclude FYI, updates and answered posts, jump straight to Needs reply from any room (#5930/#5936/#6562/#6592), and pass 44px mobile touch targets',
      filterHiddenInRoom
      && !allView.filterHidden && allView.on === 'false' && allView.controls === 'switch'
      && allView.stripHiddenInBen
      && !stripInRoom.hidden && stripInRoom.lbl === 'Waiting on you (1)'
      && /Should we ship option A/.test(stripInRoom.preview) && stripInRoom.leftBorder === '0px'
      && allView.count === '1' && /lining-nums/.test(allView.countFvn)
      && allView.fyiMarks >= 1 && allView.text.includes('Nightly backup finished') && allView.text.includes('Should we ship option A or B?')
      && replyOnly.on === 'true' && replyOnly.titles === 0 && replyOnly.stripHiddenAfterJump
      && replyOnly.text.includes('Should we ship option A or B?')
      && !replyOnly.text.includes('Nightly backup finished')
      && allView.text.includes('hall render is done') && !replyOnly.text.includes('hall render is done')
      && !/\bQuestion\b/.test(replyOnly.text)
      && !replyOnly.text.includes('which hall')
      && ansJson && ansJson.ok === true && ansJson.reply_post && ansJson.reply_post.body === 'Ship option A'
      && afterReplyInFilter.countHidden && /Nothing waiting for your reply/.test(afterReplyInFilter.text)
      && backToAll.on === 'false'
      && backToAll.text.includes('Should we ship option A or B?')
      && backToAll.text.includes('Ship option A')
      && backToAll.text.includes('Nightly backup finished')
      && mobFilter.rW >= 44 && mobFilter.rH >= 44 && mobFilter.fromRight <= 24 && !mobFilter.overflow,
      { filterHiddenInRoom, allView, stripInRoom, replyOnly, ansJson, afterReplyInFilter, backToAll, mobFilter });
    // The checkmark is his yes, in the thread; the cross only puts a question away (#530)
    for (const vp of [{ width: 390, height: 844, hasTouch: true, isMobile: true }, { width: 1280, height: 800 }]) {
      await page.setViewport(vp);
      const asked = await page.evaluate(async (where) => {
        const ids = [];
        // Other words for each width: the server takes the same words within a minute for the same post.
        for (const body of [`@ben The new graph is ready for the ${where}. Shall I put it live?`, `@ben Shall I also rename the old one on the ${where}?`]) {
          ids.push((await (await fetch('/api/posts', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ board: 'team', author: 'cy', to: 'ben', tags: 'needs-reply', body }) })).json()).id);
        }
        state.benFilter = 'needs-reply';
        await refresh(false);
        render(true);
        return ids;
      }, vp.isMobile ? 'phone' : 'computer');
      const item = (id) => `#msgs .att-item:has([data-att-post-id="${id}"])`;
      await page.waitForSelector(item(asked[1]), { visible: true, timeout: 8000 });
      const looks = await page.evaluate((sel) => [...document.querySelectorAll(`${sel} .att-actions button`)].map((b) => {
        const r = b.getBoundingClientRect();
        return { says: b.innerText.trim() || b.getAttribute('aria-label'), tick: b.innerHTML.includes('12 13 4.5'), w: r.width, h: r.height, mid: r.top + r.height / 2 };
      }), item(asked[0]));
      if (process.env.SHOT_DIR) { const el = await page.$(item(asked[0])); await el.screenshot({ path: `${process.env.SHOT_DIR}/yes-${vp.width}.png` }); }
      const press = async (sel, route) => {
        const [r] = await Promise.all([page.waitForResponse((x) => new RegExp(`/api/attention/[^/]+/${route}$`).test(x.url())), page.click(sel)]);
        return r.json();
      };
      const yes = await press(`${item(asked[0])} [data-att-choice="Yes"]`, 'resolve');
      const away = await press(`${item(asked[1])} [data-att-dismiss]`, 'dismiss');
      const replies = await page.evaluate(async (id) => (await refresh(false), DATA.posts.filter((p) => p.parent_id === id).length), asked[1]);
      check(`the checkmark says Yes and answers the question in its thread; the cross beside it sends nothing (${vp.width}px, #530)`,
        looks.map((b) => b.says).join() === 'Yes,Reply,Dismiss' && looks.map((b) => b.tick).join() === 'true,false,false'
        && looks.every((b) => Math.abs(b.mid - looks[0].mid) <= 1 && (vp.width > 390 || (b.w >= 44 && b.h >= 44)))
        && yes.reply_post?.body === 'Yes' && yes.reply_post.parent_id === asked[0] && yes.item.status === 'answered'
        && away.item.status === 'withdrawn' && replies === 0, { looks, yes, away, replies });
    }
    // A question carries its mark and its answers in every list, not only in the needs-reply one (#531)
    for (const vp of [{ width: 390, height: 844, hasTouch: true, isMobile: true }, { width: 1280, height: 800 }]) {
      await page.setViewport(vp);
      const [ask, news] = await page.evaluate(async (where) => {
        const ids = [];
        for (const [tags, body] of [['needs-reply', `@ben The jobs graph has a new ${where} design. Shall I put it live?`], ['fyi', `The ${where} build is green.`]]) {
          ids.push((await (await fetch('/api/posts', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ board: 'team', author: 'cy', to: 'ben', tags, body }) })).json()).id);
        }
        state.benFilter = 'all';
        return ids;
      }, vp.isMobile ? 'phone' : 'computer');
      const seen = {};
      for (const room of ['For you', 'team']) {
        await page.evaluate(async (r) => { openRoom(r, { type: false }); await refresh(false); render(true); }, room);
        await page.waitForSelector(`#msgs > .msg[data-id="${news}"]`, { visible: true, timeout: 8000 });
        seen[room] = await page.evaluate((a, n) => {
          const look = (id) => {
            const li = document.querySelector(`#msgs > .msg[data-id="${id}"]`), row = li.querySelector('.att-answer');
            return { mark: li.querySelector('.msg-head .needs-ben')?.innerText || '', replies: li.querySelectorAll('[data-reply-id]').length,
              row: row ? [...row.querySelectorAll('button')].map((b) => { const q = b.getBoundingClientRect(); return { says: b.innerText.trim() || b.getAttribute('aria-label'), w: q.width, h: q.height, mid: q.top + q.height / 2 }; }) : [] };
          };
          return { ask: look(a), news: look(n), wide: document.documentElement.scrollWidth > innerWidth + 1 };
        }, ask, news);
        if (process.env.SHOT_DIR) await (await page.$(`#msgs > .msg[data-id="${ask}"]`)).screenshot({ path: `${process.env.SHOT_DIR}/asks-${room === 'team' ? 'room' : 'ben'}-${vp.width}.png` });
      }
      // The yes is given from the room itself, and the message stays there without its mark.
      const [answered] = await Promise.all([page.waitForResponse((x) => /\/api\/attention\/[^/]+\/resolve$/.test(x.url())), page.click(`#msgs > .msg[data-id="${ask}"] [data-att-choice="Yes"]`)]);
      const yes = await answered.json();
      const after = await page.evaluate(async (id) => {
        await refresh(false);
        const li = document.querySelector(`#msgs > .msg[data-id="${id}"]`);
        return { there: !!li, mark: !!li?.querySelector('.needs-ben, .att-answer') };
      }, ask);
      check(`a question is marked and answered in every list it is in; a message that asks nothing is not (${vp.width}px, #531)`,
        Object.values(seen).every(({ ask: q, news: x, wide }) => q.mark === 'Needs reply' && q.replies === 1 && !wide
          && q.row.map((b) => b.says).join() === 'Yes,Reply,Dismiss' && q.row.every((b) => Math.abs(b.mid - q.row[0].mid) <= 1 && (vp.width > 390 || (b.w >= 44 && b.h >= 44)))
          && !x.mark && !x.row.length)
        && yes.reply_post?.body === 'Yes' && yes.reply_post.parent_id === ask && after.there && !after.mark, { seen, yes, after });
    }
    // One button everywhere: answers, votes, file actions, replies and crosses are measured together (#529)
    for (const vp of [{ width: 390, height: 844, hasTouch: true, isMobile: true }, { width: 1280, height: 800 }]) {
      await page.setViewport(vp);
      await page.evaluate(async (body) => {
        await fetch('/api/posts', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ board: 'team', author: 'cy', to: 'ben', tags: 'needs-reply', body }) });
        await refresh(false);
      }, `@ben Is the ${vp.width} wide page right?`);
      const found = [];
      for (const [room, filter] of [['For you', 'needs-reply'], ['For you', 'all'], ['team', 'all'], ['blindab', 'all'], ['vidroom', 'all']]) {
        found.push(...await page.evaluate((r, f) => {
          state.benFilter = f;
          openRoom(r, { type: false });
          render(true);
          const drawn = (e) => e.getClientRects().length > 0;
          const rows = [...document.querySelectorAll('#msgs .att-actions, #msgs .aud-actions, #msgs .mix-votes, #msgs .msg-head, #msgs .msg-foot')].filter(drawn);
          return rows.flatMap((row) => [...row.querySelectorAll('.btn')].filter(drawn).map((b, i, all) => {
            const q = b.getBoundingClientRect(), c = getComputedStyle(b), mark = b.querySelector('svg')?.getBoundingClientRect(), first = all[0].getBoundingClientRect();
            return { where: `${r}/${f} .${row.className}`, says: b.innerText.trim() || b.getAttribute('aria-label'), icon: b.classList.contains('icon'), d: b.querySelector('path')?.getAttribute('d') || '',
              look: [Math.round(q.height), c.borderRadius, c.borderTopWidth, c.fontSize, c.fontWeight].join(' '), w: Math.round(q.width),
              level: q.top > first.bottom - 1 || Math.abs(q.top + q.height / 2 - first.top - first.height / 2) <= 0.5,
              centered: !mark || Math.abs(mark.top + mark.height / 2 - q.top - q.height / 2) <= 0.75,
              inside: q.left >= -0.5 && q.right <= innerWidth + 0.5 };
          }));
        }, room, filter));
      }
      const of = (says) => found.filter((b) => b.says === says);
      const size = vp.width === 390 ? 44 : 36;
      const odd = found.filter((b) => b.look !== found[0].look || !b.level || !b.centered || !b.inside || (b.icon && b.w !== size) || b.w < size);
      check(`every answer, vote, file, reply and dismiss button is one button, level in its row (${vp.width}px, #529)`,
        found[0]?.look.startsWith(`${size} `) && !odd.length && new Set(of('Reply').map((b) => b.d)).size === 1
        && ['Yes', 'Reply', 'Dismiss', 'Prefer A', 'Open'].every((says) => of(says).length), { n: found.length, look: found[0]?.look, odd: odd.slice(0, 6), kinds: [...new Set(found.map((b) => b.says))] });
    }
  } finally { await browser.close(); }
  process.exit(failed);
})();
