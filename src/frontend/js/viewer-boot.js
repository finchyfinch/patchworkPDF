/* Links, fullscreen, event wiring, crash recovery and start-up. Loaded last. */

// ── Document links (clickable URLs) ─────────────────────────────────────────
// A /Link annotation with a URI action becomes a transparent hit-area over the
// page image.  Hovering one shows the pointer cursor, tints the box and puts the
// destination in a tooltip; clicking hands it to the OS default browser.
//
// The click sends an INDEX, never the URL — /api/viewer/open_link re-reads the
// destination from the document, so what opens is always what the PDF actually
// says (see its docstring).  Everything here is display-only.

let _allLinks   = {};     // page_id → [{idx, x, y, w, h, url}]
let _linkDownAt = null;   // pointer position at mousedown, to tell click from drag

// How far the pointer may travel between press and release and still count as a
// click.  Without this, starting a pan (hand tool) or a selection marquee on top
// of a link would open it on release.
const _LINK_DRAG_SLOP = 5;

async function loadAllLinks() {
  if (!SESSION_ID) return;
  try {
    const res  = await _vFetch('/api/viewer/links', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID})
    });
    const data = await res.json();
    _allLinks = data.links_by_page || {};
    _placedLinks = data.all_links || {};
  } catch(_) {
    _allLinks = _placedLinks = {};
  }
  _pageBlocks.forEach((st, pid) => { if (st.rendered) _populateLinkOverlay(pid, st); });
}

// Links are live whenever nothing else wants the click: an armed drawing tool or
// a live draft owns the page, and the hit-areas would eat the first drag.  They
// stay live under the HAND tool — panning is a drag, and the slop check above
// keeps the two apart — because following a link is reading, not editing.
function _linksActive() {
  return !_activeAnnotTool && !_draft;
}

function _refreshLinkOverlays() {
  _pageBlocks.forEach((st, pid) => { if (st.rendered) _populateLinkOverlay(pid, st); });
}

function _populateLinkOverlay(page_id, st) {
  const ov = document.getElementById('link-ov-' + page_id);
  if (!ov) return;
  ov.innerHTML = '';
  if (st.rendered && _activeAnnotTool === 'link') { _lkDrawEditable(ov, page_id, st); return; }
  // Web links by their index, then the jumps to a page of this document.
  const links = (_allLinks[page_id] || []).concat(
    (_placedLinks[page_id] || []).filter(l => l.dest && allPages.some(p => p.id === l.dest)));
  if (!links.length || !st.rendered) return;

  const active = _linksActive();
  const scale  = st.renderScale * zoomLevel;
  links.forEach(link => {
    const el = document.createElement('div');
    el.className = 'pdf-link-hit';
    // Same frame as every other overlay: PDF points, y up from the bottom, so
    // the top edge is measured down from the page top.
    el.style.left   = (link.x * scale).toFixed(1) + 'px';
    el.style.top    = ((st.pageH - (link.y + link.h)) * scale).toFixed(1) + 'px';
    el.style.width  = (link.w * scale).toFixed(1) + 'px';
    el.style.height = (link.h * scale).toFixed(1) + 'px';
    el.style.pointerEvents = active ? 'all' : 'none';
    // The tooltip is the whole point of the hover state: it answers "where does
    // this go?" before the click, which is the one question a link overlay on
    // someone else's document has to be able to answer.
    el.title = _lkWhere(link);
    el.setAttribute('role', 'link');
    el.setAttribute('aria-label', el.title);
    el.addEventListener('mousedown', (e) => {
      _linkDownAt = { x: e.clientX, y: e.clientY };
      // Deliberately NOT stopped: the hand tool's pan and the pointer tool's
      // marquee both start on mousedown, and a press that turns into a drag
      // must still reach them.
    });
    el.addEventListener('click', (e) => {
      if (!_linksActive()) return;
      const d = _linkDownAt;
      _linkDownAt = null;
      if (d && (Math.abs(e.clientX - d.x) > _LINK_DRAG_SLOP ||
                Math.abs(e.clientY - d.y) > _LINK_DRAG_SLOP)) return;   // that was a drag
      e.preventDefault(); e.stopPropagation();
      if (link.dest) goToPage(allPages.findIndex(p => p.id === link.dest));
      else openDocumentLink(page_id, link.idx);
    });
    ov.appendChild(el);
  });
}

async function openDocumentLink(page_id, idx) {
  try {
    const res  = await _vFetch('/api/viewer/open_link', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID, page_id, idx})
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    showToast(window.t('toast.link_opened') + data.url, 'success');
  } catch(e) {
    if (e.name === 'AbortError') return;      // tab switched mid-click
    showToast(window.t('toast.link_open_failed') + e.message, 'error');
  }
}

function _formFieldDisplayRect(field, renderScale) {
  const s = renderScale * zoomLevel;
  return {
    x: field.x1 * s,
    y: (field.page_h - field.y2) * s,
    w: (field.x2 - field.x1) * s,
    h: (field.y2 - field.y1) * s,
  };
}

function _populateFormOverlay(page_id, st) {
  const ov = document.getElementById('form-ov-' + page_id);
  if (!ov) return;
  ov.innerHTML = '';
  const fields = _allFormFields[page_id];
  if (!fields || !fields.length) return;

  const editing = _ffEditing();
  ov.classList.toggle('ff-edit-mode', editing);
  fields.forEach(field => {
    const r   = _formFieldDisplayRect(field, st.renderScale);
    const el  = _makeFormElement(field, r);
    if (el) ov.appendChild(el);
    // While the Field tool is armed the widgets are not fillable — a
    // transparent hit-area on top is what you grab to move or resize.
    if (editing) _ffDecorate(ov, field, r, page_id);
  });
}

function _makeFormElement(field, r) {
  const ftype     = field.type;
  const baseFontSz = Math.max(8, Math.min(r.h * 0.62, 20));
  const baseStyle  =
    `left:${r.x.toFixed(1)}px;top:${r.y.toFixed(1)}px;` +
    `width:${r.w.toFixed(1)}px;height:${r.h.toFixed(1)}px;` +
    `font-size:${baseFontSz.toFixed(0)}px;`;

  let el;

  if (ftype === 'text') {
    el = document.createElement('input');
    el.type = 'text';
    el.className = 'pdf-form-field';
    el.style.cssText = baseStyle;
    el.value = field.value || '';

  } else if (ftype === 'multiline') {
    el = document.createElement('textarea');
    el.className = 'pdf-form-field';
    el.style.cssText = baseStyle + 'resize:none;overflow:auto;padding:2px 3px;';
    el.value = field.value || '';

  } else if (ftype === 'checkbox') {
    const sz  = Math.min(r.w, r.h) * 0.85;
    const off = { x: r.x + (r.w - sz) / 2, y: r.y + (r.h - sz) / 2 };
    el = document.createElement('input');
    el.type = 'checkbox';
    el.className = 'pdf-form-field';
    el.style.cssText =
      `left:${off.x.toFixed(1)}px;top:${off.y.toFixed(1)}px;` +
      `width:${sz.toFixed(1)}px;height:${sz.toFixed(1)}px;` +
      'accent-color:var(--accent2);cursor:pointer;';
    el.checked = field.value === 'on' || field.value === 'Yes';

  } else if (ftype === 'radio') {
    const sz  = Math.min(r.w, r.h) * 0.85;
    const off = { x: r.x + (r.w - sz) / 2, y: r.y + (r.h - sz) / 2 };
    el = document.createElement('input');
    el.type = 'radio';
    el.name = 'ff_radio_' + field.name;
    el.className = 'pdf-form-field';
    el.style.cssText =
      `left:${off.x.toFixed(1)}px;top:${off.y.toFixed(1)}px;` +
      `width:${sz.toFixed(1)}px;height:${sz.toFixed(1)}px;` +
      'accent-color:var(--accent2);cursor:pointer;';
    el.checked = field.value === 'on';

  } else if (ftype === 'dropdown') {
    el = document.createElement('select');
    el.className = 'pdf-form-select';
    el.style.cssText = baseStyle;
    const blank = document.createElement('option');
    blank.value = ''; blank.textContent = '';
    el.appendChild(blank);
    (field.options || []).forEach(opt => {
      const o = document.createElement('option');
      o.value = opt; o.textContent = opt;
      if (opt === field.value) o.selected = true;
      el.appendChild(o);
    });

  } else if (ftype === 'listbox') {
    el = document.createElement('select');
    el.multiple = true;
    el.className = 'pdf-form-select';
    el.style.cssText = baseStyle + 'overflow-y:auto;';
    (field.options || []).forEach(opt => {
      const o = document.createElement('option');
      o.value = opt; o.textContent = opt;
      if (opt === field.value) o.selected = true;
      el.appendChild(o);
    });

  } else {
    return null;
  }

  // A restricted document forbids filling its fields as much as any other edit.
  if (field.readonly || IS_RESTRICTED) { el.disabled = true; }
  el.title        = field.label || field.name || '';
  el.dataset.ffId = field.id;

  el.addEventListener('change',  _onFFChange);
  if (ftype === 'text' || ftype === 'multiline')
    el.addEventListener('input', _onFFChange);

  return el;
}

function _onFFChange(e) {
  const el  = e.currentTarget;
  const fid = el.dataset.ffId;
  const val = el.type === 'checkbox' || el.type === 'radio'
    ? (el.checked ? 'on' : 'off')
    : el.value;
  // Values belong to the document they were typed in, whichever tab is showing
  // when they are sent.
  if (_ffSid && _ffSid !== SESSION_ID) _flushFF();
  _ffSid = SESSION_ID;
  _ffPending[fid] = val;
  // Update local cache so the value persists across zoom redraws
  for (const fields of Object.values(_allFormFields)) {
    const f = fields.find(f => f.id === fid);
    if (!f) continue;
    f.value = val;
    // The browser lets go of the other buttons of the group; so must the cache.
    if (f.type === 'radio' && val === 'on') {
      Object.values(_allFormFields).forEach(l => l.forEach(o => {
        if (o !== f && o.type === 'radio' && o.name === f.name) o.value = 'off';
      }));
    }
    break;
  }
  clearTimeout(_ffSaveTimer);
  _ffSaveTimer = setTimeout(_flushFF, 800);
}

// Send the typed values now.  Resolves once everything typed so far — including a
// send the timer already started — has reached the server, so Save and Print can
// wait for it.
let _ffInFlight = Promise.resolve();
let _ffSid      = null;          // the session _ffPending was typed into
function _flushFF() {
  clearTimeout(_ffSaveTimer);
  if (!Object.keys(_ffPending).length) return _ffInFlight;
  const values = Object.assign({}, _ffPending);
  Object.keys(values).forEach(k => delete _ffPending[k]);
  const sid = _ffSid || SESSION_ID;
  _ffSid = null;
  _ffInFlight = _ffInFlight.then(() => _sendFF(sid, values));
  return _ffInFlight;
}

async function _sendFF(sid, values) {
  try {
    await apiFetch('/api/viewer/fill_form', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: sid, values})
    });
    // Filled values live in the session until save writes them into the PDF —
    // the same "committed but not on disk" state an applied edit is in.
    if (sid === SESSION_ID) {
      if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    } else {
      const tab = _tabs.find(t => t.session_id === sid);   // left meanwhile
      if (tab) { tab.dirty = true; _renderTabBar(); }
    }
  } catch(_) {}
}

function _clearFormOverlays() {
  _allFormFields = {};
  document.querySelectorAll('.page-form-overlay').forEach(ov => ov.remove());
}

// ── Fullscreen ────────────────────────────────────────────────────────────────
let _fsHintTimer = null;

function enterFullscreen() {
  _hideCtxMenu();
  document.getElementById('panel-viewer').classList.add('fullscreen-mode');
  _showFsHint();
}

function exitFullscreen() {
  document.getElementById('panel-viewer').classList.remove('fullscreen-mode');
  _hideFsHint();
}

function _showFsHint() {
  const hint = document.getElementById('fullscreen-esc-hint');
  if (!hint) return;
  clearTimeout(_fsHintTimer);
  hint.style.opacity = '1';
  hint.style.display = 'block';
  // After 2 s visible, fade out over 0.5 s (matches the CSS transition duration)
  _fsHintTimer = setTimeout(() => {
    hint.style.opacity = '0';
    setTimeout(() => { hint.style.display = 'none'; }, 500);
  }, 2000);
}

function _hideFsHint() {
  const hint = document.getElementById('fullscreen-esc-hint');
  if (!hint) return;
  clearTimeout(_fsHintTimer);
  hint.style.opacity = '0';
  hint.style.display = 'none';
}

// ── Wire up canvas-area events ────────────────────────────────────────────────
(function _initViewerTools() {
  const area = document.getElementById('canvas-area');
  if (!area) return;
  area.addEventListener('contextmenu', _showCtxMenu);
  area.addEventListener('mousedown',   _onViewerMouseDown);
  document.addEventListener('mousemove', _onViewerMouseMove);
  document.addEventListener('mouseup',   _onViewerMouseUp);
  // Passive cursor tracker — paste (Ctrl+V) targets the page under the cursor.
  document.addEventListener('mousemove', (e) => { _lastMouse = { x: e.clientX, y: e.clientY }; });
  // Set initial cursor
  _updateViewerCursor();
})();

// ── Crash recovery (launch-time) ────────────────────────────────────────────
// On launch, if the disk-backed draft store holds un-applied editor edits from a
// previous run, surface them up front so the user doesn't have to remember and
// reopen what they were working on. "Restore" reopens the source file and drops
// the user straight into the editor on the affected page with edits restored.
let _recoveryDrafts = [];

async function _checkCrashRecovery() {
  // A window spawned by tab detach (popout) hosts an already-live session, not a
  // post-crash relaunch — it must never show the recovery prompt.  Its
  // sessionStorage is fresh (per-window), so the once-per-launch guard below
  // wouldn't stop it; key off the URL marker instead and set the guard so any
  // later in-window navigation stays quiet too.
  try {
    if (_params.get('detached')) { sessionStorage.setItem('_pw_recovery_checked', '1'); return; }
  } catch (_) {}

  // Run once per app launch. sessionStorage survives the in-app layout round-trip
  // (so we don't re-prompt on every navigation) but is empty on a fresh launch.
  try {
    if (sessionStorage.getItem('_pw_recovery_checked')) return;
    sessionStorage.setItem('_pw_recovery_checked', '1');
  } catch (_) {}

  // Drafts were the editor's un-applied edits.  Nothing writes them now — every
  // viewer edit commits immediately — so any on disk are leftovers from an
  // older build that nothing can restore.  Dispose of them rather than leaving
  // them to sit there forever unmentioned.
  pwDraftClear().catch(() => {});

  let snaps = [];
  try { snaps  = await pwRecoveryList(); } catch (_) {}

  const items = [];
  // Committed working-bytes snapshots.  Full bytes are stored, so these
  // restore without needing the original file.
  for (const s of (snaps || [])) {
    items.push({
      _type: 'snapshot', docId: s.docId, filename: s.filename,
      page_num: s.page_num, total_pages: s.total_pages,
      updatedAt: s.updatedAt, _restorable: true,
    });
  }
  if (!items.length) return;
  items.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));

  _recoveryDrafts = items;
  _renderRecoveryList();
  const ov = document.getElementById('recovery-overlay');
  if (ov) { ov.style.display = 'flex'; ov.style.pointerEvents = 'all'; }
}

function _renderRecoveryList() {
  const list = document.getElementById('recovery-list');
  if (!list) return;
  list.innerHTML = '';
  _recoveryDrafts.forEach((d, i) => {
    const missing = !d._restorable;
    const when = d.updatedAt ? new Date(d.updatedAt).toLocaleString() : '';

    const row = document.createElement('div');
    row.className = 'recovery-row';

    const info = document.createElement('div');
    info.className = 'flex-fill';
    const title = document.createElement('div');
    title.className = 'recovery-name';
    title.textContent = window.t('ui.recovery_item', {file: d.filename || window.t('ui.this_document'), n: d.page_num || '?'});
    const sub = document.createElement('div');
    sub.className = 'recovery-when';
    sub.textContent = (d._type === 'snapshot')
      ? (window.t('ui.unsaved_changes') + (when ? ' · ' + when : ''))
      : (missing ? '⚠ ' + window.t('ui.original_missing')
                 : (when ? window.t('ui.saved_when', {when}) : window.t('ui.unsaved_changes')));
    info.appendChild(title); info.appendChild(sub);

    const btns = document.createElement('div');
    btns.className = 'btn-row';
    if (!missing) {
      const rb = document.createElement('button');
      rb.className = 'btn btn-ghost'; rb.textContent = window.t('ui.restore');
      rb.onclick = () => _recoverByIndex(i);
      btns.appendChild(rb);
    }
    const db = document.createElement('button');
    db.className = 'btn btn-ghost'; db.textContent = window.t('ui.discard');
    db.onclick = () => _discardByIndex(i);
    btns.appendChild(db);

    row.appendChild(info); row.appendChild(btns);
    list.appendChild(row);
  });
}

function _hideRecovery() {
  const ov = document.getElementById('recovery-overlay');
  if (ov) { ov.style.display = 'none'; ov.style.pointerEvents = 'none'; }
}

async function _recoverByIndex(i) {
  const d = _recoveryDrafts[i];
  if (!d) return;
  _hideRecovery();
  if (d._type === 'snapshot') await _recoverSnapshot(d);
}

async function _discardByIndex(i) {
  const d = _recoveryDrafts[i];
  if (!d) return;
  if (d._type === 'snapshot') await pwRecoveryClear({ docId: d.docId });
  _recoveryDrafts.splice(i, 1);
  if (!_recoveryDrafts.length) { _hideRecovery(); return; }
  _renderRecoveryList();
}

async function recoveryRestoreAll() {
  _hideRecovery();
  const recoverable = _recoveryDrafts.filter(d => d._restorable);
  let entered = false;
  for (const d of recoverable) {
    if (d._type === 'snapshot') await _recoverSnapshot(d);
    entered = true;
  }
  const missing = _recoveryDrafts.length - recoverable.length;
  if (missing > 0)
    showToast(window.t('toast.recovery_missing', { count: missing }), 'error');
}

async function recoveryDiscardAll() {
  _hideRecovery();
  const snaps = _recoveryDrafts.filter(d => d._type === 'snapshot');
  for (const s of snaps) await pwRecoveryClear({ docId: s.docId });
  _recoveryDrafts = [];
}

// Restore an applied/committed working-bytes snapshot: the server rebuilds a
// full session from the stored page bytes (no original file needed) and we open
// it like any freshly-opened document.  The restored bytes are unsaved, so the
// doc stays dirty until the user saves.
async function _recoverSnapshot(d) {
  const data = await pwRecoveryRestore(d.docId);
  if (!data || !data.pages || !data.pages.length) {
    showToast(window.t('toast.could_not_restore') + (d.filename || 'document'), 'error');
    return;
  }
  await _viewerHandleOpenResponse(data);
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
}

// "Not now" — keep the drafts on disk so they're offered again next launch.
function recoveryDismiss() { _hideRecovery(); }

// ── Boot ──────────────────────────────────────────────────────────────────────
window.addEventListener('load', () => {
  if (SESSION_ID) showLoading(window.t('ui.loading'));

  // When returning from the layout editor, sessionStorage holds the full tab
  // list that was open before navigation.  Restore it so all tabs reappear.
  const savedJson = sessionStorage.getItem('_pw_tabs');
  if (savedJson) {
    try {
      const savedTabs = JSON.parse(savedJson);
      sessionStorage.removeItem('_pw_tabs');
      sessionStorage.removeItem('_pw_active_tab');

      if (Array.isArray(savedTabs) && savedTabs.length) {
        // The active tab is identified by the session_id in the current URL
        // (entry.html always returns to /viewer?session_id=ACTIVE_SESSION).
        const urlSession  = _params.get('session_id') || '';
        let   activeIdx   = savedTabs.findIndex(t => t.session_id === urlSession);
        if (activeIdx < 0) activeIdx = 0;

        _tabs         = savedTabs;
        _activeTabIdx = activeIdx;
        SESSION_ID    = _tabs[_activeTabIdx].session_id;
        currentPageId = _tabs[_activeTabIdx].page_id || '';
        zoomLevel     = _tabs[_activeTabIdx].zoomLevel || 1.0;
        _zoomMode     = _tabs[_activeTabIdx].zoomMode
                        || (_tabs[_activeTabIdx].zoomLevel ? 'custom' : 'fit');
        _fitWidthPending = !_tabs[_activeTabIdx].zoomLevel;
        _pendingScrollAnchor = _tabs[_activeTabIdx].scroll || null;
        const zl = document.getElementById('zoom-label');
        if (zl) zl.textContent = Math.round(zoomLevel * 100) + '%';
        _renderTabBar();
      }
    } catch(_) {
      // Malformed storage — fall through to normal single-tab init
    }
  }

  // If _tabs wasn't populated above, initialise the single first tab
  if (!_tabs.length) {
    _tabs         = [{session_id: SESSION_ID, page_id: currentPageId,
                      label: 'Document', zoomLevel: null,
                      mode: 'viewer', scroll: null}];
    _activeTabIdx = 0;
    _fitWidthPending = true;   // boot document opens fitted to width
  }

  if (SESSION_ID) {
    loadPageList().then(() => {
      if (window.bootMark) bootMark('page list loaded');
      return Promise.all([loadAllAnnotations(), loadFormFields(), loadAllLinks()]);
    });
  } else {
    // No session on fresh start — show the empty state immediately
    if (window.bootMark) bootMark('empty state (no document)');
    _updateViewerEmptyState();
  }

  // After boot settles, offer to recover any unsaved editor drafts left behind by
  // a previous crash/forced close. Guarded to run once per app launch.
  setTimeout(_checkCrashRecovery, 600);
});
