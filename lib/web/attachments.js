function fileHref(rel) {
  const parts = String(rel || '').split('/').filter(Boolean).map(encodeURIComponent).join('/');
  return (LIVE ? '/files/' : 'files/') + parts;
}

function humanSize(n) {
  let v = Math.max(0, Number(n) || 0);
  for (const u of ['B', 'KB', 'MB', 'GB']) {
    if (v < 1024 || u === 'GB') return u === 'B' ? `${Math.round(v)} ${u}` : `${v.toFixed(1)} ${u}`;
    v /= 1024;
  }
  return `${v.toFixed(1)} GB`;
}

const fileNumber = (name) => (/^0*(\d+[a-z]?)(?![a-z0-9])/i.exec(name) || [])[1]?.toLowerCase();

// A line of the message that starts with the numbers of files ("03/04 Which hall?", or "- **01/02 — ...**") belongs beside those files.
function takeQuestions(body, files) {
  const byNumber = new Map();
  const paddedNumbers = new Set();
  for (const f of files) {
    if (f.kind !== 'audio') continue;
    const rawNum = (/^(\d+[a-z]?)(?![a-z0-9])/i.exec(f.name) || [])[1];
    const n = rawNum?.replace(/^0+(?=\d)/, '').toLowerCase();
    if (n && !byNumber.has(n)) {
      byNumber.set(n, f.rel);
      if (rawNum.length > 1 && rawNum.startsWith('0')) paddedNumbers.add(n);
    }
  }
  const asked = [], rest = [];
  for (const line of String(body || '').split('\n')) {
    const m = /^\s*(?:[-*]\s+)?(\*\*|__)?(\d+[a-z]?(?:\s*(?:\/|,|&|and|or|vs\.?)\s*\d+[a-z]?)*)(\*\*|__)?(?:(?:\s*([.:)—–-])(\*\*|__)?\s+)|\s+)(\S.*)$/i.exec(line);
    if (!m) { rest.push(line); continue; }
    const [, openMark, numsRaw, closeBeforeSep, sep, closeAfterSep, tail] = m;
    const rawNums = numsRaw.match(/\d+[a-z]?/gi) || [];
    const normNums = rawNums.map((n) => n.replace(/^0+(?=\d)/, '').toLowerCase());
    // Do not hijack Markdown numbered prose lists ("1. How ...") when the audio clips are zero-padded ("01 ...").
    if (rawNums.length === 1 && !openMark && (sep === '.' || sep === ')') && paddedNumbers.has(normNums[0]) && !/^0/.test(rawNums[0])) {
      rest.push(line);
      continue;
    }
    const rels = normNums.map((n) => byNumber.get(n));
    if (rels.length && rels.every(Boolean)) {
      let text = tail;
      if (openMark && !closeBeforeSep && !closeAfterSep && text.includes(openMark)) text = openMark + text;
      asked.push({ rels, numbers: numsRaw, text });
    } else {
      rest.push(line);
    }
  }
  return { asked, text: rest.join('\n') };
}

// The files that play as one: those a question names together, else those that are one performance.
function mixGroups(audios, asked) {
  const groups = [];
  const oneMusic = (a, b) => (a.music && b.music ? a.music === b.music : null);
  const left = new Set(audios);
  const gather = (first, joins) => {
    const g = { files: [first], asks: [] };
    left.delete(first);
    for (const f of [...left]) if (joins(f)) { g.files.push(f); left.delete(f); }
    groups.push(g);
  };
  for (const f of audios) {
    if (!left.has(f)) continue;
    const together = asked.find((q) => q.rels.length > 1 && q.rels.includes(f.rel));
    if (together) gather(f, (o) => together.rels.includes(o.rel) && oneMusic(f, o) !== false);
    else gather(f, (o) => !asked.some((q) => q.rels.length > 1 && q.rels.includes(o.rel)) && oneMusic(f, o));
  }
  for (const q of asked) groups.find((g) => g.files.some((f) => f.rel === q.rels[0]))?.asks.push(q);
  return groups;
}

function cleanTakeText(s) {
  return String(s || '')
    .replace(/_/g, ' ')
    .replace(/([A-Za-z0-9])-(?=[A-Za-z])/g, '$1 ')
    .replace(/([A-Za-z])-(?=\d)/g, '$1 ')
    .replace(/\s+/g, ' ')
    .trim();
}

// Clean plain-English labels for each take (underscores/hyphens removed, shared front words lifted to title).
function takeLabels(files) {
  const parts = files.map((f) => {
    const stem = f.name.replace(/\.[^.]+$/, '');
    const m = /^(\d+[a-z]?)?[\s._-]*(.*)$/i.exec(stem);
    return { num: m[1] || '', text: cleanTakeText(m[2]) };
  });
  if (parts.length < 2) {
    return { title: '', names: parts.map((p) => [p.num, p.text].filter(Boolean).join(' ')) };
  }
  const words = parts.map((p) => p.text.split(/\s+/).filter(Boolean));
  let same = 0;
  while (words.every((w) => same < w.length - 1 && w[same].toLowerCase() === words[0][same].toLowerCase())) same++;
  const title = words[0].slice(0, same).join(' ').replace(/[\s,–—-]+$/, '').trim();
  const names = parts.map((p, i) => {
    const diff = words[i].slice(same).join(' ').replace(/^[\s,–—-]+/, '').trim();
    return [p.num, diff].filter(Boolean).join(' ');
  });
  return { title, names };
}

function renderMix(group, postId) {
  const { title, names } = takeLabels(group.files);
  const asks = group.asks.map((q) => `<div class="mix-ask"><span>${renderInlineMarkdown(q.text)
    .replace(/(?<![\d:])(\d{1,2}):([0-5]\d(?:\.\d{1,2})?)(?![\d:]| [A-Z]{2,4}\b)/g, (t, m, sec) => `<button type="button" class="mix-at" data-at="${m * 60 + parseFloat(sec)}">${t}</button>`)}</span>
    ${LIVE ? `<button type="button" class="mix-answer" data-answer="${esc(q.numbers)}" data-answer-id="${postId}"><span class="btn">Answer</span></button>` : ''}</div>`).join('');
  const heading = !asks && title ? `<div class="mix-title">${esc(title)}</div>` : '';
  return `<div class="mix" data-on="0">${asks}${heading}
    <div class="mix-takes">${group.files.map((f, i) => `<button type="button" class="mix-take ${i ? '' : 'on'}" data-take="${i}" title="${esc(f.name)}"><span>${esc(names[i])}</span></button>`).join('')}</div>
    <div class="mix-bar"><button type="button" class="mix-play" aria-label="Play or pause"><span></span></button>
      <input class="mix-seek" type="range" min="0" max="1000" value="0" aria-label="Place in the music"><span class="mix-time"></span></div>
    ${group.files.map((f) => `<audio preload="none" src="${fileHref(f.rel)}"></audio>`).join('')}
  </div>`;
}

function renderAttachmentFiles(files, asked = [], postId = 0) {
  if (!files || !files.length) return '';
  const groups = new Map();
  for (const f of files) {
    const k = f.sub || '';
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(f);
  }
  const renderList = (items) => {
    const audios = items.filter((f) => f.kind === 'audio');
    const images = items.filter((f) => f.kind === 'image');
    const videos = items.filter((f) => f.kind === 'video');
    const others = items.filter((f) => !['audio', 'image', 'video'].includes(f.kind));
    let out = '';
    if (audios.length) {
      out += `<div class="att-audio-list">${mixGroups(audios, asked).map((g) => renderMix(g, postId)).join('')}</div>`;
    }
    if (images.length) {
      out += `<div class="att-img-grid">${images.map((f) => {
        const href = fileHref(f.rel);
        return `<a href="${href}" target="_blank" title="${esc(f.name)}"><img loading="lazy" src="${href}" alt="${esc(f.name)}"></a>`;
      }).join('')}</div>`;
    }
    if (videos.length) {
      const previewByMasterRel = new Map();
      const hiddenPreviewRels = new Set();
      const nonPreviews = videos.filter((f) => !/\.web\.mp4$/i.test(f.name || ''));
      const nonPreviewByStem = new Map(nonPreviews.map((f) => [String(f.name || '').replace(/\.[^.]+$/, '').toLowerCase(), f]));
      for (const f of videos) {
        if (f.web_rel) {
          previewByMasterRel.set(f.rel, f.web_rel);
          hiddenPreviewRels.add(f.web_rel);
        }
        if (f.web_preview_for && videos.some((m) => m.rel === f.web_preview_for)) {
          previewByMasterRel.set(f.web_preview_for, f.rel);
          hiddenPreviewRels.add(f.rel);
        } else if (/\.web\.mp4$/i.test(f.name || '')) {
          const stem = String(f.name || '').slice(0, -'.web.mp4'.length).toLowerCase();
          const master = nonPreviewByStem.get(stem);
          if (master && master.rel !== f.rel) {
            previewByMasterRel.set(master.rel, f.rel);
            hiddenPreviewRels.add(f.rel);
          }
        }
      }
      out += videos.filter((f) => !hiddenPreviewRels.has(f.rel)).map((f) => {
        const href = fileHref(f.rel);
        const previewRel = previewByMasterRel.get(f.rel) || '';
        if (previewRel) {
          const previewHref = fileHref(previewRel);
          return `<div class="att-video-wrap"><video class="att-video" controls playsinline preload="metadata"><source src="${previewHref}" type="video/mp4"></video><div class="att-video-foot"><a href="${href}" download="${esc(f.name)}">Download master (${esc(f.name)} · ${humanSize(f.size)})</a></div></div>`;
        }
        const isWebm = /\.webm$/i.test(f.name || '');
        const isAlreadySafe = f.web_ok === true || /\.web\.mp4$/i.test(f.name || '') || isWebm;
        const src = LIVE && !isAlreadySafe ? `${href}?web=1` : href;
        const mime = isWebm ? 'video/webm' : 'video/mp4';
        const isMasterWrap = /\.(mov|mkv|m4v)$/i.test(f.name || '');
        const foot = isMasterWrap
          ? `<div class="att-video-foot"><a href="${href}" download="${esc(f.name)}">Download master (${esc(f.name)} · ${humanSize(f.size)})</a></div>`
          : '';
        return `<div class="att-video-wrap"><video class="att-video" controls playsinline preload="metadata"><source src="${src}" type="${mime}"></video>${foot}</div>`;
      }).join('');
    }
    if (others.length) {
      out += `<div class="att-file-list">${others.map((f) =>
        `<div class="att-file-row"><a href="${fileHref(f.rel)}" target="_blank">${esc(f.name)}</a><span class="dim">${humanSize(f.size)}</span></div>`
      ).join('')}</div>`;
    }
    return out;
  };
  let html = '';
  for (const [sub, items] of groups.entries()) {
    const body = renderList(items);
    if (!sub) html += `<div>${body}</div>`;
    else if (sub.includes('/')) html += `<details class="att-details"><summary>${esc(sub)} (${items.length})</summary>${body}</details>`;
    else html += `<div><div class="att-group-label">${esc(sub)}</div>${body}</div>`;
  }
  return html;
}

function renderAttachments(atts, asked, postId) {
  if (!atts || !atts.length) return '';
  const showFinder = canUseFinder() && DATA.is_keeper !== false;
  const reviewBase = String(DATA.continuo_review_url || '').trim();
  return `<div class="att-list">${atts.map((a) => {
    const href = fileHref(a.rel_path);
    const meta = `${a.file_count} ${a.file_count === 1 ? 'file' : 'files'} · ${humanSize(a.size_bytes)}`;
    const displayPath = `~/Desktop/From Agents/${a.rel_path}`;
    const files = a.files || [];
    const hasAudio = files.some((f) => f.kind === 'audio' || /\.(wav|flac|aiff?|mp3|m4a|aac|ogg|opus)$/i.test(f.name || ''));
    const reviewHref = (hasAudio && reviewBase && postId)
      ? `${reviewBase}?source=${encodeURIComponent(`board:post:${postId}`)}`
      : '';
    const reviewBtn = reviewHref
      ? `<a class="btn" href="${esc(reviewHref)}" target="_blank" rel="noopener noreferrer">Review on Continuo ↗</a>`
      : '';
    const primaryFile = a.kind !== 'dir'
      ? { rel: a.rel_path, name: String(a.rel_path || '').split('/').pop() || 'download' }
      : (files.find((f) => !f.web_preview_for && !/\.web\.mp4$/i.test(f.name || '')) || files[0] || null);
    const dlHref = primaryFile ? fileHref(primaryFile.rel) : href;
    const dlName = primaryFile ? primaryFile.name : (String(a.rel_path || '').split('/').pop() || 'download');
    const locBtn = showFinder
      ? `<button type="button" class="btn" data-open-finder="${esc(a.rel_path)}">Finder</button>`
      : `<a class="btn" href="${dlHref}" download="${esc(dlName)}">Download</a>`;
    const inner = renderAttachmentFiles(files, asked, postId);
    return `<div class="att-block">
      <div class="att-head">
        <div class="att-info">
          <a class="att-path" href="${href}" target="_blank">${esc(a.label || a.rel_path)}</a>
          <span class="dim">${esc(meta)}</span>
        </div>
        <div class="att-actions">
          ${reviewBtn}
          <a class="btn" href="${href}" target="_blank">Open</a>
          ${locBtn}
          ${showFinder ? `<button type="button" class="btn" data-copy-path="${esc(displayPath)}">Copy path</button>` : ''}
        </div>
      </div>
      ${inner}
    </div>`;
  }).join('')}</div>`;
}
