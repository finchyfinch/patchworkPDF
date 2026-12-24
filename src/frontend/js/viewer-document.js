/* Tools for several pages at once: find and redact, copy and extract pages,
 * searchable scans, flatten, links, and the comments list as a table. */

function _postJson(url, body) {
  return apiFetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
                         body: JSON.stringify(body) })
    .then(r => r.json()).then(d => { if (d.error) throw apiErr(d); return d; });
}

// ── Find a word and redact it everywhere ─────────────────────────────────────
async function redactFindAll() {
  if (_blockedByRestriction()) return;
  const query = (_ctlVal('at-rx-find', '') || '').trim();
  const sid = SESSION_ID;
  if (!sid) return;
  if (query.length < 2) { showToast(window.t('err.redact_query_short'), 'error'); return; }
  try {
    showLoading(window.t('toast.rx_looking'));
    const found = await _postJson('/api/viewer/redact_matches', { session_id: sid, query, count_only: true })
      .finally(() => hideLoading());
    if (!found.count) { showToast(window.t('toast.rx_none', { text: query }), 'info'); return; }
    const ok = await showConfirm(
      window.t('confirm.redact_all_msg', { count: found.count, pages: found.page_count, text: query }),
      window.t('confirm.redact_all_title'), window.t('confirm.redact_all_ok'));
    if (!ok || SESSION_ID !== sid) return;
    showLoading(window.t('toast.rx_removing'));
    await _queueAnnotOp(() => _postJson('/api/viewer/redact_matches', { session_id: sid, query }))
      .then(_rxDone).finally(() => hideLoading());
  } catch (err) { showToast(err.message || String(err), 'error'); }
}

// ── Commands on the whole document, each one undo step ───────────────────────
async function _wholeDocument(url, noneKey, doneKey) {
  const sid = SESSION_ID, jobId = newProgressId();
  commitDraft();
  await _flushFF();
  showLoading(window.t('toast.working'));
  const stop = startProgressPoll(jobId);
  try {
    const data = await _queueAnnotOp(() => _postJson(url, { session_id: sid, progress_id: jobId }));
    if (SESSION_ID !== sid) return;
    const count = data.pages.length;
    if (!count) { showToast(window.t(noneKey), 'info'); return; }
    _showRewritten(data);
    showToast(window.t(doneKey, { count }), 'success');
  } catch (err) {
    showToast(window.t('toast.failed') + (err.message || err), 'error');
  } finally { stop(); hideLoading(); }
}
async function makeSearchable() {
  if (_blockedByRestriction() || !SESSION_ID) return;
  return _wholeDocument('/api/viewer/make_searchable', 'toast.searchable_none', 'toast.searchable_done');
}
async function flattenDocument() {
  if (_blockedByRestriction() || !SESSION_ID) return;
  if (!await showConfirm(window.t('confirm.flatten_msg'), window.t('confirm.flatten_title'),
                         window.t('confirm.flatten_ok'), 'btn-accent')) return;
  return _wholeDocument('/api/viewer/flatten', 'toast.flatten_none', 'toast.flatten_done');
}

// ── Copy a page; copy pages into a new document ──────────────────────────────
// Both are offered in the Viewer's page list and in Layout.
async function _duplicate(sid, page_id) {
  await _flushFF();
  return (await _postJson('/api/duplicate_page', { session_id: sid, page_id })).page;
}
async function pgCtxDuplicate() {
  _hidePageCtx();
  if (_blockedByRestriction() || !_ctxPageId || !SESSION_ID) return;
  commitDraft();
  showLoading(window.t('toast.working'));
  try {
    const page = await _queueAnnotOp(() => _duplicate(SESSION_ID, _ctxPageId));
    await _pgCtxReload(page.id);
    showToast(window.t('toast.page_duplicated'), 'success');
  } catch (err) { showToast(window.t('toast.failed') + (err.message || err), 'error'); }
  finally { hideLoading(); }
}
function duplicateCurrentPage() { _ctxPageId = currentPageId; return pgCtxDuplicate(); }

async function contextDuplicate() {
  document.getElementById('context-menu').style.display = 'none';
  const id = contextPageId;
  if (!id || !sessionId) return;
  showLoading(window.t('toast.working'));
  try {
    const page = await _duplicate(sessionId, id);
    _layoutDirty();
    pages.splice(pages.findIndex(p => p.id === id) + 1, 0, page);
    renderGrid();
    showToast(window.t('toast.page_duplicated'), 'success');
  } catch (err) { showToast(window.t('toast.failed') + (err.message || err), 'error'); }
  finally { hideLoading(); }
}

let _exFrom = null;                    // {sid, pages} the dialog is about
function _rangeText(indices) {         // [0,1,2,4] → '1-3, 5'
  const out = [];
  indices.forEach(i => {
    const last = out[out.length - 1];
    if (last && last[1] === i) last[1] = i + 1; else out.push([i + 1, i + 1]);
  });
  return out.map(([a, b]) => a === b ? String(a) : a + '-' + b).join(', ');
}
function _exOpen(sid, list, indices) {
  _exFrom = { sid, pages: list };
  const inp = document.getElementById('extract-range');
  inp.value = _rangeText(indices);
  document.getElementById('extract-modal').style.display = 'flex';
  setTimeout(() => { inp.focus(); inp.select(); }, 0);
}
function closeExtractModal() { document.getElementById('extract-modal').style.display = 'none'; }
function pgCtxExtract() {
  _hidePageCtx();
  if (_blockedByRestriction() || !SESSION_ID) return;
  _exOpen(SESSION_ID, allPages, [Math.max(0, allPages.findIndex(p => p.id === _ctxPageId))]);
}
function extractPages() { _ctxPageId = currentPageId; pgCtxExtract(); }
function contextExtract() {
  document.getElementById('context-menu').style.display = 'none';
  if (!sessionId) return;
  // The ticked pages, when the one clicked is among them.
  const ticked = selectedIds.has(contextPageId);
  const at = pages.map((p, i) => (ticked ? selectedIds.has(p.id) : p.id === contextPageId) ? i : -1);
  _exOpen(sessionId, pages, at.filter(i => i >= 0));
}
async function doExtract() {
  const { sid, pages: list } = _exFrom || {};
  if (!sid) return;
  const text = document.getElementById('extract-range').value;
  const { indices, error } = _parseRange(text, list.length);
  if (error || !indices.size) {
    showToast(window.t('toast.extract_bad_range', { max: list.length }), 'error');
    return;
  }
  closeExtractModal();
  if (sid === SESSION_ID) commitDraft();
  await _flushFF();
  showLoading(window.t('toast.working'));
  try {
    const first = list[Math.min(...indices)];
    const stem = String(first.filename || 'Document').replace(/\.[^.]+$/, '');
    const ids = list.filter((_, i) => indices.has(i)).map(p => p.id);
    const data = await _queueAnnotOp(() => _postJson('/api/extract_pages', {
      session_id: sid, page_ids: ids,
      name: window.t('ui.extract_name', { name: stem, pages: _rangeText([...indices].sort((a, b) => a - b)) }) + '.pdf',
    }));
    openNewTab(data.session_id, ids[0]);
    pwSetDocDirty(true);                       // it has never been saved
    showToast(window.t('toast.extract_done', { count: data.count }), 'success');
  } catch (err) { showToast(window.t('toast.failed') + (err.message || err), 'error'); }
  finally { hideLoading(); }
}

// ── The Link tool: drag a box, say where it goes; click a link to change it ──
let _placedLinks = {};                 // page_id → every link, from /api/viewer/links
let _lkSel = null;                     // {page_id, rect} new, or {page_id, link} on the page

function _lkSelect(sel) {
  if (!sel && !_lkSel) return _lkFill();
  _lkSel = sel;
  _lkFill();
  _refreshLinkOverlays();
}
function _lkFill() {
  const link = _lkSel && _lkSel.link;
  const show = (id, on) => { const el = document.getElementById(id); if (el) el.style.display = on ? '' : 'none'; };
  show('at-lk-form', !!_lkSel);
  show('at-lk-delete', !!link);
  const go = document.getElementById('at-lk-apply');
  if (go) go.textContent = window.t(link ? 'at_link_props.change' : 'at_link_props.add');
  if (_lkSel) {
    const set = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
    if (link) {
      set('at-lk-kind', link.dest ? 'page' : 'url');
      set('at-lk-url', link.url || '');
      const n = allPages.findIndex(p => p.id === link.dest) + 1;
      set('at-lk-page', n || '');
    } else set('at-lk-url', '');
  }
  linkKindChanged();
}
function linkKindChanged() {
  const page = _ctlVal('at-lk-kind', 'url') === 'page';
  const show = (id, on) => { const el = document.getElementById(id); if (el) el.style.display = on ? '' : 'none'; };
  show('at-lk-url', !page);
  show('at-lk-page', page);
}
function _lkSend(more) {
  const s = _lkSel, sid = SESSION_ID;
  if (!s) return Promise.resolve();
  const body = Object.assign({ session_id: sid, page_id: s.page_id }, more, s.link
    ? { annot_idx: s.link.annot_idx, expect: s.link.url || s.link.dest }
    : { rect: { x: s.rect.x1, y: s.rect.y1, x2: s.rect.x2, y2: s.rect.y2 } });
  return _queueAnnotOp(() => _postJson('/api/viewer/set_link', body)).then(data => {
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    if (SESSION_ID !== sid) return;
    _lkSelect(null);
    loadAllLinks();
    loadEditableAnnots(s.page_id);              // positions in /Annots have moved
    showToast(window.t(more.remove ? 'toast.link_removed' : 'toast.link_set'), 'success');
  }).catch(err => showToast(err.message || String(err), 'error'));
}
function linkApply() {
  if (_ctlVal('at-lk-kind', 'url') !== 'page') return _lkSend({ url: _ctlVal('at-lk-url', '') });
  const target = allPages[parseInt(_ctlVal('at-lk-page', ''), 10) - 1];
  if (!target) {
    showToast(window.t('toast.link_page_range', { max: allPages.length }), 'error');
    return Promise.resolve();
  }
  return _lkSend({ dest: target.id });
}
function linkRemove() { return _lkSend({ remove: true }); }

// The Link tool's own hit areas: every link as a box to click, and the new one.
function _lkDrawEditable(ov, page_id, st) {
  const scale = st.renderScale * zoomLevel;
  const box = (r, cls) => {
    const el = document.createElement('div');
    el.className = cls;
    el.style.left   = (r.x * scale).toFixed(1) + 'px';
    el.style.top    = ((st.pageH - (r.y + r.h)) * scale).toFixed(1) + 'px';
    el.style.width  = (r.w * scale).toFixed(1) + 'px';
    el.style.height = (r.h * scale).toFixed(1) + 'px';
    ov.appendChild(el);
    return el;
  };
  (_placedLinks[page_id] || []).forEach(link => {
    const mine = _lkSel && _lkSel.link && _lkSel.page_id === page_id
      && _lkSel.link.annot_idx === link.annot_idx;
    const el = box(link, 'lk-hit' + (mine ? ' sel' : ''));
    el.title = _lkWhere(link);
    el.addEventListener('mousedown', e => {
      e.preventDefault(); e.stopPropagation();
      _lkSelect({ page_id, link });
    });
  });
  if (_lkSel && _lkSel.rect && _lkSel.page_id === page_id) {
    const r = _lkSel.rect;
    box({ x: r.x1, y: r.y1, w: r.x2 - r.x1, h: r.y2 - r.y1 }, 'lk-new');
  }
}
function _lkWhere(link) {
  if (link.url) return link.url;
  const n = allPages.findIndex(p => p.id === link.dest) + 1;
  return n ? window.t('ui.go_to_page', { n }) : '';
}

// ── The comments list as a table (spreadsheet) ───────────────────────────────
function _commentRows() {
  const t = window.t;
  const rows = [[t('comments.col_page'), t('comments.col_type'), t('comments.col_author'), t('comments.col_date'),
                 t('comments.col_status'), t('comments.col_text')]];
  allPages.forEach((p, i) => (allAnnotations[p.id] || []).forEach(ann => {
    if (!_commentPasses(ann)) return;             // what the filters show
    const state = _commentState(ann);
    rows.push([String(i + 1), _commentTypeLabel(ann), ann.author || '', _fmtWhen(ann.modified || ann.created),
               state === 'none' ? '' : t(_STATUS_KEYS[state]), ann.text || '']);
    (ann.replies || []).forEach(r => rows.push(
      [String(i + 1), t('comments.type_reply'), r.author || '', _fmtWhen(r.modified || r.created), '', r.text || '']));
  }));
  return rows;
}
function exportComments() { return _openTableInExcel(_commentRows()); }
