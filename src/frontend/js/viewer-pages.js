/* The page column: page list, thumbnails, rendering, navigation, zoom. */

// ── Left panel toggle ───────────────────────────────────────────────────────
let leftCollapsed = false;
function toggleLeftPanel() {
  leftCollapsed = !leftCollapsed;
  const panel = document.getElementById('left-panel');
  const arrow = document.getElementById('lp-arrow');
  const title = document.getElementById('lp-title-text');
  const btn   = document.getElementById('lp-toggle');
  panel.classList.toggle('collapsed', leftCollapsed);
  // Flip the chevron (the svg holds a single polyline, not a path "d")
  if (arrow) arrow.innerHTML = leftCollapsed
    ? '<polyline points="9 18 15 12 9 6"/>'    // > (expand)
    : '<polyline points="15 18 9 12 15 6"/>';  // < (collapse)
  if (btn) btn.title = window.t(leftCollapsed ? 'ui.expand_panel' : 'lp_toggle.collapse_panel_tip');
  title.style.display = leftCollapsed ? 'none' : '';
  _refitAfterPanelSlide(panel);
}

// A side panel changes the canvas width over its .2s slide.  Re-fit when the
// slide has FINISHED: a fit taken mid-slide measures a canvas still on its way
// (the v3.5 "resized a bit, but not enough" report — on a heavy document the
// slide ran past a fixed 220ms guess, and the ResizeObserver, which fires on
// rendered frames only, did not always follow up).  While a panel slides,
// observer-driven re-fits are skipped; transitionend ends the slide, with a
// timeout for when it never comes (no frames), and one re-check after that.
let _panelSliding = 0;
function _refitAfterPanelSlide(panelEl) {
  if (typeof _refitForCanvasWidth !== 'function') return;
  _panelSliding++;
  let done = false;
  const onEnd = (e) => {
    if (e && e.target === panelEl && (!e.propertyName || e.propertyName === 'width')) finish();
  };
  function finish() {
    if (done) return;
    done = true;
    _panelSliding = Math.max(0, _panelSliding - 1);
    if (panelEl && panelEl.removeEventListener) panelEl.removeEventListener('transitionend', onEnd);
    _refitForCanvasWidth();
    setTimeout(_refitForCanvasWidth, 250);   // cheap no-op unless the width moved again
  }
  if (panelEl && panelEl.addEventListener) panelEl.addEventListener('transitionend', onEnd);
  setTimeout(finish, 700);
}

// ── Left panel horizontal resize ────────────────────────────────────────────
// Drag the handle on the panel/canvas seam to widen the panel so long bookmark
// titles are readable. Width is stored on :root's --left-w and persisted.
const LEFT_W_MIN = 140, LEFT_W_MAX = 600;
function _setLeftWidth(px) {
  px = Math.max(LEFT_W_MIN, Math.min(LEFT_W_MAX, Math.round(px)));
  document.documentElement.style.setProperty('--left-w', px + 'px');
  return px;
}
function startLeftResize(ev) {
  ev.preventDefault();
  const panel  = document.getElementById('left-panel');
  const handle = document.getElementById('left-resize');
  const startX = ev.clientX;
  const startW = panel.getBoundingClientRect().width;
  document.body.classList.add('left-resizing');
  if (handle) handle.classList.add('dragging');

  function onMove(e) { _setLeftWidth(startW + (e.clientX - startX)); }
  function onUp() {
    document.removeEventListener('mousemove', onMove);
    document.removeEventListener('mouseup', onUp);
    document.body.classList.remove('left-resizing');
    if (handle) handle.classList.remove('dragging');
    const w = getComputedStyle(document.documentElement)
                .getPropertyValue('--left-w').trim();
    try { localStorage.setItem('pw_left_w', w); } catch (_) {}
  }
  document.addEventListener('mousemove', onMove);
  document.addEventListener('mouseup', onUp);
}
// Restore a saved panel width on boot.
(function _restoreLeftWidth() {
  try {
    const saved = parseInt(localStorage.getItem('pw_left_w'), 10);
    if (saved) _setLeftWidth(saved);
  } catch (_) {}
})();

// ── Right panel toggle ──────────────────────────────────────────────────────
let rightCollapsed = true;
function toggleRightPanel() {
  rightCollapsed = !rightCollapsed;
  const rp = document.getElementById('right-panel');
  rp.classList.toggle('collapsed', rightCollapsed);
  _refitAfterPanelSlide(rp);
  // Text editing is gated on the panel being OPEN, not just on the tool being
  // armed — closing the panel is how the user puts the toolset away, and a
  // page click afterwards must go back to selecting text, not rewriting it.
  if (typeof _etActive === 'function') {
    if (_etActive()) _etLoadForCurrentPage();
    else {
      _etCloseEntry(); _etCancelBlock(); _etHideCtx();
      _etClearOverlays(); _etPage = null;
    }
  }
}

// The right panel has three tabs, split by what a tool does to the document:
//   comment — objects on top of the page, listed under the tools; removable
//   edit    — changes the document itself (Undo until you save)
//   sign    — form fields and signatures
// The comments list shows on the Comment tab only.  Every tool belongs to
// exactly one tab (_tabForTool), and arming a tool brings its tab forward, so
// a tool's settings are never armed out of sight.
const _RIGHT_MODES = ['comment', 'edit', 'sign'];
const _TOOL_TAB = {
  sticky: 'comment', text: 'comment', callout: 'comment', stamp: 'comment',
  highlight: 'comment', underline: 'comment', strikeout: 'comment', squiggly: 'comment',
  rect: 'comment', ellipse: 'comment', line: 'comment', polygon: 'comment',
  pen: 'comment', measure: 'comment',
  edittext: 'edit', pagetext: 'edit', image: 'edit', redact: 'edit',
  watermark: 'edit', crop: 'edit', link: 'edit',
  formfield: 'sign', signature: 'sign', tick: 'sign', cross: 'sign', date: 'sign',
};
function _tabForTool(tool) { return _TOOL_TAB[tool] || 'comment'; }

let _rightMode = 'comment';
function setRightMode(mode) {
  // Callers from before v3.2 ask for the old two views: 'annots' was the list
  // (now on the Comment tab); 'tools' just meant "not the list".
  if (mode === 'annots') mode = 'comment';
  if (_RIGHT_MODES.indexOf(mode) === -1) return;
  _rightMode = mode;
  // A tool — or an annotation being edited — that lives on another tab would
  // otherwise stay armed with its settings hidden.  Put it away.
  const held = _activeAnnotTool || (_draft && _draft.tool);
  if (held && _tabForTool(held) !== mode) {
    commitDraft();
    if (_activeAnnotTool) _disarmTool();
  }
  _RIGHT_MODES.forEach(m => {
    const grp = document.getElementById('rp-group-' + m);
    if (grp) grp.style.display = (m === mode) ? '' : 'none';
    const btn = document.getElementById('rp-seg-' + m);
    if (btn) btn.classList.toggle('active', m === mode);
  });
  const list = document.getElementById('rp-comments');
  if (list) list.style.display = (mode === 'comment') ? '' : 'none';
  _refreshStyleRows();
}

// ── Load page list ──────────────────────────────────────────────────────────
async function loadPageList() {
  try {
    const res  = await _vFetch('/api/viewer/pages', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({session_id: SESSION_ID})
    });
    const data = await res.json();
    allPages = data.pages || [];

    // Sync lock-button state with server
    _updateLockButton(!!data.is_protected);

    // Sync read-only state: the file opens freely but forbids editing
    _applyRestrictedMode(!!data.restricted);

    // File needs a password before it can be shown
    if (data.needs_password) {
      const filename = (SESSION_ID && sessions) ? 'this document' : 'document';
      _showOpenPasswordDialog(
        data.filename || 'this document',
        null, true  // isSession = true (preloaded file)
      );
      hideLoading();
      return;
    }

    if (_tabs[_activeTabIdx] && allPages.length) {
      _tabs[_activeTabIdx].label = allPages[0].filename;
      _renderTabBar();
    }
    const startIdx = allPages.findIndex(p => p.id === currentPageId);
    currentIdx = startIdx >= 0 ? startIdx : 0;
    if (allPages.length && !currentPageId) currentPageId = allPages[0].id;
    // Ask the server for the opening page's bitmap NOW, before the thumbnail
    // rail and the placeholder column are built, so the round-trip overlaps
    // that layout work instead of queueing behind it. Nothing is applied here
    // — see _prefetchRender.
    _prefetchRender(currentPageId);
    // Build the thumbnails after currentIdx settles, so the list marks the page
    // we are actually opening on rather than the one the previous state left in
    // the variable.
    const hadThumbPos = (typeof _pendingThumbScroll === 'number');
    renderThumbList();
    // Nothing remembered for the pane, but the document opens part-way in (a
    // session restored on a page, or a reload after pages were reordered):
    // show that page's thumb instead of a top-of-list matching nothing.
    if (!hadThumbPos && currentIdx > 0) _scrollThumbIntoView(currentIdx);
    // Build the continuous-scroll column of page blocks
    await buildPageColumn();
    // Position the viewport (instant, no animation on first load)
    _restoreScrollAnchor();
    hideLoading();
    _updateViewerEmptyState();
  } catch(e) {
    if (e.name === 'AbortError') return;  // tab switched — request cancelled, not an error
    showToast(window.t('toast.failed_to_load_pages') + e.message, 'error');
    hideLoading();
    _updateViewerEmptyState();
  }
}

// ── Thumbnail list ──────────────────────────────────────────────────────────
// The viewer's rail does NOT reorder pages (Layout does), so the browser's own
// image drag is switched off: dragging a thumbnail used to pull a ghost image
// across the window, which read as a reorder feature that was broken (v3.4).
// The number a page goes by everywhere: its place in the document, as in the
// toolbar, Print and page ranges.  (page_num is its number in the file it came from.)
function _pageNo(p) { return allPages.indexOf(p) + 1; }

function renderThumbList() {
  const list = document.getElementById('thumb-list');
  if (!list) return;
  // A plain re-render (one page's thumbnail changed) keeps the pane where the
  // user left it; a tab switch overrides that with the position parked for the
  // tab being restored.
  const want = (typeof _pendingThumbScroll === 'number') ? _pendingThumbScroll
                                                         : list.scrollTop;
  _pendingThumbScroll = null;
  list.innerHTML = allPages.map((p, i) => `
    <div class="thumb-item${i === currentIdx ? ' active' : ''}"
         id="thumb-${p.id}" onclick="goToPage(${i})"
         draggable="false" ondragstart="return false"
         oncontextmenu="showPageCtx(event, '${p.id}')">
      <img src="data:image/png;base64,${p.thumbnail}" alt="Page ${i + 1}"
           draggable="false"
           loading="lazy"${_thumbBoxStyle(p)} onload="this.style.aspectRatio=''">
      <div class="thumb-label" data-n="${i + 1}">${window.t('ui.page_abbr', {n: i + 1})}</div>
    </div>
  `).join('');
  _setThumbScroll(list, want);
}

// Reserve each thumbnail's box before its image decodes.  Without it every item
// is label-height until the (lazily decoded) image arrives, the pane is a
// fraction of its eventual height, and a scroll position set on it is clamped
// to that stub height and left there once the images grow the list.
// The ratio is an estimate — it comes from the MediaBox and ignores /Rotate —
// so the decoded image takes over via onload.
function _thumbBoxStyle(p) {
  const w = +p.width_pts, h = +p.height_pts;
  return (w > 0 && h > 0) ? ` style="aspect-ratio:${w}/${h}"` : '';
}

function _setThumbScroll(list, top) {
  list.scrollTop = top;
  if (!top) return;
  // Belt and braces for the first paint after a rebuild: if the pane is still
  // shorter than the target the browser clamped us, so try again once layout
  // has caught up.  This only ever moves *down* to the target, so a user scroll
  // in the meantime is left alone.
  requestAnimationFrame(() => { if (list.scrollTop < top - 1) list.scrollTop = top; });
}

function _scrollThumbIntoView(idx, smooth) {
  const el = document.getElementById('thumb-' + (allPages[idx]?.id || ''));
  if (el) el.scrollIntoView({block: 'nearest', behavior: smooth ? 'smooth' : 'auto'});
}

function updateThumbActive() {
  document.querySelectorAll('.thumb-item').forEach((el, i) => {
    el.classList.toggle('active', i === currentIdx);
  });
  _scrollThumbIntoView(currentIdx, true);   // keep the active thumb in view
}

function markThumbsWithMatches() {
  // Clear all match indicators
  document.querySelectorAll('.thumb-item').forEach(el => el.classList.remove('has-match'));
  // Set indicators for pages with matches
  const matchedPages = new Set(searchMatches.map(m => m.page_idx));
  matchedPages.forEach(idx => {
    const id = allPages[idx]?.id;
    if (id) document.getElementById('thumb-' + id)?.classList.add('has-match');
  });
}

// ── Page column — build multi-page DOM ──────────────────────────────────────
async function buildPageColumn() {
  const col = document.getElementById('canvas-column');
  col.innerHTML = '';
  _pageBlocks.clear();
  _clearRenderQueue();

  // Measure thumbnail aspect ratios to pre-size placeholder blocks,
  // minimising layout shift as real renders arrive.
  const thumbAspects = await Promise.all(allPages.map(p => new Promise(resolve => {
    const img = new Image();
    img.onload  = () => resolve(img.naturalHeight / Math.max(1, img.naturalWidth));
    img.onerror = () => resolve(11 / 8.5);  // fallback: letter portrait
    img.src = 'data:image/png;base64,' + p.thumbnail;
  })));

  const area = document.getElementById('canvas-area');
  // Placeholder width tracks the layout: full width in single, ~half (less the
  // grid gap) per column in two-up — so an unrendered placeholder never blows
  // out a grid column before its real (fitted) render arrives.
  const _cols = (_pageLayout === 'two-up') ? 2 : 1;
  const colW  = Math.max(300, ((area ? area.clientWidth : 800) - 48 - (_cols - 1) * 20) / _cols);

  allPages.forEach((p, i) => {
    const block = document.createElement('div');
    block.className      = 'page-block';
    block.id             = 'page-block-' + p.id;
    block.dataset.idx    = i;
    block.dataset.pageId = p.id;

    const ph = document.createElement('div');
    ph.className    = 'page-placeholder';
    ph.style.width  = colW + 'px';
    ph.style.height = Math.round(colW * thumbAspects[i]) + 'px';
    block.appendChild(ph);
    col.appendChild(block);

    if (i < allPages.length - 1) {
      const gap = document.createElement('div');
      gap.className = 'page-gap';
      col.appendChild(gap);
    }

    _pageBlocks.set(p.id, {
      block, placeholder: ph,
      canvas: null, hlOv: null, annotOv: null, selOv: null, linkOv: null,
      image: null, pageW: 0, pageH: 0, renderScale: 1.5,
      rendered: false, rendering: false,
    });
  });

  _setupLazyRender();
  _setupScrollTracking();
  updatePageNav();
}

// ── Lazy rendering (IntersectionObserver) ────────────────────────────────────
function _setupLazyRender() {
  if (_renderObserver) _renderObserver.disconnect();
  _renderObserver = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      _triggerRenderAround(parseInt(entry.target.dataset.idx, 10));
    });
  }, {
    root:       document.getElementById('canvas-area'),
    rootMargin: '400px 0px',
    threshold:  0,
  });
  allPages.forEach(p => {
    const block = document.getElementById('page-block-' + p.id);
    if (block) _renderObserver.observe(block);
  });
}

function _triggerRenderAround(centreIdx) {
  const lo = Math.max(0, centreIdx - PRERENDER_MARGIN);
  const hi = Math.min(allPages.length - 1, centreIdx + PRERENDER_MARGIN);
  for (let i = lo; i <= hi; i++) {
    const st = _pageBlocks.get(allPages[i].id);
    if (!st) continue;
    if (!st.rendered && !st.rendering) renderPageBlock(i);
    // Coming into view after a live zoom skipped it — draw it properly now,
    // before the CSS-stretched stand-in can be seen.
    else if (st.needsRedraw) redrawPageBlock(allPages[i].id);
  }
}

// ── Base-render queue ────────────────────────────────────────────────────────
// Every page that scrolls past fires _triggerRenderAround, and each render is a
// POST the server answers under a process-wide native lock (all pdfium work is
// serialised — see routes/viewer.py).  Firing them the moment they are asked
// for meant a fast flick through a long document queued a render for every page
// crossed: the pages the user actually STOPPED on sat behind a hundred pages
// already scrolled past, so the viewport stayed blank for seconds, and the
// request burst also blew through the server's rate limit.
//
// So renders go through a queue with a small concurrency window, and each entry
// is re-checked against the CURRENT viewport at dispatch time.  A page the user
// has already scrolled away from is dropped instead of rendered — the work is
// only worth doing for where they are now.
const RENDER_CONCURRENCY = 3;
let _renderQueue   = [];      // [{idx, at}] waiting for a base render
let _renderActive  = 0;       // renders currently in flight
let _renderDropped = false;   // something was skipped as stale — sweep on drain

// ── Opening-page render prefetch ─────────────────────────────────────────────
// The base-render POST for the page a document opens on, started the moment the
// page list lands and parked here until the normal render path asks for it.
//
// The wait it removes is dead time, not work: the lazy observer is the only
// thing that ever starts a render, and it cannot report a block visible until
// the browser has laid out and composited the whole placeholder column and
// decoded the thumbnail rail — both O(pages), both on the main thread. The
// server answers a base render in tens of milliseconds and spent all of that
// idle, waiting to be asked.
//
// Why a prefetch rather than simply rendering the opening page early: the FIRST
// render to arrive is what sets the opening fit-to-width zoom, and every block
// that swaps a placeholder for a real canvas moves the anchor _pendingPin is
// restoring. Rendering early reorders both, and both are pinned down by
// regression tests for field bugs (viewer_fit_width's mislisted landscape page,
// viewer_tab_scroll's per-tab positions). So only the round-trip moves:
// _renderPageBlockNow still builds the DOM at exactly the same point in exactly
// the same order, it just finds the answer already waiting.
let _renderPrefetch = new Map();   // page_id → Promise<render JSON | null>

// Not folded into _clearRenderQueue: that runs from buildPageColumn, which
// happens AFTER the prefetch is started and would throw it away.
function _clearRenderPrefetch() { _renderPrefetch = new Map(); }

// Start the base render for `page_id` now. Never rejects — a failure, or a tab
// switch aborting it, resolves to null and the consumer falls back to its own
// fetch. The prefetch can save time; it can never change the outcome.
function _prefetchRender(page_id) {
  if (!SESSION_ID || !page_id || _renderPrefetch.has(page_id)) return;
  _renderPrefetch.set(page_id, _vFetch('/api/viewer/render', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: SESSION_ID, page_id })
  })
  .then(r => r.json())
  .then(d => (d && !d.error) ? d : null)
  .catch(() => null));
}

// One-shot: hand the pending prefetch to the first render that asks, so a
// re-render (zoom, annotation commit) always goes back to the server.
function _takePrefetchedRender(page_id) {
  const pending = _renderPrefetch.get(page_id);
  if (pending === undefined) return null;
  _renderPrefetch.delete(page_id);
  return pending;
}

function _clearRenderQueue() {
  _renderQueue   = [];
  _renderActive  = 0;
  _renderDropped = false;
}

function _scrollTopNow() {
  const area = document.getElementById('canvas-area');
  return area ? area.scrollTop : 0;
}

// Is this page still worth rendering, or has the user moved on?
//
// `queuedAt` is the scroll position when the render was asked for.  If the
// viewport has not moved since, nothing has been scrolled past and whoever
// queued it still wants it — that keeps explicit, non-observer callers (and a
// stationary user) working exactly as before.  Only once the view HAS moved does
// distance decide, and the band kept has to be at least what the lazy observer
// legitimately warms: the viewport plus PRERENDER_MARGIN pages either side, or
// pre-rendering ahead of the scroll would be undone as fast as it is requested.
//
// Placeholder blocks are pre-sized from the thumbnails, so this geometry is
// meaningful before the real render lands.
function _renderStillWanted(idx, queuedAt) {
  const p = allPages[idx];
  if (!p) return false;
  if (p.id === currentPageId) return true;      // never drop the page in view
  const st   = _pageBlocks.get(p.id);
  const area = document.getElementById('canvas-area');
  if (!st || !st.block || !area) return true;   // can't tell — let it through
  if (queuedAt !== undefined && area.scrollTop === queuedAt) return true;
  const o = st.block.offsetTop, h = st.block.offsetHeight;
  const margin = Math.max(600, area.clientHeight) + (PRERENDER_MARGIN + 1) * h;
  const top = area.scrollTop - margin;
  const bot = area.scrollTop + area.clientHeight + margin;
  return (o + h >= top && o <= bot);
}

// Re-offer anything near the viewport that a stale-drop skipped, so a page can
// never be left blank just because the user scrolled through it and back.
function _sweepVisibleRenders() {
  for (let i = 0; i < allPages.length; i++) {
    const st = _pageBlocks.get(allPages[i].id);
    if (!st || st.rendered || st.rendering) continue;
    if (_renderStillWanted(i)) renderPageBlock(i);
  }
}

function _pumpRenderQueue() {
  while (_renderActive < RENDER_CONCURRENCY && _renderQueue.length) {
    const { idx, at } = _renderQueue.shift();
    const p   = allPages[idx];
    const st  = p && _pageBlocks.get(p.id);
    if (!st) continue;                          // page went away (tab switch)
    if (st.rendered) { st.rendering = false; continue; }
    if (!_renderStillWanted(idx, at)) {
      st.rendering   = false;                   // free it to be asked for again
      _renderDropped = true;
      continue;
    }
    _renderActive++;
    _renderPageBlockNow(idx).then(_afterRender, _afterRender);
  }
}

function _afterRender() {
  _renderActive--;
  if (_renderQueue.length) { _pumpRenderQueue(); return; }
  if (_renderActive > 0) return;                // wait for the rest to land
  // Drained after dropping stale work — make sure nothing visible was lost.
  // Guarded by the flag so a page that fails to render can't loop forever.
  if (_renderDropped) { _renderDropped = false; _sweepVisibleRenders(); }
}

// ── Scroll tracking — update the current-page indicator ─────────────────────
function _setupScrollTracking() {
  const area = document.getElementById('canvas-area');
  if (area) area.addEventListener('scroll', _onAreaScroll, { passive: true });
}

function _onAreaScroll() {
  // A scroll that moved the viewport somewhere we didn't put it means the user
  // is taking over — abandon any pending re-pin so we never yank them back.
  if (_pendingPin) {
    const area = document.getElementById('canvas-area');
    const ours = area && _selfScrollAt &&
                 Math.abs(area.scrollTop  - _selfScrollAt.top)  <= 1 &&
                 Math.abs(area.scrollLeft - _selfScrollAt.left) <= 1;
    if (!ours) _pendingPin = null;
  }
  // Sharpen pages that scroll/pan into view while zoomed in (debounced inside).
  _scheduleSharpRender();
  if (_scrollRafId) return;
  _scrollRafId = requestAnimationFrame(() => { _scrollRafId = null; _updateCurrentFromScroll(); });
}

function _updateCurrentFromScroll() {
  const area = document.getElementById('canvas-area');
  if (!area || !allPages.length) return;
  const areaRect = area.getBoundingClientRect();
  const viewRef  = areaRect.top + areaRect.height * 0.35;

  let bestIdx = currentIdx, bestDist = Infinity;
  allPages.forEach((p, i) => {
    const block = document.getElementById('page-block-' + p.id);
    if (!block) return;
    const r = block.getBoundingClientRect();
    const dist = Math.abs(r.top + r.height / 2 - viewRef);
    if (dist < bestDist) { bestDist = dist; bestIdx = i; }
  });

  if (bestIdx !== currentIdx) {
    currentIdx    = bestIdx;
    currentPageId = allPages[bestIdx].id;
    const st = _pageBlocks.get(currentPageId);
    if (st) { pageW = st.pageW; pageH = st.pageH; renderScale = st.renderScale; }
    pageAnnotations = allAnnotations[currentPageId] || [];
    updateThumbActive();
    updatePageNav();
    renderComments();
    // The watermark previews on the page the user is looking at, and that is
    // also what Stamp applies to — so it has to follow the scroll, or the
    // preview and the target drift apart silently.
    if (_activeAnnotTool === 'watermark') wmViewerPreview();
    // The Pointer loads one page's text at a time, so it follows too.
    if (_etActive()) _etLoadForCurrentPage();
  }
}

// ── Render a single page block ───────────────────────────────────────────────
// Public entry point: claim the page and get in line.  `rendering` is set here,
// at QUEUE time, so the same page is never asked for twice while it waits.
function renderPageBlock(idx) {
  if (idx < 0 || idx >= allPages.length) return;
  const p  = allPages[idx];
  const st = _pageBlocks.get(p.id);
  if (!st || st.rendered || st.rendering) return;
  st.rendering = true;
  _renderQueue.push({ idx, at: _scrollTopNow() });
  _pumpRenderQueue();
}

async function _renderPageBlockNow(idx) {
  const p  = allPages[idx];
  const st = _pageBlocks.get(p.id);
  if (!st) return;

  try {
    // The opening page's bitmap was asked for when the page list landed; take
    // it if it is waiting, otherwise ask now. A prefetch that failed or was
    // aborted resolves to null and falls through to the normal request.
    let data = null;
    const prefetched = _takePrefetchedRender(p.id);
    if (prefetched) data = await prefetched;
    if (!data) {
      const res = await _vFetch('/api/viewer/render', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({session_id: SESSION_ID, page_id: p.id})
      });
      data = await res.json();
    }
    if (data.error) throw apiErr(data);

    const img = new Image();
    img.onload = () => {
      st.pageW = data.page_w; st.pageH = data.page_h; st.renderScale = data.scale;
      st.image = img; st.imageScale = data.scale; st.rendered = true; st.rendering = false;
      // First render of a freshly opened document: fit the page to the
      // canvas width before building, so the document opens fully visible.
      if (_fitWidthPending) {
        _fitWidthPending = false;
        _fitWidestPts    = Math.max(st.pageW || 0, _docWidestWidthPts());
        _applyFitZoom(_fitZoomFor(_fitNaturalW(st)));
      } else if (st.pageW > _fitWidestPts + 1 && _zoomMode === 'fit') {
        // This page turned out wider than anything the opening fit knew about
        // — the page list under-reported it (dimensions recorded before a
        // /Rotate was taken into account, or a session recovered without
        // them).  Re-fit to what we now know, but only while the zoom is still
        // the one we chose: once the user has zoomed, the view is theirs.
        _fitWidestPts = st.pageW;
        _applyFitZoom(_fitZoomFor(_logicalW(st)));
      }
      _buildPageBlockDOM(p.id, img);
      if (p.id === currentPageId) {
        pageW = st.pageW; pageH = st.pageH; renderScale = st.renderScale;
        hideLoading();
        // Final bootstrap milestone — the opening page is now on screen.
        if (!window.__firstPageShown && window.bootMark) {
          window.__firstPageShown = true;
          bootMark('first page rendered & displayed');
        }
      }
      drawPageHighlights(p.id);
      drawPageAnnotations(p.id);
      drawEditableHitAreas(p.id);
      _populateLinkOverlay(p.id, st);
      // A re-render invalidates annot_idx values — drop any area selection on
      // this page rather than risk acting on stale records. (The clipboard is
      // unaffected: it was snapshotted at copy time.)
      if (_areaSelection && _areaSelection.page_id === p.id) _areaSelection = null;
      // A page near a pending jump just gained its real height — re-pin the
      // target so it stays at the top of the viewport.
      // (A held anchor cares about every page above it, not just its neighbours
      // — any of them settling to its real height shifts the anchor down.)
      // ANY page above the target counts, not only its PRERENDER_MARGIN
      // neighbours: the lazy observer's 400px margin reaches the page above the
      // target, whose own _triggerRenderAround queues pages further up still.
      // When one of those landed after the pin had let go, its real height
      // replaced the estimate and pushed the target down a page — a far
      // thumbnail click showed the page BEFORE the one clicked (v3.4 fix).
      if (_pendingPin && idx <= _pendingPin.idx) _applyPendingPin();
      // If this re-render was triggered by lifting an annotation, build the
      // draft now (the block was just rebuilt, so it's safe to attach to).
      if (_pendingLift && _pendingLift.page_id === p.id) {
        const pl = _pendingLift; _pendingLift = null;
        _buildLiftedDraft(pl.info, pl.page_id);
      }
      // If the page opened already zoomed in, upgrade it to a sharp render.
      _scheduleSharpRender();
    };
    img.src = 'data:image/png;base64,' + data.image;
    // loadAllAnnotations() fetches every page's annotations in ONE call when the
    // document opens and keeps allAnnotations up to date on every edit, so the
    // per-page refetch is only needed when this page is missing from that cache
    // (a render that beat the bulk load).  Skipping it when the answer is
    // already known removes a whole request per page from a fast scroll —
    // img.onload above draws this page's annotations either way.
    if (!allAnnotations[p.id]) loadAnnotations(p.id);
    loadEditableAnnots(p.id);
  } catch(e) {
    st.rendering = false;
    if (e.name === 'AbortError') return;  // tab switched — request cancelled, not an error
    if (p.id === currentPageId) { showToast(window.t('toast.render_failed') + e.message, 'error'); hideLoading(); }
  }
}

function _setSvgSize(svg, w, h) {
  svg.setAttribute('width', w); svg.setAttribute('height', h);
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
}

// Logical (base-scale) pixel dimensions of a page — pageW/H in points × the
// *logical* renderScale that overlay coordinate math is calibrated to.  These
// are independent of the resolution st.image was actually rendered at: a sharp
// zoom-in re-render gives a bigger st.image, but the canvas stays this logical
// size and drawImage downsamples into it.  At base scale these equal the
// image's natural width/height, so existing geometry is unchanged.
function _logicalW(st) { return st.pageW * st.renderScale; }
function _logicalH(st) { return st.pageH * st.renderScale; }

function _buildPageBlockDOM(page_id, img) {
  const st = _pageBlocks.get(page_id);
  if (!st) return;
  const w = Math.round(_logicalW(st) * zoomLevel);
  const h = Math.round(_logicalH(st) * zoomLevel);
  const ns = 'http://www.w3.org/2000/svg';

  const canvas = document.createElement('canvas');
  canvas.className = 'page-canvas';
  canvas.width = w; canvas.height = h;
  canvas.getContext('2d').drawImage(img, 0, 0, w, h);

  const hlOv = document.createElementNS(ns, 'svg');
  hlOv.className.baseVal = 'page-hl-overlay'; _setSvgSize(hlOv, w, h);

  const annotOv = document.createElementNS(ns, 'svg');
  annotOv.className.baseVal = 'page-annot-overlay'; _setSvgSize(annotOv, w, h);

  const selOv = document.createElementNS(ns, 'svg');
  selOv.className.baseVal = 'page-sel-overlay'; _setSvgSize(selOv, w, h);

  // Link overlay: hit-areas over the document's own URL links.  A plain div of
  // absolutely-positioned children (like the form overlay) rather than SVG, so
  // the hover affordance is ordinary CSS :hover and the target URL can ride
  // along as a native `title` tooltip.  Deliberately BELOW the edit overlay and
  // the form widgets: an annotation or a fillable field sitting on top of a link
  // is the thing the click is for.
  const linkOv = document.createElement('div');
  linkOv.className = 'page-link-overlay';
  linkOv.id        = 'link-ov-' + page_id;
  linkOv.style.cssText = `width:${w}px;height:${h}px;`;

  // Edit overlay: transparent hit-areas for selecting/lifting committed
  // annotations. Sits above the others; pointer-events gated to pointer mode.
  const editOv = document.createElementNS(ns, 'svg');
  editOv.className.baseVal = 'page-edit-overlay'; _setSvgSize(editOv, w, h);
  editOv.style.position = 'absolute'; editOv.style.top = '0'; editOv.style.left = '0';
  editOv.style.zIndex = '450';

  const formOv = document.createElement('div');
  formOv.className = 'page-form-overlay';
  formOv.id        = 'form-ov-' + page_id;
  formOv.style.cssText = `width:${w}px;height:${h}px;`;

  st.canvas = canvas; st.hlOv = hlOv; st.annotOv = annotOv; st.selOv = selOv;
  st.editOv = editOv; st.linkOv = linkOv;
  st.block.innerHTML = '';
  st.block.appendChild(canvas);
  st.block.appendChild(hlOv);
  st.block.appendChild(annotOv);
  st.block.appendChild(selOv);
  st.block.appendChild(linkOv);
  st.block.appendChild(editOv);
  st.block.appendChild(formOv);
  // A live annotation draft on this page was just wiped with the old DOM.
  // Re-attach it: committing shape N re-renders the page async, and by the time
  // the fresh raster lands the user is often already drawing shape N+1 — without
  // this, that draft silently vanishes from screen (while staying live in JS)
  // and only shows up when the NEXT draw commits it.
  if (_draft && _draft.block === st.block) {
    if (_draft.svg)       st.block.appendChild(_draft.svg);
    if (_draft.textInput) st.block.appendChild(_draft.textInput);
  }
  _populateFormOverlay(page_id, st);
  _populateLinkOverlay(page_id, st);
  // _buildPageBlockDOM replaces the block's children, so the Pointer's
  // hit-areas go with them and have to be put back.
  if (typeof _etActive === 'function' && _etActive() && _etPage === page_id) {
    _etRenderOverlays();
  }
}

// Layout-only resize: give the block its new on-screen size without touching
// the bitmap.  The canvas keeps its old pixels, stretched by CSS — wrong-looking
// up close, but this is only used for pages that are off-screen during a live
// zoom gesture, where what matters is that the column's height stays right so
// the anchored scroll position lands where it should.  st.needsRedraw brings
// them back to a real redraw before they can be seen.
function _resizePageBlockCss(page_id) {
  const st = _pageBlocks.get(page_id);
  if (!st?.canvas) return;
  const w = Math.round(_logicalW(st) * zoomLevel);
  const h = Math.round(_logicalH(st) * zoomLevel);
  const els = [st.canvas, st.hlOv, st.annotOv, st.selOv, st.editOv,
               document.getElementById('form-ov-' + page_id),
               document.getElementById('link-ov-' + page_id)];
  els.forEach(el => { if (el) { el.style.width = w + 'px'; el.style.height = h + 'px'; } });
  st.needsRedraw = true;
}

function redrawPageBlock(page_id) {
  const st = _pageBlocks.get(page_id);
  if (!st?.image || !st.canvas) return;
  const w = Math.round(_logicalW(st) * zoomLevel);
  const h = Math.round(_logicalH(st) * zoomLevel);
  st.needsRedraw = false;
  // Drop any CSS stand-in size from a live gesture — the real sizes below own it.
  [st.canvas, st.hlOv, st.annotOv, st.selOv, st.editOv].forEach(el => {
    if (el) { el.style.width = ''; el.style.height = ''; }
  });
  st.canvas.width = w; st.canvas.height = h;
  const ctx = st.canvas.getContext('2d');
  // High-quality downsampling when st.image is a sharper-than-needed zoom render.
  ctx.imageSmoothingEnabled = true; ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(st.image, 0, 0, w, h);
  [st.hlOv, st.annotOv, st.selOv, st.editOv].forEach(ov => { if (ov) _setSvgSize(ov, w, h); });
  const formOv = document.getElementById('form-ov-' + page_id);
  if (formOv) { formOv.style.width = w + 'px'; formOv.style.height = h + 'px'; }
  const linkOv = document.getElementById('link-ov-' + page_id);
  if (linkOv) { linkOv.style.width = w + 'px'; linkOv.style.height = h + 'px'; }
  drawPageHighlights(page_id);
  drawPageAnnotations(page_id);
  drawEditableHitAreas(page_id);
  if (_selectedChars.length && _selectedPageId === page_id) drawSelectionHighlights(_selectedChars, page_id);
  _populateFormOverlay(page_id, st);
  _populateLinkOverlay(page_id, st);
  // Overlays positioned in screen pixels must follow the new zoom too.  The
  // Pointer's hit-areas were left at the old size and place, so after a zoom
  // clicks missed the words until the tool was toggled off and on.
  if (typeof _etActive === 'function' && _etActive() && _etPage === page_id) {
    if (_etEntry) _etCommitEntry();          // an open editor would sit in the wrong place
    _etRenderOverlays();
  }
  if (_activeAnnotTool === 'watermark' && page_id === currentPageId) wmViewerPreview();
}

// deferOffscreen: only the pages on screen are really redrawn; the rest get a
// CSS-only resize and are queued for a proper redraw.  A full redraw of every
// page ever rendered costs tens of milliseconds in a long document — too much
// to spend on every frame of a pinch gesture.
function redrawAllRendered(opts) {
  const defer = !!(opts && opts.deferOffscreen);
  const onScreen = defer ? new Set(_visiblePageBlocks().map(([pid]) => pid)) : null;
  _pageBlocks.forEach((st, page_id) => {
    if (!st.rendered) return;
    if (defer && !onScreen.has(page_id)) _resizePageBlockCss(page_id);
    else redrawPageBlock(page_id);
  });
  _resizePlaceholders();   // unrendered pages follow the zoom too
}

// Redraw pages that a live zoom gesture left CSS-resized.
function _flushDeferredRedraws() {
  _pageBlocks.forEach((st, page_id) => { if (st.needsRedraw) redrawPageBlock(page_id); });
}

// ── Page navigation ─────────────────────────────────────────────────────────
function updatePageNav() {
  document.getElementById('page-nav-label').textContent =
    allPages.length ? `${currentIdx + 1} / ${allPages.length}` : '— / —';
}

// Double-click the "x / y" label to type a page number and jump to it.
function editPageNumber() {
  const total = allPages.length;
  if (!total) return;
  const label = document.getElementById('page-nav-label');
  if (!label || label.querySelector('input')) return;   // already editing

  label.textContent = '';
  const inp = document.createElement('input');
  inp.className = 'page-nav-input';
  inp.type = 'text';
  inp.inputMode = 'numeric';
  inp.value = String(currentIdx + 1);
  const suffix = document.createElement('span');
  suffix.textContent = ' / ' + total;
  label.appendChild(inp);
  label.appendChild(suffix);
  inp.focus();
  inp.select();

  let done = false;
  const finish = (go) => {
    if (done) return;
    done = true;
    let target = null;
    if (go) {
      const n = parseInt(inp.value, 10);
      if (!isNaN(n) && n >= 1 && n <= total) target = n - 1;
    }
    updatePageNav();                 // rebuilds the label (removes the input)
    if (target !== null) goToPage(target);
  };
  inp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter')      { e.preventDefault(); finish(true); }
    else if (e.key === 'Escape'){ e.preventDefault(); finish(false); }
  });
  inp.addEventListener('blur', () => finish(false));
}

function goToPage(idx) {
  if (idx < 0 || idx >= allPages.length) return;
  const p     = allPages[idx];
  const block = document.getElementById('page-block-' + p.id);
  // Every navigation bumps the generation so a stale re-pin (from a previous
  // jump) can't fight this one.
  const gen   = ++_navGen;
  const far   = Math.abs(idx - currentIdx) > SMOOTH_JUMP_MAX;
  if (block) {
    // Far jumps land instantly: animating a smooth scroll across hundreds of
    // pages makes the lazy-render observer fire for every page in between,
    // flooding the single-threaded native render lock and overshooting the
    // target as placeholder heights resolve mid-animation.  Nearby prev/next
    // hops keep the gentle smooth scroll.
    block.scrollIntoView({behavior: far ? 'auto' : 'smooth', block: 'start'});
    // After an instant jump the target sits at a position derived from
    // *estimated* placeholder heights; keep it pinned to the top until the
    // pages above it render to their true heights (or the user scrolls away).
    _pendingPin = far ? { pageId: p.id, idx, gen } : null;
    // An instant scrollIntoView has already moved the viewport, and its scroll
    // EVENT arrives a frame later.  Record where we put it, or _onAreaScroll
    // takes that event for the user scrolling away and drops the pin before a
    // single page above the target has rendered — each then lands at its real
    // height and pushes the target down, so a far thumbnail click showed the
    // page BEFORE the one clicked (v3.4 fix).
    if (far) {
      const area = document.getElementById('canvas-area');
      if (area) _selfScrollAt = { top: area.scrollTop, left: area.scrollLeft };
    }
  }
  // Optimistically update current-page state for instant thumb/nav feedback
  currentIdx    = idx;
  currentPageId = p.id;
  const st = _pageBlocks.get(p.id);
  if (st?.rendered) { pageW = st.pageW; pageH = st.pageH; renderScale = st.renderScale; }
  updateThumbActive();
  updatePageNav();
  if (searchQuery) {
    const mi = searchFlatList.findIndex(m => m.page_idx === idx);
    if (mi >= 0) { searchCursor = mi; updateSearchInfo(); _scrollToMatchInPage(searchFlatList[mi]); }
  }
}

// Position the viewport after the page column is (re)built: at the anchor the
// tab was left at when we're switching back to it, otherwise at the top of the
// starting page.  Either way the target is pinned until the pages above it have
// rendered their true heights, so the position doesn't drift as the placeholder
// estimates resolve — and the pin is dropped the moment the user scrolls.
function _restoreScrollAnchor() {
  const want = _pendingScrollAnchor;
  _pendingScrollAnchor = null;
  const area = document.getElementById('canvas-area');
  if (!area || !allPages.length) return;
  // Fall back to the current page's top if the remembered page is gone (it can
  // have been deleted in another window since we last showed this tab).
  const useAnchor = !!(want && want.pageId && _pageBlocks.has(want.pageId));
  const pageId = useAnchor ? want.pageId : (allPages[currentIdx] || {}).id;
  const idx    = allPages.findIndex(p => p.id === pageId);
  const block  = document.getElementById('page-block-' + pageId);
  if (!block || idx < 0) return;
  _pendingPin = {
    pageId, idx, gen: ++_navGen,
    dy: useAnchor ? (want.dy || 0) : 0,
    dx: useAnchor ? (want.dx || 0) : undefined,
    // Hold the anchor until the user scrolls (or another jump supersedes it)
    // rather than releasing once the neighbouring pages are in: pages further
    // up render whenever they like, and each one that arrives at its real
    // height moves everything below it.
    hold: true,
  };
  _applyPendingPin();
}

// Re-pin the pending-jump target to the top of the viewport.  Called as the
// pages around the target finish rendering (their real heights replace the
// placeholder estimates).  Stops once the target and the pages above it are
// rendered, or when the user scrolls (which clears _pendingPin).
function _applyPendingPin() {
  if (!_pendingPin || _pendingPin.gen !== _navGen) return;
  const area  = document.getElementById('canvas-area');
  const block = document.getElementById('page-block-' + _pendingPin.pageId);
  if (area && block) {
    // dy/dx are set when the pin is restoring a remembered scroll position
    // (a tab switch); a plain page jump pins the page top, dy = 0.
    const want  = block.offsetTop + (_pendingPin.dy || 0);
    const wantX = _pendingPin.dx;
    const movingX = (wantX !== undefined && Math.abs(area.scrollLeft - wantX) > 1);
    if (Math.abs(area.scrollTop - want) > 1 || movingX) {
      area.scrollTop = want;
      if (movingX) area.scrollLeft = wantX;
    }
    // Record where we left it either way — an event can arrive for a scroll we
    // performed earlier (or for the clamp the column rebuild caused).
    _selfScrollAt = { top: area.scrollTop, left: area.scrollLeft };
  }
  if (_pendingPin.hold) return;
  // Done once every page from the target upward to the prerender margin is in
  // AND no page above the target is still queued or in flight — any of those
  // would move the target when it lands.
  const lo = Math.max(0, _pendingPin.idx - PRERENDER_MARGIN);
  for (let i = lo; i <= _pendingPin.idx; i++) {
    const st = _pageBlocks.get(allPages[i].id);
    if (st && !st.rendered) return;        // still settling — keep the pin
  }
  for (let i = 0; i < lo; i++) {
    const st = _pageBlocks.get(allPages[i].id);
    if (st && st.rendering) return;        // will change height when it lands
  }
  _pendingPin = null;
}

function prevPage() { if (currentIdx > 0) goToPage(currentIdx - 1); }
function nextPage()  { if (currentIdx < allPages.length - 1) goToPage(currentIdx + 1); }

// ── Zoom ────────────────────────────────────────────────────────────────────
// A pinch lands on values between the preset steps, so "next step up" is
// whatever step is clear of where we are now rather than the neighbour in the
// list; the epsilon stops a zoom that is a hair under a step from re-selecting
// the step it is already showing.
const _ZOOM_EPS = 0.005;
const ZOOM_MIN  = ZOOM_STEPS[0];
const ZOOM_MAX  = ZOOM_STEPS[ZOOM_STEPS.length - 1];

function zoomIn() {
  const next = ZOOM_STEPS.find(z => z > zoomLevel + _ZOOM_EPS);
  if (next) { zoomLevel = next; _zoomMode = 'custom'; applyZoom(); }
}
function zoomOut() {
  const prev = [...ZOOM_STEPS].reverse().find(z => z < zoomLevel - _ZOOM_EPS);
  if (prev) { zoomLevel = prev; _zoomMode = 'custom'; applyZoom(); }
}
function zoomReset() { zoomLevel = 1.0; _zoomMode = 'custom'; applyZoom(); }

// ── Fit-width zoom ───────────────────────────────────────────────────────────
// Default view: pages open fitted to the canvas width.  The flag is consumed
// by the first renderPageBlock once the page's natural pixel width is known.
let _fitWidthPending = false;

// The widest page (in points) the current auto-fit was computed from, and the
// zoom it produced.  Together they let a later render that turns out wider than
// the metadata claimed correct the fit — and stop it from doing so once the
// user has set a zoom of their own.
let _fitWidestPts = 0;
let _autoFitZoom  = null;
// Is the zoom a FIT (follows the canvas width) or the user's own?  Explicit,
// per tab (saved in _saveActiveTabMeta).  It used to be inferred from
// `zoomLevel === _autoFitZoom`, and anything that reset _autoFitZoom without
// changing the zoom (_resetViewerState: a tab switch, a page-rail reload)
// silently turned a fitted page into "the user's zoom" — which a side panel
// then left overflowing (the v3.5 "panel overlaps again" report).
let _zoomMode = 'fit';

function _applyFitZoom(z) {
  zoomLevel        = z;
  _autoFitZoom     = z;
  _zoomMode        = 'fit';
  _lastAppliedZoom = z;
  _noteFitAreaWidth();   // the width this fit was made for: the baseline to re-fit from
  const zl = document.getElementById('zoom-label');
  if (zl) zl.textContent = Math.round(zoomLevel * 100) + '%';
  redrawAllRendered();   // resize any page built before the fit applied
}

// Reading layout: 'single' (continuous column) or 'two-up' (side-by-side grid).
// Viewer-wide (persists across tabs); the class lives on #panel-viewer so it
// applies in both the windowed and fullscreen views.
let _pageLayout = 'single';

// *areaW* fits to a canvas width other than the current one (what the fit WAS
// before a resize); defaults to the canvas as it is now.
function _fitZoomFor(naturalW, areaW) {
  const area = document.getElementById('canvas-area');
  if (!area || !naturalW) return 1.0;
  if (!areaW) areaW = area.clientWidth;
  // In two-up, the usable width is split between two columns (less the grid gap),
  // so pages fit to roughly half the viewport.
  const cols = (_pageLayout === 'two-up') ? 2 : 1;
  const gap  = (cols - 1) * 20;   // matches the grid gap in viewer.css
  // 24px column padding each side + a little room for the scrollbar
  const avail = Math.max(200, (areaW - 58 - gap) / cols);
  return Math.max(0.25, Math.min(4.0, avail / naturalW));
}

// Widest page width in PDF points across the whole document.  A page that has
// rendered reports its own width (pdfium's, post-/Rotate); the rest go on the
// page-list metadata.
function _docWidestWidthPts() {
  let maxW = 0;
  for (const p of allPages) {
    const st = _pageBlocks.get(p.id);
    const w  = (st && st.rendered && st.pageW) ? st.pageW : (+p.width_pts || 0);
    if (w > maxW) maxW = w;
  }
  return maxW;
}

// Logical-pixel width the canvas should fit to: the *widest* page in the
// document, expressed in the reference page's logical (render-scale) pixels.
// Fitting to the widest page (rather than just the current/first one) means a
// mixed portrait/landscape document opens with the landscape pages fitting the
// viewport and the narrower pages centred — no horizontal scrolling or sideways
// panning between page sizes. Falls back to the reference page's own width when
// per-page metadata isn't available.
function _fitNaturalW(st) {
  const widestPts = _docWidestWidthPts();
  return Math.max(_logicalW(st), widestPts ? widestPts * st.renderScale : 0);
}

function zoomFitWidth() {
  const st = _pageBlocks.get(currentPageId)
          || [..._pageBlocks.values()].find(s => s.image);
  if (!st?.image) { _fitWidthPending = true; return; }
  _fitWidestPts = Math.max(st.pageW || 0, _docWidestWidthPts());
  zoomLevel     = _fitZoomFor(_fitNaturalW(st));
  _autoFitZoom  = zoomLevel;   // a later, wider page may still correct this
  _zoomMode     = 'fit';
  _noteFitAreaWidth();
  applyZoom();
}

// ── Follow the canvas width (side panels, window size) ───────────────────────
// Opening the Tools panel (or the left panel, or shrinking the window) narrows
// the canvas; a page that was fitted then runs off the right edge and has to be
// scrolled to reach.  The usual viewer rule (Acrobat, Edge, Chrome):
//   * a FITTED zoom follows the width, both ways — narrower and wider;
//   * a zoom the user chose stays theirs — EXCEPT that a page which fitted
//     before the canvas narrowed is shrunk just enough to keep fitting, and the
//     user's zoom comes back (as far as it fits) when the room does.  A page the
//     user had zoomed past the edge on purpose is left alone.
// Driven by a ResizeObserver on #canvas-area, settled so a panel's .2s width
// transition costs one re-fit, not one per frame.
let _fitAreaW      = 0;     // canvas width the current zoom was judged against
let _squeezedFrom  = null;  // the user's zoom, while a narrowing has shrunk it
let _squeezedTo    = null;  // the zoom that narrowing set (a change = user zoomed)
let _canvasResizeTimer = null;

// A fit records the width it was made for.  The observer's own first sighting
// can come before any document (or while the canvas is hidden), and without a
// baseline the first panel toggle after opening was only recorded, not acted on.
function _noteFitAreaWidth() {
  const area = document.getElementById('canvas-area');
  if (area && area.clientWidth) _fitAreaW = area.clientWidth;
}
const _CANVAS_SETTLE_MS = 120;

function _refitForCanvasWidth() {
  const area  = document.getElementById('canvas-area');
  const panel = document.getElementById('panel-viewer');
  if (!area || (panel && panel.style.display === 'none')) return;
  if (_panelSliding) return;                       // judged when the slide ends
  const w = area.clientWidth;
  if (!w) return;                                  // hidden: judge it when shown
  const oldW = _fitAreaW;
  if (Math.abs(w - oldW) < 2) return;
  _fitAreaW = w;
  if (!oldW) return;                               // first measurement: nothing to compare

  const st = _pageBlocks.get(currentPageId)
          || [..._pageBlocks.values()].find(s => s.image);
  if (!st || !st.image) return;                    // nothing rendered: the open will fit
  const natW   = _fitNaturalW(st);
  const fitNow = _fitZoomFor(natW, w);
  const EPS    = 0.001;

  // The user zoomed since a squeeze: their new zoom is the one to keep.
  if (_squeezedFrom !== null && Math.abs(zoomLevel - _squeezedTo) > EPS) {
    _squeezedFrom = _squeezedTo = null;
  }
  const z0 = zoomLevel;
  // Fitted: follow the width.
  if (_zoomMode === 'fit') {
    if (Math.abs(fitNow - zoomLevel) < EPS) { _logFit('fit', oldW, w, z0, z0); return; }
    _fitWidestPts = Math.max(st.pageW || 0, _docWidestWidthPts());
    zoomLevel = _autoFitZoom = fitNow;
    applyZoom();
    _logFit('fit', oldW, w, z0, zoomLevel);
    return;
  }
  // The user's own zoom.
  let target;
  if (_squeezedFrom !== null) {
    target = Math.min(_squeezedFrom, fitNow);      // give it back as room allows
    if (target >= _squeezedFrom - EPS) _squeezedFrom = null;
  } else {
    const fitBefore = _fitZoomFor(natW, oldW);
    // Past the edge ON PURPOSE means clearly past it — not a scrollbar's width
    // or a rounding hair, which a fitted page can be after a re-layout.
    if (zoomLevel > fitBefore * 1.03 + EPS) { _logFit('wide', oldW, w, z0, z0); return; }
    if (zoomLevel <= fitNow + EPS) { _logFit('fits', oldW, w, z0, z0); return; }
    _squeezedFrom = zoomLevel;
    target = fitNow;
  }
  if (Math.abs(target - zoomLevel) < EPS) { _logFit('custom', oldW, w, z0, z0); return; }
  zoomLevel   = target;
  _squeezedTo = _squeezedFrom !== null ? target : null;
  applyZoom();
  _logFit('custom', oldW, w, z0, zoomLevel);
}

// One [ZOOM_FIT] line in the app log per canvas-width change: which rule ran and
// what it did.  Diagnostic only (a panel toggle or window resize, not a
// stream); a failed post is ignored.
function _logFit(rule, oldW, newW, z0, z1) {
  try {
    apiFetch('/api/ui_event', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'refit', via: rule,
                             nums: [Math.round(oldW), Math.round(newW),
                                    +z0.toFixed(4), +z1.toFixed(4)] }) }).catch(() => {});
    // ...and what the page ACTUALLY measures once the redraw has settled: the
    // model above can be right while the layout disagrees with it.
    setTimeout(() => {
      const area = document.getElementById('canvas-area');
      const st = _pageBlocks.get(currentPageId);
      const blk = st && st.block;
      if (!area || !blk) return;
      apiFetch('/api/ui_event', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: 'refitm', via: rule,
          nums: [area.clientWidth, area.scrollWidth, blk.offsetWidth,
                 st.canvas ? st.canvas.offsetWidth : 0,
                 Math.round((window.devicePixelRatio || 1) * 100),
                 Math.round((st.pageW || 0) * (st.renderScale || 0) * zoomLevel)] }) }).catch(() => {});
    }, 600);
  } catch (_) {}
}

function _onCanvasAreaResize() {
  clearTimeout(_canvasResizeTimer);
  _canvasResizeTimer = setTimeout(_refitForCanvasWidth, _CANVAS_SETTLE_MS);
}

(function _watchCanvasWidth() {
  const hook = () => {
    const area = document.getElementById('canvas-area');
    if (!area || typeof ResizeObserver === 'undefined') return;
    new ResizeObserver(_onCanvasAreaResize).observe(area);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', hook);
  else hook();
})();

// ── Two-up (side-by-side) reading layout ─────────────────────────────────────
// Toggle the same page column between a single continuous scroll and a 2-wide
// grid. Only the layout + fit change; every page-block (canvas + its highlight,
// selection and annotation overlays) moves as a unit, so annotation, search and
// text selection are unaffected. Carries into fullscreen since the class sits on
// #panel-viewer.
function toggleTwoUp() {
  _pageLayout = (_pageLayout === 'two-up') ? 'single' : 'two-up';
  const on = _pageLayout === 'two-up';
  document.getElementById('panel-viewer')?.classList.toggle('two-up', on);
  const btn = document.getElementById('zp-twoup');
  if (btn) { btn.classList.toggle('active', on); btn.setAttribute('aria-pressed', String(on)); }
  // Shrink/grow the not-yet-rendered placeholders to the new column width first,
  // so a stale full-width placeholder can't blow out a two-up grid column before
  // it lazily renders.
  _resizePlaceholders();
  // Re-fit to the new column count. zoomFitWidth → applyZoom redraws every
  // rendered page at the new size; if nothing has rendered yet it sets
  // _fitWidthPending so the first render fits (column-aware via _fitZoomFor).
  zoomFitWidth();
}

// Re-size the placeholder blocks of not-yet-rendered pages to the width they
// WILL render at — the page's width in points x the render scale x the zoom —
// preserving each one's aspect ratio.  Rendered pages size to their own canvas
// and are left untouched.
//
// They used to take the canvas width once, when the column was built, and
// were resized only by the two-up toggle.  Opening the Tools panel then
// re-fitted the rendered pages while every unrendered placeholder stayed at
// the OLD, wider canvas width: the column grew to fit them, the fitted page
// was centred in that over-wide column — pushed right, under the panel — and
// a horizontal scrollbar appeared (v3.5, measured in the app: canvas 1272,
// page 1214, column 1510).  Called from redrawAllRendered, so every zoom —
// fits, panel toggles, the user's own — keeps them in step.
function _resizePlaceholders() {
  const area = document.getElementById('canvas-area');
  if (!area) return;
  const cols = (_pageLayout === 'two-up') ? 2 : 1;
  const colW = Math.max(300, (area.clientWidth - 48 - (cols - 1) * 20) / cols);
  // Pixels per point at this zoom, from any page that has rendered (they share
  // the base render scale); none yet → the column width, as before.
  let ppt = 0;
  for (const st of _pageBlocks.values()) {
    if (st.rendered && st.renderScale) { ppt = st.renderScale * zoomLevel; break; }
  }
  const wPts = new Map(allPages.map(p => [p.id, +p.width_pts || 0]));
  _pageBlocks.forEach((st, pid) => {
    if (st.rendered || !st.placeholder) return;
    const ph     = st.placeholder;
    const oldW   = parseFloat(ph.style.width)  || colW;
    const oldH   = parseFloat(ph.style.height) || oldW;
    const aspect = oldW > 0 ? oldH / oldW : 11 / 8.5;
    const pw     = wPts.get(pid);
    const w      = (ppt && pw) ? Math.max(40, pw * ppt) : colW;
    ph.style.width  = Math.round(w) + 'px';
    ph.style.height = Math.round(w * aspect) + 'px';
  });
}

// Ctrl+scroll / trackpad pinch.  A pinch streams dozens of small deltas per
// second; stepping through the preset zoom levels on a timer turned that into a
// series of lurches.  Each delta becomes a proportional scale factor instead,
// coalesced to one zoom per animation frame, anchored under the cursor — so the
// page grows and shrinks under the fingers.
let _pinchTarget = null;   // zoom accumulated since the last frame
let _pinchFocal  = null;   // {x, y} client coords of the gesture
let _pinchRaf    = null;

window.addEventListener('wheel', e => {
  if (!e.ctrlKey) return;
  if (document.getElementById('panel-viewer').style.display === 'none') return;
  e.preventDefault();
  // deltaMode 1 is lines and 2 is pages — normalise both to pixels.
  const px = e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 100 : 1);
  // Exponential so zooming out undoes zooming in by the same gesture, clamped
  // so one notch of a mouse wheel (|delta| 100+) is a step rather than a leap.
  const factor = Math.min(1.25, Math.max(0.8, Math.exp(-px * 0.01)));
  const from   = (_pinchTarget !== null) ? _pinchTarget : zoomLevel;
  _pinchTarget = Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, from * factor));
  _pinchFocal  = { x: e.clientX, y: e.clientY };
  if (_pinchRaf) return;
  _pinchRaf = requestAnimationFrame(() => {
    _pinchRaf = null;
    const target = _pinchTarget, focal = _pinchFocal;
    _pinchTarget = null;
    if (target === null || Math.abs(target - zoomLevel) < 0.001) return;
    zoomLevel = target;
    _zoomMode = 'custom';
    applyZoom({ focalX: focal.x, focalY: focal.y, live: true });
  });
}, { passive: false });

// Where the zoom should pivot: the page point under (clientX, clientY), or the
// middle of the viewport when no focal point is given (the +/- buttons).
// Recorded as a fraction of the page block, which is the one description that
// survives the resize — absolute offsets don't, and that is what made the page
// jump: the column grows taller but scrollTop stays put, so the content slides
// out from under the viewport.
// All of this works in *layout* geometry (offsetTop/offsetHeight + scrollTop),
// never getBoundingClientRect: the settle animation below scales the column, and
// a rect read mid-animation reports the painted size, which would anchor the
// next zoom to the wrong place.
function _zoomAnchor(clientX, clientY) {
  const area = document.getElementById('canvas-area');
  if (!area) return null;
  const r = area.getBoundingClientRect();
  // Offset of the focal point within the viewport, and the content point under it.
  const ox = (clientX === undefined) ? area.clientWidth  / 2 : clientX - r.left;
  const oy = (clientY === undefined) ? area.clientHeight / 2 : clientY - r.top;
  const cx = area.scrollLeft + ox, cy = area.scrollTop + oy;

  let best = null, bestDist = Infinity;
  _pageBlocks.forEach((st, pid) => {
    if (!st.block) return;
    const bt = st.block.offsetTop, bh = st.block.offsetHeight;
    const bl = st.block.offsetLeft, bw = st.block.offsetWidth;
    if (!bh || !bw) return;
    // Distance from the focal point to the block, 0 when inside it.
    const d = (cy < bt) ? bt - cy : (cy > bt + bh ? cy - (bt + bh) : 0);
    if (d < bestDist) { bestDist = d; best = { pid, bt, bh, bl, bw }; }
  });
  if (!best) return null;
  return { pid: best.pid, ox, oy,
           fx: (cx - best.bl) / best.bw,
           fy: (cy - best.bt) / best.bh };
}

// Put the anchored page point back under the focal point.
function _restoreZoomAnchor(a) {
  if (!a) return;
  const area = document.getElementById('canvas-area');
  const st   = _pageBlocks.get(a.pid);
  if (!area || !st?.block) return;
  area.scrollTop  = st.block.offsetTop  + a.fy * st.block.offsetHeight - a.oy;
  area.scrollLeft = st.block.offsetLeft + a.fx * st.block.offsetWidth  - a.ox;
}

let _lastAppliedZoom = 1.0;
let _zoomAnim = null;   // in-flight settle animation, superseded by the next zoom
// opts: {focalX, focalY} to pivot on a point (defaults to the viewport centre),
//       live:true while a gesture is in flight — skips the settle animation and
//       defers off-screen redraws.
function applyZoom(opts) {
  opts = opts || {};
  if (_tmSel) _tmHide();   // fixed-position pop-up: the words are moving
  // A zoom retires a held scroll anchor: its offset into the page is in
  // old-zoom pixels, so re-applying it after the redraw would jump the view.
  if (_pendingPin && _pendingPin.hold) _pendingPin = null;
  document.getElementById('zoom-label').textContent = Math.round(zoomLevel * 100) + '%';
  const ratio = _lastAppliedZoom / zoomLevel;
  _lastAppliedZoom = zoomLevel;

  const anchor = _zoomAnchor(opts.focalX, opts.focalY);
  redrawAllRendered({ deferOffscreen: !!opts.live });  // also repopulates form overlays
  _restoreZoomAnchor(anchor);

  // The raster was just re-scaled; queue a crisp re-render (and, after a live
  // gesture, the real redraw of everything it skipped).
  _scheduleSharpRender();
  if (opts.live) return;

  // Discrete step (buttons, keyboard, Fit): the content is already at the new
  // size, so play it back from the old size and ease in — pivoting on the point
  // the scroll was anchored to, or the zoom would slide as it settles.
  const col  = document.getElementById('canvas-column');
  const area = document.getElementById('canvas-area');
  if (!col || !area || Math.abs(ratio - 1) < 0.01 || Math.abs(ratio - 1) > 1.5) return;
  try {
    // Origin in the column's own box: viewport offset + scroll − the column's
    // start.  (An animation, not a transition + timers: it cleans itself up, so
    // a frame that never comes — occluded window, background tab — can't strand
    // the column at half a zoom.)
    const ox = area.scrollLeft + (anchor ? anchor.ox : area.clientWidth  / 2) - col.offsetLeft;
    const oy = area.scrollTop  + (anchor ? anchor.oy : area.clientHeight / 2) - col.offsetTop;
    col.style.transformOrigin = `${ox}px ${oy}px`;
    if (_zoomAnim) _zoomAnim.cancel();
    _zoomAnim = col.animate(
      [{ transform: `scale(${ratio})` }, { transform: 'scale(1)' }],
      { duration: 160, easing: 'ease' });
  } catch (_) { /* no Web Animations — the zoom still applied, just not eased */ }
}

// ── Re-render on zoom (sharp text at any zoom, like Adobe) ───────────────────
// The base render is a ~144 DPI raster.  Scaling it up on the canvas (CSS-style)
// blurs text past 100%.  Instead, once a zoom/scroll settles we re-rasterize the
// *visible* pages from vector at a scale matching the current zoom, so the
// source bitmap has at least as many pixels as the screen shows.  Only visible
// pages are upgraded, and the bitmap is released back toward base when zoomed
// out again, so memory stays bounded.
let _sharpTimer = null;
function _scheduleSharpRender() {
  clearTimeout(_sharpTimer);
  _sharpTimer = setTimeout(_ensureSharpRenders, 240);
}

function _visiblePageBlocks() {
  const area = document.getElementById('canvas-area');
  if (!area) return [];
  const top = area.scrollTop - 100, bot = area.scrollTop + area.clientHeight + 100;
  const out = [];
  _pageBlocks.forEach((st, pid) => {
    if (!st.rendered || !st.block) return;
    const o = st.block.offsetTop, h = st.block.offsetHeight;
    if (o + h >= top && o <= bot) out.push([pid, st]);
  });
  return out;
}

async function _ensureSharpRenders() {
  // Only when the viewer panel is actually showing.
  const panel = document.getElementById('panel-viewer');
  if (panel && panel.style.display === 'none') return;
  // The zoom/scroll has settled — pay back any redraws a live gesture deferred.
  _flushDeferredRedraws();
  const dpr = window.devicePixelRatio || 1;

  for (const [pid, st] of _visiblePageBlocks()) {
    if (st.hiPending) continue;
    // Pixels-per-point the on-screen canvas currently shows on this device.
    const wantScale = st.renderScale * zoomLevel * dpr;
    // The most pdfium will actually give this page: the global guard, lowered to
    // st.capScale once a previous render came back clamped (large-format page
    // hitting the pixel budget).  Prevents re-requesting an unachievable scale
    // on every scroll/zoom-in.
    const capMax = Math.min(_MAX_RENDER_SCALE_CLIENT,
                            st.capScale || _MAX_RENDER_SCALE_CLIENT);
    const target = Math.max(st.renderScale, Math.min(capMax, wantScale));
    const have   = st.imageScale || st.renderScale;
    // One comparison handles both directions: sharpen (target > have) when
    // zoomed in, and release the heavy bitmap (target < have) when zoomed out.
    if (Math.abs(target - have) < 0.10) continue;

    st.hiPending = true;
    try {
      const res = await _vFetch('/api/viewer/render', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({session_id: SESSION_ID, page_id: pid, scale: target})
      });
      const data = await res.json();
      if (data.error) throw apiErr(data);
      // If pdfium clamped below what we asked, the page is pixel-budget limited;
      // remember that ceiling so we stop asking for more.
      if (data.scale < target - 0.05) st.capScale = data.scale;
      await new Promise((resolve, reject) => {
        const img = new Image();
        img.onload  = () => {
          // A later zoom may have superseded this request — only swap if the
          // page block still exists.
          const cur = _pageBlocks.get(pid);
          if (cur && cur.rendered) {
            cur.image = img; cur.imageScale = data.scale;
            redrawPageBlock(pid);
          }
          resolve();
        };
        img.onerror = reject;
        img.src = 'data:image/png;base64,' + data.image;
      });
    } catch (e) {
      if (e.name !== 'AbortError') console.warn('sharp re-render failed:', e.message);
    } finally {
      st.hiPending = false;
    }
  }
}
