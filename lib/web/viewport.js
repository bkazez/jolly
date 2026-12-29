// iOS slides the whole page up behind its keyboard instead of shrinking it, and the head goes with it.
const VIEWPORT_CONTENT = document.querySelector('meta[name="viewport"]')?.getAttribute('content') || 'width=device-width,initial-scale=1,viewport-fit=cover';
let lastWidth = window.innerWidth;
let rotateTimers = [];
function clearScreenFit() {
  const root = document.documentElement.style;
  root.removeProperty('--screen-top');
  root.removeProperty('--screen-height');
  root.removeProperty('--foot');
  document.documentElement.classList.remove('kb-open');
}
function fitScreen() {
  const v = window.visualViewport, root = document.documentElement.style;
  if (!v) return;
  // Opening the iPhone keyboard shrinks height below width without changing width; only a width change is a rotation.
  if (Math.abs(window.innerWidth - lastWidth) > 1) {
    onRotate();
    return;
  }
  if (v.scale > 1.02) {
    // Never leave stale portrait or keyboard pixel dimensions pinned while zoomed in.
    clearScreenFit();
    return;
  }
  const kb = keyboardOpen();
  document.documentElement.classList.toggle('kb-open', kb);
  // An iPhone slides the page up to show the field. The chat already fits above the keyboard, so slide it back.
  if (kb && (window.scrollY || v.offsetTop)) window.scrollTo(0, 0);
  const top = kb ? 0 : Math.max(0, v.offsetTop);
  if (kb || top > 0 || Math.abs(v.height - window.innerHeight) > 2) {
    root.setProperty('--screen-top', `${top}px`);
    root.setProperty('--screen-height', `${v.height}px`);
  } else {
    root.removeProperty('--screen-top');
    root.removeProperty('--screen-height');
  }
  // The keyboard covers the strip the phone keeps clear at the bottom.
  if (kb) root.setProperty('--foot', '0px');
  else root.removeProperty('--foot');
  if (replyKeepVisible) requestAnimationFrame(() => ensureReplyVisible());
}
function onRotate() {
  lastWidth = window.innerWidth;
  tallest = { width: 0, height: 0 };
  dropSwipe();
  clearScreenFit();
  if (window.scrollX || window.scrollY) window.scrollTo(0, 0);
  // If iOS Safari carried over or amplified zoom across rotation, snap back to 1x while keeping pinch-zoom enabled.
  const vp = document.querySelector('meta[name="viewport"]');
  if (vp && (window.visualViewport?.scale || 1) > 1.02 && !/maximum-scale/.test(vp.getAttribute('content') || '')) {
    vp.setAttribute('content', `${VIEWPORT_CONTENT},maximum-scale=1`);
    requestAnimationFrame(() => vp.setAttribute('content', VIEWPORT_CONTENT));
  }
  for (const id of rotateTimers) clearTimeout(id);
  rotateTimers = [0, 120, 320].map((ms) => setTimeout(() => {
    tallest = { width: 0, height: 0 };
    fitScreen();
    if ((window.visualViewport?.scale || 1) <= 1.02 && (window.scrollX || window.scrollY)) window.scrollTo(0, 0);
  }, ms));
}
if (window.visualViewport) for (const on of ['resize', 'scroll']) window.visualViewport.addEventListener(on, fitScreen);
fitScreen();
window.addEventListener('orientationchange', onRotate);
if (screen.orientation && screen.orientation.addEventListener) screen.orientation.addEventListener('change', onRotate);
window.addEventListener('resize', () => {
  if (Math.abs(window.innerWidth - lastWidth) > 1) onRotate();
  else fitScreen();
});
