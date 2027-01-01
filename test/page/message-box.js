// Every box he types in keeps one shape from its first line to its full height: the same four corners, and a focus ring with no gap (#541).
const { launch } = require('../quiet-chrome');
const base = process.argv[2];
let failed = 0;
const check = (label, ok, detail) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${label}${ok ? '' : `: ${JSON.stringify(detail)}`}`); if (!ok) failed = 1; };
const BOXES = {
  'message box': '<form class="compose-bar"><textarea></textarea></form>',
  'message box of a worker': '<form class="compose-bar is-worker"><textarea></textarea></form>',
  'order reply': '<form class="order-reply-form"><textarea class="order-reply-input"></textarea></form>',
  'question reply': '<textarea class="att-reply-input"></textarea>',
};
const SCALE = 2, CORNER = 18;
// Pixels of a 36 by 36 corner that may differ: Chrome smooths a bottom edge a little unlike a top one (8). A stretched corner is off by 160 or more.
const NOISE = 16;

(async () => {
  const browser = await launch();
  const reader = await browser.newPage();
  const run = async (screen, viewport, scheme) => {
    const page = await browser.newPage();
    page.on('pageerror', (e) => check('no script error', false, e.message));
    await page.setViewport({ ...viewport, deviceScaleFactor: SCALE });
    await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: scheme }]);
    await page.goto(base, { waitUntil: 'load' });
    await page.evaluate((boxes) => {
      const sheet = document.createElement('div');
      sheet.id = 'boxes';
      sheet.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:var(--bg)';
      let top = 10;
      for (const [name, html] of Object.entries(boxes)) for (const grow of ['one line', 'several lines', 'full height']) {
        const at = document.createElement('div');
        at.innerHTML = html;
        sheet.append(at);
        const ta = at.querySelector('textarea');
        // No bar around it, no grip, and nothing of its size left to the font.
        if (ta.form) ta.form.style.cssText = 'display:block;padding:0;border:0;background:none';
        document.body.append(sheet);
        const css = getComputedStyle(ta), low = parseFloat(css.minHeight), high = parseFloat(css.maxHeight) || 200;
        const height = Math.round({ 'one line': low, 'several lines': low + 24, 'full height': high }[grow]);
        ta.dataset.box = `${name}, ${grow}`;
        ta.style.cssText = `display:block;position:absolute;left:10px;top:${top}px;width:200px;height:${height}px;resize:none;transition:none;caret-color:transparent`;
        top += height + 10;
      }
      sheet.style.height = `${top}px`;
    }, BOXES);
    const cdp = await page.createCDPSession();
    await cdp.send('DOM.enable'); await cdp.send('CSS.enable');
    const { root } = await cdp.send('DOM.getDocument');
    const { nodeIds } = await cdp.send('DOM.querySelectorAll', { nodeId: root.nodeId, selector: '#boxes textarea' });
    for (const nodeId of nodeIds) await cdp.send('CSS.forcePseudoState', { nodeId, forcedPseudoClasses: ['focus'] });
    for (const native of [true, false]) {
      const spec = await page.evaluate((n) => {
        window.smoothCorners(n);
        const color = (v) => { const i = document.createElement('i'); i.style.color = v; document.body.append(i); const c = getComputedStyle(i).color; i.remove(); return c; };
        return { acc: color('var(--acc)'), bg: color('var(--bg)'), boxes: [...document.querySelectorAll('#boxes textarea')].map((t) => { const r = t.getBoundingClientRect(); return { name: t.dataset.box, x: r.x, y: r.y, w: r.width, h: r.height }; }) };
      }, native);
      const height = Math.ceil(Math.max(...spec.boxes.map((b) => b.y + b.h)) + 10);
      const shot = await page.screenshot({ encoding: 'base64', captureBeyondViewport: true, clip: { x: 0, y: 0, width: 220, height } });
      const seen = await reader.evaluate(async (png, { acc, bg, boxes }, scale, corner) => {
        const img = new Image(); img.src = `data:image/png;base64,${png}`; await img.decode();
        const canvas = new OffscreenCanvas(img.width, img.height), ctx = canvas.getContext('2d');
        const rgb = (v) => { ctx.fillStyle = v; ctx.fillRect(0, 0, 1, 1); return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3); };
        const ACC = rgb(acc), BG = rgb(bg);
        ctx.drawImage(img, 0, 0);
        const far = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]), span = far(ACC, BG), n = corner * scale;
        return boxes.map((box) => {
          const [x0, y0, w, h] = [box.x, box.y, box.w, box.h].map((v) => Math.round(v * scale));
          const data = ctx.getImageData(x0, y0, w, h).data;
          const px = (x, y) => [...data.slice((y * w + x) * 4, (y * w + x) * 4 + 3)];
          // Each corner, turned so that all four read as the top left one.
          const corners = [[0, 0], [1, 0], [1, 1], [0, 1]].map(([r, b]) => Array.from({ length: n * n }, (_, i) => px(r ? w - 1 - i % n : i % n, b ? h - 1 - (i / n | 0) : i / n | 0)));
          // From outside along every row and column, the first thing met is the ring.
          let gaps = 0;
          for (const c of corners) for (const at of [(i, j) => c[i * n + j], (i, j) => c[j * n + i]]) for (let i = 0; i < n; i++) {
            let j = 0;
            while (j < n && far(at(i, j), BG) < span * 0.25) j++;
            const near = [0, 1, 2, 3].map((k) => at(i, Math.min(n - 1, j + k)));
            if (j < n && Math.min(...near.map((p) => far(p, ACC))) > span * 0.45) gaps++;
          }
          return { name: box.name, gaps, corners };
        });
      }, shot, spec, SCALE, CORNER);
      const off = (a, b) => a.filter((p, i) => Math.hypot(p[0] - b[i][0], p[1] - b[i][1], p[2] - b[i][2]) > 60).length;
      const where = `${screen}, ${scheme}, ${native ? 'Chrome' : 'Safari'}'s corners`;
      for (const name of Object.keys(BOXES)) {
        const three = seen.filter((s) => s.name.startsWith(`${name}, `)), model = three[2].corners[0];
        check(`${where}: the ${name} has the same four corners at every height`, three.every((s) => s.corners.every((c) => off(c, model) <= NOISE)), three.map((s) => [s.name, s.corners.map((c) => off(c, model))]));
        check(`${where}: the ${name} has a focus ring with no gap at every height`, three.every((s) => s.gaps === 0), three.map((s) => [s.name, s.gaps]));
      }
    }
    await page.close();
  };
  const jobs = [];
  for (const scheme of ['light', 'dark']) jobs.push(run('phone', { width: 390, height: 844, isMobile: true, hasTouch: true }, scheme), run('desktop', { width: 1280, height: 800 }, scheme));
  await Promise.all(jobs);
  await browser.close();
  process.exit(failed);
})();
