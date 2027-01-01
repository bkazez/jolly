// Apple's smooth ("continuous") corners for any page: include this after the page's styles and every
// border-radius given in px becomes one. Circles (50%) and pills (99px and up) are already Apple's shape.
// Chrome draws the curve itself (corner-shape). Safari and Firefox do not have that yet, so in
// Safari a mask cuts the corner and a border-image draws the line along it, and Firefox keeps its own round corners.
(() => {
  const REACH = 1.528665; // how far Apple's curve runs along each edge, for a radius of 1
  // The top left corner of UIBezierPath(roundedRect:cornerRadius:), for a radius of 1, inset by d.
  const curve = (r, d) => {
    const p = (x, y) => `${(x * r + d).toFixed(3)} ${(y * r + d).toFixed(3)}`;
    return `${p(0, REACH)}C${p(0, 1.088493)} ${p(0, 0.868407)} ${p(0.074911, 0.631494)}`
      + `C${p(0.16906, 0.372824)} ${p(0.372824, 0.16906)} ${p(0.631494, 0.074911)}C${p(0.868407, 0)} ${p(1.088493, 0)} ${p(REACH, 0)}`;
  };
  const svg = (size, body) => `url("data:image/svg+xml,${encodeURIComponent(
    `<svg xmlns='http://www.w3.org/2000/svg' width='${size}' height='${size}' viewBox='0 0 ${size} ${size}' preserveAspectRatio='none'>${body}</svg>`)}")`;
  const turn = (deg, size, body) => `<g transform='rotate(${deg} ${size / 2} ${size / 2})'>${body}</g>`;

  // One picture cut in nine: the line, what it encloses, or both. The mask and the line are both drawn from it, so
  // on a box too low for two whole corners the browser shrinks them alike. A mask of its own size rule cut off the line.
  function picture(c, width, color, fill) {
    const size = 3 * c, mid = size / 2 + 1, around = (path) => [0, 90, 180, 270].map((a) => turn(a, size, path)).join('');
    const inside = fill ? around(`<path d='M${curve(c / REACH, 0)}H${mid}V${mid}H0Z' fill='${fill}'/>`) : '';
    const line = width ? around(`<path d='M${curve((c - width / 2) / REACH, width / 2)}H${mid}M${width / 2} ${c - 1}V${mid}' fill='none' stroke='${color}' stroke-width='${width}'/>`) : '';
    return `${svg(size, inside + line)} ${c}${fill ? ' fill' : ''} / ${c}px stretch`;
  }

  const sheet = document.createElement('style');
  document.head.append(sheet);
  const probe = document.createElement('i');
  const resolve = (color) => {
    document.documentElement.append(probe);
    probe.style.color = color;
    const seen = getComputedStyle(probe).color;
    probe.remove();
    return seen;
  };

  function draw(native = CSS.supports('corner-shape', 'superellipse(1.7)')) {
    // Firefox has no mask cut in nine: there the browser's own round corners stay.
    if (!native && !CSS.supports('-webkit-mask-box-image', 'none')) { sheet.textContent = ''; return; }
    const radii = new Map(), widths = new Map(), fills = new Map();
    // Only inherit from a rule targeting the same element (states/classes), never an ancestor or prefix match.
    const sameEl = (sel, k) => sel === k || (sel.startsWith(k) && /^(?:\.|:(?!:)|\[|#)(?:[^\s>+~]*)$/.test(sel.slice(k.length)));
    const base = (map, sel) => [...map.keys()].filter((k) => sameEl(sel, k)).sort((a, b) => b.length - a.length)[0];
    const one = (sel, style) => {
      const out = [], radius = parseFloat(style.borderRadius);
      const prevR = radii.get(base(radii, sel));
      const prevFill = fills.get(base(fills, sel));
      // A box that starts as a pill and grows keeps the pill's round ends: a longer curve would not fit its first line.
      const low = style.minHeight || style.height, pill = low.endsWith('px') && radius * 2 >= parseFloat(low);
      if (style.borderRadius) radii.set(sel, /^[\d.]+px$/.test(style.borderRadius) && radius > 0 && radius < 99 && !pill ? radius : 0);
      const r = radii.get(base(radii, sel));
      // A later rule that squares or makes asymmetric corners has to undo what an earlier rule drew.
      if (!r) {
        if (parseFloat(style.borderRadius) === 0 || (style.borderRadius && prevR)) {
          return `${sel}{corner-shape:round;-webkit-mask-box-image:none;border-image:none${prevFill ? `;background:${prevFill}` : ''}}`;
        }
        return '';
      }
      if (native) return style.borderRadius ? `${sel}{border-radius:${r * REACH}px;corner-shape:superellipse(1.7)}` : '';
      const c = Math.round(r * REACH), shadow = style.boxShadow && style.boxShadow !== 'none';
      const noBorder = style.borderStyle === 'none' || style.borderWidth === '0px' || /^0(?:px)?(?:\s|$)/.test(style.border);
      const line = style.border.match(/^([\d.]+)px solid (.+)$/);
      const prevW = widths.get(base(widths, sel));
      if (noBorder) widths.set(sel, 0);
      else if (line) widths.set(sel, Number(line[1]));
      const width = noBorder ? 0 : (line ? Number(line[1]) : prevW);
      const rawColor = line ? line[2] : style.borderColor;
      const color = rawColor && !/^(initial|inherit|unset|revert|none|transparent)$/i.test(rawColor) ? rawColor : '';
      if (style.borderRadius && !shadow) {
        out.push(`border-radius:0;-webkit-mask-box-image:${picture(c, 0, '', '#000')};-webkit-box-decoration-break:clone;box-decoration-break:clone`);
      }
      if (noBorder && prevW) out.push(`border-image:none${prevFill ? `;background:${prevFill}` : ''}`);
      else if (width && color) {
        // A mask would cut off a shadow, so there the picture carries the background too.
        const fill = shadow && resolve(style.background || style.backgroundColor);
        if (fill) fills.set(sel, fill);
        out.push(`border-image:${picture(c, width, resolve(color), fill)}${fill ? ';background:none' : ''}`);
      }
      return out.length ? `${sel}{${out.join(';')}}` : '';
    };
    const walk = (rules) => [...rules].map((rule) => {
      if (rule.selectorText) return rule.selectorText.split(/,(?![^(]*\))/).map((s) => one(s.trim(), rule.style)).join('');
      return rule.media ? `@media ${rule.media.mediaText}{${walk(rule.cssRules)}}` : '';
    }).join('');
    sheet.textContent = [...document.styleSheets].filter((s) => s.ownerNode !== sheet)
      .map((s) => { try { return walk(s.cssRules); } catch { return ''; } }).join(''); // another site's stylesheet cannot be read
  }
  draw();
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => draw());
  window.smoothCorners = draw; // after adding styles of your own
})();
