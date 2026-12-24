/* Printing, keyboard shortcuts and files handed over by a second launch. */

// ── Print ────────────────────────────────────────────────────────────────────
// Ctrl+P opens an in-app page picker (see below). The user's selection is baked
// into the PDF server-side so the OS print preview only ever receives the chosen
// pages — it never has to re-render the whole document as pages are typed into
// its own (laggy, WebView2-owned) range field.
// Print is reachable from every panel (Ctrl+P is bound document-wide), so it
// must not assume the viewer already owns the document — a file dropped
// straight into Layout lives in a session the viewer has never loaded.
async function printDocument() {
  if (!(await adoptLayoutDocument())) {
    showToast(window.t('toast.no_document_loaded'), 'error');
    return;
  }
  _showPrintModal();
}

// Push keyboard focus back into the page, several times over ~2s.
//
// One push is not enough after a native modal: Windows keeps moving focus while
// the dialog is destroyed, so a push made a moment too early is silently undone
// and every document-level shortcut stays dead (Ctrl+P above all) until the user
// happens to click something focusable.  Spreading a handful of cheap pushes
// across the teardown costs nothing and removes the timing question.
function _reclaimNativeFocus() {
  const push = () => {
    try {
      document.body.tabIndex = -1;      // body isn't focusable by default
      document.body.focus();
      window.focus();
    } catch (_) {}
    try {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.restore_focus)
        window.pywebview.api.restore_focus();
    } catch (_) {}
  };
  push();
  [200, 600, 1200, 2000].forEach(ms => setTimeout(push, ms));
}

// Fetch a PDF of the given page IDs (null ⇒ whole document) and hand it to the
// OS print dialog via a hidden iframe.
async function _sendToPrint(pageIds) {
  showLoading(window.t('ui.preparing_print'));
  try {
    await _flushFF();             // a value typed a moment ago must print too
    const res = await apiFetch('/api/viewer/pdf', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(
        pageIds && pageIds.length
          ? {session_id: SESSION_ID, pages: pageIds}
          : {session_id: SESSION_ID})
    });
    if (!res.ok) throw await resErr(res);
    const blob = await res.blob();
    const url  = URL.createObjectURL(blob);
    // Keep the overlay up: the server has finished baking the PDF, but WebView2
    // still has to parse it into the hidden iframe and spin up the OS print
    // dialog — several seconds on a big document, with nothing on screen unless
    // we hold the spinner until the dialog itself takes over.
    showLoading(window.t('ui.opening_print'));

    // Hidden iframe hosts the PDF so the browser sends it to the OS print dialog
    const iframe = document.createElement('iframe');
    iframe.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0;';
    document.body.appendChild(iframe);
    iframe.src = url;
    // ONCE: WebView2's built-in PDF viewer can fire `load` again as it navigates
    // internally, and a second run would open a second print dialog and register
    // a second set of teardown listeners whose `cleaned` flag knows nothing about
    // the first — one of them then yanks the iframe out from under the other.
    iframe.addEventListener('load', () => {
      // Tear down only once the print dialog is actually done — never on a fixed
      // timer.  With a heavy document each page-range keystroke makes WebView2
      // re-render its preview (seconds each), so a hard 60s timer used to fire
      // WHILE the dialog was still open, yanking the iframe + revoking the blob
      // URL out from under it and collapsing the dialog mid-selection.
      let cleaned = false;
      const cleanup = () => {
        if (cleaned) return;
        cleaned = true;
        // Move DOM focus back into the main document BEFORE removing the iframe.
        // Printing put keyboard focus inside the iframe; removing the focused
        // frame leaves Chromium's focused-frame pointer dangling and key events
        // route NOWHERE — Ctrl+P stays dead until the user happens to click a
        // focusable element (a toolbar button revives it; clicks on plain
        // divs/canvas don't). window.focus() alone is window-level and does not
        // fix frame focus, so explicitly focus a real element in this document.
        try {
          document.body.tabIndex = -1;    // body isn't focusable by default
          document.body.focus();
          window.focus();
        } catch (_) {}
        if (iframe.parentNode) iframe.parentNode.removeChild(iframe);
        // ...and push focus back into the WebView2 content HWND, which the modal
        // print dialog took at the WINDOW level (JS can't reach that).  Repeated,
        // because Windows moves focus again while the dialog tears itself down,
        // and a single push made at the wrong instant is simply undone — which is
        // the "Ctrl+P is dead after a successful print" report.  The Python-side
        // guard armed before print() covers the case where we never get here at
        // all; this covers the case where we get here too early.
        _reclaimNativeFocus();
        URL.revokeObjectURL(url);
      };
      try {
        iframe.focus();
        // Primary signal: the preview finished (printed or cancelled).
        iframe.contentWindow.addEventListener('afterprint', cleanup, { once: true });
        // Fallback for WebView2, where afterprint is unreliable: the dialog is
        // modal, so the main window regaining focus means it has closed. Delay a
        // beat so a genuine print job isn't torn down before it's spooled.
        window.addEventListener('focus', () => setTimeout(cleanup, 1000), { once: true });
        // Keep the spinner up until the dialog visibly takes over: the window
        // losing focus IS the dialog appearing (it's modal), so hide on blur.
        // Passive listeners only — never touch focus while the dialog opens
        // (print() returns immediately; stealing focus back cancels the open).
        window.addEventListener('blur', hideLoading, { once: true });
        // Safety: if no dialog ever takes focus (silent failure, or a print path
        // that doesn't blur), don't strand the overlay on screen.
        setTimeout(hideLoading, 15000);
        // Recovery of last resort: the preview is modal, so a mousedown reaching
        // the main page means it has closed — even when afterprint AND the
        // window-focus fallback both failed to fire (seen on WebView2 cancel).
        // Same 1s grace as the focus fallback so a real job isn't torn down
        // before it's spooled.
        document.addEventListener('mousedown',
          () => setTimeout(cleanup, 1000), { once: true, capture: true });
        // Arm the OS-side watcher BEFORE the dialog opens.  It does not depend
        // on afterprint, on a window focus event, or on the user clicking — all
        // three of which can miss (see begin_print_focus_guard in entry.py).
        try {
          if (window.pywebview && window.pywebview.api &&
              window.pywebview.api.begin_print_focus_guard)
            window.pywebview.api.begin_print_focus_guard();
        } catch (_) {}
        iframe.contentWindow.print();
      } catch (_) {
        // Fallback: open in new tab so the user can print from the browser toolbar
        hideLoading();
        window.open(url, '_blank');
        cleanup();
        return;
      }
      // Last-resort safety net only, so a stuck dialog can't leak the iframe/blob
      // forever. Long enough that it never races the user's interaction.
      setTimeout(cleanup, 600000);
    });
  } catch (e) {
    hideLoading();
    showToast(window.t('toast.print_failed') + e.message, 'error');
  }
}

// ── Print dialog (in-app page picker) ─────────────────────────────────────────
// Single source of truth: a Set of 0-based indices into allPages. Thumbnails,
// the range field and the mode radios all read from and write to it. Pages are
// numbered 1..N by DOCUMENT POSITION here (what the range field controls), not by
// the source page_num shown in the left panel.
let _printSel  = new Set();
let _printMode = 'all';

// Above this many pages the thumbnail grid paginates into fixed-size sections
// instead of rendering every page at once — hundreds of base64 <img> nodes both
// tank the dialog and collapse to unusable slivers. Small docs keep the single
// scroll grid unchanged. Retune here if needed.
const PRINT_SECTION_THRESHOLD = 50;
const PRINT_SECTION_SIZE      = 24;   // thumbnails per section (even across the 4-wide grid)
let _printPage = 0;                   // current section index when sectioning is active

// Sectioning is purely a rendering concern; _printSel stays a Set of absolute
// page indices, so selection/range/count keep spanning the whole document.
function _printSectioned()    { return allPages.length > PRINT_SECTION_THRESHOLD; }
function _printSectionCount() { return Math.max(1, Math.ceil(allPages.length / PRINT_SECTION_SIZE)); }
function _printSectionHasSel(s) {
  const a = s * PRINT_SECTION_SIZE, b = Math.min(a + PRINT_SECTION_SIZE, allPages.length);
  for (let i = a; i < b; i++) if (_printSel.has(i)) return true;
  return false;
}

function _showPrintModal() {
  _printPage = 0;
  _printBuildGrid();
  _printSetMode('all');
  document.getElementById('print-modal-overlay').classList.add('show');
  // Focus the range field only once the user opts into Custom; start neutral.
  const inp = document.getElementById('print-range');
  if (inp) inp.value = '';
}

function _hidePrintModal() {
  document.getElementById('print-modal-overlay').classList.remove('show');
}

function _printBuildGrid() {
  const grid = document.getElementById('print-thumb-grid');
  const sectioned = _printSectioned();
  const start = sectioned ? _printPage * PRINT_SECTION_SIZE : 0;
  const end   = sectioned ? Math.min(start + PRINT_SECTION_SIZE, allPages.length) : allPages.length;
  let html = '';
  for (let i = start; i < end; i++) {
    const p = allPages[i];
    html += `
    <div class="pthumb${_printSel.has(i) ? ' sel' : ''}" id="pthumb-${i}" onclick="_printToggleThumb(${i})" title="Page ${i + 1}">
      <span class="pthumb-num">${i + 1}</span>
      <img src="data:image/png;base64,${p.thumbnail}" alt="Page ${i + 1}" loading="lazy">
    </div>`;
  }
  grid.innerHTML = html;
  grid.scrollTop = 0;
  _printBuildSectionNav();
}

// Render (or hide) the section navigator beneath the grid. The jump menu lists
// every section's page range and flags any that hold a selected page with •, so
// picks made in other sections never feel lost.
function _printBuildSectionNav() {
  const nav = document.getElementById('print-sections');
  if (!nav) return;
  if (!_printSectioned()) { nav.hidden = true; return; }
  nav.hidden = false;

  const total = _printSectionCount();
  const sel = document.getElementById('print-sec-jump');
  if (sel) {
    let opts = '';
    for (let s = 0; s < total; s++) {
      const a = s * PRINT_SECTION_SIZE + 1;
      const b = Math.min((s + 1) * PRINT_SECTION_SIZE, allPages.length);
      const mark = _printSectionHasSel(s) ? '• ' : '';
      opts += `<option value="${s}"${s === _printPage ? ' selected' : ''}>${mark}${window.t('print_section.pages_range', { a, b })}</option>`;
    }
    sel.innerHTML = opts;
  }
  const label = document.getElementById('print-sec-label');
  if (label) label.textContent = `${_printPage + 1} / ${total}`;
  const prev = document.getElementById('print-sec-prev');
  const next = document.getElementById('print-sec-next');
  if (prev) prev.disabled = (_printPage === 0);
  if (next) next.disabled = (_printPage === total - 1);
}

function _printSectionStep(delta) { _printSectionGo(_printPage + delta); }

function _printSectionGo(page) {
  const total = _printSectionCount();
  _printPage = Math.max(0, Math.min(page, total - 1));
  _printBuildGrid();   // re-renders the slice (with correct sel state) and the nav
}

// Switch selection mode. 'all' and 'current' are presets that overwrite the
// selection; 'custom' leaves the current selection in place for the user to edit.
function _printSetMode(mode) {
  _printMode = mode;
  const radio = document.querySelector(`input[name="print-mode"][value="${mode}"]`);
  if (radio) radio.checked = true;

  if (mode === 'all') {
    _printSel = new Set(allPages.map((_, i) => i));
  } else if (mode === 'current') {
    _printSel = new Set([currentIdx]);
    // Bring the current page's section into view so its highlight is visible.
    if (_printSectioned()) {
      _printPage = Math.floor(currentIdx / PRINT_SECTION_SIZE);
      _printBuildGrid();
    }
  }
  const inp = document.getElementById('print-range');
  if (inp) {
    // readOnly, never disabled: a disabled input receives no click or focus,
    // so clicking into it could not switch to Custom (v3.4 fix).
    inp.disabled = false;
    inp.readOnly = (mode !== 'custom');
    if (mode === 'custom') { inp.focus(); }
  }
  // Presets rewrite the field; Custom is user-driven so leave their text alone.
  _printSyncUI({ skipField: mode === 'custom' });
}

function _printToggleThumb(i) {
  // Any direct thumbnail interaction means the user is hand-picking → Custom.
  if (_printMode !== 'custom') {
    _printMode = 'custom';
    const radio = document.querySelector('input[name="print-mode"][value="custom"]');
    if (radio) radio.checked = true;
    const inp = document.getElementById('print-range');
    if (inp) inp.readOnly = false;
  }
  if (_printSel.has(i)) _printSel.delete(i); else _printSel.add(i);
  _printSyncUI();   // rewrite the field to match the new selection
}

// Clicking (or tabbing) into the read-only range field means "I want to type
// pages": select Custom, unlock the field and leave the caret at the end of the
// text, ready for entry.
function _printRangeActivate() {
  const inp = document.getElementById('print-range');
  if (!inp || _printMode === 'custom') return;
  _printSetMode('custom');
  // The mousedown that focused a read-only field has already placed (or
  // withheld) the caret; put it at the end once the field is editable.
  const place = () => {
    try { inp.focus(); const n = inp.value.length; inp.setSelectionRange(n, n); } catch (_) {}
  };
  if (typeof requestAnimationFrame === 'function') requestAnimationFrame(place); else place();
}

function _printRangeInput() {
  _printMode = 'custom';
  const inp = document.getElementById('print-range');
  const { indices, error } = _parseRange(inp.value, allPages.length);
  _printSel = indices;
  // Don't fight the user's cursor — update thumbnails/count/error, not the field.
  _printSyncUI({ skipField: true, error });
}

// Parse "1, 3, 10-12" (1-based positions) into a Set of 0-based indices.
// Blank tokens and a trailing "N-" (range still being typed) are tolerated so
// live typing doesn't flash errors; anything else is reported.
function _parseRange(str, max) {
  const indices = new Set();
  for (let raw of String(str).split(',')) {
    const tok = raw.trim();
    if (!tok) continue;                                   // trailing/empty comma
    let m;
    if ((m = tok.match(/^(\d+)$/))) {
      const n = +m[1];
      if (n < 1 || n > max) return { indices, error: `Page ${n} is out of range (1–${max})` };
      indices.add(n - 1);
    } else if ((m = tok.match(/^(\d+)-$/))) {
      const n = +m[1];                                    // incomplete range — treat as single
      if (n < 1 || n > max) return { indices, error: `Page ${n} is out of range (1–${max})` };
      indices.add(n - 1);
    } else if ((m = tok.match(/^(\d+)-(\d+)$/))) {
      const a = +m[1], b = +m[2];
      if (a < 1 || b > max)  return { indices, error: `Range ${a}-${b} is out of range (1–${max})` };
      if (a > b)             return { indices, error: `Range ${a}-${b} is backwards` };
      for (let n = a; n <= b; n++) indices.add(n - 1);
    } else {
      return { indices, error: `“${tok}” isn’t a valid page or range` };
    }
  }
  return { indices, error: '' };
}

// Compress the current selection back into a compact "1-3, 5, 8-10" string.
function _printSerialize() {
  const nums = [..._printSel].map(i => i + 1).sort((a, b) => a - b);
  const parts = [];
  for (let i = 0; i < nums.length; i++) {
    let j = i;
    while (j + 1 < nums.length && nums[j + 1] === nums[j] + 1) j++;
    parts.push(i === j ? `${nums[i]}` : `${nums[i]}-${nums[j]}`);
    i = j;
  }
  return parts.join(', ');
}

function _printSyncUI(opts = {}) {
  const { skipField = false, error = '' } = opts;
  // Thumbnail highlights — only the currently-rendered section has DOM nodes.
  document.querySelectorAll('#print-thumb-grid .pthumb').forEach(el => {
    const i = +el.id.slice('pthumb-'.length);
    el.classList.toggle('sel', _printSel.has(i));
  });
  // Refresh the section jump menu's • markers to match the new selection.
  _printBuildSectionNav();
  // Range field reflects the selection (unless the field IS the input source)
  if (!skipField) {
    const inp = document.getElementById('print-range');
    if (inp) inp.value = _printSerialize();
  }
  // Error + count + Print button
  const errEl = document.getElementById('print-range-error');
  const inp   = document.getElementById('print-range');
  if (errEl) errEl.textContent = error;
  if (inp)   inp.classList.toggle('invalid', !!error);

  const count = _printSel.size;
  const countEl = document.getElementById('print-count');
  if (countEl) countEl.textContent =
    count === 0 ? window.t('ui.no_pages_selected') : window.t('ui.pages_selected', {count});

  const go = document.getElementById('print-go-btn');
  if (go) go.disabled = (!!error || count === 0);
}

function _printConfirm() {
  if (!_printSel.size) { showToast(window.t('toast.select_at_least_one_page'), 'error'); return; }
  // Emit IDs in document order; the server also enforces order, this keeps intent clear.
  const ids = allPages.filter((_, i) => _printSel.has(i)).map(p => p.id);
  _hidePrintModal();
  // Whole document selected ⇒ send null so the server takes its fast all-pages path.
  _sendToPrint(ids.length === allPages.length ? null : ids);
}

// Backdrop click and Escape close the picker.
document.getElementById('print-modal-overlay').addEventListener('mousedown', function(e) {
  if (e.target === this) _hidePrintModal();
});
document.addEventListener('keydown', function(e) {
  if (!document.getElementById('print-modal-overlay').classList.contains('show')) return;
  if (e.key === 'Escape') { e.stopPropagation(); _hidePrintModal(); }
  else if (e.key === 'Enter') {                       // Enter confirms if valid
    const go = document.getElementById('print-go-btn');
    if (go && !go.disabled) { e.preventDefault(); e.stopPropagation(); _printConfirm(); }
  }
}, true);

// ── Keyboard shortcuts ───────────────────────────────────────────────────────
// Ctrl+P has TWO paths (v3.4).  This page listener only hears keys while focus
// is inside the web content; on Windows the app window also catches Ctrl+P
// itself (platform_io/win_shortcuts.py), which works wherever focus is — the
// fix for "Ctrl+P does nothing, the Print button works".  Both arrive here, so
// a second copy within a moment, or one while the dialog is already open, is
// ignored.  Each is reported to the log as [SHORTCUT] <name> caught by <via>.
let _lastAppShortcut = { name: '', at: 0 };
window.pwAppShortcut = function (name, via) {
  const now = Date.now();
  if (_lastAppShortcut.name === name && now - _lastAppShortcut.at < 600) return;
  _lastAppShortcut = { name, at: now };
  let outcome = 'run';
  if (name === 'print') {
    const ov = document.getElementById('print-modal-overlay');
    if (ov && ov.classList && ov.classList.contains('show')) outcome = 'alreadyopen';
    else printDocument();
  }
  try {
    apiFetch('/api/ui_event', { method: 'POST', headers: {'Content-Type': 'application/json'},
                                body: JSON.stringify({ name, via: via || 'page', outcome }) }).catch(() => {});
  } catch (_) {}
};

// Capture-phase listener intercepts Ctrl+P before the browser handles it
document.addEventListener('keydown', function(e) {
  if ((e.key === 'p' || e.key === 'P') && (e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey) {
    e.preventDefault();
    e.stopPropagation();
    window.pwAppShortcut('print', 'page');
  }
}, true);

// Toolbar shortcuts — capture phase so the browser's own Open/Save/Close/Find
// defaults are pre-empted. Open (O), Save (S) and Close-tab (W) work in EVERY
// view and route to that view's own command; New (N) and Find (F) are
// viewer-only (a new tab / the find box have no meaning in layout or editor).
// (Ctrl+W is reliably interceptable in the native app window; a plain dev browser
// may close the tab before JS sees it.)
document.addEventListener('keydown', function(e) {
  if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
  const k = (e.key || '').toLowerCase();
  if (e.shiftKey && k !== 's') return;             // Shift only means Save As
  if (k !== 'n' && k !== 'o' && k !== 's' && k !== 'w' && k !== 'f') return;

  const panel = _activePanelId();
  if (!panel) return;
  const inViewer = (panel === 'panel-viewer');

  // New (new tab) and Find (the search box) only apply in the viewer; elsewhere
  // let the browser keep its default.
  if ((k === 'n' || k === 'f') && !inViewer) return;

  e.preventDefault();
  e.stopPropagation();
  closeFileMenu();
  const ae = document.activeElement;

  switch (k) {
    case 'f': {                                   // focus + select the find box
      const si = document.getElementById('search-input');
      if (si) { si.focus(); si.select(); }
      break;
    }
    case 'n':                                     // viewer-only: new blank doc → new tab
      newDocument();
      break;
    case 'w':                                     // close the active tab (any view)
      if (typeof _tabs !== 'undefined' && _tabs.length > 1) _closeTab(_activeTabIdx);
      break;
    case 'o':                                     // open — per view
      if (panel === 'panel-layout' && typeof addFiles === 'function') addFiles();
      else viewerOpenViaDialog();                 // viewer & editor → open as a new tab
      break;
    case 's':                                     // save — per view
      if (ae && typeof ae.blur === 'function') ae.blur();   // flush any in-progress field edit
      if      (panel === 'panel-layout') { if (typeof saveDocument === 'function') saveDocument(e.shiftKey); }
      else if (allPages.length)            viewerSaveToFile(e.shiftKey);
      break;
  }
}, true);

document.addEventListener('keydown', e => {
  // Don't intercept when focus is on an input / textarea
  if (['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)) return;
  if (e.key === 'Escape' && document.getElementById('panel-viewer').classList.contains('fullscreen-mode')) {
    exitFullscreen(); return;
  }
  // Page/zoom keys belong to the viewer only.  Without this guard they also ran
  // in layout and editor, and — because '=' matches with Ctrl held — a single
  // Ctrl+= ran BOTH this handler and the editor's over the shared `zoomLevel`,
  // leaving the viewer's label and the real zoom disagreeing.
  if (_curPanel() !== 'panel-viewer') return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;   // bare keys only
  if (e.key === 'ArrowUp'   || e.key === 'PageUp')   { e.preventDefault(); prevPage(); }
  if (e.key === 'ArrowDown' || e.key === 'PageDown')  { e.preventDefault(); nextPage(); }
  if (e.key === '+'  || e.key === '=') { e.preventDefault(); zoomIn(); }
  if (e.key === '-')                   { e.preventDefault(); zoomOut(); }
  // Ctrl+F (find) is handled by the capture-phase toolbar-shortcuts listener above.
});

// ── Second-instance "open in new tab" ────────────────────────────────────────
// The pywebview window owns the process lifecycle, so no SSE keep-alive is
// needed.  When a second PDF is double-clicked, the backend opens it as a tab
// by calling window.openNewTab(sid, pid) directly via pywebview.evaluate_js.
// Expose it on window so that bridge can reach it.
window.openNewTab = openNewTab;

// Labels that depend on state are written by code, so a language change has to
// write them again (the data-i18n sweep would leave the default text there).
window.addEventListener('pw-lang-changed', () => {
  _vUpdateUndoButtons();
  _updateLockButton(_isProtected);
  if (_leftMode === 'bookmarks') setLeftMode('bookmarks');
  document.querySelectorAll('.thumb-label[data-n]').forEach(el => {
    el.textContent = window.t('ui.page_abbr', {n: el.dataset.n});
  });
  renderComments();
  _renderTabBar();
});

// Report focus to the backend so second-instance "open in new tab" requests are
// routed into whichever window the user is currently using — and, crucially, so
// they still reach a live window after the original window has been closed.
function _noteActiveWindow() {
  try {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.note_active)
      window.pywebview.api.note_active();
  } catch (_) { /* not running in the native app */ }
}
window.addEventListener('focus', _noteActiveWindow);
// Fire once on load so a freshly-shown window registers itself as active even
// before it first receives a focus event.
_noteActiveWindow();
