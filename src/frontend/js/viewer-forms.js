/* Document properties, passwords, read-only files and form fields. */

// ── Document Properties (metadata) ───────────────────────────────────────────
async function showDocProperties() {
  if (!SESSION_ID) return;
  const modal = document.getElementById('doc-props-modal');
  if (!modal) return;
  try {
    const res  = await apiFetch('/api/metadata', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID, action: 'get'})
    });
    const data = await res.json();
    const m    = data.metadata || {};
    document.getElementById('meta-title').value    = m.title    || '';
    document.getElementById('meta-author').value   = m.author   || '';
    document.getElementById('meta-subject').value  = m.subject  || '';
    document.getElementById('meta-keywords').value = m.keywords || '';
  } catch(_) {}
  modal.style.display = 'flex';
  setTimeout(() => document.getElementById('meta-title').focus(), 50);
}

function closeDocProperties() {
  const modal = document.getElementById('doc-props-modal');
  if (modal) modal.style.display = 'none';
}

async function saveDocProperties() {
  if (_blockedByRestriction()) return;
  if (!SESSION_ID) return;
  const metadata = {
    title:    document.getElementById('meta-title').value.trim(),
    author:   document.getElementById('meta-author').value.trim(),
    subject:  document.getElementById('meta-subject').value.trim(),
    keywords: document.getElementById('meta-keywords').value.trim(),
  };
  try {
    await apiFetch('/api/metadata', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID, action: 'set', metadata})
    });
    // Properties are held in the session and written at save time, so the
    // document now differs from the file on disk.
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    closeDocProperties();
    showToast(window.t('toast.properties_saved_will_be_written_on'), 'success');
  } catch(e) {
    showToast(window.t('toast.failed_to_save_properties') + e.message, 'error');
  }
}

// ── Password / encryption ─────────────────────────────────────────────────────
let _isProtected        = false;   // whether the current session has a save password
let _openPasswordRef    = null;    // ref id for an encrypted upload awaiting password
let _openPasswordIsSession = false; // true = unlocking preloaded session file

function _updateLockButton(protected_) {
  _isProtected = protected_;
  const btn    = document.getElementById('lock-btn');
  const open   = document.getElementById('lock-icon-open');
  const closed = document.getElementById('lock-icon-closed');
  if (!btn) return;
  btn.classList.toggle('protected', protected_);
  btn.title = window.t(protected_ ? 'ui.protected_tip' : 'lock_btn.password_protect_tip');
  if (open)   open.style.display   = protected_ ? 'none' : '';
  if (closed) closed.style.display = protected_ ? ''     : 'none';
}

// ── Save-password modal ───────────────────────────────────────────────────────
function showPasswordProtectModal() {
  if (_blockedByRestriction()) return;
  if (!SESSION_ID) return;
  const modal = document.getElementById('pw-protect-modal');
  if (!modal) return;
  document.getElementById('pp-set-section').style.display       = _isProtected ? 'none' : '';
  document.getElementById('pp-protected-section').style.display = _isProtected ? ''     : 'none';
  document.getElementById('pp-password').value  = '';
  document.getElementById('pp-confirm').value   = '';
  document.getElementById('pp-error').style.display = 'none';
  modal.style.display = 'flex';
  if (!_isProtected) setTimeout(() => document.getElementById('pp-password').focus(), 50);
}

function closePasswordProtectModal() {
  const modal = document.getElementById('pw-protect-modal');
  if (modal) modal.style.display = 'none';
}

function showChangePassword() {
  document.getElementById('pp-protected-section').style.display = 'none';
  document.getElementById('pp-set-section').style.display       = '';
  document.getElementById('pp-password').value = '';
  document.getElementById('pp-confirm').value  = '';
  setTimeout(() => document.getElementById('pp-password').focus(), 50);
}

async function savePasswordProtection() {
  const pw  = document.getElementById('pp-password').value;
  const cfm = document.getElementById('pp-confirm').value;
  const err = document.getElementById('pp-error');
  if (!pw) { err.textContent = window.t('ui.enter_password'); err.style.display = ''; return; }
  if (pw !== cfm) { err.textContent = window.t('ui.passwords_differ'); err.style.display = ''; return; }
  err.style.display = 'none';
  try {
    await apiFetch('/api/set_password', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID, password: pw})
    });
    // Encryption is applied at save time, so the session now differs from disk.
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    _updateLockButton(true);
    closePasswordProtectModal();
    showToast(window.t('toast.document_will_be_encrypted_when_saved'), 'success');
  } catch(e) { err.textContent = window.t('ui.failed') + e.message; err.style.display = ''; }
}

async function removePasswordProtection() {
  try {
    await apiFetch('/api/set_password', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID, password: ''})
    });
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    _updateLockButton(false);
    closePasswordProtectModal();
    showToast(window.t('toast.password_protection_removed'), 'success');
  } catch(e) { showToast(window.t('toast.failed') + e.message, 'error'); }
}

// ── Read-only (permission-restricted) documents ───────────────────────────────
// A PDF carrying only an owner password opens with no prompt but forbids
// changes.  We show every page, switch every editing control off, and flag the
// state in the toolbar so the operator can see why nothing can be changed.
let IS_RESTRICTED = false;

// Controls that change the document.  Viewing, search, zoom, print, theme and
// the File menu stay live.
const _RESTRICTED_CONTROLS = [
  'v-btn-layout', 'v-btn-edit',      // header: Layout and Edit panels
  'v-btn-undo', 'v-btn-redo',
  'lock-btn',                        // save-time password protection
  'annot-tools',                     // every tool on every tab (not the list)
  'lp-add-bookmark', 'lp-auto-bookmark',
];

function _applyRestrictedMode(on) {
  IS_RESTRICTED = !!on;
  for (const id of _RESTRICTED_CONTROLS) {
    const el = document.getElementById(id);
    if (el) el.classList.toggle('ro-locked', IS_RESTRICTED);
  }
  const badge = document.getElementById('restricted-badge');
  if (badge) badge.style.display = IS_RESTRICTED ? '' : 'none';
}

// Guard for edit actions reachable by other routes (keyboard shortcuts, context
// menus) that never pass through a greyed-out button.
function _blockedByRestriction() {
  if (!IS_RESTRICTED) return false;
  showToast(window.t('toast.document_is_read_only'), 'error');
  return true;
}

// Badge click — the owner password lifts the restrictions.
function unlockRestricted() {
  if (!SESSION_ID) return;
  const name = (allPages[0] && allPages[0].filename) || window.t('ui.this_document');
  _showOpenPasswordDialog(name, null, true);
}

// ── Open-file password dialog ─────────────────────────────────────────────────
function _showOpenPasswordDialog(filename, ref, isSession) {
  _openPasswordRef       = ref       || null;
  _openPasswordIsSession = isSession || false;
  const modal = document.getElementById('pw-open-modal');
  if (!modal) return;
  // A restricted document is already on screen — the password unlocks editing
  // rather than opening the file, so say so.
  document.getElementById('pw-open-filename').textContent = window.t(
    IS_RESTRICTED ? 'pw_open_modal.unlock_body' : 'pw_open_modal.open_body',
    {file: filename});
  document.getElementById('pw-open-input').value = '';
  document.getElementById('pw-open-error').style.display = 'none';
  modal.style.display = 'flex';
  setTimeout(() => document.getElementById('pw-open-input').focus(), 50);
}

function cancelOpenPassword() {
  document.getElementById('pw-open-modal').style.display = 'none';
  _openPasswordRef = null;
  hideLoading();
  _updateViewerEmptyState();
}

async function submitOpenPassword() {
  const pw  = document.getElementById('pw-open-input').value;
  const err = document.getElementById('pw-open-error');
  if (!pw) { err.textContent = window.t('ui.enter_password'); err.style.display = ''; return; }
  err.style.display = 'none';
  showLoading(window.t('ui.opening'));

  try {
    if (_openPasswordIsSession) {
      // Preloaded file (command-line or file-association)
      const res  = await apiFetch('/api/unlock_session', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({session_id: SESSION_ID, password: pw})
      });
      const data = await res.json();
      if (data.error) throw apiErr(data);
      document.getElementById('pw-open-modal').style.display = 'none';
      currentPageId = data.page_id;
      // loadPageList() re-syncs the lock button and read-only state from the
      // server, which now knows whether an open password is still in force.
      await loadPageList();
      await Promise.all([loadAllAnnotations(), loadFormFields(), loadAllLinks()]);
    } else {
      // Deferred upload ref
      const res  = await apiFetch('/api/retry_encrypted', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        // No session id: the file gets a session of its own.  Sending the
        // current one added its pages, and its password, to the open document.
        body: JSON.stringify({ref: _openPasswordRef, password: pw})
      });
      const data = await res.json();
      if (data.error) throw apiErr(data);
      document.getElementById('pw-open-modal').style.display = 'none';
      _openPasswordRef = null;
      const newSession = data.session_id;
      const firstPage  = data.pages && data.pages.length ? data.pages[0].id : '';
      if (SESSION_ID) {
        openNewTab(newSession, firstPage);
      } else {
        SESSION_ID = newSession;
        if (_tabs[_activeTabIdx]) _tabs[_activeTabIdx].session_id = SESSION_ID;
        _updateLockButton(true);
        await loadPageList();
        await Promise.all([loadAllAnnotations(), loadFormFields(), loadAllLinks()]);
      }
    }
  } catch(e) {
    hideLoading();
    err.textContent = e.message || window.t('err.incorrect_password');
    err.style.display = '';
    document.getElementById('pw-open-input').select();
  }
}

// ── Viewer form field overlay ─────────────────────────────────────────────────
let _allFormFields  = {};   // page_id → [field_dict]
let _ffSaveTimer    = null;
const _ffPending    = {};   // field_id → value (batched before API call)

// ── Field tool: drag on the page to place a widget ──────────────────────────
//
// The coordinates sent are the VIEWER DISPLAY FRAME, exactly as drawn — the
// server translates into PDF user space.  Do not "helpfully" add the page's
// CropBox origin here: one wire convention, server-side translation, is what
// keeps this correct on cropped and rotated pages (CLAUDE.md, "Viewer page
// coordinates").
//
// Unlike a drawing tool this never creates a draft, because a form field is a
// real widget in the PDF rather than an annotation object.  Placement is a
// single POST, queued like every other mutation so it cannot overtake one still
// in flight.

let _pageToolDrag = null;   // {tool, page_id, st, block, bRect, startX, startY, box}

const _PAGE_TOOL_MIN_PX = 6;   // a drag smaller than this is a click, not an edit

// Per-tool drag behaviour: the preview class, and what to do with the finished
// rect.  Both tools drag out a box on a page and post it in the display frame,
// so the drag itself is shared — only these two differ.
const _PAGE_TOOL_DRAG = {
  formfield: {
    previewClass: 'ff-draw-box',
    commit: (page_id, r) => _ffPlace(page_id, Object.assign(_ffNewFromPanel(), {
      x1: r.x1, y1: r.y1, x2: r.x2, y2: r.y2,
    })),
    click: () => _ffSelect(null),          // a click beside every field lets go
  },
  redact: {
    previewClass: 'rx-draw-box',
    commit: (page_id, r) => _rxApply(page_id, r),
  },
  link: {
    previewClass: 'lk-draw-box',
    commit: (page_id, r) => _lkSelect({ page_id, rect: r }),
    click: () => _lkSelect(null),
  },
  // Underline, strikethrough, squiggly: drag over words, the marks follow the text.
  underline: { previewClass: 'tm-draw-box', thin: true, commit: (p, r) => _tmMarkWords('Underline', p, r) },
  strikeout: { previewClass: 'tm-draw-box', thin: true, commit: (p, r) => _tmMarkWords('StrikeOut', p, r) },
  squiggly:  { previewClass: 'tm-draw-box', thin: true, commit: (p, r) => _tmMarkWords('Squiggly', p, r) },
  crop: {
    previewClass: 'cr-draw-box',
    commit: (page_id, r) => _cropApply(page_id, r),
  },
  // Add text: a drag gives a wrapped box, a plain click a single line whose
  // baseline is where you clicked.
  pagetext: {
    previewClass: 'pt-draw-box',
    commit: (page_id, r) => _ptOpenBox(page_id, r),
    click:  (d) => _ptOpenLine(d.page_id, d.st, d.block, d.startX, d.startY),
  },
};

function _pageToolDragStart(tool, page_id, st, block, bRect, startX, startY) {
  const spec = _PAGE_TOOL_DRAG[tool];
  if (!spec) return;
  const box = document.createElement('div');
  box.className = spec.previewClass;
  block.appendChild(box);
  _pageToolDrag = { tool, page_id, st, block, bRect, startX, startY, box,
                    curX: startX, curY: startY };
  _pageToolDragUpdate();
  document.addEventListener('mousemove', _pageToolDragMove);
  document.addEventListener('mouseup',   _pageToolDragEnd);
}

function _pageToolDragUpdate() {
  const d = _pageToolDrag;
  if (!d) return;
  const x = Math.min(d.startX, d.curX), y = Math.min(d.startY, d.curY);
  const w = Math.abs(d.curX - d.startX), h = Math.abs(d.curY - d.startY);
  d.box.style.cssText = `left:${x}px;top:${y}px;width:${w}px;height:${h}px`;
}

function _pageToolDragMove(e) {
  if (!_pageToolDrag) return;
  _pageToolDrag.curX = e.clientX - _pageToolDrag.bRect.left;
  _pageToolDrag.curY = e.clientY - _pageToolDrag.bRect.top;
  _pageToolDragUpdate();
}

function _pageToolDragEnd(e) {
  document.removeEventListener('mousemove', _pageToolDragMove);
  document.removeEventListener('mouseup',   _pageToolDragEnd);
  const d = _pageToolDrag; _pageToolDrag = null;
  if (!d) return;
  if (d.box.parentNode) d.box.parentNode.removeChild(d.box);

  const x1px = Math.min(d.startX, d.curX), x2px = Math.max(d.startX, d.curX);
  const y1px = Math.min(d.startY, d.curY), y2px = Math.max(d.startY, d.curY);
  const w = x2px - x1px, h = y2px - y1px;
  // `thin`: a stroke along a line of text has no height worth the name.
  const small = _PAGE_TOOL_DRAG[d.tool].thin ? Math.max(w, h) : Math.min(w, h);
  if (small < _PAGE_TOOL_MIN_PX) {
    // Too small to be a box.  Most tools ignore it; Add text treats it as the
    // click that opens a one-line entry.
    const click = _PAGE_TOOL_DRAG[d.tool].click;
    if (click) click(d);
    return;
  }

  // Display px → display-frame points (y-up), which is what the routes expect.
  // The CropBox origin is the SERVER's to add: one wire convention.
  const s  = d.st.renderScale * zoomLevel;
  const ph = d.st.pageH;
  _PAGE_TOOL_DRAG[d.tool].commit(d.page_id, {
    x1: x1px / s, y1: ph - y2px / s,
    x2: x2px / s, y2: ph - y1px / s,
  });
}

// ── Editing a placed field: select, move, resize, delete ────────────────────
//
// While the Field tool is armed the form overlay stops being fillable and
// becomes editable: the widgets themselves go pointer-events:none and a
// transparent hit-area per field sits on top.  Without that you cannot grab a
// text field to move it — the click lands in the input and starts typing.
//
// Geometry goes to the server in the DISPLAY frame, like every other page-tool
// mutation.  A drag that never moved sends nothing: the editor's ffDrag has the
// same rule, because a press that moved nothing should neither spend a round
// trip nor turn a saved document unsaved.

let _ffSel  = null;   // {page_id, field_id}
let _ffDrag = null;   // {page_id, id, mode, corner, st, bRect, sx, sy, orig, moved}

const _FF_HANDLE_PX = 9;   // corner grab size
const _FF_DRAG_SLOP = 3;   // px before a press counts as a drag

// The panel describes the selected field, or with none selected the next one.
function _ffSelected() {
  return _ffSel && (_allFormFields[_ffSel.page_id] || []).find(f => f.id === _ffSel.field_id) || null;
}

function _ffSelect(page_id, field_id) {
  _ffSel = page_id ? { page_id, field_id } : null;
  _ffFillPanel();
  _ffRefreshOverlays();
}

function _ffChoicesFromPanel() {
  return _ctlVal('at-ff-options', '').split('\n').map(s => s.trim()).filter(Boolean);
}

function _ffNewFromPanel() {
  // `|| 'text'`: a select with no selection answers '', which the route refuses.
  const type = _ctlVal('at-ff-type', 'text') || 'text';
  const field = { type };
  const sel = _ffSelected();
  // The name on show is the selected field's: only a radio button may share it.
  if (!sel || type === 'radio') field.name = _ctlVal('at-ff-name', '').trim();
  if (!sel) {
    field.required = !!(document.getElementById('at-ff-required') || {}).checked;
    if (type === 'dropdown' || type === 'listbox') field.options = _ffChoicesFromPanel();
  }
  return field;
}

function _ffFillPanel() {
  const set = (id, prop, v) => { const el = document.getElementById(id); if (el) el[prop] = v; };
  const sel = _ffSelected();
  if (sel) set('at-ff-type', 'value', sel.type);
  set('at-ff-name', 'value', sel ? sel.name || '' : '');
  set('at-ff-options', 'value', sel ? (sel.options || []).join('\n') : '');
  set('at-ff-choice', 'value', sel ? sel.choice || '' : '');
  set('at-ff-required', 'checked', !!(sel && sel.required));
  _ffRefreshRows();
}

function _ffRefreshRows() {
  const type = _ctlVal('at-ff-type', 'text') || 'text';
  const show = (id, on) => { const el = document.getElementById(id); if (el) el.style.display = on ? '' : 'none'; };
  show('at-ff-options-row', type === 'dropdown' || type === 'listbox');
  show('at-ff-choice-row', type === 'radio' && !!_ffSelected());
  show('at-ff-radio-hint', type === 'radio');
  show('at-ff-delete', !!_ffSelected());
}

// Another type is for the NEXT field: changing the selected one under the user's
// hand would throw its value away.
function ffTypeChanged() {
  const sel = _ffSelected();
  if (sel && sel.type !== _ctlVal('at-ff-type', 'text')) {
    const type = _ctlVal('at-ff-type', 'text');
    _ffSelect(null);
    const el = document.getElementById('at-ff-type');
    if (el) el.value = type;
  }
  _ffRefreshRows();
}

function ffPanelChanged() {
  const sel = _ffSelected();
  if (!sel) return;
  const now = { name: _ctlVal('at-ff-name', '').trim(),
                required: !!(document.getElementById('at-ff-required') || {}).checked };
  if (sel.type === 'dropdown' || sel.type === 'listbox') now.options = _ffChoicesFromPanel();
  if (sel.type === 'radio') now.choice = _ctlVal('at-ff-choice', '').trim();
  const updates = {};
  Object.keys(now).forEach(k => {
    const was = k === 'required' ? !!sel[k] : k === 'options' ? sel[k] || [] : sel[k] || '';
    if (JSON.stringify(was) !== JSON.stringify(now[k])) updates[k] = now[k];
  });
  if (!Object.keys(updates).length) return;
  return _ffUpdate(_ffSel.page_id, _ffSel.field_id, updates);
}

function ffDeleteSelected() {
  if (!_ffSel) return;
  const { page_id, field_id } = _ffSel;
  _ffSel = null;
  return _ffDelete(page_id, field_id);
}

function _ffEditing() { return _activeAnnotTool === 'formfield'; }

function _ffRefreshOverlays() {
  _pageBlocks.forEach((st, pid) => { if (st.rendered) _populateFormOverlay(pid, st); });
}

/** Overlay furniture for one field while the Field tool is armed. */
function _ffDecorate(ov, field, r, page_id) {
  const hit = document.createElement('div');
  hit.className = 'ff-hit' + (_ffSel && _ffSel.field_id === field.id ? ' sel' : '');
  hit.style.cssText =
    `left:${r.x.toFixed(1)}px;top:${r.y.toFixed(1)}px;` +
    `width:${r.w.toFixed(1)}px;height:${r.h.toFixed(1)}px;`;
  hit.title = field.name || field.type;
  hit.addEventListener('mousedown', (e) => _ffGrab(e, page_id, field, null));
  ov.appendChild(hit);

  if (_ffSel && _ffSel.field_id === field.id) {
    // Corners: 0 = TL, 1 = TR, 2 = BL, 3 = BR, matching the editor's ffDrag.
    [[0, r.x, r.y], [1, r.x + r.w, r.y],
     [2, r.x, r.y + r.h], [3, r.x + r.w, r.y + r.h]].forEach(([c, hx, hy]) => {
      const g = document.createElement('div');
      g.className = 'ff-handle';
      g.style.cssText =
        `left:${(hx - _FF_HANDLE_PX / 2).toFixed(1)}px;` +
        `top:${(hy - _FF_HANDLE_PX / 2).toFixed(1)}px;` +
        `width:${_FF_HANDLE_PX}px;height:${_FF_HANDLE_PX}px;`;
      g.addEventListener('mousedown', (e) => _ffGrab(e, page_id, field, c));
      ov.appendChild(g);
    });
  }
}

function _ffGrab(e, page_id, field, corner) {
  if (e.button !== 0) return;
  e.preventDefault();
  e.stopPropagation();          // must not start a placement drag underneath
  const st = _pageBlocks.get(page_id);
  if (!st?.rendered) return;
  const block = document.getElementById('page-block-' + page_id);
  if (!block) return;

  const wasSelected = _ffSel && _ffSel.field_id === field.id;
  _ffSel = { page_id, field_id: field.id };
  if (!wasSelected) _ffFillPanel();
  const bRect = block.getBoundingClientRect();
  _ffDrag = {
    page_id, id: field.id,
    mode: (corner === null || corner === undefined) ? 'move' : 'resize',
    corner, st, bRect,
    sx: e.clientX - bRect.left, sy: e.clientY - bRect.top,
    orig: { x1: field.x1, y1: field.y1, x2: field.x2, y2: field.y2 },
    moved: false,
  };
  document.addEventListener('mousemove', _ffDragMove);
  document.addEventListener('mouseup',   _ffDragEnd);
  if (!wasSelected) _ffRefreshOverlays();   // draw the handles, here only
}

function _ffDragMove(e) {
  const d = _ffDrag;
  if (!d) return;
  const dxPx = (e.clientX - d.bRect.left) - d.sx;
  const dyPx = (e.clientY - d.bRect.top)  - d.sy;
  if (!d.moved &&
      Math.abs(dxPx) < _FF_DRAG_SLOP && Math.abs(dyPx) < _FF_DRAG_SLOP) return;
  d.moved = true;

  const s  = d.st.renderScale * zoomLevel;
  const dx = dxPx / s, dy = -dyPx / s;     // screen y is down, PDF y is up
  const o  = d.orig;
  let r;
  if (d.mode === 'move') {
    r = { x1: o.x1 + dx, y1: o.y1 + dy, x2: o.x2 + dx, y2: o.y2 + dy };
  } else {
    r = { ...o };
    switch (d.corner) {
      case 0: r.x1 = o.x1 + dx; r.y2 = o.y2 + dy; break;
      case 1: r.x2 = o.x2 + dx; r.y2 = o.y2 + dy; break;
      case 2: r.x1 = o.x1 + dx; r.y1 = o.y1 + dy; break;
      case 3: r.x2 = o.x2 + dx; r.y1 = o.y1 + dy; break;
    }
  }
  // Live feedback only — the server is told once, on release.
  const f = (_allFormFields[d.page_id] || []).find(x => x.id === d.id);
  if (f) {
    f.x1 = Math.min(r.x1, r.x2); f.x2 = Math.max(r.x1, r.x2);
    f.y1 = Math.min(r.y1, r.y2); f.y2 = Math.max(r.y1, r.y2);
    _populateFormOverlay(d.page_id, d.st);
  }
}

function _ffDragEnd() {
  document.removeEventListener('mousemove', _ffDragMove);
  document.removeEventListener('mouseup',   _ffDragEnd);
  const d = _ffDrag; _ffDrag = null;
  if (!d || !d.moved) return;          // a click is a selection, not an edit
  const f = (_allFormFields[d.page_id] || []).find(x => x.id === d.id);
  if (!f) return;
  _ffUpdate(d.page_id, d.id, { x1: f.x1, y1: f.y1, x2: f.x2, y2: f.y2 });
}

function _ffUpdate(page_id, field_id, updates) {
  return _queueAnnotOp(() => _vFetch('/api/viewer/update_form_field', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id: SESSION_ID, page_id, field_id, updates}),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    const list = _allFormFields[page_id] || [];
    const i = list.findIndex(x => x.id === field_id);
    if (i >= 0 && data.field) list[i] = data.field;
    if (_ffSel && _ffSel.field_id === field_id) _ffFillPanel();
    const st = _pageBlocks.get(page_id);
    if (st?.rendered) _populateFormOverlay(page_id, st);
  })
  .catch(err => {
    showToast(err.message || String(err), 'error');
    // The drag already moved the field on screen (live feedback); the server
    // did not.  Put the overlay back to the truth rather than leave it lying.
    loadFormFields();
  }));
}

/** Del / Backspace removes the selected field while the Field tool is armed. */
function _ffKey(e) {
  if (!_ffEditing() || !_ffSel) return;
  if (e.key !== 'Delete' && e.key !== 'Backspace') return;
  const t = e.target;
  if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' ||
            t.tagName === 'SELECT' || t.isContentEditable)) return;
  e.preventDefault();
  ffDeleteSelected();
}

function _ffPlace(page_id, field) {
  return _queueAnnotOp(() => _vFetch('/api/viewer/add_form_field', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id: SESSION_ID, page_id, field}),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    // Trust the echoed field rather than what was drawn: the server is the one
    // that decided the name and id, and it round-trips the geometry.
    vRefreshHistory(data);
    (_allFormFields[page_id] = _allFormFields[page_id] || []).push(data.field);
    _ffSelect(page_id, data.field.id);     // its name and choices come next
    const list = data.field.type === 'dropdown' || data.field.type === 'listbox';
    if (list && !(data.field.options || []).length) {
      const box = document.getElementById('at-ff-options');
      if (box) box.focus();
      showToast(window.t('toast.field_needs_choices'), 'info');
    } else showToast(window.t('toast.field_added'), 'success');
  })
  .catch(err => showToast(err.message || String(err), 'error')));
}
