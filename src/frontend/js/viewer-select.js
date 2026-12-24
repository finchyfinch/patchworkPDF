/* The Pointer: selecting text and areas, copying, text markup, tables. */

// ── Viewer Tool System ────────────────────────────────────────────────────────
let viewerTool      = 'pointer';
let _pageTextCache  = null;
let _pageTextPageId = null;
let _selectedChars  = [];
let _selectedPageId = null;   // page_id that owns the active selection highlight
let _vDrag          = null;
let _dragPageId     = null;   // which page the current pointer drag started on

function setViewerTool(tool) {
  // Hand (or any non-pointer tool) and an armed drawing tool collide on the same
  // left-button press — the pan and the draw both start at once. Keep them
  // mutually exclusive: leaving pointer disarms any active annotation tool.
  if (tool !== 'pointer' && _activeAnnotTool) { commitDraft(); _disarmTool(); }
  viewerTool = tool;
  _updateViewerCursor();
  _updateCtxMenuActive();
  _hideCtxMenu();
  if (tool !== 'pointer') { _selectedChars = []; clearAllSelectionOverlays(); }
  if (typeof _refreshEditHitAreas === 'function') _refreshEditHitAreas();
}

function _updateViewerCursor() {
  const area = document.getElementById('canvas-area');
  if (area) area.style.cursor = viewerTool === 'hand' ? 'grab' : 'default';
}

function toggleHandTool() { setViewerTool(viewerTool === 'hand' ? 'pointer' : 'hand'); }

// ── Context menu ─────────────────────────────────────────────────────────────
function _showCtxMenu(e) {
  e.preventDefault();
  _updateCtxMenuActive();
  // Capture the page + PDF-space Y under the cursor for "Add bookmark here".
  _ctxBookmarkTarget = null;
  const block = _hitTestPageBlock(e.clientX, e.clientY);
  if (block) {
    const page_id = block.dataset.pageId;
    const st = _pageBlocks.get(page_id);
    if (st && st.rendered) {
      const bRect = block.getBoundingClientRect();
      const scale = st.renderScale * zoomLevel;
      const y = st.pageH - (e.clientY - bRect.top) / scale;  // PDF y (from bottom)
      _ctxBookmarkTarget = { page_id, y };
    }
  }
  const bmItem = document.getElementById('vctx-bookmark');
  if (bmItem) bmItem.style.display = _ctxBookmarkTarget ? '' : 'none';
  const menu = document.getElementById('viewer-ctx-menu');
  menu.style.display = 'block';
  // Position near cursor, keeping menu fully on-screen
  const mw = menu.offsetWidth  || 170;
  const mh = menu.offsetHeight || 80;
  menu.style.left = Math.min(e.clientX, window.innerWidth  - mw - 8) + 'px';
  menu.style.top  = Math.min(e.clientY, window.innerHeight - mh - 8) + 'px';
}

function _hideCtxMenu() {
  const menu = document.getElementById('viewer-ctx-menu');
  if (menu) menu.style.display = 'none';
}

function _updateCtxMenuActive() {
  const hand = document.getElementById('zp-hand');
  if (hand) {
    hand.classList.toggle('active', viewerTool === 'hand');
    hand.setAttribute('aria-pressed', String(viewerTool === 'hand'));
  }
  const cp = document.getElementById('vctx-pointer');
  const ch = document.getElementById('vctx-hand');
  if (cp) cp.classList.toggle('active', viewerTool === 'pointer');
  if (ch) ch.classList.toggle('active', viewerTool === 'hand');
}

// Close menu on any click outside it (capture phase so it fires first)
document.addEventListener('mousedown', function(e) {
  const menu = document.getElementById('viewer-ctx-menu');
  if (menu && !menu.contains(e.target)) _hideCtxMenu();
  const bmenu = document.getElementById('bm-ctx-menu');
  if (bmenu && !bmenu.contains(e.target)) _hideBookmarkCtx();
  const pmenu = document.getElementById('pg-ctx-menu');
  if (pmenu && !pmenu.contains(e.target)) _hidePageCtx();
}, true);

// ── Mouse event handlers ──────────────────────────────────────────────────────
function _hitTestPageBlock(clientX, clientY) {
  let el = document.elementFromPoint(clientX, clientY);
  while (el && el !== document.body) {
    if (el.classList?.contains('page-block')) return el;
    el = el.parentElement;
  }
  return null;
}

function _onViewerMouseDown(e) {
  if (e.button !== 0) return;
  // Let form field elements receive focus and input natively
  const tag = e.target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
  _hideCtxMenu();

  if (viewerTool === 'hand') {
    const area = document.getElementById('canvas-area');
    _vDrag = { tool: 'hand', startX: e.clientX, startY: e.clientY,
               initScrollX: area.scrollLeft, initScrollY: area.scrollTop };
    area.style.cursor = 'grabbing';
    e.preventDefault();

  } else if (viewerTool === 'pointer') {
    // An annotation tool is armed → _annotMouseDown owns this drag; don't also
    // start a text-selection marquee (its blue dashed box would render over the
    // shape being drawn).
    if (_activeAnnotTool) return;
    // A live draft is being edited (e.g. a lifted image/signature/shape). The
    // draft's own elements stop propagation, so reaching here means the click
    // landed OUTSIDE the draft → commit it (the natural "click away to accept").
    if (_draft) { commitDraft(); return; }
    const pageBlock = _hitTestPageBlock(e.clientX, e.clientY);
    if (!pageBlock) return;
    const page_id = pageBlock.dataset.pageId;
    const st = _pageBlocks.get(page_id);
    if (!st?.canvas) return;
    const r  = st.canvas.getBoundingClientRect();
    const cx = e.clientX - r.left, cy = e.clientY - r.top;
    if (cx < 0 || cy < 0 || cx > r.width || cy > r.height) return;
    clearAllSelectionOverlays();
    _vDrag      = { tool: 'pointer', startX: cx, startY: cy, currX: cx, currY: cy };
    _dragPageId = page_id;
    e.preventDefault();
  }
}

function _onViewerMouseMove(e) {
  if (!_vDrag) return;
  if (_vDrag.tool === 'hand') {
    const area = document.getElementById('canvas-area');
    area.scrollLeft = _vDrag.initScrollX - (e.clientX - _vDrag.startX);
    area.scrollTop  = _vDrag.initScrollY - (e.clientY - _vDrag.startY);
  } else if (_vDrag.tool === 'pointer' && _dragPageId) {
    const st = _pageBlocks.get(_dragPageId);
    if (!st?.canvas) return;
    const r = st.canvas.getBoundingClientRect();
    _vDrag.currX = e.clientX - r.left;
    _vDrag.currY = e.clientY - r.top;
    _drawSelectionRect(_dragPageId, _vDrag.startX, _vDrag.startY, _vDrag.currX, _vDrag.currY);
  }
}

async function _onViewerMouseUp(e) {
  if (!_vDrag) return;
  const drag = _vDrag; _vDrag = null;
  if (drag.tool === 'hand') {
    document.getElementById('canvas-area').style.cursor = 'grab';
  } else if (drag.tool === 'pointer' && _dragPageId) {
    const sx = Math.min(drag.startX, drag.currX), sy = Math.min(drag.startY, drag.currY);
    const sw = Math.abs(drag.currX - drag.startX), sh = Math.abs(drag.currY - drag.startY);
    const tmPress = _tmPending; _tmPending = null;
    if (tmPress && (sw <= 5 || sh <= 5)) {
      // A click on a highlight/underline: select it.
      clearAllSelectionOverlays();
      _tmShowForMarkup(tmPress.info, tmPress.page_id);
    } else if (sw > 5 && sh > 5) {
      // Auto-detect: a marquee fully enclosing annotations selects those for
      // copy/paste; otherwise it is a plain text selection as before.
      const hits = _annotsFullyInRect(_dragPageId, sx, sy, sw, sh);
      if (hits.length) _setAreaSelection(_dragPageId, hits);
      else await _selectTextInRect(_dragPageId, sx, sy, sw, sh);
    }
    else clearAllSelectionOverlays();
    _dragPageId = null;
  }
}

// ── Selection overlay (per-page) ──────────────────────────────────────────────
function clearAllSelectionOverlays() {
  if (_tmSel && _tmSel.mode === 'selection') _tmHide();
  _selectedChars  = [];
  _selectedPageId = null;
  _areaSelection  = null;
  _pageBlocks.forEach(st => {
    if (st.selOv) while (st.selOv.firstChild) st.selOv.removeChild(st.selOv.firstChild);
  });
}

function _drawSelectionRect(page_id, x1, y1, x2, y2) {
  const st = _pageBlocks.get(page_id);
  if (!st?.selOv) return;
  const ov = st.selOv;
  while (ov.firstChild) ov.removeChild(ov.firstChild);
  if (st.canvas) _setSvgSize(ov, st.canvas.width, st.canvas.height);
  const ns = 'http://www.w3.org/2000/svg';
  const el = document.createElementNS(ns, 'rect');
  el.setAttribute('x',               Math.min(x1, x2));
  el.setAttribute('y',               Math.min(y1, y2));
  el.setAttribute('width',           Math.abs(x2 - x1));
  el.setAttribute('height',          Math.abs(y2 - y1));
  el.setAttribute('class', 'sel-rect');
  ov.appendChild(el);
}

// ── Area-select + copy/paste of annotations ───────────────────────────────────
// A pointer-tool marquee that fully encloses one or more annotations selects
// them (instead of text). Ctrl+C snapshots the selection as ready-to-send
// add_annotation bodies (PDF points, independent of annot_idx, so later edits
// or deletes cannot corrupt a paste). Ctrl+V replays them centred on the
// cursor, on whichever page the cursor is over — including a different page.

function _annotsFullyInRect(page_id, sx, sy, sw, sh) {
  const b   = _displayRectToPdfBounds(page_id, sx, sy, sw, sh);
  const EPS = 0.5;   // PDF-point tolerance for float noise
  const inside = (x, y) => x >= b.minX - EPS && x <= b.maxX + EPS &&
                           y >= b.minY - EPS && y <= b.maxY + EPS;
  return (_editableAnnots[page_id] || []).filter(info => {
    // Same exclusions as lift-to-edit: comments keep their popup flow.
    if (info.tool === 'sticky') return false;
    if (info.tool === 'text' && info.is_comment) return false;
    if (_isLineInfo(info)) {
      if (!info.line) return false;
      return inside(info.line[0], info.line[1]) && inside(info.line[2], info.line[3]);
    }
    if (!info.rect) return false;
    const rx1 = Math.min(info.rect[0], info.rect[2]), ry1 = Math.min(info.rect[1], info.rect[3]);
    const rx2 = Math.max(info.rect[0], info.rect[2]), ry2 = Math.max(info.rect[1], info.rect[3]);
    return inside(rx1, ry1) && inside(rx2, ry2);
  });
}

function _setAreaSelection(page_id, items) {
  _selectedChars = []; _selectedPageId = null;   // exclusive with text selection
  _areaSelection = { page_id, items };
  _drawAreaSelectionRings(page_id);
  showToast(items.length + window.t('toast.annots_selected'), 'info');
}

function _clearAreaSelection() {
  if (!_areaSelection) return;
  const st = _pageBlocks.get(_areaSelection.page_id);
  _areaSelection = null;
  if (st?.selOv) while (st.selOv.firstChild) st.selOv.removeChild(st.selOv.firstChild);
}

function _drawAreaSelectionRings(page_id) {
  const st = _pageBlocks.get(page_id);
  if (!st?.selOv || _areaSelection?.page_id !== page_id) return;
  const ov = st.selOv;
  while (ov.firstChild) ov.removeChild(ov.firstChild);
  if (st.canvas) _setSvgSize(ov, st.canvas.width, st.canvas.height);
  const scale = st.renderScale * zoomLevel, pageH = st.pageH;
  const PAD = 3;   // px of breathing room around each ring
  _areaSelection.items.forEach(info => {
    const g = info.rect || info.line;
    if (!g) return;
    const rx1 = Math.min(g[0], g[2]), ry1 = Math.min(g[1], g[3]);
    const rx2 = Math.max(g[0], g[2]), ry2 = Math.max(g[1], g[3]);
    const el = document.createElementNS(NS_SVG, 'rect');
    el.setAttribute('x',      rx1 * scale - PAD);
    el.setAttribute('y',      (pageH - ry2) * scale - PAD);
    el.setAttribute('width',  (rx2 - rx1) * scale + PAD * 2);
    el.setAttribute('height', (ry2 - ry1) * scale + PAD * 2);
    el.setAttribute('class', 'annot-sel-ring');
    ov.appendChild(el);
  });
}

// Map an _editableAnnots record to the add_annotation body commitDraft would
// send (field-for-field mirror of commitDraft, but geometry is already in PDF
// points). Returns null for items that cannot be replayed (empty text, unknown
// tool) — mirrors commitDraft's own skips.
function _annotInfoToAddBody(info) {
  const subtypeMap = { text:'FreeText', callout:'FreeText', rect:'Square', ellipse:'Circle',
                       line:'Line', arrow:'Line', darrow:'Line', cloud:'Polygon',
                       highlight:'Highlight', image:'Stamp', stamp:'Stamp',
                       polygon:'Polygon', pen:'Ink', tick:'Ink', cross:'Ink', date:'FreeText',
                       measure: info.line ? 'Line' : 'Polygon' };
  const subtype = subtypeMap[info.tool];
  if (!subtype) return null;
  if (info.tool === 'stamp' && !(info.stamp && info.stamp.label)) return null;
  const extra = Object.assign({}, info.measure ? { measure: info.measure } : {},
                              _FILL_NAMES[info.tool] ? { fill_mark: _FILL_NAMES[info.tool] } : {});
  if (_isPolyInfo(info)) {
    return Object.assign(extra, { subtype: info.closed ? 'Polygon' : 'PolyLine',
      vertices: info.vertices.slice(), border_color: info.border_color,
      border_width: (info.border_width != null ? info.border_width : 1),
      border_style: info.border_style || 'solid', line_ends: info.line_ends },
      info.fill_color && info.closed ? { fill_color: info.fill_color } : {},
      info.author ? { author: info.author } : {});
  }
  if (info.strokes) {
    return Object.assign(extra, { subtype: 'Ink', ink: info.strokes.map(st => st.slice()),
      border_color: info.border_color, border_width: (info.border_width != null ? info.border_width : 1),
      highlighter: !!info.highlighter }, info.author ? { author: info.author } : {});
  }
  const body = Object.assign(extra, { subtype,
                 border_color: info.border_color,
                 border_width: (info.border_width != null ? info.border_width : 1) });
  if (info.author) body.author = info.author;
  if (info.tool === 'text' || info.tool === 'date') {
    const text = (info.text || '').trim();
    if (!text) return null;                       // don't clone empty notes
    body.rect       = info.rect.slice();
    body.text       = text;
    body.text_color = info.text_color || [0, 0, 0];
    body.font_size  = info.font_size || 11;
    body.font       = info.font || 'Helvetica';
    body.border_width = info.border_width || 0;   // 0 = no border box
    body.is_comment = false;
  } else if (info.tool === 'callout') {
    const text = (info.text || '').trim();
    if (!text || !info.tip) return null;
    body.rect        = info.rect.slice();
    body.callout_tip = info.tip.slice();
    body.text        = text;
    body.text_color  = info.text_color || [0, 0, 0];
    body.font_size   = info.font_size || 11;
    body.font        = info.font || 'Helvetica';
    body.is_comment  = false;
  } else if (_isLineInfo(info)) {
    body.line  = info.line.slice();
    body.line_ends   = info.line_ends ? info.line_ends.slice()
                     : [info.tool === 'darrow' ? 'open' : 'none',
                        (info.tool === 'arrow' || info.tool === 'darrow') ? 'open' : 'none'];
    body.arrow       = body.line_ends[1] !== 'none';
    body.arrow_start = body.line_ends[0] !== 'none';
    body.border_style = info.border_style || 'solid';
  } else {
    body.rect = info.rect.slice();
    if (info.tool === 'stamp') body.stamp = Object.assign({}, info.stamp);
    if (info.tool === 'rect' || info.tool === 'ellipse') {
      body.border_style = info.border_style || 'solid';
      if (info.fill_color) body.fill_color = info.fill_color;
    }
    if (info.tool === 'image') {
      if (!info.imageData) return null;           // image fetched at copy time
      body.image = info.imageData;
    }
  }
  return body;
}

async function _copyAreaSelection() {
  if (!_areaSelection?.items.length) return;
  const items = _areaSelection.items;
  const page_id = _areaSelection.page_id;
  // Image stamps: fetch the embedded image NOW, while annot_idx is still valid
  // (the clipboard must stay usable after the original is edited or deleted).
  try {
    await Promise.all(items
      .filter(i => i.tool === 'image' && !i.imageData)
      .map(info => _vFetch('/api/viewer/stamp_image', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: SESSION_ID, page_id, annot_idx: info.annot_idx })
      })
      .then(r => r.json())
      .then(d => {
        if (d.error || !d.image) throw apiErr(d.error ? d : { error_key: 'err.no_image_found' });
        info.imageData = d.image;
      })));
  } catch (err) {
    showToast(window.t('toast.copy_failed') + err.message, 'error');
    return;
  }
  const bodies = items.map(_annotInfoToAddBody).filter(Boolean);
  if (!bodies.length) return;
  let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
  bodies.forEach(b => {
    const g = b.rect || b.line;
    x1 = Math.min(x1, g[0], g[2]); x2 = Math.max(x2, g[0], g[2]);
    y1 = Math.min(y1, g[1], g[3]); y2 = Math.max(y2, g[1], g[3]);
  });
  _annotClipboard = { items: bodies, bbox: { x1, y1, x2, y2 } };
  showToast(bodies.length + window.t('toast.annots_copied'), 'success');
}

function _pasteAnnotClipboard() {
  if (!_annotClipboard?.items.length) return;
  // Target = page under the cursor; fall back to the current page's centre.
  let page_id = null, cx = null, cy = null;
  const pb = _lastMouse && _hitTestPageBlock(_lastMouse.x, _lastMouse.y);
  if (pb) {
    const pid = pb.dataset.pageId;
    const pst = _pageBlocks.get(pid);
    if (pst?.canvas && pst.rendered) {
      const r = pst.canvas.getBoundingClientRect();
      page_id = pid;
      cx = _lastMouse.x - r.left; cy = _lastMouse.y - r.top;
    }
  }
  if (!page_id) page_id = currentPageId;
  const st = _pageBlocks.get(page_id);
  if (!st?.rendered) { showToast(window.t('toast.paste_failed') + 'page not ready', 'error'); return; }
  const s = st.renderScale * zoomLevel;
  const px = (cx !== null) ? cx / s : st.pageW / 2;
  const py = (cy !== null) ? st.pageH - cy / s : st.pageH / 2;

  // Translate the group so its centre lands on the cursor, clamped so the
  // group's bbox stays on the page (centred if it is larger than the page).
  const bb = _annotClipboard.bbox;
  const bw = bb.x2 - bb.x1, bh = bb.y2 - bb.y1;
  let dx = px - (bb.x1 + bw / 2), dy = py - (bb.y1 + bh / 2);
  dx = (bw >= st.pageW) ? (st.pageW - bw) / 2 - bb.x1
                        : Math.min(Math.max(dx, -bb.x1), st.pageW - bb.x2);
  dy = (bh >= st.pageH) ? (st.pageH - bh) / 2 - bb.y1
                        : Math.min(Math.max(dy, -bb.y1), st.pageH - bb.y2);

  const bodies = _annotClipboard.items.map((it, i) => {
    const b = JSON.parse(JSON.stringify(it));
    const g = b.rect || b.line;
    if (g) { g[0] += dx; g[2] += dx; g[1] += dy; g[3] += dy; }
    const shift = (fl) => { for (let k = 0; k + 1 < fl.length; k += 2) { fl[k] += dx; fl[k + 1] += dy; } };
    if (b.vertices) shift(b.vertices);
    if (b.ink) b.ink.forEach(shift);
    if (b.callout_tip) { b.callout_tip[0] += dx; b.callout_tip[1] += dy; }
    b.session_id = SESSION_ID;
    b.page_id    = page_id;
    // One undo step for the whole paste: only the first add snapshots (same
    // invariant lift-edit relies on — see commitDraft's no_snapshot).
    if (i > 0) b.no_snapshot = true;
    return b;
  });
  // Queue as one unit on the commit chain so it can't interleave with draws;
  // catch so a failed paste can't wedge the commits that follow it.
  _queueAnnotOp(() => _doPasteBatch(bodies, page_id))
    .catch(err => showToast(window.t('toast.paste_failed') + err.message, 'error'));
}

async function _doPasteBatch(bodies, page_id) {
  let done = 0, last = null;
  try {
    for (const body of bodies) {
      const r = await _vFetch('/api/viewer/add_annotation', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json();
      if (data.error) throw apiErr(data);
      last = data; done++;
    }
  } catch (err) {
    // Abort the rest; one undo still removes whatever partially landed
    // (the batch shares a single pre-paste snapshot).
    showToast(window.t('toast.paste_failed') +
              (done ? `(${done}/${bodies.length}) ` : '') + err.message, 'error');
  }
  if (!last) return;
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
  vRefreshHistory(last);
  allAnnotations[page_id] = last.annotations || [];
  if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
  drawPageAnnotations(page_id);
  _invalidateViewerPage(page_id);   // re-render → loadEditableAnnots refreshes indices
  if (last.thumbnail) {
    const pg = allPages.find(p => p.id === page_id);
    if (pg) { pg.thumbnail = last.thumbnail; renderThumbList(); }
  }
  renderComments();
  if (done === bodies.length)
    showToast(done + window.t('toast.annots_pasted'), 'success');
}

function drawSelectionHighlights(chars, page_id) {
  const pid = page_id || _dragPageId || currentPageId;
  const st  = _pageBlocks.get(pid);
  if (!st?.selOv || !chars.length) return;
  const ov  = st.selOv;
  while (ov.firstChild) ov.removeChild(ov.firstChild);
  if (st.canvas) _setSvgSize(ov, st.canvas.width, st.canvas.height);
  const ns = 'http://www.w3.org/2000/svg';
  const pd = { pageH: st.pageH, renderScale: st.renderScale };
  chars.forEach(ch => {
    const d  = pdfToDisplay({x: ch.x, y: ch.y, w: ch.w, h: ch.h}, pd);
    const el = document.createElementNS(ns, 'rect');
    el.setAttribute('x',      d.x);
    el.setAttribute('y',      d.y);
    el.setAttribute('width',  Math.max(1, d.w));
    el.setAttribute('height', Math.max(1, d.h));
    el.setAttribute('class',  'sel-char');
    ov.appendChild(el);
  });
}

// ── Text markup: highlight / underline / strikethrough / squiggly (v3.5) ─────
// Select text (a marquee in Pointer mode) and a small pop-up offers the four
// marks.  Each is ONE annotation with one quad per selected line — the
// standard /QuadPoints shape — written by add_annotation with `quads`.
// Clicking an existing text markup selects it (dashed ring) and the same
// pop-up recolours it, changes its kind or deletes it, in place
// (/api/viewer/restyle_text_markup).  It is never lifted into a movable box:
// moving a highlight off its words makes no sense.  The box Highlight tool on
// the Comment tab is unchanged — it is what a scanned page with no text needs.
//
// Coordinates: the selection's chars and the server's quads are both in the
// viewer DISPLAY frame, PDF points, y up.  Every write goes through
// _queueAnnotOp like every other annotation mutation.
// (State — _tmSel, _tmPending, _tmLastColor — is declared with the other
// annotation state near the top: reset/zoom/selection code reads it at load.)

// Line boxes for a selection: each line split at column gaps, so a two-column
// selection does not paint the gutter between the columns.
function _tmQuadsFromLines(lines) {
  const quads = [];
  (lines || []).forEach(l => {
    _splitIntoColumnGroups(l.chars).forEach(g => {
      if (!g.chars.length) return;
      let y1 = Infinity, y2 = -Infinity;
      g.chars.forEach(c => { y1 = Math.min(y1, c.y); y2 = Math.max(y2, c.y + c.h); });
      if (g.maxX > g.minX && y2 > y1) quads.push([g.minX, y1, g.maxX, y2]);
    });
  });
  return quads;
}

// Client-pixel position of a display-frame point (PDF y-up).
function _tmClientPoint(page_id, x, y) {
  const st = _pageBlocks.get(page_id);
  if (!st || !st.canvas || !st.pageW) return null;
  const r = st.canvas.getBoundingClientRect();
  const k = r.width / st.pageW;
  return { x: r.left + x * k, y: r.top + (st.pageH - y) * k };
}

// Under the LOWEST line, at its right-hand end; above the top line when there
// is no room below.  Fixed position, so it is put away on scroll and zoom.
function _tmPlace(page_id, quads) {
  const pop = document.getElementById('tm-popup');
  if (!pop || !quads.length) return;
  const low = quads.reduce((a, q) => (q[1] < a[1] ? q : a), quads[0]);
  const top = quads.reduce((a, q) => (q[3] > a[3] ? q : a), quads[0]);
  const below = _tmClientPoint(page_id, low[2], low[1]);
  const above = _tmClientPoint(page_id, top[2], top[3]);
  if (!below || !above) return;
  pop.classList.add('show');
  const w = pop.offsetWidth || 150, h = pop.offsetHeight || 40;
  let y = below.y + 8;
  if (y + h > window.innerHeight - 8) y = above.y - h - 8;
  pop.style.left = Math.max(8, Math.min(below.x - w, window.innerWidth - w - 8)) + 'px';
  pop.style.top  = Math.max(8, y) + 'px';
}

function _tmSetActiveKind(kind) {
  document.querySelectorAll('#tm-popup .tm-btn[data-kind]').forEach(b =>
    b.classList.toggle('active', !!kind && b.dataset.kind === kind));
}

function _tmShowForSelection(page_id, lines) {
  if (IS_RESTRICTED || _activeAnnotTool || _draft) return;
  const quads = _tmQuadsFromLines(lines);
  if (!quads.length) return;
  _tmClearRing();
  _tmSel = { mode: 'selection', page_id, quads,
             text: (lines || []).map(l => _charsToText(l.chars)).join('\n').trim() };
  const pop = document.getElementById('tm-popup');
  if (pop) pop.classList.remove('editing');
  _tmSetActiveKind(null);
  _tmPlace(page_id, quads);
}

function _tmShowForMarkup(info, page_id) {
  if (!info || !info.quads || !info.quads.length) return;
  clearAllSelectionOverlays();
  _tmSel = { mode: 'markup', page_id, info };
  const pop = document.getElementById('tm-popup');
  if (pop) pop.classList.toggle('editing', !IS_RESTRICTED);
  _tmSetActiveKind(info.markup_kind);
  _tmDrawRing();
  _tmPlace(page_id, info.quads);
}

function _tmClearRing() {
  document.querySelectorAll('.tm-ring').forEach(el => el.remove());
}

// Dashed ring round each quad of the selected markup, on the page's edit
// overlay (redrawn by drawEditableHitAreas after any re-render).
function _tmDrawRing() {
  _tmClearRing();
  if (!_tmSel || _tmSel.mode !== 'markup') return;
  const st = _pageBlocks.get(_tmSel.page_id);
  if (!st || !st.editOv || !st.rendered) return;
  const scale = st.renderScale * zoomLevel, pageH = st.pageH;
  _tmSel.info.quads.forEach(q => {
    const el = document.createElementNS(NS_SVG, 'rect');
    el.setAttribute('class', 'tm-ring');
    el.setAttribute('x', q[0] * scale - 2);
    el.setAttribute('y', (pageH - q[3]) * scale - 2);
    el.setAttribute('width',  (q[2] - q[0]) * scale + 4);
    el.setAttribute('height', (q[3] - q[1]) * scale + 4);
    st.editOv.appendChild(el);
  });
}

function _tmHide() {
  _tmSel = null;
  _tmClearRing();
  const pop = document.getElementById('tm-popup');
  if (pop) pop.classList.remove('show', 'editing');
}

// Apply a write's response the way every other annotation write does.
function _tmApply(page_id, data) {
  if (data.error) throw apiErr(data);
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
  vRefreshHistory(data);
  if (data.editable) _editableAnnots[page_id] = data.editable;
  allAnnotations[page_id] = data.annotations || [];
  if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
  drawPageAnnotations(page_id);
  _invalidateViewerPage(page_id);
  if (data.thumbnail) {
    const pg = allPages.find(p => p.id === page_id);
    if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
  }
  renderComments();
}

// A kind button: mark up the selection, or change the selected markup's kind.
function _tmKind(kind) {
  if (!_tmSel || _blockedByRestriction()) return;
  const sel = _tmSel;
  if (sel.mode === 'selection') {
    _tmHide();
    clearAllSelectionOverlays();
    return _tmAdd(kind, sel.page_id, sel.quads, sel.text, _tmLastColor[kind]);
  }
  if (kind === sel.info.markup_kind) return;
  return _tmRestyle({ kind });
}

function _tmAdd(kind, page_id, quads, text, colour) {
  const body = { session_id: SESSION_ID, page_id, subtype: kind, quads, text, author: _reviewer() };
  if (colour) body.border_color = colour;
  return _queueAnnotOp(() => _vFetch('/api/viewer/add_annotation', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }).then(r => r.json()).then(data => {
    _tmApply(page_id, data);
    showToast(window.t('toast.added_listed'), 'success');
  })).catch(err => showToast(window.t('toast.failed') + err.message, 'error'));
}

function _tmColor(rgb) {
  if (!_tmSel || _tmSel.mode !== 'markup' || _blockedByRestriction()) return;
  _tmLastColor[_tmSel.info.markup_kind] = rgb;
  return _tmRestyle({ color: rgb });
}

function _tmRestyle(change) {
  const { page_id, info } = _tmSel;
  const idx = info.annot_idx;
  return _queueAnnotOp(() => _vFetch('/api/viewer/restyle_text_markup', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(Object.assign({ session_id: SESSION_ID, page_id, annot_idx: idx }, change)),
  }).then(r => r.json()).then(data => {
    _tmApply(page_id, data);
    // Same object, same index: keep it selected so colours can be tried in turn.
    const fresh = (data.editable || []).find(e => e.annot_idx === idx && e.tool === 'textmarkup');
    if (fresh && _tmSel && _tmSel.mode === 'markup' && _tmSel.info.annot_idx === idx) {
      _tmSel.info = fresh;
      _tmSetActiveKind(fresh.markup_kind);
    }
  })).catch(err => showToast(window.t('toast.failed') + err.message, 'error'));
}

function _tmDelete() {
  if (!_tmSel || _tmSel.mode !== 'markup' || _blockedByRestriction()) return;
  const { page_id, info } = _tmSel;
  _tmHide();
  return _queueAnnotOp(() => _vFetch('/api/viewer/delete_annotation', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: SESSION_ID, page_id, annot_idx: info.annot_idx }),
  }).then(r => r.json()).then(data => {
    _tmApply(page_id, data);
    showToast(window.t('toast.annotation_deleted'), 'success');
  })).catch(err => showToast(window.t('toast.failed') + err.message, 'error'));
}

// Anything that moves the page under the pop-up puts it away.
document.addEventListener('mousedown', e => {
  if (!_tmSel) return;
  if (e.target.closest && e.target.closest('#tm-popup')) return;
  if (e.target.classList && e.target.classList.contains('tm-hit')) return;
  _tmHide();
}, true);
document.addEventListener('keydown', e => {
  if (!_tmSel) return;
  const ae = document.activeElement;
  if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.isContentEditable)) return;
  if (e.key === 'Escape') { e.preventDefault(); _tmHide(); clearAllSelectionOverlays(); }
  else if ((e.key === 'Delete' || e.key === 'Backspace') && _tmSel.mode === 'markup') {
    e.preventDefault(); _tmDelete();
  }
});
(function _tmHideOnScroll() {
  const hook = () => {
    const area = document.getElementById('canvas-area');
    if (area) area.addEventListener('scroll', () => { if (_tmSel) _tmHide(); }, { passive: true });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', hook);
  else hook();
})();

// ── Text selection logic ──────────────────────────────────────────────────────

// Group characters into lines using vertical-overlap detection, top line
// first, each line's chars left to right.  Midpoint-based grouping misplaces
// descenders (y, g, p, q) onto a separate line because their bounding box
// extends below the baseline, shifting the midpoint down.  Overlap correctly
// groups any character whose y-range intersects the running line range,
// regardless of descender depth.  Shared by copy and text markup.
function _groupCharsIntoLines(chars) {
  const lines = [];
  chars.forEach(ch => {
    let bestLine = null, bestOverlap = 0;
    lines.forEach(l => {
      const ov = Math.min(ch.y + ch.h, l.maxY) - Math.max(ch.y, l.minY);
      if (ov > bestOverlap) { bestOverlap = ov; bestLine = l; }
    });
    if (bestLine) {
      bestLine.minY = Math.min(bestLine.minY, ch.y);
      bestLine.maxY = Math.max(bestLine.maxY, ch.y + ch.h);
      bestLine.chars.push(ch);
    } else {
      lines.push({ minY: ch.y, maxY: ch.y + ch.h, chars: [ch] });
    }
  });
  lines.sort((a, b) => b.maxY - a.maxY);   // higher maxY = higher on page (PDF y increases upward)
  lines.forEach(l => l.chars.sort((a, b) => a.x - b.x));
  return lines;
}

// Reconstruct text from a sorted char array, inserting spaces at word gaps.
// (Extracted from the old inline closure so both the normal and table paths share it.)
function _charsToText(chars) {
  if (!chars.length) return '';
  const lineH = Math.max(...chars.map(c => c.h));
  const gaps  = [];
  for (let i = 1; i < chars.length; i++)
    gaps.push(chars[i].x - (chars[i - 1].x + chars[i - 1].w));

  let threshold = lineH * 0.25;
  if (gaps.length >= 4) {
    const posGaps = gaps.filter(g => g > 0);
    if (posGaps.length >= 4) {
      const sorted = [...posGaps].sort((a, b) => a - b);
      let maxJump = 0;
      for (let i = 1; i < sorted.length; i++) {
        const jump = sorted[i] - sorted[i - 1];
        if (jump > maxJump) { maxJump = jump; threshold = (sorted[i] + sorted[i - 1]) / 2; }
      }
      if (maxJump < lineH * 0.1) threshold = lineH * 0.25;
    }
  }
  let out = chars[0].c;
  for (let i = 1; i < chars.length; i++) {
    if (gaps[i - 1] > threshold) out += ' ';
    out += chars[i].c;
  }
  return out;
}

// Returns [{chars, minX, maxX}] — one entry per detected column in the char array.
// A horizontal gap >= 0.8× line height is treated as a column separator.
function _splitIntoColumnGroups(chars) {
  if (!chars.length) return [];
  const lineH       = Math.max(...chars.map(c => c.h));
  const colGapThresh = lineH * 0.8;
  const groups = [{ chars: [chars[0]], minX: chars[0].x, maxX: chars[0].x + chars[0].w }];
  for (let i = 1; i < chars.length; i++) {
    const gap = chars[i].x - (chars[i - 1].x + chars[i - 1].w);
    if (gap >= colGapThresh) groups.push({ chars: [], minX: chars[i].x, maxX: chars[i].x });
    const g = groups[groups.length - 1];
    g.chars.push(chars[i]);
    g.maxX = Math.max(g.maxX, chars[i].x + chars[i].w);
  }
  return groups;
}


// Returns { isTable, rows } where rows is array-of-array-of-string (table rows × cells).
//
// Classification is based purely on column alignment, not vertical spacing, so it
// works regardless of how tightly rows are packed.
//
// For each visual line (top → bottom):
//   • ≥2 column groups detected  →  always a new table row.
//   • 1 column group             →  check x-overlap against the last row's columns:
//       - overlaps exactly 1 column  →  wrapped continuation; text appended to that cell.
//       - overlaps 0 or 2+ columns   →  new table row (header, spanning cell, etc.).
//
// "isTable" fires when ≥2 rows have multiple columns and make up ≥50% of rows.
function _detectTable(lines) {
  if (lines.length < 2) return { isTable: false };

  // tableRows: array of column-cell arrays, each cell is { text, minX, maxX }
  const tableRows = [];

  for (const line of lines) {
    const groups = _splitIntoColumnGroups(line.chars);

    if (groups.length >= 2) {
      // Multi-column line → new table row
      tableRows.push(groups.map(g => ({
        text: _charsToText(g.chars).trim(), minX: g.minX, maxX: g.maxX
      })));

    } else {
      // Single-column line: try to match it to one column of the last row
      const g        = groups[0];
      const lastRow  = tableRows.length ? tableRows[tableRows.length - 1] : null;
      const matches  = lastRow
        ? lastRow.filter(col => g.minX < col.maxX && g.maxX > col.minX)
        : [];

      if (matches.length === 1) {
        // Falls cleanly inside one existing column → wrapped continuation
        const lineText = _charsToText(g.chars).trim();
        if (lineText) matches[0].text += (matches[0].text ? '\n' : '') + lineText;
      } else {
        // Spans 0 or multiple columns → treat as its own new row
        tableRows.push(groups.map(g => ({
          text: _charsToText(g.chars).trim(), minX: g.minX, maxX: g.maxX
        })));
      }
    }
  }

  const rows     = tableRows.map(row => row.map(col => col.text));
  const multiCol = rows.filter(r => r.length >= 2).length;
  const isTable  = multiCol >= 2 && multiCol / rows.length >= 0.5;
  return { isTable, rows };
}

// Normalise rows to the same column count and encode as RFC-4180 CSV with UTF-8 BOM.
function _rowsToCSV(rows) {
  const maxCols = Math.max(...rows.map(r => r.length));
  const lines = rows.map(cells => {
    while (cells.length < maxCols) cells.push('');
    return cells.map(v => {
      const s = String(v);
      return (s.includes(',') || s.includes('"') || s.includes('\n'))
        ? '"' + s.replace(/"/g, '""') + '"'
        : s;
    }).join(',');
  });
  return '﻿' + lines.join('\r\n');   // BOM so Excel opens UTF-8 correctly
}

function _downloadCSV(csv) {
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
  const url  = URL.createObjectURL(blob);
  const a    = document.createElement('a');
  a.href = url; a.download = 'selection.csv'; a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(url); }, 1000);
}

// Open the selected table in a spreadsheet app.  In the desktop app the backend
// writes an .xlsx to a temp file and launches it in the OS default handler for
// .xlsx (Excel, or LibreOffice/OpenOffice Calc) — the old <a download> blob
// click is silently dropped by the embedded WebView2 window.  When no app is
// registered (e.g. an industrial PC without Office) we fall back to letting the
// user save the data as CSV.
async function _openTableInExcel(rows) {
  showToast(window.t('toast.opening_in_excel'), 'success');
  let opened = false;
  try {
    const res  = await apiFetch('/api/viewer/open_table', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, rows })
    });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    opened = !!data.opened;
  } catch (e) { /* couldn't reach/open — fall through to the save fallback */ }
  if (opened) return;
  await _saveTableAsCSV(rows);
}

// Save fallback when nothing could auto-open the table.  Uses the same native
// file picker the PDF save / document export use (works in the WebView2 window,
// unlike <a download>); plain blob download is the last resort for old runtimes.
async function _saveTableAsCSV(rows) {
  const csv  = _rowsToCSV(rows);
  if (typeof window.showSaveFilePicker === 'function') {
    try {
      const fh = await window.showSaveFilePicker({
        suggestedName: 'selection.csv',
        types: [{ description: 'CSV (comma-separated)', accept: { 'text/csv': ['.csv'] } }],
      });
      const ws = await fh.createWritable();
      await ws.write(new Blob([csv], { type: 'text/csv;charset=utf-8;' }));
      await ws.close();
      showToast(window.t('toast.saved') + fh.name, 'success');
      return;
    } catch (e) {
      if (e.name === 'AbortError') return;   // user cancelled the save dialog
      // otherwise fall through to the plain-download last resort
    }
  }
  _downloadCSV(csv);
  showToast(window.t('toast.saved_table_as_csv'), 'success');
}

// ── Table modal ───────────────────────────────────────────────────────────────
let _tableModalOnExcel = null;
let _tableModalOnCopy  = null;

function _showTableModal(onExcel, onCopy) {
  _tableModalOnExcel = onExcel;
  _tableModalOnCopy  = onCopy;
  document.getElementById('table-modal-overlay').classList.add('show');
}
function _hideTableModal() {
  document.getElementById('table-modal-overlay').classList.remove('show');
  _tableModalOnExcel = _tableModalOnCopy = null;
}
function _tableModalExcel() { const cb = _tableModalOnExcel; _hideTableModal(); if (cb) cb(); }
function _tableModalCopy()  { const cb = _tableModalOnCopy;  _hideTableModal(); if (cb) cb(); }

// Dismiss on click outside the card
document.getElementById('table-modal-overlay').addEventListener('mousedown', function(e) {
  if (e.target === this) { const cb = _tableModalOnCopy; _hideTableModal(); if (cb) cb(); }
});

function _displayRectToPdfBounds(page_id, sx, sy, sw, sh) {
  const st = _pageBlocks.get(page_id);
  const s  = (st ? st.renderScale : renderScale) * zoomLevel;
  const pH = st ? st.pageH : pageH;
  return { minX: sx / s, maxX: (sx + sw) / s,
           minY: pH - (sy + sh) / s, maxY: pH - sy / s };
}

async function _copyTextToClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    // Fallback for browsers where clipboard API isn't available
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;opacity:0;pointer-events:none';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); return true; } catch(_) { return false; }
    finally { document.body.removeChild(ta); }
  }
}

// The page's characters, read (and recognised, on a scan) the first time.  Null,
// with the reason on screen, when it has none.
async function _pageChars(page_id) {
  if (_pageTextPageId !== page_id || !_pageTextCache) {
    _pageTextCache  = null;
    _pageTextPageId = null;
    // A scanned page must be OCR'd server-side before its text is selectable.
    // Poll progress under a job id so the same loading overlay used for document
    // loading shows the OCR stages.  Native pages register no progress, so the
    // poll never surfaces the overlay — no flash on the common (fast) path.
    const jobId    = newProgressId();
    const stopPoll = startProgressPoll(jobId);
    try {
      const res  = await apiFetch('/api/viewer/page_text', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({session_id: SESSION_ID, page_id, progress_id: jobId})
      });
      const data = await res.json();
      if (!data.has_text) {
        showToast(window.t('toast.no_selectable_text_on_this_page'), 'error');
        clearAllSelectionOverlays();
        return null;
      }
      _pageTextCache  = data.chars || [];
      _pageTextPageId = page_id;
    } catch (err) {
      showToast(window.t('toast.could_not_load_text_data'), 'error');
      clearAllSelectionOverlays();
      return null;
    } finally {
      stopPoll();
      hideLoading();
    }
  }

  if (!_pageTextCache || !_pageTextCache.length) {
    showToast(window.t('toast.no_selectable_text_on_this_page'), 'error');
    clearAllSelectionOverlays();
    return null;
  }
  return _pageTextCache;
}

// Characters whose boxes overlap the bounds (display-frame points, y up).
function _charsWithin(chars, b) {
  return chars.filter(ch => ch.x + ch.w > b.minX && ch.x < b.maxX &&
                            ch.y + ch.h > b.minY && ch.y < b.maxY);
}

// The Underline / Strikethrough / Squiggly tools: mark the words dragged over.
async function _tmMarkWords(kind, page_id, r) {
  const chars = await _pageChars(page_id);
  if (!chars) return;
  const lines = _groupCharsIntoLines(_charsWithin(chars,
    { minX: r.x1, maxX: r.x2, minY: r.y1, maxY: r.y2 }));
  const quads = _tmQuadsFromLines(lines);
  if (!quads.length) { showToast(window.t('toast.no_text_in_selection'), 'error'); return; }
  const tool = kind.toLowerCase();
  return _tmAdd(kind, page_id, quads, lines.map(l => _charsToText(l.chars)).join('\n').trim(),
                _hexToRgb01(_markColour[tool]));
}

async function _selectTextInRect(page_id, sx, sy, sw, sh) {
  if (!_pageBlocks.get(page_id)) return;
  const chars = await _pageChars(page_id);
  if (!chars) return;
  const selected = _charsWithin(chars, _displayRectToPdfBounds(page_id, sx, sy, sw, sh));

  if (!selected.length) {
    showToast(window.t('toast.no_text_in_selection'), 'error');
    clearAllSelectionOverlays();
    return;
  }

  const lines = _groupCharsIntoLines(selected);

  const text = lines.map(l => _charsToText(l.chars)).join('\n').trim();

  _selectedChars  = selected;
  _selectedPageId = page_id;
  _lastSelectedText = text;          // used to pre-fill bookmark titles
  drawSelectionHighlights(selected, page_id);

  if (!text) {
    showToast(window.t('toast.no_text_in_selection'), 'error');
    return;
  }
  _tmShowForSelection(page_id, lines);

  // ── Table detection ───────────────────────────────────────────────────────
  const { isTable, rows } = _detectTable(lines);

  if (isTable) {
    _showTableModal(
      // "Open in Excel"
      () => { _openTableInExcel(rows); },
      // "Copy as text"
      async () => {
        const ok      = await _copyTextToClipboard(text);
        const preview = text.length > 40 ? text.slice(0, 40) + '…' : text;
        showToast(ok ? window.t('toast.copied') + preview
                    : window.t('toast.text_selected_ctrl_c'), 'success');
      }
    );
  } else {
    const ok      = await _copyTextToClipboard(text);
    const preview = text.length > 40 ? text.slice(0, 40) + '…' : text;
    showToast(ok ? window.t('toast.copied') + preview
                    : window.t('toast.text_selected_ctrl_c'), 'success');
  }
}
