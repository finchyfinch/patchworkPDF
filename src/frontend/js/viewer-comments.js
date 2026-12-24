/* Search, highlights, the Comments list and bookmarks. */

// ── Search ───────────────────────────────────────────────────────────────────
let _searchTimer = null;
// Reading the pages is nearly all of a first search, so it starts as soon as the
// user clicks into the box. Nothing waits for it, and a failure costs nothing.
function prepareSearch() {
  if (!SESSION_ID) return;
  apiFetch('/api/viewer/prepare_search', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({session_id: SESSION_ID})
  }).catch(() => {});
}
function onSearchInput() {
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(runSearch, 350);
}
function onSearchKey(e) {
  if (e.key === 'Enter') {
    e.preventDefault();
    // Words not searched for yet: search now, rather than step through the
    // results of the words before them.
    if (e.target.value.trim() !== searchQuery) {
      clearTimeout(_searchTimer);
      runSearch();
    } else if (e.shiftKey) searchPrev(); else searchNext();
  } else if (e.key === 'Escape') {
    clearSearch();
  }
}

async function runSearch() {
  const q = document.getElementById('search-input').value.trim();
  if (q === searchQuery) return;
  searchQuery = q;
  document.getElementById('clear-search-btn').style.display = q ? '' : 'none';
  markThumbsWithMatches();

  if (!q) {
    searchMatches  = [];
    searchFlatList = [];
    searchCursor   = -1;
    _setSearchInfo('', false);
    clearAllHighlights();
    markThumbsWithMatches();
    return;
  }

  _setSearchInfo(window.t('ui.searching'), true);
  const sid = SESSION_ID;

  try {
    const res  = await apiFetch('/api/viewer/search', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({session_id: sid, query: q})
    });
    const data = await res.json();
    // A slower, older search must not replace the results of the newest one,
    // nor arrive in a document the user has since switched to.
    if (q !== searchQuery || sid !== SESSION_ID || data.superseded) return;
    if (!res.ok) throw apiErr(data);
    searchMatches  = data.matches || [];
    searchFlatList = [];
    searchMatches.forEach((m, mi) => {
      m.rects.forEach((rect, ri) => {
        searchFlatList.push({match_i: mi, rect_i: ri, page_idx: m.page_idx,
                             page_id: m.page_id, rect});
      });
    });
    searchCursor = -1;
    markThumbsWithMatches();
    // Draw highlights on all already-rendered pages
    _pageBlocks.forEach((st, pid) => { if (st.rendered) drawPageHighlights(pid); });

    if (!searchFlatList.length) {
      _setSearchInfo(window.t('ui.no_matches'), false);
      return;
    }
    searchCursor = 0;
    updateSearchInfo();
    await jumpToMatch(searchCursor);
  } catch(e) {
    if (q !== searchQuery || sid !== SESSION_ID) return;
    _setSearchInfo('', false);
    showToast(window.t('toast.search_failed') + e.message, 'error');
  }
}

async function searchNext() {
  if (!searchFlatList.length) return;
  searchCursor = (searchCursor + 1) % searchFlatList.length;
  await jumpToMatch(searchCursor);
}
async function searchPrev() {
  if (!searchFlatList.length) return;
  searchCursor = (searchCursor - 1 + searchFlatList.length) % searchFlatList.length;
  await jumpToMatch(searchCursor);
}

async function jumpToMatch(cursor) {
  const item = searchFlatList[cursor];
  if (!item) return;
  updateSearchInfo();
  const st = _pageBlocks.get(item.page_id);
  if (!st?.rendered) {
    // Scroll the block into view so the IntersectionObserver triggers its render
    goToPage(item.page_idx);
    for (let i = 0; i < 50 && !_pageBlocks.get(item.page_id)?.rendered; i++) {
      await new Promise(r => setTimeout(r, 40));
    }
    if (searchFlatList[searchCursor] !== item) return;   // moved on meanwhile
  }
  // Redraw so the newly-focused match gets its highlight style
  _pageBlocks.forEach((s, pid) => { if (s.rendered) drawPageHighlights(pid); });
  _scrollToMatchInPage(item);
}

// Centralised search-status setter. `busy` toggles the animated "Searching…"
// state (pulsing text + cycling dots) so long OCR searches clearly look active.
function _setSearchInfo(text, busy) {
  const el = document.getElementById('search-info');
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('searching', !!busy);
}

function updateSearchInfo() {
  _setSearchInfo(
    searchFlatList.length ? `${searchCursor + 1} / ${searchFlatList.length}` : window.t('ui.no_matches'),
    false);
}

function clearSearch() {
  document.getElementById('search-input').value = '';
  searchQuery = '';
  searchMatches  = [];
  searchFlatList = [];
  searchCursor   = -1;
  _setSearchInfo('', false);
  document.getElementById('clear-search-btn').style.display = 'none';
  clearAllHighlights();
  markThumbsWithMatches();
}

// ── Coordinate conversion ─────────────────────────────────────────────────────
// pd = { pageH, renderScale } — omit to use current-page globals.
// PDF y=0 is at the bottom; display y=0 is at the top.
function pdfToDisplay(rect, pd) {
  const pH = pd ? pd.pageH       : pageH;
  const rs = pd ? pd.renderScale : renderScale;
  const s  = rs * zoomLevel;
  return { x: rect.x * s, y: (pH - rect.y - rect.h) * s, w: rect.w * s, h: rect.h * s };
}

// ── Per-page highlight drawing ────────────────────────────────────────────────
function clearAllHighlights() {
  _pageBlocks.forEach(st => {
    if (st.hlOv) while (st.hlOv.firstChild) st.hlOv.removeChild(st.hlOv.firstChild);
  });
}

function drawPageHighlights(page_id) {
  const st = _pageBlocks.get(page_id);
  if (!st?.hlOv) return;
  const ov = st.hlOv;
  while (ov.firstChild) ov.removeChild(ov.firstChild);
  if (!searchQuery || !searchFlatList.length) return;

  const ns      = 'http://www.w3.org/2000/svg';
  const pageIdx = allPages.findIndex(p => p.id === page_id);
  const match   = searchMatches.find(m => m.page_idx === pageIdx);
  if (!match) return;

  const pd = { pageH: st.pageH, renderScale: st.renderScale };
  match.rects.forEach((rect, ri) => {
    const flat_i  = searchFlatList.findIndex(f => f.page_id === page_id && f.rect_i === ri);
    const focused = flat_i === searchCursor;
    const d = pdfToDisplay(rect, pd);
    const el = document.createElementNS(ns, 'rect');
    el.setAttribute('x',      Math.max(0, d.x - 1));
    el.setAttribute('y',      Math.max(0, d.y - 1));
    el.setAttribute('width',  d.w + 2);
    el.setAttribute('height', d.h + 2);
    el.setAttribute('rx',     '2');
    // Colours come from the --sel / --hl theme tokens (viewer.css)
    el.setAttribute('class',  focused ? 'hl-rect focused' : 'hl-rect');
    ov.appendChild(el);
  });
}

function _scrollToMatchInPage(item) {
  const st    = _pageBlocks.get(item.page_id);
  if (!st?.rendered) return;
  const d     = pdfToDisplay(item.rect, { pageH: st.pageH, renderScale: st.renderScale });
  const block = document.getElementById('page-block-' + item.page_id);
  const area  = document.getElementById('canvas-area');
  if (!block || !area) return;
  area.scrollTop  = block.offsetTop  + d.y + d.h / 2 - area.clientHeight / 2;
  area.scrollLeft = block.offsetLeft + d.x + d.w / 2 - area.clientWidth  / 2;
}

// ── Sticky note annotations ──────────────────────────────────────────────────

async function loadAllAnnotations() {
  try {
    const res  = await _vFetch('/api/viewer/all_annotations', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID})
    });
    const data = await res.json();
    allAnnotations = data.annotations_by_page || {};
    vRefreshHistory(data);
  } catch(_) {
    allAnnotations = {};
  }
  pageAnnotations = allAnnotations[currentPageId] || [];
  _pageBlocks.forEach((st, pid) => { if (st.rendered) drawPageAnnotations(pid); });
  renderComments();
}

async function loadAnnotations(page_id) {
  try {
    const res  = await _vFetch('/api/viewer/annotations', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID, page_id})
    });
    const data = await res.json();
    allAnnotations[page_id] = data.annotations || [];
  } catch(_) {
    allAnnotations[page_id] = [];
  }
  if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
  const st = _pageBlocks.get(page_id);
  if (st?.rendered) drawPageAnnotations(page_id);
  renderComments();
}


function drawPageAnnotations(page_id) {
  const st = _pageBlocks.get(page_id);
  if (!st?.annotOv) return;
  const ov  = st.annotOv;
  while (ov.firstChild) ov.removeChild(ov.firstChild);
  const anns = allAnnotations[page_id] || [];
  if (!anns.length) return;

  const ns = 'http://www.w3.org/2000/svg';
  const pd = { pageH: st.pageH, renderScale: st.renderScale };
  const cw = st.canvas ? st.canvas.width : 0;
  const ch = st.canvas ? st.canvas.height : 0;
  _setSvgSize(ov, cw, ch);

  anns.forEach((ann, annIdx) => {
    const d  = pdfToDisplay({x: ann.x, y: ann.y, w: ann.w, h: ann.h}, pd);
    const iw = Math.max(d.w, 18), ih = Math.max(d.h, 18);
    const isHighlighted = _annotHighlight &&
      _annotHighlight.page_id === page_id && _annotHighlight.annIdx === annIdx;

    // Markup (shapes, highlights, Text-tool text) is listed but is not a
    // comment: no hit area or popup here — lift-to-edit owns its clicks.  It
    // only gets the ring, so a click on its card in the list shows where it is.
    if (ann.markup) {
      if (!isHighlighted) return;
      const ring = document.createElementNS(ns, 'rect');
      ring.setAttribute('x',      (d.x - 6).toFixed(1));
      ring.setAttribute('y',      (d.y - 6).toFixed(1));
      ring.setAttribute('width',  (iw + 12).toFixed(1));
      ring.setAttribute('height', (ih + 12).toFixed(1));
      ring.setAttribute('rx',     '4');
      ring.setAttribute('class',  'annot-ring');
      ring.style.pointerEvents = 'none';
      ov.appendChild(ring);
      return;
    }

    // FreeText — already rendered into the page image; draw an invisible hit area
    // (and a highlight ring when selected)
    if (ann.subtype === 'FreeText') {
      const grp = document.createElementNS(ns, 'g');
      grp.style.cursor = 'pointer';
      grp.style.pointerEvents = 'all';
      // Transparent hit area so the annotation is clickable
      const hit = document.createElementNS(ns, 'rect');
      hit.setAttribute('x',      d.x.toFixed(1));
      hit.setAttribute('y',      d.y.toFixed(1));
      hit.setAttribute('width',  iw.toFixed(1));
      hit.setAttribute('height', ih.toFixed(1));
      hit.setAttribute('fill',   'transparent');
      grp.appendChild(hit);
      if (isHighlighted) {
        const ring = document.createElementNS(ns, 'rect');
        ring.setAttribute('x',            (d.x - 6).toFixed(1));
        ring.setAttribute('y',            (d.y - 6).toFixed(1));
        ring.setAttribute('width',        (iw + 12).toFixed(1));
        ring.setAttribute('height',       (ih + 12).toFixed(1));
        ring.setAttribute('rx',           '4');
        ring.setAttribute('class',        'annot-ring');
        grp.appendChild(ring);
      }
      grp.addEventListener('click', e => openAnnotEdit(e, ann, page_id));
      ov.appendChild(grp);
      return;
    }

    // Sticky note (Text) — draw the folded-corner icon
    const [r,g,b] = (ann.color || [1, 0.92, 0]).map(c => Math.round(Math.min(255, c * 255)));
    const fill = `rgba(${r},${g},${b},0.88)`;
    const dark = `rgba(${Math.max(0,r-70)},${Math.max(0,g-70)},${Math.max(0,b-70)},1)`;
    const fold = iw * 0.28;

    const grp = document.createElementNS(ns, 'g');
    grp.style.cursor = 'pointer';
    grp.style.pointerEvents = 'all';

    if (isHighlighted) {
      const ring = document.createElementNS(ns, 'rect');
      ring.setAttribute('x',            (d.x - 6).toFixed(1));
      ring.setAttribute('y',            (d.y - 6).toFixed(1));
      ring.setAttribute('width',        (iw + 12).toFixed(1));
      ring.setAttribute('height',       (ih + 12).toFixed(1));
      ring.setAttribute('rx',           '4');
      ring.setAttribute('class',        'annot-ring');
      grp.appendChild(ring);
    }

    const body = document.createElementNS(ns, 'polygon');
    const x1 = d.x, y1 = d.y, x2 = d.x + iw, y2 = d.y + ih;
    body.setAttribute('points',
      `${x1},${y1} ${x2-fold},${y1} ${x2},${y1+fold} ${x2},${y2} ${x1},${y2}`);
    body.setAttribute('fill',            fill);
    body.setAttribute('stroke',          dark);
    body.setAttribute('stroke-width',    '1.5');
    body.setAttribute('stroke-linejoin', 'round');
    grp.appendChild(body);

    const corner = document.createElementNS(ns, 'polygon');
    corner.setAttribute('points',
      `${x2-fold},${y1} ${x2},${y1+fold} ${x2-fold},${y1+fold}`);
    corner.setAttribute('fill',
      `rgba(${Math.max(0,r-40)},${Math.max(0,g-40)},${Math.max(0,b-40)},0.55)`);
    corner.setAttribute('stroke',       dark);
    corner.setAttribute('stroke-width', '1');
    grp.appendChild(corner);

    [0.42, 0.65].forEach(frac => {
      const line = document.createElementNS(ns, 'line');
      line.setAttribute('x1',            (x1 + iw * 0.18).toFixed(1));
      line.setAttribute('y1',            (y1 + ih * frac).toFixed(1));
      line.setAttribute('x2',            (x1 + iw * 0.72).toFixed(1));
      line.setAttribute('y2',            (y1 + ih * frac).toFixed(1));
      line.setAttribute('stroke',        dark);
      line.setAttribute('stroke-width',  '1.5');
      line.setAttribute('stroke-linecap','round');
      line.setAttribute('opacity',       '0.45');
      grp.appendChild(line);
    });

    grp.addEventListener('mouseover', e => showAnnotTooltip(e, ann));
    grp.addEventListener('mousemove', moveAnnotTooltip);
    grp.addEventListener('mouseout',  hideAnnotTooltip);
    grp.addEventListener('click',     e => openAnnotEdit(e, ann, page_id));
    ov.appendChild(grp);
  });
}

function showAnnotTooltip(e, ann) {
  const tt  = document.getElementById('annot-tooltip');
  const ael = document.getElementById('annot-tooltip-author');
  const tel = document.getElementById('annot-tooltip-text');
  if (ann.author) { ael.textContent = ann.author; ael.style.display = ''; }
  else            { ael.style.display = 'none'; }
  tel.textContent = ann.text || window.t('comments.empty_note');
  tt.style.display = 'block';
  moveAnnotTooltip(e);
}

function moveAnnotTooltip(e) {
  const tt   = document.getElementById('annot-tooltip');
  const offX = 14, offY = 14;
  const maxX = window.innerWidth  - tt.offsetWidth  - 10;
  const maxY = window.innerHeight - tt.offsetHeight - 10;
  tt.style.left = Math.min(e.clientX + offX, maxX) + 'px';
  tt.style.top  = Math.min(e.clientY + offY, maxY) + 'px';
}

function hideAnnotTooltip() {
  document.getElementById('annot-tooltip').style.display = 'none';
}

// ── Annotation editing ────────────────────────────────────────────────────────
function openAnnotEdit(e, ann, page_id) {
  e.stopPropagation();
  hideAnnotTooltip();
  _editingAnnot = { page_id, annot_idx: ann.idx, ann };

  document.getElementById('annot-edit-author').value = ann.author || '';
  document.getElementById('annot-edit-text').value   = ann.text   || '';
  document.getElementById('annot-edit-save').disabled = false;

  // Position popup near click, clamped to viewport
  const popup = document.getElementById('annot-edit-popup');
  popup.style.display = 'block';
  const pw = popup.offsetWidth || 300, ph = popup.offsetHeight || 240;
  let left = e.clientX + 14, top = e.clientY + 14;
  if (left + pw > window.innerWidth  - 10) left = e.clientX - pw - 14;
  if (top  + ph > window.innerHeight - 10) top  = e.clientY - ph - 14;
  popup.style.left = Math.max(10, left) + 'px';
  popup.style.top  = Math.max(10, top)  + 'px';

  document.getElementById('annot-edit-text').focus();
}

function closeAnnotEdit() {
  document.getElementById('annot-edit-popup').style.display = 'none';
  _editingAnnot = null;
}

async function saveAnnotEdit() {
  if (!_editingAnnot) return;
  const btn       = document.getElementById('annot-edit-save');
  const newText   = document.getElementById('annot-edit-text').value;
  const newAuthor = document.getElementById('annot-edit-author').value;
  btn.disabled    = true;
  try {
    const res  = await _queueAnnotOp(() => _vFetch('/api/viewer/update_annotation', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        session_id: SESSION_ID,
        page_id:    _editingAnnot.page_id,
        annot_idx:  _editingAnnot.annot_idx,
        text:       newText,
        author:     newAuthor,
      })
    }));
    const data = await res.json();
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);

    const pid = _editingAnnot.page_id;
    closeAnnotEdit();

    // Refresh annotation overlays
    vRefreshHistory(data);
    allAnnotations[pid] = data.annotations || [];
    if (pid === currentPageId) pageAnnotations = allAnnotations[pid];
    drawPageAnnotations(pid);

    // Re-render page image (FreeText text is baked in) and update thumbnail
    _invalidateViewerPage(pid);
    if (data.thumbnail) {
      const pg = allPages.find(p => p.id === pid);
      if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
    }

    showToast(window.t('toast.annotation_saved'), 'success');
  } catch (err) {
    showToast(window.t('toast.save_failed') + err.message, 'error');
    btn.disabled = false;
  }
}

async function deleteAnnotEdit() {
  if (!_editingAnnot) return;
  const pid = _editingAnnot.page_id;
  const idx = _editingAnnot.annot_idx;
  try {
    const res  = await _queueAnnotOp(() => _vFetch('/api/viewer/update_annotation', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        session_id: SESSION_ID, page_id: pid, annot_idx: idx, delete: true,
      })
    }));
    const data = await res.json();
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    closeAnnotEdit();
    vRefreshHistory(data);
    allAnnotations[pid] = data.annotations || [];
    if (pid === currentPageId) pageAnnotations = allAnnotations[pid];
    drawPageAnnotations(pid);
    _invalidateViewerPage(pid);
    if (data.thumbnail) {
      const pg = allPages.find(p => p.id === pid);
      if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
    }
    renderComments();
    showToast(window.t('toast.annotation_deleted'), 'success');
  } catch (err) {
    showToast(window.t('toast.delete_failed_2') + err.message, 'error');
  }
}

// Close popup on Escape
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && _editingAnnot) closeAnnotEdit();
});

// ── Comments ─────────────────────────────────────────────────────────────────
// ── Bookmarks (document outline) ─────────────────────────────────────────────
// State (_leftMode, _bookmarks, _ctxBookmarkTarget, _lastSelectedText) is
// declared in the main state section so _resetViewerState can reference it.

function setLeftMode(mode) {
  _leftMode = (mode === 'bookmarks') ? 'bookmarks' : 'pages';
  const isBm = _leftMode === 'bookmarks';
  const tl = document.getElementById('thumb-list');
  const bl = document.getElementById('bookmark-list');
  const tt = document.getElementById('lp-title-text');
  const add = document.getElementById('lp-add-bookmark');
  const auto = document.getElementById('lp-auto-bookmark');
  const mt  = document.getElementById('lp-mode-toggle');
  if (tl) tl.style.display = isBm ? 'none' : '';
  if (bl) bl.style.display = isBm ? '' : 'none';
  if (tt) tt.textContent = window.t(isBm ? 'ui.bookmarks' : 'ui.pages');
  if (add) add.style.display = isBm ? '' : 'none';
  if (auto) auto.style.display = isBm ? '' : 'none';
  if (mt) { mt.classList.toggle('active', isBm); mt.title = window.t(isBm ? 'ui.show_pages' : 'ui.show_bookmarks'); }
  if (isBm) loadBookmarks();
}
function toggleLeftMode() { setLeftMode(_leftMode === 'pages' ? 'bookmarks' : 'pages'); }

async function loadBookmarks() {
  try {
    const res  = await _vFetch('/api/viewer/bookmarks', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID })
    });
    const data = await res.json();
    _bookmarks = data.bookmarks || [];
  } catch (_) { _bookmarks = []; }
  renderBookmarks();
}

// Store an outline the server just handed back, and flag the document dirty.
// Bookmarks reach the file only at save time (entry.py _write_outlines), so a
// change that isn't flagged is lost silently when the tab closes — every path
// that *edits* the outline goes through here.  loadBookmarks() deliberately
// does not: reading the existing outline is not a change.
function _setBookmarks(list) {
  _bookmarks = list || [];
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
}

function renderBookmarks() {
  const list = document.getElementById('bookmark-list');
  if (!list) return;
  // Drop ids that no longer exist (deleted here, or a different document loaded)
  // so a stale selection can never widen a later bulk delete.
  if (_bmSelected.size) {
    const live = new Set(_bookmarks.map(b => b.id));
    _bmSelected.forEach(id => { if (!live.has(id)) _bmSelected.delete(id); });
  }
  if (!_bookmarks.length) {
    list.innerHTML = `<div class="bm-empty">${window.t('ui.no_bookmarks')}<br>${window.t('ui.no_bookmarks_hint')}</div>`;
    return;
  }
  list.innerHTML = _bookmarks.map(bm => {
    const pg      = allPages.find(p => p.id === bm.page_id);
    const pageNum = pg ? _pageNo(pg) : '?';
    const indent  = 8 + (bm.level || 0) * 14;
    const sel     = _bmSelected.has(bm.id) ? ' selected' : '';
    return `<div class="bm-item${sel}" style="padding-left:${indent}px"
         onmousedown="if(event.shiftKey)event.preventDefault()"
         onclick="bmItemClick(event,'${bm.id}')"
         oncontextmenu="showBookmarkCtx(event,'${bm.id}')"
         title="${window.t('ui.bookmark_tip')}">
      <svg class="bm-ico" viewBox="0 0 24 24" fill="currentColor" stroke="none"><path d="M6 2a2 2 0 0 0-2 2v18l8-5.5 8 5.5V4a2 2 0 0 0-2-2z"/></svg>
      <span class="bm-title">${escapeHtml(bm.title)}</span>
      <span class="bm-page">${window.t('ui.page_abbr', {n: pageNum})}</span>
      <button class="bm-del" title="${window.t('ui.delete_bookmark')}" aria-label="${window.t('ui.delete_bookmark')}"
              onclick="event.stopPropagation();deleteBookmark('${bm.id}')">&times;</button>
    </div>`;
  }).join('');
}

// Click in the bookmark list.  A plain click navigates (and makes that entry
// the sole selection / range anchor); Ctrl/Cmd-click toggles one entry and
// Shift-click takes the block from the anchor, neither of which navigates —
// that is what "Delete selected" then acts on.
function bmItemClick(e, id) {
  const idx = _bookmarks.findIndex(b => b.id === id);
  if (idx < 0) return;
  if (e && (e.ctrlKey || e.metaKey)) {
    if (_bmSelected.has(id)) _bmSelected.delete(id); else _bmSelected.add(id);
    _bmAnchorId = id;
    renderBookmarks();
    return;
  }
  if (e && e.shiftKey) {
    const from = _bookmarks.findIndex(b => b.id === _bmAnchorId);
    const a    = from < 0 ? idx : from;           // no anchor yet → just this one
    const lo   = Math.min(a, idx), hi = Math.max(a, idx);
    _bmSelected = new Set(_bookmarks.slice(lo, hi + 1).map(b => b.id));
    if (from < 0) _bmAnchorId = id;
    renderBookmarks();
    return;
  }
  _bmSelected = new Set([id]);
  _bmAnchorId = id;
  renderBookmarks();
  goToBookmark(id);
}

async function goToBookmark(id) {
  const bm = _bookmarks.find(b => b.id === id);
  if (!bm) return;
  const idx = allPages.findIndex(p => p.id === bm.page_id);
  if (idx < 0) { showToast(window.t('toast.bookmarked_page_not_found'), 'error'); return; }
  goToPage(idx);
  const st = _pageBlocks.get(bm.page_id);
  if (!st || !st.rendered) await new Promise(r => setTimeout(r, 700));
  const pst = _pageBlocks.get(bm.page_id);
  if (pst && pst.rendered && bm.y != null) {
    const scale = pst.renderScale * zoomLevel;
    const dispY = (pst.pageH - bm.y) * scale;
    const block = document.getElementById('page-block-' + bm.page_id);
    const area  = document.getElementById('canvas-area');
    if (block && area) area.scrollTop = block.offsetTop + dispY - 40;
  }
}

async function _addBookmark(page_id, y, title) {
  try {
    const res  = await _vFetch('/api/viewer/add_bookmark', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, page_id, y, title })
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    _setBookmarks(data.bookmarks);
    if (_leftMode !== 'bookmarks') setLeftMode('bookmarks'); else renderBookmarks();
    showToast(window.t('toast.bookmark_added'), 'success');
  } catch (e) { showToast(window.t('toast.failed') + e.message, 'error'); }
}

// Right-click → "Add bookmark here": bookmark the exact clicked spot.
function addBookmarkAtCtx() {
  _hideCtxMenu();
  if (_blockedByRestriction()) return;
  const t = _ctxBookmarkTarget;
  if (!t) { showToast(window.t('toast.right_click_on_a_page_to'), 'error'); return; }
  const pg  = allPages.find(p => p.id === t.page_id);
  const def = _lastSelectedText || (pg ? window.t('ui.page_n', {n: _pageNo(pg)}) : window.t('ui.bookmark'));
  const title = window.prompt(window.t('ui.bookmark_title'), def);
  if (title === null) return;
  _addBookmark(t.page_id, t.y, title.trim() || def);
}

// Panel "+" button: bookmark the top of the current page.
function addBookmarkCurrentPage() {
  if (_blockedByRestriction()) return;
  const pg = allPages[currentIdx];
  if (!pg) { showToast(window.t('toast.no_page_open'), 'error'); return; }
  const def = _lastSelectedText || window.t('ui.page_n', {n: _pageNo(pg)});
  const title = window.prompt(window.t('ui.bookmark_title'), def);
  if (title === null) return;
  _addBookmark(pg.id, null, title.trim() || def);   // null y → top of page
}

async function deleteBookmark(id) {
  try {
    const res  = await _vFetch('/api/viewer/delete_bookmark', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, bookmark_id: id })
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    _setBookmarks(data.bookmarks);
    renderBookmarks();
  } catch (e) { showToast(window.t('toast.delete_failed_2') + e.message, 'error'); }
}

// ── Bookmark right-click menu (rename / move up / move down / delete) ─────────
let _ctxBookmarkId = null;

function showBookmarkCtx(e, id) {
  e.preventDefault();
  e.stopPropagation();
  _ctxBookmarkId = id;
  // Right-clicking outside the current selection acts on that entry alone —
  // otherwise the menu would offer to delete a block the user can no longer see.
  if (!_bmSelected.has(id)) {
    _bmSelected = new Set([id]);
    _bmAnchorId = id;
    renderBookmarks();
  }
  const menu = document.getElementById('bm-ctx-menu');
  if (!menu) return;
  // Grey out move options that aren't possible at the ends of the list.
  const idx  = _bookmarks.findIndex(b => b.id === id);
  const up   = document.getElementById('bmctx-up');
  const down = document.getElementById('bmctx-down');
  const disable = (el, off) => {
    if (!el) return;
    el.style.opacity       = off ? '.35' : '';
    el.style.pointerEvents = off ? 'none' : '';
  };
  disable(up,   idx <= 0);
  disable(down, idx < 0 || idx >= _bookmarks.length - 1);

  // "Delete selected" carries its count and stays greyed (but visible, so the
  // multi-select is discoverable) until more than one entry is selected.
  const nSel = _bmSelected.size;
  const lbl  = document.getElementById('bmctx-delsel-label');
  if (lbl) lbl.textContent = window.t('bmctx.delete_selected', {count: nSel});
  disable(document.getElementById('bmctx-delete-selected'), nSel < 2);
  disable(document.getElementById('bmctx-delete-all'), !_bookmarks.length);

  menu.style.display = 'block';
  const mw = menu.offsetWidth  || 168;
  const mh = menu.offsetHeight || 220;
  menu.style.left = Math.min(e.clientX, window.innerWidth  - mw - 8) + 'px';
  menu.style.top  = Math.min(e.clientY, window.innerHeight - mh - 8) + 'px';
}

// ── Page-rail context menu ───────────────────────────────────────────────────
// The viewer's thumbnail rail is a page list, but until now its only verb was
// "scroll to": rotating or deleting a page you spotted while reading meant a
// round trip through Layout and finding your reading position again.  These act
// on the single right-clicked page and reload the viewer in place.
let _ctxPageId = '';

function showPageCtx(e, pageId) {
  e.preventDefault();
  e.stopPropagation();
  _ctxPageId = pageId;
  const menu = document.getElementById('pg-ctx-menu');
  if (!menu) return;
  // The last page cannot be deleted — a zero-page document has nowhere to go.
  const del = document.getElementById('pgctx-delete');
  if (del) {
    const only = allPages.length <= 1;
    del.style.opacity       = only ? '.35' : '';
    del.style.pointerEvents = only ? 'none' : '';
  }
  menu.style.display = 'block';
  const mw = menu.offsetWidth  || 200;
  const mh = menu.offsetHeight || 300;
  menu.style.left = Math.min(e.clientX, window.innerWidth  - mw - 8) + 'px';
  menu.style.top  = Math.min(e.clientY, window.innerHeight - mh - 8) + 'px';
}

function _hidePageCtx() {
  const menu = document.getElementById('pg-ctx-menu');
  if (menu) menu.style.display = 'none';
}

// Reload the page list after a structural change, holding the reader's place.
// Rotation changes a page's recorded dimensions and insert/delete shifts every
// index after it, so a targeted re-render is not enough — the column has to be
// rebuilt from the server's view of the document.
// Every caller has just rotated / deleted / inserted a page server-side, so this
// is also the one place that flags the document unsaved for the whole rail menu.
async function _pgCtxReload(keepPageId) {
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
  currentPageId = keepPageId || currentPageId;
  _resetViewerState();
  await loadPageList();
  loadAllAnnotations();
  loadFormFields();
  loadAllLinks();
  // Same page id, new geometry (a rotate): the Pointer does not see a page
  // change, so ask it to load again.
  if (_etActive()) _etLoadForCurrentPage();
}

async function pgCtxRotate(deg) {
  _hidePageCtx();
  if (_blockedByRestriction()) return;
  const pageId = _ctxPageId;
  if (!pageId || !SESSION_ID) return;
  showLoading(window.t('toast.rotating_page'));
  try {
    const res = await apiFetch('/api/rotate', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ session_id: SESSION_ID, page_id: pageId, direction: deg })
    });
    if (!res.ok) throw await resErr(res);
    await _pgCtxReload(pageId);
    showToast(window.t('toast.page_rotated'), 'success');
  } catch (err) {
    showToast(window.t('toast.rotation_failed'), 'error');
  } finally { hideLoading(); }
}

async function pgCtxDelete() {
  _hidePageCtx();
  if (_blockedByRestriction()) return;
  const pageId = _ctxPageId;
  if (!pageId || !SESSION_ID || allPages.length <= 1) return;
  const idx = allPages.findIndex(p => p.id === pageId);
  if (!await showConfirm(window.t('confirm.delete_this_page', {n: idx + 1}),
                         window.t('confirm.delete_pages_title'),
                         window.t('confirm.delete'), 'btn-danger')) return;
  showLoading(window.t('toast.deleting_page'));
  try {
    const res = await apiFetch('/api/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ session_id: SESSION_ID, page_id: pageId })
    });
    if (!res.ok) throw await resErr(res);
    // Land on the page that takes the deleted one's place (or the new last one).
    const next = allPages[idx + 1] || allPages[idx - 1];
    await _pgCtxReload(next ? next.id : '');
    showToast(window.t('toast.page_deleted'), 'success');
  } catch (err) {
    showToast(window.t('toast.delete_failed'), 'error');
  } finally { hideLoading(); }
}

async function pgCtxInsertBlank(before) {
  _hidePageCtx();
  if (_blockedByRestriction()) return;
  const pageId = _ctxPageId;
  if (!pageId || !SESSION_ID) return;
  // Match the reference page's size, which is what "insert a blank here" means
  // in a mixed-size document.
  const ref = allPages.find(p => p.id === pageId) || {};
  showLoading(window.t('toast.inserting_page'));
  try {
    const res = await apiFetch('/api/insert_blank_page', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        session_id: SESSION_ID, ref_page_id: pageId, insert_before: !!before,
        width_pts:  ref.width_pts  || 595.28,
        height_pts: ref.height_pts || 841.89,
      })
    });
    const data = await res.json();
    if (!res.ok) throw apiErr(data);
    await _pgCtxReload((data.page && data.page.id) || pageId);
    showToast(window.t('toast.blank_page_inserted'), 'success');
  } catch (err) {
    showToast(window.t('toast.insert_failed'), 'error');
  } finally { hideLoading(); }
}

function _hideBookmarkCtx() {
  const menu = document.getElementById('bm-ctx-menu');
  if (menu) menu.style.display = 'none';
}

function renameBookmarkCtx() {
  _hideBookmarkCtx();
  if (_blockedByRestriction()) return;
  const bm = _bookmarks.find(b => b.id === _ctxBookmarkId);
  if (!bm) return;
  const title = window.prompt(window.t('ui.rename_bookmark'), bm.title);
  if (title === null) return;
  const trimmed = title.trim();
  if (!trimmed || trimmed === bm.title) return;
  _renameBookmark(bm.id, trimmed);
}

async function _renameBookmark(id, title) {
  try {
    const res  = await _vFetch('/api/viewer/rename_bookmark', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, bookmark_id: id, title })
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    _setBookmarks(data.bookmarks);
    renderBookmarks();
  } catch (e) { showToast(window.t('toast.rename_failed') + e.message, 'error'); }
}

async function moveBookmark(direction) {
  if (_blockedByRestriction()) return;
  _hideBookmarkCtx();
  const id = _ctxBookmarkId;
  if (!id) return;
  try {
    const res  = await _vFetch('/api/viewer/move_bookmark', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, bookmark_id: id, direction })
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    _setBookmarks(data.bookmarks);
    renderBookmarks();
  } catch (e) { showToast(window.t('toast.move_failed') + e.message, 'error'); }
}

function deleteBookmarkCtx() {
  _hideBookmarkCtx();
  if (_blockedByRestriction()) return;
  if (_ctxBookmarkId) deleteBookmark(_ctxBookmarkId);
}

// ── Bulk delete (merged documents arrive with a mess of outline entries) ──────

async function deleteSelectedBookmarksCtx() {
  _hideBookmarkCtx();
  if (_blockedByRestriction()) return;
  // Walk _bookmarks, not the Set, so the ids sent are ones the server still has.
  const ids = _bookmarks.filter(b => _bmSelected.has(b.id)).map(b => b.id);
  if (!ids.length) return;
  const ok = await showConfirm(
    window.t('confirm.delete_selected_bookmarks', {count: ids.length}),
    window.t('confirm.delete_bookmarks_title'),
    window.t('confirm.delete'), 'btn-danger');
  if (!ok) return;
  _deleteBookmarks(ids, false);
}

async function deleteAllBookmarksCtx() {
  _hideBookmarkCtx();
  if (_blockedByRestriction()) return;
  const n = _bookmarks.length;
  if (!n) return;
  const ok = await showConfirm(
    window.t('confirm.delete_all_bookmarks', {count: n}),
    window.t('confirm.delete_bookmarks_title'),
    window.t('confirm.delete_all'), 'btn-danger');
  if (!ok) return;
  _deleteBookmarks([], true);
}

async function _deleteBookmarks(ids, all) {
  try {
    const res  = await _vFetch('/api/viewer/delete_bookmarks', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, bookmark_ids: ids, all: !!all })
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    _setBookmarks(data.bookmarks);
    _bmSelected.clear();
    _bmAnchorId = null;
    renderBookmarks();
    const n = (data.deleted != null) ? data.deleted : (all ? 0 : ids.length);
    showToast(window.t('toast.bookmarks_deleted', {count: n}), 'success');
  } catch (e) { showToast(window.t('toast.delete_failed_2') + e.message, 'error'); }
}

// ── Auto-bookmarks (detect a contents page, else headings) ───────────────────
let _abProposed = [];

async function autoBookmarks() {
  if (_blockedByRestriction()) return;
  if (!SESSION_ID) { showToast(window.t('toast.open_a_document_first'), 'error'); return; }
  showLoading(window.t('ui.scanning_bookmarks'));
  try {
    const res  = await _vFetch('/api/viewer/auto_bookmarks', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID })
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    _abProposed = data.proposed || [];
    if (!_abProposed.length) {
      showToast(window.t('toast.no_contents_page_or_headings_detected'), 'info');
      return;
    }
    _openAutoBookmarkModal(data.source);
  } catch (e) {
    if (e.name !== 'AbortError') showToast(window.t('toast.auto_bookmark_failed') + e.message, 'error');
  } finally {
    hideLoading();
  }
}

function _openAutoBookmarkModal(source) {
  const sub  = document.getElementById('auto-bm-subtitle');
  const list = document.getElementById('auto-bm-list');
  if (sub) sub.textContent = window.t(source === 'toc' ? 'ui.ab_from_contents' : 'ui.ab_from_headings');
  if (list) {
    list.innerHTML = _abProposed.map((bm, i) => {
      const pg      = allPages.find(p => p.id === bm.page_id);
      const pageNum = pg ? _pageNo(pg) : (bm.page_idx != null ? bm.page_idx + 1 : '?');
      const indent  = 4 + (bm.level || 0) * 16;
      return `<label class="ab-row">
        <input type="checkbox" class="ab-cb" data-i="${i}" checked>
        <span class="ab-title" style="padding-left:${indent}px">${escapeHtml(bm.title)}</span>
        <span class="ab-page">${window.t('ui.page_abbr', {n: pageNum})}</span>
      </label>`;
    }).join('');
  }
  _abUpdateCount();
  list.querySelectorAll('.ab-cb').forEach(cb => cb.addEventListener('change', _abUpdateCount));
  document.getElementById('auto-bm-modal').style.display = 'flex';
}

function _abUpdateCount() {
  const n = document.querySelectorAll('#auto-bm-list .ab-cb:checked').length;
  const c = document.getElementById('auto-bm-count');
  if (c) c.textContent = window.t('ui.n_of_m_selected', {n, total: _abProposed.length});
  const btn = document.getElementById('auto-bm-add-btn');
  if (btn) btn.disabled = n === 0;
}

function abSelectAll(check) {
  document.querySelectorAll('#auto-bm-list .ab-cb').forEach(cb => { cb.checked = check; });
  _abUpdateCount();
}

function closeAutoBookmarkModal() {
  document.getElementById('auto-bm-modal').style.display = 'none';
  _abProposed = [];
}

async function confirmAutoBookmarks() {
  const chosen = [...document.querySelectorAll('#auto-bm-list .ab-cb:checked')]
    .map(cb => _abProposed[parseInt(cb.dataset.i, 10)])
    .filter(Boolean)
    .map(bm => ({ title: bm.title, page_id: bm.page_id, y: bm.y, level: bm.level || 0 }));
  if (!chosen.length) return;
  try {
    const res  = await _vFetch('/api/viewer/add_bookmarks', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, bookmarks: chosen })
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    _setBookmarks(data.bookmarks);
    closeAutoBookmarkModal();
    if (_leftMode !== 'bookmarks') setLeftMode('bookmarks'); else renderBookmarks();
    showToast(window.t('toast.added_bookmarks', {count: chosen.length}), 'success');
  } catch (e) { showToast(window.t('toast.failed_to_add') + e.message, 'error'); }
}

// Comments-list card label for each listed subtype (see _get_annotations).
const _COMMENT_TYPE_KEYS = {
  Text: 'comments.type_sticky', FreeText: 'comments.type_text',
  Highlight: 'comments.type_highlight', Square: 'comments.type_rect',
  Circle: 'comments.type_ellipse', Polygon: 'comments.type_cloud',
  PolyLine: 'comments.type_polyline', Ink: 'comments.type_ink',
  Underline: 'comments.type_underline', StrikeOut: 'comments.type_strikeout',
  Squiggly: 'comments.type_squiggly', Caret: 'comments.type_caret',
};
function _commentTypeLabel(ann) {
  if (ann.kind === 'callout') return window.t('comments.type_callout');
  if (ann.kind === 'stamp') return window.t('comments.type_stamp');
  if (ann.kind === 'measure') return window.t('comments.type_measure');
  if (ann.kind === 'polygon') return window.t('comments.type_polygon');
  if (ann.kind === 'highlighter') return window.t('comments.type_highlighter');
  if (ann.subtype === 'Line') {
    return window.t(ann.kind === 'darrow' ? 'comments.type_darrow'
                  : ann.kind === 'arrow'  ? 'comments.type_arrow'
                  : 'comments.type_line');
  }
  return window.t(_COMMENT_TYPE_KEYS[ann.subtype] || 'comments.type_markup');
}

// List filters.  '' = everything; _NO_AUTHOR / 'none' match an empty author /
// no status.  Kept across re-renders, dropped when the value is no longer
// present in the document (a filter nobody can see is a list that looks empty).
const _NO_AUTHOR = '\u0000';
let _commentFilter = { type: '', author: '', status: '' };
let _replyingTo = null;     // {page_id, annot_idx} while a reply box is open
let _replyDraft = '';       // its text, so a re-render does not lose it

function _commentTypeId(ann) {
  if (ann.kind === 'callout') return 'callout';
  if (ann.kind === 'stamp') return 'stamp';
  if (ann.kind === 'measure' || ann.kind === 'polygon' || ann.kind === 'highlighter') return ann.kind;
  return ann.subtype === 'Line' ? (ann.kind || 'line') : ann.subtype;
}
function _commentState(ann) {
  return (ann.status && ann.status.state && ann.status.state !== 'None') ? ann.status.state : 'none';
}
function _fmtWhen(iso) {
  if (!iso) return '';
  try {
    const lang = (window.I18N && I18N.lang && I18N.lang()) || undefined;
    return new Date(iso).toLocaleString(lang, { dateStyle: 'medium', timeStyle: 'short' });
  } catch (_) { return ''; }
}
function _metaHtml(author, iso, extra) {
  const who  = author ? `<span class="who">${escapeHtml(author)}</span>` : '';
  const when = _fmtWhen(iso);
  const sep  = (who && when) ? '<span>·</span>' : '';
  return `<div class="comment-meta">${who}${sep}${when ? `<span>${escapeHtml(when)}</span>` : ''}${extra || ''}</div>`;
}
const _STATUS_KEYS = { none: 'comments.status_none', Accepted: 'comments.status_accepted',
                       Rejected: 'comments.status_rejected', Cancelled: 'comments.status_cancelled',
                       Completed: 'comments.status_completed' };

function _renderCommentFilters(items) {
  const el = document.getElementById('comment-filters');
  if (!el) return;
  if (!items.length) { el.innerHTML = ''; return; }
  const types = new Map(), authors = new Set(), states = new Set();
  items.forEach(({ ann }) => {
    types.set(_commentTypeId(ann), _commentTypeLabel(ann));
    authors.add(ann.author || _NO_AUTHOR);
    states.add(_commentState(ann));
  });
  // Drop a filter whose value has left the document.
  if (_commentFilter.type && !types.has(_commentFilter.type)) _commentFilter.type = '';
  if (_commentFilter.author && !authors.has(_commentFilter.author)) _commentFilter.author = '';
  if (_commentFilter.status && !states.has(_commentFilter.status)) _commentFilter.status = '';
  const opt = (v, label, cur) =>
    `<option value="${escapeHtml(v)}"${v === cur ? ' selected' : ''}>${escapeHtml(label)}</option>`;
  const sel = (key, allKey, entries) =>
    `<select class="at-sel" onchange="setCommentFilter('${key}', this.value)" title="${escapeHtml(window.t(allKey))}">`
    + opt('', window.t(allKey), _commentFilter[key])
    + entries.map(([v, label]) => opt(v, label, _commentFilter[key])).join('') + '</select>';
  const byLabel = (x, y) => x[1].localeCompare(y[1]);
  el.innerHTML =
      sel('type', 'comments.filter_all_types', [...types.entries()].sort(byLabel))
    + sel('author', 'comments.filter_all_authors',
          [...authors].map(a => [a, a === _NO_AUTHOR ? window.t('comments.no_author') : a]).sort(byLabel))
    + sel('status', 'comments.filter_all_statuses',
          ['none', 'Accepted', 'Rejected', 'Cancelled', 'Completed'].filter(s => states.has(s))
            .map(s => [s, window.t(_STATUS_KEYS[s])]));
}

function setCommentFilter(key, value) {
  if (!(key in _commentFilter)) return;
  _commentFilter[key] = value || '';
  renderComments();
}

function _commentPasses(ann) {
  const f = _commentFilter;
  if (f.type && _commentTypeId(ann) !== f.type) return false;
  if (f.author && (ann.author || _NO_AUTHOR) !== f.author) return false;
  if (f.status && _commentState(ann) !== f.status) return false;
  return true;
}

function renderComments() {
  const list  = document.getElementById('comment-list');
  const badge = document.getElementById('rp-badge');

  // Everything listed — comments and review markup — across every page
  const items = [];
  allPages.forEach((p, pageIdx) => {
    (allAnnotations[p.id] || []).forEach((ann, annIdx) => items.push({ p, pageIdx, ann, annIdx }));
  });
  const total = items.length;

  _renderCommentFilters(items);
  const exp = document.getElementById('comment-export');
  if (exp) exp.style.display = total ? '' : 'none';
  if (!total) {
    list.innerHTML = `<div class="no-comments">${escapeHtml(window.t('comments.empty'))}</div>`;
    badge.style.display = 'none';
    return;
  }
  badge.style.display = '';
  badge.textContent = total;

  const shown = items.filter(({ ann }) => _commentPasses(ann));
  let html = '';
  if (shown.length !== total) {
    const fl = document.getElementById('comment-filters');
    if (fl) fl.innerHTML += `<div class="count">${escapeHtml(
      window.t('comments.showing', { shown: shown.length, total }))}</div>`;
  }
  if (!shown.length) {
    html = `<div class="no-comments">${escapeHtml(window.t('comments.none_match'))}</div>`;
  }
  const stop = 'event.stopPropagation();';
  shown.forEach(({ p, pageIdx, ann, annIdx }) => {
    const [r,g,b] = (ann.color || [1,0.92,0]).map(c => Math.round(Math.min(255,c*255)));
    const dot = `<span class="comment-dot" style="background:rgb(${r},${g},${b})"></span>`;
    const isCurrentPage = p.id === currentPageId;
    const pageLbl = window.t('comments.page', { n: _pageNo(p) });
    // A markup (shape, highlight…) usually has no text of its own — show
    // nothing rather than a "(no content)" placeholder for every one.
    const text = ann.text ? escapeHtml(ann.text)
               : (ann.markup ? '' : escapeHtml(window.t('comments.no_text')));
    const state = _commentState(ann);
    const chip = state === 'none' ? '' :
      `<span class="comment-status st-${state}" title="${escapeHtml(
        [ann.status.author, _fmtWhen(ann.status.modified || ann.status.created)].filter(Boolean).join(' · '))}">${
        escapeHtml(window.t(_STATUS_KEYS[state]))}</span>`;
    const pid = escapeHtml(p.id);
    const aidx = Number(ann.annot_idx);
    const canThread = Number.isInteger(aidx);
    const replies = (ann.replies || []).map(rp => `<div class="comment-reply">${
        _metaHtml(rp.author, rp.created || rp.modified,
          canThread ? `<button class="comment-reply-del" onclick="${stop}commentDeleteReply('${pid}',${Number(rp.annot_idx)})" title="${escapeHtml(window.t('comments.delete_reply'))}">&times;</button>` : '')}
        <div class="comment-text">${escapeHtml(rp.text || '')}</div></div>`).join('');
    const replying = _replyingTo && _replyingTo.page_id === p.id && _replyingTo.annot_idx === aidx;
    html += `<div class="comment-card${isCurrentPage ? ' on-page' : ''}"
         onclick="goToAnnotation('${pid}',${pageIdx},${annIdx})"
         title="${escapeHtml(window.t('comments.card_tip'))}">
      <div class="comment-page">
        ${dot}${escapeHtml(pageLbl)} &mdash; ${escapeHtml(_commentTypeLabel(ann))}${chip}
      </div>
      ${(ann.author || ann.created || ann.modified) ? _metaHtml(ann.author, ann.created || ann.modified) : ''}
      ${text ? `<div class="comment-text">${text}</div>` : ''}
      ${replies ? `<div class="comment-replies">${replies}</div>` : ''}
      ${canThread ? `<div class="comment-actions" onclick="${stop}">
        <button class="comment-act" onclick="${stop}commentReplyStart('${pid}',${aidx})">${escapeHtml(window.t('comments.reply'))}</button>
        <select class="at-sel comment-status-sel" onclick="${stop}" onchange="commentSetStatus('${pid}',${aidx},this.value)" title="${escapeHtml(window.t('comments.status_tip'))}">
          ${['None', 'Accepted', 'Rejected', 'Cancelled', 'Completed'].map(s =>
            `<option value="${s}"${(s === 'None' ? 'none' : s) === state ? ' selected' : ''}>${
              escapeHtml(window.t(_STATUS_KEYS[s === 'None' ? 'none' : s]))}</option>`).join('')}
        </select>
      </div>` : ''}
      ${replying ? `<div class="comment-reply-box" onclick="${stop}">
        <textarea id="comment-reply-text" placeholder="${escapeHtml(window.t('comments.reply_ph'))}"
                  oninput="_replyDraft = this.value"
                  onkeydown="if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); commentReplyPost(); } else if (event.key === 'Escape') { event.stopPropagation(); commentReplyCancel(); }"></textarea>
        <div class="row">
          <button class="comment-act" onclick="${stop}commentReplyCancel()">${escapeHtml(window.t('comments.cancel'))}</button>
          <button class="comment-act" onclick="${stop}commentReplyPost()">${escapeHtml(window.t('comments.post_reply'))}</button>
        </div>
      </div>` : ''}
    </div>`;
  });

  // Re-rendering must not eat a half-typed reply or its focus.
  const hadFocus = document.activeElement && document.activeElement.id === 'comment-reply-text';
  list.innerHTML = html;
  const ta = document.getElementById('comment-reply-text');
  if (ta) {
    ta.value = _replyDraft;
    if (hadFocus || _replyFocusPending) {
      _replyFocusPending = false;
      try { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); } catch (_) {}
    }
  }
}

// ── Replies and status ──────────────────────────────────────────────────────
let _replyFocusPending = false;
function commentReplyStart(page_id, annot_idx) {
  if (_blockedByRestriction()) return;
  if (!_replyingTo || _replyingTo.page_id !== page_id || _replyingTo.annot_idx !== annot_idx) {
    _replyDraft = '';
  }
  _replyingTo = { page_id, annot_idx };
  _replyFocusPending = true;
  renderComments();
}
function commentReplyCancel() {
  _replyingTo = null; _replyDraft = '';
  renderComments();
}
function commentReplyPost() {
  if (!_replyingTo) return;
  const text = (_replyDraft || '').trim();
  if (!text) { showToast(window.t('toast.type_a_reply_first'), 'error'); return; }
  const { page_id, annot_idx } = _replyingTo;
  _replyingTo = null; _replyDraft = '';
  return _commentThreadOp(page_id, { action: 'reply', annot_idx, text }, 'toast.reply_added');
}
function commentSetStatus(page_id, annot_idx, state) {
  if (_blockedByRestriction()) { renderComments(); return; }
  return _commentThreadOp(page_id, { action: 'status', annot_idx, state }, 'toast.status_set');
}
function commentDeleteReply(page_id, annot_idx) {
  if (_blockedByRestriction()) return;
  return _commentThreadOp(page_id, { action: 'delete_reply', annot_idx }, 'toast.reply_deleted');
}

// One queued mutation, like every other annotation change (CLAUDE.md, "Viewer
// annotation mutations"): the thread routes push their own undo snapshot.
function _commentThreadOp(page_id, body, okKey) {
  return _queueAnnotOp(() => _vFetch('/api/viewer/comment_thread', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(Object.assign({ session_id: SESSION_ID, page_id,
                                         author: _reviewer() }, body)),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    allAnnotations[page_id] = data.annotations || [];
    if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
    // Deleting a reply shifts the /Annots positions after it.
    if (data.editable) _editableAnnots[page_id] = data.editable;
    drawPageAnnotations(page_id);
    _refreshEditHitAreas();
    renderComments();
    showToast(window.t(okKey), 'success');
  }))
  .catch(err => { renderComments(); showToast(window.t('toast.failed') + err.message, 'error'); });
}

async function goToAnnotation(page_id, pageIdx, annIdx) {
  goToPage(pageIdx);
  const st = _pageBlocks.get(page_id);
  if (!st?.rendered) await new Promise(r => setTimeout(r, 700));

  _annotHighlight = { page_id, annIdx };
  drawPageAnnotations(page_id);

  const ann = (allAnnotations[page_id] || [])[annIdx];
  if (ann) {
    const pst = _pageBlocks.get(page_id);
    if (pst?.rendered) {
      const pd    = { pageH: pst.pageH, renderScale: pst.renderScale };
      const d     = pdfToDisplay({x: ann.x, y: ann.y, w: ann.w, h: ann.h}, pd);
      const block = document.getElementById('page-block-' + page_id);
      const area  = document.getElementById('canvas-area');
      if (block && area) {
        area.scrollTop  = block.offsetTop  + d.y + d.h / 2 - area.clientHeight / 2;
        area.scrollLeft = block.offsetLeft + d.x + d.w / 2 - area.clientWidth  / 2;
      }
    }
  }
  setTimeout(() => { _annotHighlight = null; drawPageAnnotations(page_id); }, 2500);
}

function escapeHtml(s) {
  return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
          .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}
