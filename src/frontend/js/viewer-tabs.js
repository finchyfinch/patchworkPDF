/* Open tabs and the viewer's shared state. */

// ── URL params ──────────────────────────────────────────────────────────────
// ── Per-page block state ─────────────────────────────────────────────────────
// page_id → { block, canvas, hlOv, annotOv, selOv,
//             image, pageW, pageH, renderScale, rendered, rendering }
const _pageBlocks = new Map();
let _renderObserver = null;   // IntersectionObserver for lazy rendering
let _scrollRafId    = null;   // rAF handle for scroll-tracking debounce

// ── Tab management ──────────────────────────────────────────────────────────
// Each entry: {session_id, page_id, label, zoomLevel, scroll}
// The active tab's full state lives in the regular globals below.
// Inactive tabs only keep this lightweight descriptor; they reload on switch.
let _tabs         = [];
let _activeTabIdx = 0;

// Scroll position is remembered per tab as an *anchor* — {pageId, dy, dx}: the
// page block the viewport starts in, plus the offset into it — not a raw
// scrollTop.  Switching back rebuilds the column from placeholder heights that
// only settle as pages render, so a raw scrollTop would land somewhere else;
// an anchor is expressed in coordinates that survive the rebuild, and re-pins
// itself as the true heights arrive (see _pendingPin).
// Returns null when there is nothing meaningful to capture (no document, or the
// viewer panel is hidden because the tab is in the editor/layout) — callers keep
// the previously stored anchor in that case.
function _captureScrollAnchor() {
  const area = document.getElementById('canvas-area');
  if (!area || !area.clientHeight || !allPages.length) return null;
  // The anchor is the last block starting at or above the viewport top; if the
  // viewport sits above every block (column padding), anchor to the first one.
  let pageId = '', top = 0;
  for (const p of allPages) {
    const block = document.getElementById('page-block-' + p.id);
    if (!block) continue;
    const bt = block.offsetTop;
    if (pageId && bt > area.scrollTop + 1) break;
    pageId = p.id; top = bt;
  }
  if (!pageId) return null;
  return { pageId, dy: area.scrollTop - top, dx: area.scrollLeft };
}

// Anchor to restore on the next loadPageList(), set when switching to a tab.
let _pendingScrollAnchor = null;

// The thumbnail pane carries its own scroll position, remembered per tab as a
// raw scrollTop.  A raw value is enough here (unlike the page column): the
// thumb boxes are pre-sized from the page dimensions, so the list's geometry
// does not move under the value while the images decode.
// null = nothing remembered for the pane — it keeps whatever position it has,
// which after _resetViewerState is the top.
let _pendingThumbScroll = null;

// Returns null when there is no live position worth reading: the pane is hidden
// (the tab is in the editor/layout, or the left panel is showing bookmarks),
// where scrollTop reads 0 and would erase what the tab had.
function _captureThumbScroll() {
  const list = document.getElementById('thumb-list');
  if (!list || !list.clientHeight || !allPages.length) return null;
  return list.scrollTop;
}

// Adopt a tab's parked unsaved-changes state as we make it the active one.
function _restoreTabDirty(tab) {
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(tab && tab.dirty === true);
}

// The shared guard only knows the document on screen.  Closing the window with
// edits sitting in a BACKGROUND tab has to warn as well, so report those too.
if (typeof pwRegisterDirtyCheck === 'function') {
  pwRegisterDirtyCheck(() => _tabs.some((t, i) => i !== _activeTabIdx && t.dirty === true));
}

function _saveActiveTabMeta() {
  if (!_tabs[_activeTabIdx]) return;
  // Unsaved-changes state belongs to the document, but the flag it lives in is
  // a single global describing whatever is on screen.  Park it with the tab we
  // are leaving, or the next document inherits this one's dirtiness — and the
  // next Save clears a flag that was standing for a different file.
  if (typeof pwIsDocDirty === 'function') _tabs[_activeTabIdx].dirty = pwIsDocDirty();
  _tabs[_activeTabIdx].page_id   = currentPageId;
  _tabs[_activeTabIdx].label     = allPages.length ? allPages[0].filename : 'Document';
  _tabs[_activeTabIdx].zoomLevel = zoomLevel;
  _tabs[_activeTabIdx].zoomMode  = _zoomMode;
  const anchor = _captureScrollAnchor();
  if (anchor) _tabs[_activeTabIdx].scroll = anchor;
  const thumbTop = _captureThumbScroll();
  if (thumbTop !== null) _tabs[_activeTabIdx].thumbScroll = thumbTop;
  // Remember which panel this tab is currently showing so switching back to it
  // restores the same mode (Viewer / Layout) rather than always reverting to
  // the viewer. Read the live DOM — it is the source of truth for the active tab.
  // An EMPTY inline display is the Layout panel's hidden default (the CSS
  // hides it; only _setActivePanel ever writes 'flex'/'none').  Testing
  // `!== 'none'` read that default as "visible", so every tab left before
  // Layout had ever been opened was parked as a Layout tab — and coming back
  // to it (clicking it, or closing the tab in front of it) dropped the user
  // into Layout for no reason.
  const layPanel = document.getElementById('panel-layout');
  _tabs[_activeTabIdx].mode = _panelShown(layPanel) ? 'layout' : 'viewer';
}

// Restore the panel (Viewer / Layout) the given tab was last showing.
function _restoreTabPanel(tab) {
  if (tab && tab.mode === 'layout' && typeof switchToLayout === 'function') {
    switchToLayout();
  } else if (typeof _setActivePanel === 'function') {
    _setActivePanel('panel-viewer');
  }
}

function _escHtml(s) {
  return String(s || 'Document')
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

function _tabMarkup() {
  // No onclick / pop-out button: tab switching and tear-off-to-new-window are
  // both driven by the pointer-drag controller below (a click — press without
  // drag — switches; dragging a tab off the window detaches it).
  return _tabs.map((t, i) => `
    <div class="v-tab${i === _activeTabIdx ? ' active' : ''}"
         data-idx="${i}" title="${_escHtml(t.label)}">
      <span class="v-tab-label">${_escHtml(t.label)}</span>
      ${_tabs.length > 1 ? `<button class="v-tab-close" onclick="event.stopPropagation();_closeTab(${i})" title="${window.t('file_menu.close_tab')}" aria-label="${window.t('file_menu.close_tab')}">&#x2715;</button>` : ''}
    </div>`).join('');
}

function _renderTabBar() {
  // Runs after every tab mutation (open / close / switch / reorder), which is
  // the only time _tabs[].dirty can change — and the doc-dirty flag alone does
  // not see other tabs.  Cheap: pwPublishUnsaved only crosses the bridge when
  // the answer actually changed.
  if (typeof pwPublishUnsaved === 'function') pwPublishUnsaved();
  const native  = document.body.classList.contains('has-native-window');
  const inPanel = document.getElementById('tab-bar');
  const tbTabs  = document.getElementById('tb-tabs');

  if (native && tbTabs) {
    // Native app: tabs live in the custom titlebar, always shown (>=1 tab).
    if (inPanel) { inPanel.classList.remove('show'); inPanel.innerHTML = ''; }
    tbTabs.innerHTML = _tabMarkup();
    if (typeof _reportDragRegions === 'function') _reportDragRegions();
    return;
  }

  // Browser/dev: keep the in-panel bar, shown only when there's more than one tab.
  if (!inPanel) return;
  inPanel.classList.toggle('show', _tabs.length > 1);
  inPanel.innerHTML = (_tabs.length <= 1) ? '' : _tabMarkup();
}

// AbortController used to cancel in-flight viewer API requests when switching tabs.
// Replaced in _resetViewerState() so old requests abort immediately.
let _viewerAbortCtrl = new AbortController();

// Wrapper around apiFetch that injects the current viewer AbortController signal.
// Use this for all viewer-side data fetches so they are cancelled on tab switch.
function _vFetch(url, options) {
  options = options || {};
  options.signal = _viewerAbortCtrl.signal;
  return apiFetch(url, options);
}

function _resetViewerState() {
  if (typeof _tmHide === 'function') _tmHide();
  // Cancel any in-flight requests from the previous tab
  _viewerAbortCtrl.abort();
  _viewerAbortCtrl = new AbortController();

  allPages        = [];
  currentIdx      = 0;
  _pendingPin     = null; _selfScrollAt = null;
  _pendingScrollAnchor = null;   // callers re-arm it after the reset
  _pendingThumbScroll  = null;   // ditto
  _fitWidestPts = 0; _autoFitZoom = null;   // the fit belongs to the old document
  pageW = 0; pageH = 0; renderScale = 1.5;
  searchMatches   = []; searchFlatList = []; searchCursor = -1; searchQuery = '';
  allAnnotations  = {}; pageAnnotations = []; _annotHighlight = null;
  // Bookmarks belong to the document — clear them and revert the left panel to
  // Pages view so a newly opened/switched document never shows stale bookmarks.
  _bookmarks = [];
  _bmSelected.clear(); _bmAnchorId = null;
  _editableAnnots = {};
  _allLinks = _placedLinks = {};
  // The Pointer's runs belong to the pages being thrown away.
  if (typeof _etInvalidate === 'function') _etInvalidate(null, false);
  if (typeof setLeftMode === 'function') setLeftMode('pages');
  _pageBlocks.clear();
  // Queued indices point into the OLD allPages — drop them with the blocks they
  // belonged to, or they would render pages of the previous document.
  _clearRenderQueue();
  _clearRenderPrefetch();   // and any opening-page render started for that document
  const col = document.getElementById('canvas-column');
  if (col) col.innerHTML = '';
  // Wipe the thumbnail pane too, its scroll position included.  Replacing the
  // list's innerHTML does NOT move scrollTop — the emptied list is never laid
  // out, so nothing clamps it — which means a new document would otherwise
  // open with the previous document's pane position: the thumbnails sitting on
  // some page of the file you were reading before, while the viewer shows
  // page 1.
  const tl = document.getElementById('thumb-list');
  if (tl) { tl.innerHTML = ''; tl.scrollTop = 0; }
  _clearFormOverlays();
  _updateLockButton(false);
  if (_renderObserver) { _renderObserver.disconnect(); _renderObserver = null; }
  const si = document.getElementById('search-input');
  if (si) si.value = '';
  const sinfo = document.getElementById('search-info');
  if (sinfo) { sinfo.textContent = ''; sinfo.classList.remove('searching'); }
  const csb = document.getElementById('clear-search-btn');
  if (csb) csb.style.display = 'none';
}

/** Put the armed tool away when the active document changes.  A tool belongs
 *  to the page it was armed on: carrying it into another tab left, e.g., Edit
 *  text armed over a document whose runs it had never loaded.  A shape still
 *  being drawn is committed first — to the document it was drawn on, which is
 *  why every caller runs this BEFORE SESSION_ID moves — or dropped when that
 *  document is being closed anyway. */
function _putToolAway(keepDraft = true) {
  if (typeof _draft !== 'undefined' && _draft) {
    if (keepDraft) commitDraft(); else _removeDraft();
  }
  if (typeof _activeAnnotTool !== 'undefined' && _activeAnnotTool) _disarmTool();
}

async function _loadActiveTab() {
  showLoading(window.t('ui.loading'));
  await loadPageList().then(() => Promise.all([loadAllAnnotations(), loadFormFields(),
                                               loadAllLinks()]));
}

async function _switchTab(idx) {
  if (idx < 0 || idx >= _tabs.length) return;
  // Re-clicking the already-active tab is a no-op — stay in whatever panel
  // (Viewer / Layout) it is currently showing.
  if (idx === _activeTabIdx) return;
  _putToolAway();
  _saveActiveTabMeta();
  _activeTabIdx = idx;
  const tab     = _tabs[idx];
  SESSION_ID    = tab.session_id;
  currentPageId = tab.page_id || '';
  zoomLevel     = tab.zoomLevel || 1.0;
  _fitWidthPending = !tab.zoomLevel;   // no stored zoom yet → open fitted
  _zoomMode = tab.zoomMode || (tab.zoomLevel ? 'custom' : 'fit');
  _restoreTabDirty(tab);
  const zl = document.getElementById('zoom-label');
  if (zl) zl.textContent = Math.round(zoomLevel * 100) + '%';
  _resetViewerState();
  _pendingScrollAnchor = tab.scroll || null;   // where this tab was left scrolled
  _pendingThumbScroll  = (typeof tab.thumbScroll === 'number') ? tab.thumbScroll : null;
  _renderTabBar();
  await _loadActiveTab();
  // Restore the panel (Viewer/Editor) this tab was last showing.
  _restoreTabPanel(tab);
}

async function _closeTab(idx, skipCleanup) {
  if (_tabs.length <= 1) { return; /* SPA: stay in viewer */ }
  const wasActive = (idx === _activeTabIdx);
  // Closing a tab throws its session away, and nothing else asks about it —
  // beforeunload only fires for the whole window.  skipCleanup means the
  // session lives on (detach / pop-out), so there is nothing to lose there.
  if (!skipCleanup) {
    // The active tab's state is the live doc-dirty flag; a background tab has
    // only the flag parked against it when it was left.  (Every edit commits
    // immediately, so there is no un-applied work to ask about separately.)
    const dirty = wasActive
      ? (typeof pwIsDocDirty === 'function' && pwIsDocDirty())
      : _tabs[idx].dirty === true;
    if (dirty) {
      const name = _tabs[idx].label || window.t('ui.this_document');
      const ok = await showConfirm(
        window.t('confirm.close_tab_unsaved_msg', {file: name}),
        window.t('confirm.close_tab_unsaved_title'),
        window.t('confirm.close_without_saving'), 'btn-danger');
      if (!ok) return;
    }
  }
  // The document in view is going away: nothing drawn on it is worth keeping.
  if (wasActive) _putToolAway(false);
  const closedSessionId = _tabs[idx].session_id;
  _tabs.splice(idx, 1);
  if (_activeTabIdx > idx)        _activeTabIdx--;
  if (_activeTabIdx >= _tabs.length) _activeTabIdx = _tabs.length - 1;
  if (wasActive) {
    const tab     = _tabs[_activeTabIdx];
    SESSION_ID    = tab.session_id;
    currentPageId = tab.page_id || '';
    zoomLevel     = tab.zoomLevel || 1.0;
    _fitWidthPending = !tab.zoomLevel;   // no stored zoom yet → open fitted
    _zoomMode = tab.zoomMode || (tab.zoomLevel ? 'custom' : 'fit');
    _restoreTabDirty(tab);
    const zl = document.getElementById('zoom-label');
    if (zl) zl.textContent = Math.round(zoomLevel * 100) + '%';
    _resetViewerState();
    _pendingScrollAnchor = tab.scroll || null;   // where the promoted tab was left
    _pendingThumbScroll  = (typeof tab.thumbScroll === 'number') ? tab.thumbScroll : null;
    _renderTabBar();
    await _loadActiveTab();
    // Closing the active tab promotes a neighbour — show its own mode.
    _restoreTabPanel(tab);
  } else {
    _renderTabBar();
  }
  if (!skipCleanup) {
    // Free the backend session so its page bytes/thumbnails/undo history are
    // released.  Must go through apiFetch (not navigator.sendBeacon): the API is
    // token- and origin-guarded, and sendBeacon cannot set the X-App-Token
    // header, so a beacon is rejected (403) and the session would leak forever.
    // keepalive lets the request complete even if the tab teardown races it.
    try {
      apiFetch('/api/clear', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: closedSessionId }),
        keepalive: true
      });
    } catch (_) { /* best-effort cleanup */ }
  }
}

// Tear a tab off into its own native window at (screenX, screenY) — the drop
// point, in CSS px, which equals the logical px create_window expects (spike
// confirmed).  Session bytes don't move: the session lives on in the backend,
// so the new window just opens the same session_id and this tab is dropped.
function _detachTab(idx, screenX, screenY) {
  const tab = _tabs[idx];
  if (!tab || !tab.session_id) return;
  _flushFF();              // the new window reads the values from the server
  // Mark the popout so its (fresh, per-window) sessionStorage doesn't cause the
  // launch-time crash-recovery prompt to re-fire — a detached window hosts an
  // already-live session, not a post-crash relaunch.  See _checkCrashRecovery.
  const url = location.origin + '/viewer?session_id=' + encodeURIComponent(tab.session_id) + '&detached=1';
  if (window.pywebview && window.pywebview.api && window.pywebview.api.popout) {
    window.pywebview.api.popout(url, Math.round(screenX), Math.round(screenY));
  } else {
    window.open(url, '_blank',
      'width=1100,height=850,menubar=no,toolbar=no,location=no,status=no,resizable=yes,scrollbars=yes');
  }
  _closeTab(idx, true);   // session lives on in the new window
}

function openNewTab(session_id, page_id) {
  _putToolAway();
  _saveActiveTabMeta();
  // If the only open tab is the blank "Document" placeholder (the empty state
  // shown when the app is launched without a file), replace it instead of
  // appending — otherwise a file opened via double-click lands in tab 2 behind
  // an empty tab 1.  The placeholder is the boot tab with no session_id.
  if (_tabs.length === 1 && !_tabs[0].session_id) {
    _tabs[0] = {session_id, page_id, label: 'Document', zoomLevel: null,
                mode: 'viewer', scroll: null, thumbScroll: null};
    _activeTabIdx = 0;
  } else {
    _tabs.push({session_id, page_id, label: 'Document', zoomLevel: null,
                mode: 'viewer', scroll: null, thumbScroll: null});
    _activeTabIdx = _tabs.length - 1;
  }
  SESSION_ID    = session_id;
  currentPageId = page_id;
  zoomLevel     = 1.0;
  _fitWidthPending = true;   // new documents open fitted to width
  _zoomMode     = 'fit';
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(false);   // nothing edited yet
  const zl = document.getElementById('zoom-label');
  if (zl) zl.textContent = '100%';
  _resetViewerState();
  _renderTabBar();
  // A new tab always opens in the Viewer — make that explicit here so callers
  // don't need to switch panels first (switching before this runs would cause
  // _saveActiveTabMeta above to mis-record the outgoing tab's mode).
  if (typeof _setActivePanel === 'function') _setActivePanel('panel-viewer');
  _loadActiveTab();
}

// ── Tab drag: reorder (Phase 1), tear-off & re-join (Phases 2–3) ─────────────
// Tabs are HTCLIENT in the native chrome, so JS owns the whole gesture. The spike
// (_spike/spike_tabtear.py) confirmed WebView2 keeps delivering captured
// pointermove with usable screenX/Y even when the cursor leaves the window, and
// that screen coords are CSS px (== logical px) — the currency we work in here.
// Capture is taken on the tab's CONTAINER (not the tab element) so the gesture
// survives the innerHTML re-render a live reorder performs.
const _TAB_DRAG_THRESH = 5;   // px of movement before a press becomes a drag
let _tabDrag = null;

function _tabContainerOf(el) {
  return el.closest('#tb-tabs, #tab-bar');
}

function _onTabPointerDown(e) {
  if (e.button !== 0) return;                       // left button only
  const tabEl = e.target.closest('.v-tab');
  if (!tabEl) return;
  if (e.target.closest('.v-tab-close')) return;     // let close-button clicks through
  const cont = _tabContainerOf(tabEl);
  if (!cont) return;
  const idx = [...cont.querySelectorAll('.v-tab')].indexOf(tabEl);
  if (idx < 0) return;
  const r = tabEl.getBoundingClientRect();
  _tabDrag = {
    cont, idx, startIdx: idx, pointerId: e.pointerId,
    startSX: e.screenX, startSY: e.screenY,
    grabDX: e.clientX - r.left, grabDY: e.clientY - r.top,
    grabClientX: e.clientX, grabClientY: e.clientY,   // cursor's offset in the window
    soleFollow: (_tabs.length === 1 && isNativeApp()), // sole tab → window follows cursor
    started: false, ghost: null,
  };
  try { cont.setPointerCapture(e.pointerId); } catch (_) {}
  cont.addEventListener('pointermove', _onTabPointerMove);
  cont.addEventListener('pointerup', _onTabPointerUp);
  cont.addEventListener('pointercancel', _onTabPointerUp);
  cont.addEventListener('lostpointercapture', _onTabPointerUp);
  e.preventDefault();                               // suppress text selection / native drag
}

function _beginTabDrag() {
  _tabDrag.started = true;
  document.body.classList.add('tab-dragging');
  const cur = _tabDrag.cont.querySelectorAll('.v-tab')[_tabDrag.idx];
  if (cur) cur.classList.add('dragging');
  // A single-tab window follows the cursor itself (Edge-style), so no ghost.
  if (_tabDrag.soleFollow) return;
  const ghost = document.createElement('div');
  ghost.className   = 'tab-drag-ghost';
  ghost.textContent = _tabs[_tabDrag.idx] ? _tabs[_tabDrag.idx].label : 'Document';
  document.body.appendChild(ghost);
  _tabDrag.ghost = ghost;
}

function _onTabPointerMove(e) {
  if (!_tabDrag || e.pointerId !== _tabDrag.pointerId) return;
  if (!_tabDrag.started) {
    if (Math.hypot(e.screenX - _tabDrag.startSX, e.screenY - _tabDrag.startSY) < _TAB_DRAG_THRESH) return;
    _beginTabDrag();
  }
  if (_tabDrag.soleFollow) {
    _followWindowThrottled();          // backend tracks the live cursor
  } else {
    if (_tabDrag.ghost) {
      _tabDrag.ghost.style.left = (e.clientX - _tabDrag.grabDX) + 'px';
      _tabDrag.ghost.style.top  = (e.clientY - _tabDrag.grabDY) + 'px';
    }
    // Reorder within the bar while the cursor is over (or near) it.
    const cr = _tabDrag.cont.getBoundingClientRect();
    const overBar = e.clientX >= cr.left - 30 && e.clientX <= cr.right + 30 &&
                    e.clientY >= cr.top - 12 && e.clientY <= cr.bottom + 24;
    if (overBar) {
      const to = _insertIndexAt(_tabDrag.cont, e.clientX, _tabDrag.idx);
      if (to !== _tabDrag.idx) _moveTabLive(_tabDrag.idx, to);
    }
  }
  // Cross-window dock indicator (throttled; the backend reads the live cursor).
  if (isNativeApp()) _dockHoverThrottled();
}

// Throttle the backend hover bridge call to ~one per frame; it reads the live
// cursor position itself and toggles the drop indicator on whichever window's
// tab bar the cursor is over.
let _dockHoverBusy = false;
function _dockHoverThrottled() {
  if (_dockHoverBusy) return;
  _dockHoverBusy = true;
  setTimeout(() => {
    _dockHoverBusy = false;
    if (!_tabDrag || !_tabDrag.started) return;
    try { window.pywebview.api.tab_drag_hover(); } catch (_) {}
  }, 55);
}

// Single-tab window-follow, throttled to ~one SetWindowPos per frame.  We pass
// only the constant grab offset; the backend reads the live cursor itself, which
// stays accurate across monitors with different DPI.
let _followBusy = false;
function _followWindowThrottled() {
  if (_followBusy) return;
  _followBusy = true;
  setTimeout(() => {
    _followBusy = false;
    if (!_tabDrag || !_tabDrag.started || !_tabDrag.soleFollow) return;
    try {
      window.pywebview.api.move_window_to_cursor(_tabDrag.grabClientX, _tabDrag.grabClientY);
    } catch (_) {}
  }, 16);
}

// Insertion slot for the cursor, expressed as a destination index for the
// dragged tab (already corrected for its own removal from the list).
function _insertIndexAt(cont, clientX, draggingIdx) {
  const els = [...cont.querySelectorAll('.v-tab')];
  let idx = els.length;
  for (let i = 0; i < els.length; i++) {
    const r = els[i].getBoundingClientRect();
    if (clientX < r.left + r.width / 2) { idx = i; break; }
  }
  if (idx > draggingIdx) idx--;
  return Math.max(0, Math.min(_tabs.length - 1, idx));
}

function _moveTabLive(from, to) {
  if (from === to) return;
  const active = _tabs[_activeTabIdx];              // follow the active tab by identity
  const [moved] = _tabs.splice(from, 1);
  _tabs.splice(to, 0, moved);
  _activeTabIdx = _tabs.indexOf(active);
  _tabDrag.idx  = to;
  _renderTabBar();                                  // rebuilds innerHTML; capture (on cont) survives
  const cur = _tabDrag.cont.querySelectorAll('.v-tab')[to];
  if (cur) cur.classList.add('dragging');
}

// Detach intent: the tab was pulled clearly off the bar — below the titlebar
// strip by a margin, or the cursor left the window entirely.  (Dragging within
// the strip is a reorder, handled live; dragging right onto the spacer is not a
// detach.)
function _shouldDetach(e) {
  const cr = _tabDrag.cont.getBoundingClientRect();
  const M = 28;
  return e.clientY > cr.bottom + M ||
         e.clientX < -10 || e.clientY < -10 ||
         e.clientX > window.innerWidth + 10 || e.clientY > window.innerHeight + 10;
}

async function _onTabPointerUp(e) {
  if (!_tabDrag || e.pointerId !== _tabDrag.pointerId) return;
  const d = _tabDrag;
  // Decide BEFORE teardown (which reads/clears _tabDrag).  Tearing off a sole
  // tab is pointless (it's already its own window), so require >1 tab.
  const wasStarted = d.started;
  const detach = wasStarted && _tabs.length > 1 && isNativeApp() && _shouldDetach(e);
  const dropX = e.screenX - d.grabDX, dropY = e.screenY - d.grabDY;
  // Tear down (clears _tabDrag) BEFORE any await, so the trailing
  // lostpointercapture event can't re-enter this handler and double-fire.
  _endTabDrag();   // also clears the drop indicator

  // Probe (without committing) whether the cursor is over another window's bar,
  // so we know if this gesture is about to MOVE the tab.
  let dockable = false;
  if (wasStarted && isNativeApp()) {
    try { dockable = !!(await window.pywebview.api.tab_dock_target()); } catch (_) {}
  }

  // Dock takes priority: drop the tab onto the window under the cursor.
  if (dockable) {
    const tab = _tabs[d.idx];
    if (tab && tab.session_id) {
      try {
        const res = await window.pywebview.api.tab_drop(tab.session_id, tab.page_id || '');
        if (res && res.docked) { _onTabDocked(d.idx); return; }
      } catch (_) {}
    }
  }
  if (detach) { _detachTab(d.idx, dropX, dropY); return; }
  // A press without a drag is a click → switch to that tab.
  if (!wasStarted) _switchTab(d.startIdx);
}

// The dragged tab was docked into another window — drop it from this one (its
// session lives on in the target).  If it was the only tab, close this window.
function _onTabDocked(idx) {
  if (_tabs.length <= 1) {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.close)
      window.pywebview.api.close();
    return;
  }
  _closeTab(idx, true);
}

function _endTabDrag() {
  const d = _tabDrag;
  _tabDrag = null;
  if (!d) return;
  try { d.cont.releasePointerCapture(d.pointerId); } catch (_) {}
  d.cont.removeEventListener('pointermove', _onTabPointerMove);
  d.cont.removeEventListener('pointerup', _onTabPointerUp);
  d.cont.removeEventListener('pointercancel', _onTabPointerUp);
  d.cont.removeEventListener('lostpointercapture', _onTabPointerUp);
  if (d.ghost) d.ghost.remove();
  document.body.classList.remove('tab-dragging');
  document.querySelectorAll('.v-tab.dragging').forEach(el => el.classList.remove('dragging'));
  // Clear any cross-window drop indicator the hover put up.
  if (isNativeApp()) { try { window.pywebview.api.tab_drag_end(); } catch (_) {} }
}

// Target-side: the backend calls this (via evaluate_js) on the window whose tab
// bar a tab from ANOTHER window is hovering over, to show a "drop here" cue.
window.showTabDock = function (on) {
  document.body.classList.toggle('tab-dock-target', !!on);
};

// Delegated pointerdown so it works for both the titlebar bar (#tb-tabs) and the
// in-panel bar (#tab-bar), no matter when their tabs are (re)rendered.
document.addEventListener('pointerdown', _onTabPointerDown);

// ── State ───────────────────────────────────────────────────────────────────
let allPages   = [];   // [{id, filename, page_num, total_pages, thumbnail}]
let currentIdx = 0;    // index of the currently visible page

// Navigation state for thumbnail/page jumps.  Far jumps land instantly (no
// animated sweep that would render every intervening page); _navGen lets a
// newer jump supersede an older one's re-pin, and _pendingPin keeps the target
// pinned to the top as the surrounding placeholders settle to real heights.
let _navGen              = 0;
let _pendingPin          = null;   // { pageId, idx, gen, dy, dx }
// The scroll position WE last wrote, so a scroll event can be told apart from
// the user's.  A one-shot "ignore the next event" flag isn't enough: rebuilding
// the page column clamps scrollTop, and that event lands after the pin is set —
// comparing positions makes any event that merely reports where we put the
// viewport harmless, while a real user scroll still cancels the pin.
let _selfScrollAt        = null;   // { top, left } | null
// Jumps farther than this animate smoothly; anything beyond jumps instantly.
const SMOOTH_JUMP_MAX = 3;
// currentPageId is declared above from URL params
// Current-page render info — updated when the visible page changes
// (pageW, pageH, renderScale, zoomLevel declared in shared JS)
const ZOOM_STEPS = [0.25, 0.33, 0.5, 0.67, 0.75, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0];

// Upper guard on the per-page render scale requested on zoom-in.  Must match the
// server's _MAX_RENDER_SCALE so the client never asks for more than pdfium will
// produce (and never spins on a request it thinks didn't sharpen enough).
const _MAX_RENDER_SCALE_CLIENT = 8.0;
const PRERENDER_MARGIN = 2;  // extra pages to render beyond the visible area

// Search state
let searchMatches   = [];  // [{page_idx, page_id, rects:[{x,y,w,h}]}]
let searchFlatList  = [];  // flat list: [{match_i, rect_i, page_idx, page_id, rect}]
let searchCursor    = -1;  // index into searchFlatList
let searchQuery     = '';

// Bookmarks state (referenced by _resetViewerState, defined above)
let _leftMode          = 'pages';  // 'pages' | 'bookmarks'
let _bookmarks         = [];
let _ctxBookmarkTarget = null;     // {page_id, y} captured at right-click
let _bmSelected        = new Set(); // bookmark ids highlighted for a bulk delete
let _bmAnchorId        = null;      // shift-click range anchor
let _lastSelectedText  = '';       // most recent text selection (title pre-fill)

// Editable-annotation state: page_id → [info] for selection/lift-to-edit/delete
let _editableAnnots    = {};
// Text markup (see "Text markup" below).
let _tmSel     = null;   // {mode:'selection', page_id, quads, text}
                         // | {mode:'markup', page_id, info}
let _tmPending = null;   // a press on a markup hit-area, resolved on mouseup
const _tmLastColor = {}; // kind -> colour last picked for it (this session)
let _pendingLift       = null;     // {info, page_id} awaiting page re-render to build draft

// Area-select + annotation clipboard (marquee → Ctrl+C → Ctrl+V, cross-page)
let _areaSelection  = null;  // { page_id, items:[info,...] } — live marquee selection
let _annotClipboard = null;  // { items:[add_annotation bodies], bbox:{x1,y1,x2,y2} } PDF pts
let _lastMouse      = null;  // last cursor position (clientX/Y) — paste targeting

// Annotation state
let pageAnnotations = [];  // annotations for the current page (compat reference)
let allAnnotations  = {};  // page_id → [{idx,x,y,w,h,text,author,color,subtype,markup,kind}]
                           // what the Comments list shows; idx is null for markup
let _annotHighlight = null; // { page_id, annIdx }
let _editingAnnot   = null; // { page_id, annot_idx, ann } while popup is open
