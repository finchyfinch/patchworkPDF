/* Opening, recent files, drag and drop, and saving. */

// ── Return / Layout / Edit ───────────────────────────────────────────────────
// Layout is a page-management view (reorder/rotate/delete/merge) and, like the
// editor, requires an open document.  Dropping a doc into an empty Layout panel
// would strand it: layout sets its own session but switchToViewerFromLayout()
// never adopts it, so the viewer returns to its empty state.  Opening a first
// doc is handled by the viewer's own empty-state drop zone instead.
function goLayout() {
  if (_blockedByRestriction()) return;
  if (SESSION_ID) switchToLayout();
  else showToast(window.t('toast.open_a_document_first_to_use'));
}
// ── Viewer empty state ────────────────────────────────────────────────────────
function _updateViewerEmptyState() {
  const es = document.getElementById('viewer-empty-state');
  if (!es) return;
  if (allPages.length === 0) {
    es.classList.add('show');
    _loadRecentFiles();
  } else {
    es.classList.remove('show');
  }
}

// ── Recent files ─────────────────────────────────────────────────────────────
// Shared fetch — used by both the empty-state cards and the File-menu list so
// the two stay in sync from a single source of truth.
async function _fetchRecentFiles() {
  try {
    const res = await apiFetch('/api/recent_files', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
    });
    return (await res.json()).files || [];
  } catch (_) {
    return [];
  }
}

// Empty-state cards (shown on the canvas when no document is loaded).
async function _loadRecentFiles() {
  const wrap = document.getElementById('recent-files');
  const list = document.getElementById('recent-files-list');
  if (!wrap || !list) return;
  const files = await _fetchRecentFiles();
  list.innerHTML = '';
  files.forEach(f => {
      const card = document.createElement('button');
      card.className = 'recent-card';
      card.title     = f.path;
      const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      icon.setAttribute('viewBox', '0 0 24 24');
      icon.innerHTML = '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" ' +
        'fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>' +
        '<polyline points="14 2 14 8 20 8" fill="none" stroke="currentColor" ' +
        'stroke-width="1.6" stroke-linecap="round"/>';
      const name = document.createElement('span');
      name.className   = 'rc-name';
      name.textContent = f.name || f.path;
      const dir = document.createElement('span');
      dir.className   = 'rc-path';
      dir.textContent = (f.path || '').replace(/[\\/][^\\/]+$/, '');
      card.appendChild(icon); card.appendChild(name); card.appendChild(dir);
      card.onclick = () => _openRecent(f.path);
      list.appendChild(card);
  });
  wrap.style.display = files.length ? '' : 'none';
}

async function _openRecent(path) {
  showLoading(window.t('ui.opening'));
  const jobId = newProgressId();
  const stopPoll = startProgressPoll(jobId);
  try {
    const res = await apiFetch('/api/open_paths', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ paths: [path], progress_id: jobId })
    });
    await _viewerHandleOpenResponse(await res.json());
  } catch (e) {
    showToast(window.t('toast.open_failed_2') + e.message, 'error');
    hideLoading();
  } finally {
    stopPoll();
  }
}

// ── File menu (toolbar dropdown) ─────────────────────────────────────────────
// Surfaces New / Open / Save / Close / Print plus the recent-files list so they
// are reachable while a document is loaded (the empty-state cards only show when
// the canvas is empty). Each item dispatches to a function that already exists.
// Which of the three panels is currently visible (only one ever is):
// 'panel-viewer' | 'panel-layout', or null if none.
function _activePanelId() {
  for (const id of ['panel-viewer', 'panel-layout']) {
    if (_panelShown(document.getElementById(id))) return id;
  }
  return null;
}

/** Is an app panel on screen?  Panels are hidden by CSS until _setActivePanel
 *  writes an inline display, so an EMPTY inline value means hidden, not shown. */
function _panelShown(el) {
  return !!(el && el.style.display && el.style.display !== 'none');
}


// There is one #file-menu dropdown but a File button in each of the three
// toolbars; remember which one opened it so the menu lands under that button and
// a click on it counts as "inside".
let _fileMenuBtnId = 'file-menu-btn';
function _fileMenuBtn() { return document.getElementById(_fileMenuBtnId); }

function toggleFileMenu(ev, btnId) {
  if (ev) ev.stopPropagation();
  const menu = document.getElementById('file-menu');
  if (!menu) return;
  const wasOpen = menu.classList.contains('show');
  const sameBtn = !btnId || btnId === _fileMenuBtnId;
  closeFileMenu();
  if (btnId) _fileMenuBtnId = btnId;
  if (!(wasOpen && sameBtn)) openFileMenu();
}

async function openFileMenu() {
  const btn  = _fileMenuBtn();
  const menu = document.getElementById('file-menu');
  if (!btn || !menu) return;

  // Reflect document/tab state on the items that need it.  Layout can hold a
  // document the viewer has not loaded, so "is there a document" has to ask the
  // active panel, not just allPages.
  const hasDoc   = allPages.length > 0 ||
                   (typeof pages !== 'undefined' && Array.isArray(pages) && pages.length > 0);
  const multiTab = _tabs.length > 1;
  menu.querySelectorAll('[data-needs-doc]').forEach(el =>
    el.classList.toggle('disabled', !hasDoc));
  menu.querySelectorAll('[data-needs-tabs]').forEach(el =>
    el.classList.toggle('disabled', !multiTab));

  _populateFileMenuRecent();

  // Show first (so we can measure), then position under the button. Fixed
  // positioning keeps it clear of the toolbar's horizontal overflow.
  menu.style.visibility = 'hidden';
  menu.style.left = '0px';
  menu.style.top  = '0px';
  menu.classList.add('show');
  btn.setAttribute('aria-expanded', 'true');
  const r  = btn.getBoundingClientRect();
  const mw = menu.offsetWidth;
  let left = r.left;
  if (left + mw > window.innerWidth - 8) left = window.innerWidth - mw - 8;
  menu.style.left = Math.max(8, left) + 'px';
  menu.style.top  = (r.bottom + 4) + 'px';
  menu.style.visibility = '';

  document.addEventListener('mousedown', _fileMenuOutside, true);
  document.addEventListener('keydown', _fileMenuKey, true);

  // Land keyboard focus on the first item so arrow keys drive the menu.
  _fileMenuFocus(0);
}

function closeFileMenu() {
  const menu = document.getElementById('file-menu');
  if (menu) menu.classList.remove('show');
  ['file-menu-btn', 'file-menu-btn-layout', 'file-menu-btn-editor'].forEach(id => {
    const b = document.getElementById(id);
    if (b) b.setAttribute('aria-expanded', 'false');
  });
  document.removeEventListener('mousedown', _fileMenuOutside, true);
  document.removeEventListener('keydown', _fileMenuKey, true);
}

function _fileMenuOutside(e) {
  const menu = document.getElementById('file-menu');
  const btn  = _fileMenuBtn();
  if (menu && menu.contains(e.target)) return;
  if (btn  && btn.contains(e.target))  return;
  closeFileMenu();
}

// The enabled, visible menu items (static actions + recent files) in DOM order.
function _fileMenuItems() {
  const menu = document.getElementById('file-menu');
  if (!menu) return [];
  return Array.from(menu.querySelectorAll('[role="menuitem"]'))
    .filter(el => !el.classList.contains('disabled') && el.offsetParent !== null);
}

// Roving focus: exactly one item is tabbable (tabindex 0) and focused at a time.
function _fileMenuFocus(idx) {
  const items = _fileMenuItems();
  if (!items.length) return;
  const i = ((idx % items.length) + items.length) % items.length;
  items.forEach((el, j) => el.setAttribute('tabindex', j === i ? '0' : '-1'));
  items[i].focus();
}

// Menu keyboard model: ↑/↓ move (wrapping), Home/End jump, Enter/Space activate,
// Esc closes and returns focus to the button, Tab closes and lets focus move on.
function _fileMenuKey(e) {
  if (e.key === 'Escape') {
    e.preventDefault(); e.stopPropagation();
    closeFileMenu();
    const btn = _fileMenuBtn();
    if (btn) btn.focus();
    return;
  }
  if (e.key === 'Tab') { closeFileMenu(); return; }   // don't preventDefault: focus proceeds

  const items = _fileMenuItems();
  if (!items.length) return;
  const cur = items.indexOf(document.activeElement);
  // stopPropagation as well as preventDefault: this is a capture-phase listener,
  // so stopping here keeps the bubble-phase page-nav handler (Arrow = prev/next
  // page) from also firing while the menu owns the keyboard.
  const handled = () => { e.preventDefault(); e.stopPropagation(); };
  if (e.key === 'ArrowDown')      { handled(); _fileMenuFocus(cur + 1); }
  else if (e.key === 'ArrowUp')   { handled(); _fileMenuFocus(cur < 0 ? -1 : cur - 1); }
  else if (e.key === 'Home')      { handled(); _fileMenuFocus(0); }
  else if (e.key === 'End')       { handled(); _fileMenuFocus(items.length - 1); }
  else if (e.key === 'Enter' || e.key === ' ') {
    handled();
    if (cur >= 0) items[cur].click();
  }
}

async function _populateFileMenuRecent() {
  const box = document.getElementById('file-menu-recent');
  if (!box) return;
  const files = await _fetchRecentFiles();
  box.innerHTML = '';
  if (!files.length) {
    const empty = document.createElement('div');
    empty.className = 'fm-empty';
    empty.textContent = window.t('recent.none');
    box.appendChild(empty);
    return;
  }
  files.forEach(f => {
    const item = document.createElement('div');
    item.className = 'fm-recent';
    item.setAttribute('role', 'menuitem');
    item.setAttribute('tabindex', '-1');
    item.title = f.path || '';
    const name = document.createElement('div');
    name.className   = 'fm-rname';
    name.textContent = f.name || f.path;
    const path = document.createElement('div');
    path.className   = 'fm-rpath';
    path.textContent = (f.path || '').replace(/[\\/][^\\/]+$/, '');
    item.appendChild(name);
    item.appendChild(path);
    item.onclick = () => { closeFileMenu(); _openRecent(f.path); };
    box.appendChild(item);
  });
}

function fileMenuAction(kind) {
  closeFileMenu();
  // Open / Save mean different things per panel; _cmdOpen and _cmdSave already
  // encode that (they back the Ctrl+O / Ctrl+S shortcuts), so reuse them rather
  // than hard-wiring the viewer's version into a menu three panels now share.
  switch (kind) {
    case 'new':   newDocument();            break;
    case 'open':  _cmdOpen();               break;
    case 'save':  _cmdSave();               break;
    case 'save-as': _cmdSave(true);         break;
    case 'print': printDocument();          break;
    case 'watermark-all': wmViewerApplyAll(); break;
    case 'searchable': makeSearchable();    break;
    case 'flatten': flattenDocument();      break;
    case 'extract': _curPanel() === 'panel-layout'
      ? _exOpen(sessionId, pages, pages.map((p, i) => selectedIds.has(p.id) ? i : -1).filter(i => i >= 0))
      : extractPages(); break;
    case 'close': if (_tabs.length > 1) _closeTab(_activeTabIdx); break;
  }
}

// Open files into a new tab. Native app → OS file dialog by real path; plain
// browser → the hidden <input type=file> fallback.
async function viewerOpenViaDialog() {
  const paths = await nativePickOpenFiles(null);   // null → don't bind to a session
  if (paths === undefined) {                        // not the native app
    const inp = document.getElementById('viewer-file-input');
    if (inp) inp.click();
    return;
  }
  if (!paths || !paths.length) return;              // dialog cancelled
  showLoading(window.t('ui.opening'));
  const jobId = newProgressId();
  const stopPoll = startProgressPoll(jobId);
  try {
    const res = await apiFetch('/api/open_paths', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ paths, progress_id: jobId })
    });
    await _viewerHandleOpenResponse(await res.json());
  } catch (e) {
    showToast(window.t('toast.open_failed_2') + e.message, 'error');
    hideLoading();
  } finally {
    stopPoll();
  }
}

function _viewerFileInputChange(e) {
  const files = Array.from(e.target.files || []);
  e.target.value = '';                              // allow re-picking the same file
  if (files.length) viewerOpenFiles(files);
}

// ── Viewer drag & drop (open files directly) ─────────────────────────────────
function viewerDragOver(e) {
  if (e.dataTransfer.types.includes('Files')) {
    e.preventDefault();
    document.getElementById('canvas-area').classList.add('drag-over');
  }
}
function viewerDragLeave(e) {
  if (!e.currentTarget.contains(e.relatedTarget))
    document.getElementById('canvas-area').classList.remove('drag-over');
}
async function viewerDrop(e) {
  e.preventDefault();
  document.getElementById('canvas-area').classList.remove('drag-over');
  const files = Array.from(e.dataTransfer.files);
  if (!files.length) return;
  // A viewer drop opens each file as its own tab (window.onViewerFilesDropped),
  // unlike the layout panel which appends them to one document.
  await dispatchFileDrop(files, window.onViewerFilesDropped,
                         () => viewerOpenFiles(files));
}

// Native drop entry point: open each dropped file (by real OS path) as a new tab.
window.onViewerFilesDropped = async function (paths) {
  if (!paths || !paths.length) return;
  // Real paths arrived — but only open them if the byte-upload fallback has not
  // already handled this same drop (see claimNativeDrop in shared.js).
  if (typeof claimNativeDrop === 'function' && !claimNativeDrop()) return;
  showLoading(window.t('toast.opening_files', {count: paths.length}));
  try {
    // Open EACH file as its OWN tab: one request (→ one fresh session) per file.
    // Sending them all in a single open_paths call merges them into one document
    // (one tab) — merging is the layout panel's job, not a viewer drop's.
    for (const p of paths) {
      const jobId = newProgressId();
      const stopPoll = startProgressPoll(jobId);
      try {
        const res = await apiFetch('/api/open_paths', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ paths: [p], progress_id: jobId })
        });
        await _viewerHandleOpenResponse(await res.json());
      } finally {
        stopPoll();
      }
    }
  } catch (err) {
    showToast(window.t('toast.open_failed_2') + err.message, 'error');
  } finally {
    hideLoading();
  }
};

async function viewerOpenFiles(files) {
  const hasDocs = files.some(f => !f.name.toLowerCase().endsWith('.pdf'));
  showLoading(files.length > 1
    ? window.t('toast.opening_files', {count: files.length})
    : window.t(hasDocs ? 'ui.converting' : 'ui.uploading'));
  // Never pass the existing SESSION_ID, and upload ONE file per request — each
  // file gets its own fresh session so it opens in its own tab rather than being
  // merged into a single document. (Appending is the layout panel's job.)
  try {
    for (const f of files) {
      const jobId = newProgressId();
      const stopPoll = startProgressPoll(jobId);
      const formData = new FormData();
      formData.append('files', f);
      formData.append('progress_id', jobId);
      try {
        const res = await apiFetch('/api/upload', { method: 'POST', body: formData });
        await _viewerHandleOpenResponse(await res.json());
      } finally {
        stopPoll();
      }
    }
  } catch(err) {
    showToast(window.t('toast.upload_failed_2') + err.message, 'error');
  } finally {
    hideLoading();
  }
}

// Shared post-open handling for both byte-upload and path-based opens.
async function _viewerHandleOpenResponse(data) {
  if (data.errors && data.errors.length > 0)
    setTimeout(() => showToast(window.t('toast.could_not_open') + errText(data.errors[0]), 'error'), 600);

  // Handle encrypted files that need a password
  if (data.password_required && data.password_required.length > 0) {
    hideLoading();   // dismiss the "Uploading…" overlay so the dialog is reachable
    const first = data.password_required[0];
    _showOpenPasswordDialog(first.filename, first.ref, false);
  }

  const newSession = data.session_id;
  const firstPage  = data.pages && data.pages.length ? data.pages[0].id : '';
  if (data.pages && data.pages.length > 0) {
    if (SESSION_ID) {
      openNewTab(newSession, firstPage);
    } else {
      SESSION_ID = newSession;
      if (typeof sessionId !== 'undefined') sessionId = SESSION_ID;
      if (_tabs[_activeTabIdx]) _tabs[_activeTabIdx].session_id = SESSION_ID;
      _updateLockButton(!!data.is_protected);
      await loadPageList();
      await Promise.all([loadAllAnnotations(), loadFormFields(), loadAllLinks()]);
    }
  } else if (!data.password_required || !data.password_required.length) {
    // No pages and no password prompt — nothing loaded
    hideLoading();
  }
}

// ── New blank document (opens in a new tab) ──────────────────────────────────
async function newDocument() {
  try {
    const res  = await apiFetch('/api/new_document', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({})
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    if (SESSION_ID) {
      openNewTab(data.session_id, data.page_id);
    } else {
      SESSION_ID = data.session_id;
      if (typeof sessionId !== 'undefined') sessionId = SESSION_ID;
      if (_tabs[_activeTabIdx]) _tabs[_activeTabIdx].session_id = SESSION_ID;
      await loadPageList();
    }
    showToast(window.t('toast.new_document_created'), 'success');
  } catch (err) {
    showToast(window.t('toast.could_not_create_document') + err.message, 'error');
  }
}

// ── Save PDF ─────────────────────────────────────────────────────────────────
// After a confirmed save the working state is on disk, so clear the doc-dirty
// flag and drop the crash-recovery snapshot for this session.  shared.js owns
// the pair (pwMarkSaved) because the editor and layout Saves have to record
// exactly the same thing.
function _viewerClearRecoveryAfterSave() {
  if (typeof pwMarkSaved === 'function') pwMarkSaved(SESSION_ID);
}

// Save writes to the file this document was last saved to; the first time, or
// for Save As, it asks (native app).  See knownSavePath in shared.js.
async function viewerSaveToFile(saveAs) {
  if (!SESSION_ID || !allPages.length) { showToast(window.t('toast.open_a_document_first')); return; }
  const baseName = (allPages[0]?.filename || 'document').replace(/\.pdf$/i, '');
  const suggestedName = baseName + '_edited.pdf';

  // Native app: OS save dialog defaulting to the document's source folder.
  const np = (saveAs !== true && await knownSavePath(SESSION_ID))
    || await nativePickSavePath(SESSION_ID, suggestedName);
  if (np !== undefined) {                 // native app
    if (!np) return;                      // dialog cancelled
    showLoading(window.t('ui.saving_pdf'));
    try {
      await _flushFF();           // a value typed a moment ago must be saved too
      await saveSessionToPath(SESSION_ID, np);   // throws with the reason
      _viewerClearRecoveryAfterSave();
      showToast(window.t('toast.saved') + np, 'success');
    } catch (e) {
      showToast(window.t('toast.save_failed') + e.message, 'error');
    } finally {
      hideLoading();
    }
    return;
  }

  showLoading(window.t('ui.saving_pdf'));
  try {
    await _flushFF();
    const resp = await apiFetch('/api/save_blob', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID }),
    });
    if (!resp.ok) throw await resErr(resp);
    const blob = await resp.blob();
    if (window.showSaveFilePicker) {
      try {
        const fh = await window.showSaveFilePicker({
          suggestedName,
          types: [{ description: 'PDF Document', accept: { 'application/pdf': ['.pdf'] } }],
        });
        const ws = await fh.createWritable();
        await ws.write(blob);
        await ws.close();
        _viewerClearRecoveryAfterSave();
        showToast(window.t('toast.pdf_saved'));
        return;
      } catch (err) {
        if (err.name === 'AbortError') return;
        // fall through to download fallback
      }
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = suggestedName;
    document.body.appendChild(a); a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    _viewerClearRecoveryAfterSave();
    showToast(window.t('toast.pdf_downloaded'));
  } catch (e) {
    showToast(window.t('toast.save_failed') + e.message);
  } finally {
    hideLoading();
  }
}
