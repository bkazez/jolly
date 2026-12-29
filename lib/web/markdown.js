function safeHref(url) {
  const u = String(url || '').trim();
  return /^(https?:\/\/|mailto:)/i.test(u) ? u : '';
}

function renderInlineMarkdown(raw) {
  const slots = [];
  const hold = (html) => { slots.push(html); return `\u0000${slots.length - 1}\u0000`; };
  let s = esc(raw);
  s = s.replace(/`([^`\n]+)`/g, (m, code, offset, full) => {
    const refMatch = code.match(/^#(\d+|[a-z0-9][a-z0-9-]*[a-z0-9])$/i);
    if (refMatch) {
      const name = refMatch[1];
      const before = full.slice(Math.max(0, offset - 20), offset);
      const skip = /^\d+$/.test(name) && REF_SKIP_PREFIX_RE.test(before);
      const explicitWord = REF_WORD_PREFIX_RE.test(before);
      if (!skip) {
        const link = resolveRefLink(name, explicitWord);
        if (link) return hold(link);
      }
    }
    return hold(`<code>${code}</code>`);
  });
  s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (m, label, url) => {
    if (url === '#waiting') return hold(`<a href="#waiting">${label}</a>`);
    const href = safeHref(url);
    return href ? hold(`<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`) : m;
  });
  s = s.replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, (_, pre, url) => {
    const clean = url.replace(/[.,;:!?]+$/, '');
    const trail = url.slice(clean.length);
    return `${pre}${hold(`<a href="${clean}" target="_blank" rel="noopener noreferrer">${clean}</a>`)}${trail}`;
  });
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
  s = linkifyPosts(s, hold);
  s = linkifyMentions(s);
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => slots[Number(i)]);
}

function tableCells(line) {
  const cells = [''];
  for (const part of line.trim().match(/\\\||`[^`]*`|[\s\S]/g) || []) {
    if (part === '|') cells.push('');
    else cells[cells.length - 1] += part === '\\|' ? '|' : part;
  }
  if (cells.length > 1 && !cells[0].trim()) cells.shift();
  if (cells.length > 1 && !cells[cells.length - 1].trim() && /\|$/.test(line.trim())) cells.pop();
  return cells.map((c) => c.trim());
}

function isTableStart(lines, i) {
  if (!lines[i].includes('|') || !(lines[i + 1] || '').includes('|')) return false;
  const rule = tableCells(lines[i + 1]);
  return rule.every((c) => /^:?-+:?$/.test(c)) && rule.length === tableCells(lines[i]).length;
}

function renderTable(head, rule, rows) {
  const align = rule.map((mark, col) => {
    if (/^:-+:$/.test(mark)) return 'md-center';
    if (/-:$/.test(mark)) return 'md-right';
    if (/^:/.test(mark) || col === 0) return '';
    // Agents rarely mark alignment, so a column of numbers lines up on the right by itself.
    const filled = rows.map((r) => r[col]).filter(Boolean);
    return filled.length && filled.every((c) => /^[*~≈<>≤≥±+\-−$€£]*\d.{0,14}$|^[-–—]$/.test(c)) ? 'md-right' : '';
  });
  const row = (tag, cells) => `<tr>${rule.map((_, col) =>
    `<${tag}${align[col] ? ` class="${align[col]}"` : ''}>${renderInlineMarkdown(cells[col] || '')}</${tag}>`).join('')}</tr>`;
  return `<div class="md-table"><table><thead>${row('th', head)}</thead><tbody>${rows.map((r) => row('td', r)).join('')}</tbody></table></div>`;
}

function renderMarkdown(raw) {
  if (!raw) return '';
  const src = String(raw).replace(/\r\n?/g, '\n');
  const codeBlocks = [];
  const withPlaceholders = src.replace(/```([A-Za-z0-9_+-]*)\n([\s\S]*?)```/g, (_, _lang, code) => {
    codeBlocks.push(`<pre><code>${esc(code.replace(/\n$/, ''))}</code></pre>`);
    return `\n\u0001CODE${codeBlocks.length - 1}\u0001\n`;
  });

  const lines = withPlaceholders.split('\n');
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    // Never draw horizontal rules inside messages; lines belong only between messages.
    if (/^-{3,}$|^\*{3,}$|^_{3,}$/.test(line.trim())) { i++; continue; }
    const cm = line.trim().match(/^\u0001CODE(\d+)\u0001$/);
    if (cm) { out.push(codeBlocks[Number(cm[1])]); i++; continue; }
    const hm = line.match(/^(#{1,4})\s+(.+)$/);
    if (hm) {
      out.push(`<div class="md-h">${renderInlineMarkdown(hm[2])}</div>`);
      i++; continue;
    }
    if (isTableStart(lines, i)) {
      const head = tableCells(line);
      const rule = tableCells(lines[i + 1]);
      const rows = [];
      i += 2;
      while (i < lines.length && lines[i].includes('|')) rows.push(tableCells(lines[i++]));
      out.push(renderTable(head, rule, rows));
      continue;
    }
    if (/^>\s?/.test(line)) {
      const qlines = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        qlines.push(lines[i].replace(/^>\s?/, ''));
        i++;
      }
      out.push(`<blockquote>${qlines.map(renderInlineMarkdown).join('<br>')}</blockquote>`);
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMarkdown(lines[i].replace(/^\s*[-*]\s+/, ''))}</li>`);
        i++;
      }
      out.push(`<ul>${items.join('')}</ul>`);
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMarkdown(lines[i].replace(/^\s*\d+\.\s+/, ''))}</li>`);
        i++;
      }
      out.push(`<ol>${items.join('')}</ol>`);
      continue;
    }
    const para = [];
    while (
      i < lines.length && lines[i].trim()
      && !/^\u0001CODE\d+\u0001$/.test(lines[i].trim())
      && !isTableStart(lines, i)
      && !/^#{1,4}\s+/.test(lines[i])
      && !/^>\s?/.test(lines[i])
      && !/^\s*[-*]\s+/.test(lines[i])
      && !/^\s*\d+\.\s+/.test(lines[i])
      && !/^-{3,}$|^\*{3,}$|^_{3,}$/.test(lines[i].trim())
    ) {
      para.push(renderInlineMarkdown(lines[i]));
      i++;
    }
    out.push(`<p>${para.join('<br>')}</p>`);
  }
  return out.join('');
}
