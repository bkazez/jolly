function renderScope(posts) {
  const el = $('search-scope'), q = state.query.trim();
  el.hidden = !q;
  if (!q) return;
  const byId = new Map(posts.map((p) => [p.id, p])), found = posts.filter((p) => matchesQuery(p, q));
  const here = found.filter((p) => inRoom(p, state.room, byId)).length;
  const button = (all, label, n) => `<button type="button" data-everywhere="${all ? 1 : ''}" aria-pressed="${state.everywhere === all}">${esc(label)} · ${n}</button>`;
  el.innerHTML = button(true, 'All rooms', found.length) + button(false, roomLabel(state.room), here);
}
function highlightFound() {
  if (!window.Highlight) return;
  CSS.highlights.delete('found');
  const terms = state.query.toLowerCase().trim().split(/\s+/).filter(Boolean);
  if (!terms.length) return;
  const ranges = [], walk = document.createTreeWalker($('msgs'), NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    if (n.parentElement?.closest('.msg-time, .msg-foot')) continue;
    const text = n.data.toLowerCase();
    for (const t of terms) for (let i = text.indexOf(t); i >= 0; i = text.indexOf(t, i + t.length)) {
      const r = new Range(); r.setStart(n, i); r.setEnd(n, i + t.length); ranges.push(r);
    }
  }
  CSS.highlights.set('found', new Highlight(...ranges));
}

function isDeliveredPost(p) {
  if (!p) return false;
  if (Array.isArray(p.delivered_orders) && p.delivered_orders.length > 0) return true;
  return (p.tags || '').toLowerCase().split(',').map((t) => t.trim()).includes('delivered');
}

const DELIVERED_GEM_SVG = '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" aria-hidden="true"><path d="M4.2 2.5h7.6L14.5 6.2 8 13.75 1.5 6.2 4.2 2.5Z" fill="currentColor" fill-opacity=".18" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/><path d="M1.5 6.2h13M5.6 2.5 4.9 6.2 8 13.75 11.1 6.2 10.4 2.5" stroke="currentColor" stroke-width="1.1" stroke-linejoin="round"/></svg>';

function messageHtml(p, byId, showRoom, unread = false) {
  drawing = p._optimistic ? highestSeen : p.id;
  const parent = p.parent_id ? byId.get(p.parent_id) : null;
  const delivered = isDeliveredPost(p);
  const delivTitles = Array.isArray(p.delivered_orders) ? p.delivered_orders.map((o) => o.title).filter(Boolean) : [];
  const delivTip = delivTitles.length ? `Delivered: ${delivTitles.join(' · ')}` : 'Finished deliverable';
  const delivGem = delivered ? `<span class="delivered-gem" title="${esc(delivTip)}" aria-label="Finished deliverable">${DELIVERED_GEM_SVG}<span>Done</span></span>` : '';
  const replyRef = parent ? `<span class="dim msg-re">re ${shortName(parent.author)}</span>` : '';
  const fyiMark = showRoom && isPostFyi(p) ? '<span class="dim msg-re msg-fyi">FYI</span>' : '';
  const replyBtn = LIVE ? `<button type="button" class="msg-reply-btn" data-reply-id="${p.id}" data-reply-author="${esc(p.author)}" title="Reply" aria-label="Reply"><span class="reply-icon" aria-hidden="true"></span></button>` : '';
  const bottomReply = LIVE ? `<div class="msg-foot" hidden><button type="button" class="msg-reply-btn msg-reply-bottom" data-reply-id="${p.id}" data-reply-author="${esc(p.author)}" title="Reply" aria-label="Reply"><span class="reply-icon" aria-hidden="true"></span><span>Reply</span></button></div>` : '';
  const unreadDot = unread ? '<span class="dot unread-dot" title="Unread" aria-label="Unread"></span>' : '';
  const { text, asked } = takeQuestions(p.body, (p.attachments || []).flatMap((a) => a.files || []));
  return `<li class="msg${delivered ? ' is-delivered' : ''}" data-id="${p.id}">
      <div class="msg-head">
        <span class="msg-who"><span class="msg-author">${shortName(p.author)}</span>${delivGem}
        ${replyRef}${fyiMark}${showRoom ? `<button type="button" class="msg-room msg-re" data-go="${p.id}" title="Open in its room">#${esc(p.channel)}</button>` : ''}</span>
        <span class="msg-right">${replyBtn}<span class="msg-time-wrap">${unreadDot}<span class="msg-time">${fmtTime(p.created_at)}</span></span></span>
      </div>
      <div class="msg-body">${renderMarkdown(text || p.title)}</div>
      ${renderAttachments(p.attachments, asked, p.id)}
      ${bottomReply}
    </li>`;
}

function renderChat(posts, scrollToBottom) {
  const filtering = !!state.person && !state.query;
  if (!state.worker) {
    $('subbar').hidden = !filtering;
    $('worker-back').hidden = true;
    $('worker-sep').hidden = true;
    $('clear-person').hidden = !filtering;
    $('room-heading').textContent = state.person
      ? `${roomLabel(state.room)} · @${state.person}`
      : roomLabel(state.room);
    $('room-heading').classList.toggle('filtering', filtering);
    if (LIVE) {
      // Two lines of hint would make the empty field two lines tall.
      $('msg-input').placeholder = `${state.room === FOR_YOU ? (MOBILE_MQ.matches ? 'Message' : `Message #${DATA.home}`) : `Message #${state.room}`}${MOBILE_MQ.matches ? '' : ' (@ tags, ! interrupts, Enter sends)'}`;
    }
  }

  const stream = $('stream');
  const nearBottom = isNearBottom(stream, 30);

  renderScope(posts);
  renderBenFilter(posts);
  const view = `${state.room} ${state.person} ${state.room === FOR_YOU ? state.benFilter : ''}`;
  if (view !== shownIn) [shown, shownIn] = [SHOWN, view];
  const items = roomMessages(posts, state.room, state.person, state.query ? FOUND_SHOWN : shown);
  if (!items.length) {
    $('msgs').innerHTML = state.query
      ? '<li class="empty">Nothing found.</li>'
      : (state.room === FOR_YOU && state.benFilter === 'needs-reply'
        ? '<li class="empty">Nothing waiting for your reply.</li>'
        : NO_MESSAGES);
    return;
  }
  patchMessages($('msgs'), items);
  syncLongMessages();
  syncReplyingHighlight();
  highlightFound();

  if (state.room === FOR_YOU && state.benFilter === 'needs-reply' && !state.query) {
    if (scrollToBottom === true) stream.scrollTop = 0;
    return;
  }
  if (scrollToBottom === 'keep') {
    cancelGoingToEnd();
    return;
  }
  if (scrollToBottom === true || (nearBottom && !scrolling() && !isMediaPlaying() && !(state.replyTo && !state.replyTo.auto))) {
    cancelGoingToEnd();
    goingToEnd = true;
    goingToEndRaf = requestAnimationFrame(() => {
      goingToEndRaf = 0;
      stream.scrollTop = stream.scrollHeight;
      notePlace();
      goingToEndRaf = requestAnimationFrame(() => {
        goingToEndRaf = 0;
        goingToEnd = false;
      });
    });
  } else if (stream.clientHeight && (!place.height || stream.clientHeight === place.height)) {
    notePlace();
  }
}

// The project in front of a name shows only where there is room for it.
const shortName = (name) => esc(name).replace(/^.*\//, '<span class="msg-project">$&</span>');

// A browser stops a player the moment its element leaves the page or moves, so a
// message that has not changed stays where it is and the others go in around it.
function patchMessages(list, htmls) {
  const kept = new Map([...list.children].filter((li) => li._html).map((li) => [li.dataset.id, li]));
  const make = document.createElement('template');
  const next = htmls.map((html) => {
    make.innerHTML = html;
    const li = make.content.firstElementChild;
    const old = kept.get(li.dataset.id);
    const playing = old && [...old.querySelectorAll('audio, video')].some((el) => !el.paused);
    const editing = old && typeof old.querySelector === 'function' && !!old.querySelector('.att-reply-form:not([hidden])');
    if (old && (old._html === html || playing || editing)) return old;
    li._html = html;
    return li;
  });
  const staying = new Set(next);
  for (const child of [...list.childNodes]) if (!staying.has(child)) child.remove();
  let at = list.firstChild;
  for (const li of next) {
    if (li === at) at = at.nextSibling;
    else list.insertBefore(li, at);
  }
}

const LONG_MSG_PX = 260;
let lastStreamWidth = 0;
function syncLongMessages(root = $('msgs')) {
  if (!LIVE || !root) return;
  if (root === $('msgs')) {
    const w = $('stream')?.clientWidth || 0;
    if (w > 0) lastStreamWidth = w;
  }
  const items = root.classList?.contains('msg') ? [root] : root.querySelectorAll('.msg');
  for (const li of items) {
    const foot = li.querySelector('.msg-foot');
    if (!foot) continue;
    const body = li.querySelector('.msg-body');
    const last = li.querySelector('.att-list') || body;
    if (!body || !last) continue;
    const h = last.getBoundingClientRect().bottom - body.getBoundingClientRect().top;
    if (h <= 0) continue;
    const isLong = h >= LONG_MSG_PX;
    if (foot.hidden === isLong) foot.hidden = !isLong;
  }
}
