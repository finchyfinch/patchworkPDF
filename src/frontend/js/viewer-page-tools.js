/* Tools that change the page itself: watermark, edit text, add text, crop, redact. */

// ── Watermark: stamp text across one page ───────────────────────────────────
//
// The odd one out among the page tools: it takes NO geometry.  apply_edits
// derives the page centre from the CropBox itself, which is why a watermark
// lands correctly even on a cropped+rotated page that Redact has to refuse
// (tests/test_viewer_watermark.py).  So there is nothing to drag — the panel
// previews live over the page in view and a button stamps it.
//
// The preview is an SVG overlay rather than a canvas draw, matching how the
// viewer draws every other overlay, and is deliberately approximate: it shows
// position, size, angle, colour and density so the user can judge the settings.
// The authority is the server.

// The live preview node, held directly rather than looked up by class when it
// needs removing: this code created it, so this code owns the reference, and a
// stray querySelectorAll would also pick up a preview on a page block that has
// since been rebuilt underneath us.
let _wmPreviewEl = null;

function _wmViewerParams() {
  return {
    text:     (_ctlVal('at-wm-text', 'DRAFT') || '').trim(),
    color:     _ctlVal('at-wm-color', '#808080') || '#808080',
    opacity:   (parseInt(_ctlVal('at-wm-opacity', '25'), 10) || 25) / 100,
    size:      parseInt(_ctlVal('at-wm-size', '60'), 10) || 60,
    angleDeg:  parseFloat(_ctlVal('at-wm-angle', '45')) || 0,
    layout:    _ctlVal('at-wm-layout', 'center') || 'center',
  };
}

function wmViewerOpacityLabel() {
  const el = document.getElementById('at-wm-opacity-lbl');
  if (el) el.textContent = _ctlVal('at-wm-opacity', '25') + '%';
}

function _wmClearPreview() {
  if (_wmPreviewEl && _wmPreviewEl.parentNode) {
    _wmPreviewEl.parentNode.removeChild(_wmPreviewEl);
  }
  _wmPreviewEl = null;
}

function wmViewerPreview() {
  _wmClearPreview();
  if (_activeAnnotTool !== 'watermark') return;
  const p  = _wmViewerParams();
  const st = _pageBlocks.get(currentPageId);
  if (!p.text || !st || !st.rendered || !st.block) return;

  const ns = 'http://www.w3.org/2000/svg';
  const w  = Math.round(_logicalW(st) * zoomLevel);
  const h  = Math.round(_logicalH(st) * zoomLevel);
  const s  = st.renderScale * zoomLevel;        // points → CSS px
  const svg = document.createElementNS(ns, 'svg');
  // setAttribute rather than className.baseVal (which the neighbouring overlays
  // use): both work on an SVG element in a browser, and this one is also
  // readable back, so the preview's presence can be asserted.
  svg.setAttribute('class', 'page-wm-preview');
  _setSvgSize(svg, w, h);

  const px = p.size * s;
  const mk = (cx, cy) => {
    const t = document.createElementNS(ns, 'text');
    t.setAttribute('x', cx);
    t.setAttribute('y', cy);
    t.setAttribute('text-anchor', 'middle');
    t.setAttribute('dominant-baseline', 'central');
    t.setAttribute('font-family', 'Helvetica, Arial, sans-serif');
    t.setAttribute('font-weight', 'bold');
    t.setAttribute('font-size', px);
    t.setAttribute('fill', p.color);
    t.setAttribute('fill-opacity', p.opacity);
    t.setAttribute('transform', `rotate(${-p.angleDeg} ${cx} ${cy})`);
    t.textContent = p.text;
    svg.appendChild(t);
  };

  if (p.layout === 'tiled') {
    // Mirrors the server's spacing formula closely enough to judge density.
    const spacing = Math.max(p.text.length * px * 0.6 * 1.8, px * 4);
    const steps   = Math.ceil(Math.max(w, h) / spacing) + 1;
    for (let i = -steps; i <= steps; i++)
      for (let j = -steps; j <= steps; j++)
        mk(w / 2 + i * spacing, h / 2 + j * spacing);
  } else {
    mk(w / 2, h / 2);
  }
  st.block.appendChild(svg);
  _wmPreviewEl = svg;
}

function wmViewerApply() {
  const p = _wmViewerParams();
  if (!p.text) { showToast(window.t('toast.enter_watermark_text_first'), 'error'); return; }
  if (!currentPageId) return;
  const page_id = currentPageId;
  return _queueAnnotOp(() => _vFetch('/api/viewer/watermark', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id: SESSION_ID, page_id, watermark: p}),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    _invalidateViewerPage(page_id);
    if (data.thumbnail) {
      const pg = allPages.find(p2 => p2.id === page_id);
      if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
    }
    // The stamp is in the page now; leaving the preview up would double it.
    _wmClearPreview();
    showToast(window.t('toast.watermark_stamped'), 'success');
  })
  .catch(err => showToast(err.message || String(err), 'error')));
}

// Watermark every page — a DOCUMENT-level command from the File menu, not a
// panel tool.  It rewrites every page in one pass, so it cannot join the
// per-page undo history and it clears that history rather than leaving entries
// that would restore one page to a pre-watermark state.  Both facts are in the
// confirmation, because neither is guessable and neither is reversible.
async function wmViewerApplyAll() {
  if (_blockedByRestriction()) return;
  if (!SESSION_ID || !allPages.length) {
    showToast(window.t('toast.open_a_document_first_to_use'));
    return;
  }
  // Arm the panel so the settings being applied are the ones on screen, and the
  // user can see a preview of them before confirming.
  if (_activeAnnotTool !== 'watermark') {
    if (rightCollapsed) toggleRightPanel();
    selectAnnotTool('watermark');
  }
  const p = _wmViewerParams();
  if (!p.text) { showToast(window.t('toast.enter_watermark_text_first'), 'error'); return; }

  const ok = await showConfirm(
    window.t('confirm.watermark_all_msg', { count: allPages.length, text: p.text }),
    window.t('confirm.watermark_all_title'),
    window.t('confirm.watermark_all_ok'));
  if (!ok) return;

  showLoading(window.t('toast.watermarking_every_page'));
  return _queueAnnotOp(() => _vFetch('/api/viewer/watermark_all', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id: SESSION_ID, watermark: p}),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);                 // the server cleared the history
    _wmClearPreview();
    (data.updated || []).forEach(u => {
      const pg = allPages.find(p2 => p2.id === u.id);
      if (pg && u.thumbnail) pg.thumbnail = u.thumbnail;
      _invalidateViewerPage(u.id);
    });
    renderThumbList();
    showToast(data.failed
      ? window.t('toast.watermark_all_partial', { failed: data.failed })
      : window.t('toast.watermark_all_done', { count: (data.updated || []).length }),
      data.failed ? 'error' : 'success');
  })
  .catch(err => showToast(err.message || String(err), 'error'))
  .finally(() => hideLoading()));
}

// ── The Pointer: edit the page's OWN text ───────────────────────────────────
//
// The gate, by design: text editing is only reachable with the Tools panel open
// AND this tool armed.  There is no separate "editing mode" and no modal panel
// — but a click on the page must not start editing text unless the user has
// deliberately asked for it, or people trying to select text for copying would
// find themselves rewriting the document.
//
// Elements load PER PAGE, on demand.  The extraction behind /api/viewer/
// page_elements runs OCR on a scanned page, so loading every page on screen
// would be ruinous on a long scan; only the page in view is loaded, and it
// reloads when the user scrolls to another one.
//
// Each edit is committed immediately — one request, one byte snapshot, one
// Ctrl+Z — rather than staged behind an Apply button.  That keeps one undo
// system instead of two, which was the biggest risk identified when this merge
// was planned, and it means the ids from the last load are stale afterwards:
// every successful edit reloads the element model.

let _etPage  = null;    // page_id the loaded elements belong to
let _etItems = [];      // the editable runs on that page
let _etSel   = null;    // id of the selected run
let _etEntry = null;    // {el, wrap, item} while the inline editor is open
let _etLoading = false;
// The runs come in the extraction's own frame, which is absolute user space:
// on a CROPPED page that is the display frame plus the CropBox origin.  The
// server says where that origin is (page_left / page_top); ignoring it drew
// every hit-area off by the crop and moved text twice as far as dragged.
let _etPageLeft = 0;
let _etPageTop  = null; // null = "same as the page height" (no offset)

function _etOff(st) {
  const oy = (_etPageTop == null || !st) ? 0 : _etPageTop - st.pageH;
  return { x: _etPageLeft || 0, y: Math.abs(oy) < 0.01 ? 0 : oy };
}

/** Screen box (px, relative to the page block) of an item-frame rectangle. */
function _etBoxPx(st, x1, y1, x2, y2) {
  const s = st.renderScale * zoomLevel, o = _etOff(st);
  return { left: (x1 - o.x) * s, top: (st.pageH - (y2 - o.y)) * s,
           width: (x2 - x1) * s, height: (y2 - y1) * s };
}

function _etActive() {
  // The tools panel must be OPEN, not merely the tool armed: collapsing the
  // panel is how the user puts the whole toolset away.
  return _activeAnnotTool === 'edittext' && !rightCollapsed;
}

function _etArm() {
  document.addEventListener('keydown', _etKey);
  // A canvas measures with a FALLBACK face until the webfont has loaded, and
  // the row/area editor wraps by measuring.  Ask for the bundled faces now so
  // they are there by the time anything is edited.
  try {
    if (document.fonts && document.fonts.load) {
      for (const f of ["12px 'PWCalibri'", "bold 12px 'PWCalibri'",
                       "12px 'PWArial'", "12px 'PWTimes'", "12px 'PWCourier'"]) {
        document.fonts.load(f).catch(() => {});
      }
    }
  } catch (_) {}
  document.addEventListener('mousedown', _etPageClick, true);
  _etLoadForCurrentPage();
}

/** A click on a page the Pointer is not on moves it there, and — once that
 *  page's text has loaded — selects the word that was clicked. */
function _etPageClick(e) {
  if (!_etActive() || e.button !== 0 || _etEntry) return;
  const t = e.target;
  const block = t && t.closest ? t.closest('.page-block') : null;
  if (!block || !block.id || !block.id.startsWith('page-block-')) return;
  const pid = block.id.slice('page-block-'.length);
  if (pid === _etPage) return;
  e.preventDefault();
  e.stopPropagation();
  _etPending = { pid, x: e.clientX, y: e.clientY };
  _etLoadPage(pid);
}

function _etServePendingClick(pid) {
  const P = _etPending;
  _etPending = null;
  if (!P || P.pid !== pid || !document.elementFromPoint) return;
  const el = document.elementFromPoint(P.x, P.y);
  const ov = document.getElementById('et-ov-' + pid);
  if (!el || !ov || el.parentNode !== ov) return;
  const idx = [...ov.children].indexOf(el);
  if (idx >= 0 && _etItems[idx]) _etSelect(_etItems[idx]);
}

function _etDisarm() {
  document.removeEventListener('keydown', _etKey);
  document.removeEventListener('mousedown', _etPageClick, true);
  _etWant = null; _etPending = null;
  _etCloseEntry();
  _etCancelBlock();
  _etHideCtx();
  _etPage = null; _etItems = []; _etSel = null;
  _etRenderOverlays();
}

/** The page's bytes changed under the Pointer (Undo/Redo, a rotate, a reload):
 *  every run id it holds is POSITIONAL (`txt_12`, `ocr_90`) and may now name a
 *  different run, so an edit through a stale hit-area could rewrite the wrong
 *  words.  Drop the model — and any editor or box open over it — and reload.
 *  *page_id* null means "whatever page it holds". */
function _etInvalidate(page_id, reload = true) {
  if (page_id && _etPage !== page_id) return;
  _etCloseEntry();
  _etCancelBlock();
  _etHideCtx();
  _etPage = null; _etItems = []; _etSel = null;
  _etClearOverlays();
  if (!reload) { _etWant = null; _etPending = null; return; }
  if (_etActive()) _etLoadPage(_etWant || currentPageId);
}

function _etOverlayFor(page_id, make) {
  const block = document.getElementById('page-block-' + page_id);
  if (!block) return null;
  let ov = document.getElementById('et-ov-' + page_id);
  if (!ov && make) {
    ov = document.createElement('div');
    ov.className = 'page-edittext-overlay';
    ov.id = 'et-ov-' + page_id;
    block.appendChild(ov);
  }
  return ov;
}

function _etClearOverlays() {
  // Walk the blocks rather than trusting a stale id lookup: _buildPageBlockDOM
  // replaces a block's children wholesale, so an overlay can be detached and
  // still answer to getElementById until it is collected.
  _pageBlocks.forEach((st, _pid) => {
    const block = st && st.block;
    if (!block || !block.children) return;
    for (const c of [...block.children]) {
      // classList, NOT className: a page block also holds SVG overlays, and an
      // SVG element's className is an SVGAnimatedString with no string methods.
      if (c.classList && c.classList.contains('page-edittext-overlay')) {
        block.removeChild(c);
      }
    }
  });
}

function _etRenderOverlays() {
  _etClearOverlays();
  if (!_etActive() || !_etPage) return;
  const st = _pageBlocks.get(_etPage);
  if (!st?.rendered) return;
  const ov = _etOverlayFor(_etPage, true);
  if (!ov) return;
  ov.style.cssText = `width:${Math.round(_logicalW(st) * zoomLevel)}px;` +
                     `height:${Math.round(_logicalH(st) * zoomLevel)}px;`;
  // Start empty: the row/area box re-renders on every drag step, and a node
  // that was detached but still reachable must not keep yesterday's children.
  ov.innerHTML = '';
  const inBlock = _etBlock ? new Set(_etBlockItems().map(i => i.id)) : null;
  for (const it of _etItems) {
    const d = document.createElement('div');
    d.className = 'et-run' + (it.id === _etSel ? ' sel' : '') +
                  (inBlock && inBlock.has(it.id) ? ' inblk' : '');
    const r = _etBoxPx(st, it.x, it.y, it.x2, it.y2);
    d.style.cssText =
      `left:${r.left.toFixed(1)}px;top:${r.top.toFixed(1)}px;` +
      `width:${r.width.toFixed(1)}px;height:${r.height.toFixed(1)}px;`;
    d.title = it.text;
    d.addEventListener('mousedown', (e) => _etGrab(e, it));
    d.addEventListener('dblclick', (e) => { e.preventDefault(); _etOpenEntry(it); });
    d.addEventListener('contextmenu', (e) => _etShowCtx(e, it));
    ov.appendChild(d);
  }
  // The row/area box sits on top of the runs, AFTER them, so a run's index in
  // ov.children is still its index in _etItems (_etSelect relies on that).
  if (_etBlock) _etDrawBlock(ov, st);
}

// The page the Pointer should be on.  Normally the page in view (it follows the
// scroll), but clicking text on ANOTHER visible page moves it there — with
// several pages on screen only the "current" one had hit-areas, so text on
// the others looked editable and wasn't (the "sometimes it works after
// scrolling" report).  It is still one page at a time: loading every visible
// page would OCR every visible scan.
let _etWant = null;
let _etPending = null;   // {pid, x, y}: a click that asked for another page
let _etReadImagesFor = null;   // page asked to "Read text in images" (v3.4)

async function _etLoadForCurrentPage() {
  return _etLoadPage(currentPageId);
}

async function _etLoadPage(pid) {
  if (!_etActive() || !SESSION_ID || !pid) return;
  _etWant = pid;
  if (_etLoading || _etPage === pid) return;
  const want = pid;
  _etLoading = true;
  _etSel = null;
  // A scanned page is OCR'd by this request — seconds on a slow machine, and
  // the first click on a word used to look ignored while it ran (v3.4).  The
  // server reports the OCR stages under a job id, so the same loading overlay
  // text selection uses shows them; a native page reports nothing and the
  // overlay never appears.  Arming the tool loads the page in view at once,
  // so the OCR happens when the user picks Edit text, not on their first click.
  const jobId    = (typeof newProgressId === 'function') ? newProgressId() : '';
  const stopPoll = (jobId && typeof startProgressPoll === 'function')
                   ? startProgressPoll(jobId) : () => {};
  const t0 = (typeof performance !== 'undefined') ? performance.now() : Date.now();
  try {
    const res = await _vFetch('/api/viewer/page_elements', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID, page_id: want, progress_id: jobId,
                            read_images: _etReadImagesFor === want || undefined}),
    });
    const data = await res.json();
    const askedImages = (_etReadImagesFor === want);
    if (askedImages) _etReadImagesFor = null;
    try {
      const t1 = (typeof performance !== 'undefined') ? performance.now() : Date.now();
      console.info(`[edit text] page ${want}: ${(data.items || []).length} runs in ${Math.round(t1 - t0)} ms`);
    } catch (_) {}
    if (data.error) throw apiErr(data);
    // The user may have scrolled (or clicked) on while this was in flight.
    if (want !== _etWant || !_etActive()) return;
    _etPage  = want;
    _etItems = data.items || [];
    _etPageLeft = +data.page_left || 0;
    _etPageTop  = (data.page_top == null) ? null : +data.page_top;
    _etBlock = null;             // a box drawn over the old ids means nothing now
    _etRenderOverlays();
    _etSelect(null);             // and the panel must not keep naming a stale run
    _etServePendingClick(want);
    _etShowReadImages(!!data.can_read_images);
    if (askedImages) {
      const n = +data.ocr_words || 0;
      showToast(n ? window.t('toast.read_images_done', { count: n })
                  : window.t('toast.read_images_none'), n ? 'success' : 'info');
    }
  } catch (err) {
    showToast(err.message || String(err), 'error');
  } finally {
    stopPoll();
    if (jobId && typeof hideLoading === 'function') hideLoading();
    _etLoading = false;
    // A page change that arrived mid-flight still needs serving.
    if (_etActive() && _etWant && _etPage !== _etWant) _etLoadPage(_etWant);
  }
}

// ── "Read text in images" (v3.4) ───────────────────────────────────────────
// The old Editor's Force OCR, done so it cannot lose anything: the page's own
// text stays exactly as it is, and OCR only ADDS the words found where there
// is no real text (pictures).  One request — the same page_elements load,
// asked to OCR — so it shows the same progress overlay and reloads the model.
function _etShowReadImages(on) {
  const b = document.getElementById('at-et-readimg');
  if (b) b.style.display = on ? '' : 'none';
}

function editTextReadImages() {
  const pid = _etPage || _etWant || currentPageId;
  if (!_etActive() || !pid) return;
  _etShowReadImages(false);
  _etReadImagesFor = pid;
  _etInvalidate(pid, false);
  _etLoadPage(pid);
}

function _etSelect(item) {
  _etSel = item ? item.id : null;
  // Re-style the EXISTING nodes; never rebuild the overlay here.  This runs on
  // MOUSEDOWN, and a rebuild replaces the very node the pointer is over, so the
  // browser sees the two halves of a double-click land on different elements
  // and never fires `dblclick` at all — "it goes yellow but I can't edit it".
  // The children are built from _etItems in order, which is what lets an index
  // stand in for a lookup (the drag preview relies on the same thing).
  const ov = document.getElementById('et-ov-' + _etPage);
  if (ov && ov.children) {
    for (let i = 0; i < ov.children.length; i++) {
      const c = ov.children[i], it = _etItems[i];
      if (!c.classList) continue;
      if (it && it.id === _etSel) c.classList.add('sel');
      else                       c.classList.remove('sel');
    }
  }
  const box = document.getElementById('at-et-selected');
  if (box) box.textContent = item ? item.text : '';
  _etFillStyle(item);
  const del = document.getElementById('at-et-delete');
  if (del) del.disabled = !item;
  const blk = document.getElementById('at-et-block');
  if (blk) blk.disabled = !item;
}

// ── move ────────────────────────────────────────────────────────────────────

let _etDrag = null;

function _etGrab(e, item) {
  if (e.button !== 0) return;
  e.preventDefault();
  e.stopPropagation();
  _etSelect(item);
  const st = _pageBlocks.get(_etPage);
  if (!st) return;
  _etDrag = { item, st, sx: e.clientX, sy: e.clientY, moved: false };
  document.addEventListener('mousemove', _etDragMove);
  document.addEventListener('mouseup',   _etDragEnd);
}

function _etDragMove(e) {
  const d = _etDrag;
  if (!d) return;
  const dx = e.clientX - d.sx, dy = e.clientY - d.sy;
  if (!d.moved && Math.abs(dx) < 3 && Math.abs(dy) < 3) return;
  d.moved = true;
  d.dx = dx; d.dy = dy;
  // Live feedback without a round trip: nudge the hit-area itself.  The
  // overlay is rebuilt from the server's answer on commit, so a transform is
  // enough and nothing has to be un-done if the drag is abandoned.
  const ov = document.getElementById('et-ov-' + _etPage);
  if (ov && ov.children && ov.children.length) {
    const idx = _etItems.findIndex(i => i.id === d.item.id);
    const el = ov.children[idx];
    if (el) el.style.transform = `translate(${dx}px, ${dy}px)`;
  }
}

function _etDragEnd() {
  document.removeEventListener('mousemove', _etDragMove);
  document.removeEventListener('mouseup',   _etDragEnd);
  const d = _etDrag; _etDrag = null;
  if (!d || !d.moved) return;          // a press is a selection, not a move
  const s = d.st.renderScale * zoomLevel, o = _etOff(d.st);
  // 'move' speaks the DISPLAY frame (the server adds the CropBox origin back).
  _etCommit(d.item.id, 'move',
            { x: d.item.x - o.x + d.dx / s, y: d.item.y - o.y - d.dy / s });
}

// ── inline text entry ───────────────────────────────────────────────────────

function _etCloseEntry() {
  if (_etEntry && _etEntry.wrap && _etEntry.wrap.parentNode) {
    _etEntry.wrap.parentNode.removeChild(_etEntry.wrap);
  }
  _etEntry = null;
  document.removeEventListener('mousedown', _etOutside, true);
}

function _etOutside(e) {
  if (!_etEntry) return;
  if (_etEntry.wrap.contains && _etEntry.wrap.contains(e.target)) return;
  // The style controls are part of the edit (v3.4): changing Bold or the size
  // while typing restyles the open editor rather than committing it.
  const props = document.getElementById('at-edittext-props');
  if (props && props.contains && props.contains(e.target)) return;
  _etCommitEntry();
}

/** True for a colour that would vanish on the editor's white background —
 *  white-on-band header text, for one.  OCR samples the real ink colour now,
 *  so the entry must not assume dark text: typing "GST" into a white header
 *  was invisible, white on white. */
function _etIsLight(hex) {
  const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(String(hex || ''));
  if (!m) return false;
  const [r, g, b] = [m[1], m[2], m[3]].map(v => parseInt(v, 16) / 255);
  return 0.299 * r + 0.587 * g + 0.114 * b > 0.6;
}

/** Paint an entry field in the run's own colour on a background it can be
 *  read against. */
function _etEntryColours(el, color) {
  const fg = color || '#000000';
  el.style.color = fg;
  el.style.caretColor = fg;
  el.style.background = _etIsLight(fg) ? '#2b2f36' : '#ffffff';
}

function _etMeasure(text, font) {
  if (!_ptMeasureCtx) _ptMeasureCtx = document.createElement('canvas').getContext('2d');
  _ptMeasureCtx.font = font;
  const m = _ptMeasureCtx.measureText(String(text || ''));
  return (m && m.width) || 0;
}

/** The run's EM size in points.  `size` is the measured cap/ink height and is
 *  ~70% of the em, so sizing the field from it made the box too short for
 *  the line and pushed what was typed out of view. */
function _etEm(item) {
  return +item.font_size || (+item.size || 8) * 1.35;
}

function _etOpenEntry(item) {
  _etCloseEntry();
  _etHideCtx();
  const st = _pageBlocks.get(_etPage);
  const block = document.getElementById('page-block-' + _etPage);
  if (!st?.rendered || !block) return;
  const s = st.renderScale * zoomLevel;
  const r = _etBoxPx(st, item.x, item.y, item.x2, item.y2);
  const fontPx = Math.max(9, _etEm(item) * s);
  const font = _ptFontCss(item.rl_font || 'Helvetica', fontPx);
  const h = Math.ceil(fontPx * 1.3) + 4;
  // 3.5px = the 1.5px border + 2px padding, so the first letter typed sits
  // where the run's first letter is.
  const PAD = 3.5;

  const wrap = document.createElement('div');
  wrap.className = 'et-entry';
  wrap.style.cssText =
    `left:${(r.left - PAD).toFixed(1)}px;` +
    `top:${(r.top + r.height / 2 - h / 2).toFixed(1)}px;` +
    `height:${h}px;`;
  const el = document.createElement('input');
  el.type = 'text';
  el.className = 'et-entry-input';
  el.value = item.text;
  el.style.font = font;
  _etEntryColours(el, item.color);
  el.setAttribute('spellcheck', 'false');
  // Exactly as wide as the words (never less than the run), growing as you
  // type.  The field used to take the <input>'s default ~20-character width.
  const fit = () => {
    const w = Math.max(r.width, _etMeasure(el.value, font)) + PAD * 2 + fontPx * 0.6;
    wrap.style.width = w.toFixed(1) + 'px';
  };
  fit();
  el.addEventListener('input', fit);
  wrap.appendChild(el);
  block.appendChild(wrap);
  _etEntry = { el, wrap, item };

  el.onkeydown = (e) => {
    if (e.key === 'Escape') { e.preventDefault(); _etCloseEntry(); return; }
    if (e.key === 'Enter')  { e.preventDefault(); _etCommitEntry(); }
  };
  if (el.focus) el.focus();
  if (el.select) el.select();
  document.addEventListener('mousedown', _etOutside, true);
}

function _etCommitEntry() {
  const E = _etEntry;
  if (!E) return;
  if (E.block) { _etCloseEntry(); return _etCommitBlock(E); }
  const next = E.el.value;
  const item = E.item;
  _etCloseEntry();
  // Text and style go in ONE request, so a retype-and-bold is one Ctrl+Z.
  const style = _etStyleFromPanel(item);
  // An unchanged editor commits nothing: re-injecting identical text would
  // still re-render the run in the app's font and cost an undo step for a
  // change the user never made.
  if (next === item.text && !Object.keys(style).length) return;
  _etReselectAfter(item, next);
  _etCommit(item.id, 'text', Object.assign({ text: next }, style));
}

// ── committing ──────────────────────────────────────────────────────────────

function _etCommit(id, op, extra) {
  const page_id = _etPage;
  // Say which words we mean: ids are positional, and the server refuses an id
  // that no longer holds this text rather than edit whatever it names now.
  const it = _etItems.find(i => i.id === id);
  const body = Object.assign({ session_id: SESSION_ID, page_id, id, op },
                             it ? { expect: it.text } : {}, extra || {});
  return _etPost('/api/viewer/edit_text', page_id, body);
}

/** One page-content rewrite: queued like every other mutation, then the page,
 *  its thumbnail, Undo and the element model are all brought up to date. */
function _etPost(url, page_id, body) {
  return _queueAnnotOp(() => _vFetch(url, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    // PDF does not reflow, so a replacement longer than the run it replaces is
    // condensed to fit the gap before the next word.  Mild condensing needs no
    // comment; being made SMALLER does, or the only clue is that the words came
    // out a different size from their neighbours.  And when even that was not
    // enough, say so plainly rather than leave the user to spot the overlap.
    if (data.too_long_for_space)  showToast(window.t('toast.text_too_long_for_space'), 'warn');
    else if (data.shrunk_to_fit)  showToast(window.t('toast.text_shrunk_to_fit'));
    if (data.only_covered) showToast(window.t('toast.text_only_covered'), 'error');
    vRefreshHistory(data);
    _invalidateViewerPage(page_id);
    if (data.thumbnail) {
      const pg = allPages.find(p => p.id === page_id);
      if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
    }
    // The page was rewritten, so every element id from the last load is stale.
    _etPage = null;
    return _etLoadPage(page_id).then(_etServeReselect);
  })
  .catch(err => {
    showToast(err.message || String(err), 'error');
    _etPage = null;
    return _etLoadPage(page_id).then(_etServeReselect);
  }));
}

function editTextDeleteSelected() {
  if (!_etSel) return;
  _etCommit(_etSel, 'delete', {});
  _etSel = null;
}

// ── the selected run's style in the panel (v3.4) ───────────────────────────
// The panel used to show only the words: Size stayed "—" and there was no font
// or weight at all, so nothing said what the run was set in or let it be
// changed.  Selecting a run now fills Font / Bold / Italic / Size / Colour from
// it; "Document font" means the PDF's own embedded font (the server re-uses
// it when it has every glyph needed), and picking a font or changing
// Bold/Italic sends a bundled face instead.

function _etStyleOf(item) {
  const rl   = String((item && item.rl_font) || '');
  const name = String((item && item.font) || '').toLowerCase();
  return {
    bold:   /bold|black|heavy/.test(rl.toLowerCase()) || /bold|black|heavy/.test(name),
    italic: /italic|oblique/.test(rl.toLowerCase()) || /italic|oblique/.test(name),
  };
}

/** Bundled family for a run's mapped rl_font ('Arial-Bold' → 'Arial'). */
function _etFamilyOf(rl) {
  const base = String(rl || '').split('-')[0];
  if (['Calibri', 'Arial', 'TimesNR', 'CourierNew'].includes(base)) return base;
  if (/^times/i.test(base)) return 'TimesNR';
  if (/^courier/i.test(base)) return 'CourierNew';
  return 'Arial';                       // Helvetica and anything unmapped
}

function _etFillStyle(item) {
  const doc = document.getElementById('at-et-font-doc');
  if (doc) {
    const nm = item && item.font ? String(item.font).replace(/^[A-Z]{6}\+/, '') : '';
    // An OCR'd word has no font of its own; say which face was matched to it
    // (pdf/font_guess.py) rather than pretend it is the document's font.
    const isOcr = !!(item && String(item.id || '').startsWith('ocr'));
    const FAM = { Calibri: 'Calibri', Arial: 'Arial', TimesNR: 'Times New Roman',
                  CourierNew: 'Courier New' };
    const matched = isOcr ? (FAM[_etFamilyOf(item.rl_font)] || '') : '';
    doc.textContent = matched ? window.t('at_edittext_props.font_matched', { name: matched })
                    : nm ? window.t('at_edittext_props.font_doc_named', { name: nm })
                         : window.t('at_edittext_props.font_doc');
  }
  const f = document.getElementById('at-et-font');
  if (f) f.value = '';
  const st = _etStyleOf(item);
  const b = document.getElementById('at-et-bold');   if (b) b.checked = !!(item && st.bold);
  const i = document.getElementById('at-et-italic'); if (i) i.checked = !!(item && st.italic);
  const sz = document.getElementById('at-et-size');
  if (sz) {
    const em = item ? (+item.font_size || 0) : 0;
    sz.value = em > 0 ? String(Math.round(em * 10) / 10) : '';
  }
  const c = document.getElementById('at-et-color');
  if (c && item && /^#[0-9a-f]{6}$/i.test(item.color || '')) c.value = item.color;
}

/** rl_font to request, or undefined to keep the document's own font. */
function _etChosenFont(item) {
  const fam  = _ctlVal('at-et-font', '');
  const bold = !!document.getElementById('at-et-bold')?.checked;
  const ital = !!document.getElementById('at-et-italic')?.checked;
  const st   = _etStyleOf(item);
  if (!fam && bold === st.bold && ital === st.italic) return undefined;
  const base = fam || _etFamilyOf(item && item.rl_font);
  return base + (bold && ital ? '-BoldItalic' : bold ? '-Bold' : ital ? '-Italic' : '');
}

/** Only what the panel CHANGES relative to the run: an untouched Size or
 *  Colour must not be sent, or every restyle would also "set" them (and a
 *  rounded size would nudge the text). */
function _etStyleFromPanel(item) {
  const out = {};
  if (!item) return out;
  const rl = _etChosenFont(item);
  if (rl) out.rl_font = rl;
  const sz = parseFloat(_ctlVal('at-et-size', ''));
  const cur = Math.round((+item.font_size || 0) * 10) / 10;
  if (sz > 0 && Math.abs(sz - cur) > 0.05) out.size = sz;
  const col = String(_ctlVal('at-et-color', '') || '').toLowerCase();
  if (/^#[0-9a-f]{6}$/.test(col) && col !== String(item.color || '#000000').toLowerCase()) {
    out.color = col;
  }
  return out;
}

// After a rewrite every id is new; select the run that replaced this one so
// the panel keeps showing it (and a second change applies to the NEW run).
let _etReselect = null;
function _etReselectAfter(item, text) {
  _etReselect = item ? { x: (item.x + item.x2) / 2, y: (item.y + item.y2) / 2,
                         text: text != null ? text : item.text } : null;
}
function _etServeReselect() {
  const R = _etReselect;
  _etReselect = null;
  if (!R || !_etItems.length) return;
  let best = null, bd = Infinity;
  for (const it of _etItems) {
    if (it.text !== R.text) continue;
    const d = Math.hypot((it.x + it.x2) / 2 - R.x, (it.y + it.y2) / 2 - R.y);
    if (d < bd) { bd = d; best = it; }
  }
  if (best && bd < 30) _etSelect(best);
  // A control changed while that rewrite was in flight: put the user's
  // choices back (the reload refilled the panel from the run) and apply them
  // to the NEW run — its id is the only valid one now.
  const again = _etStyleAgain;
  _etStyleAgain = null;
  if (again && best && bd < 30) {
    const set = (id, k, v) => { const el = document.getElementById(id); if (el) el[k] = v; };
    set('at-et-font', 'value', again.font);
    set('at-et-bold', 'checked', again.bold);
    set('at-et-italic', 'checked', again.italic);
    set('at-et-size', 'value', again.size);
    set('at-et-color', 'value', again.color);
    editTextStyleChanged();
  }
}
let _etStyleAgain = null;

/** A Font / Bold / Italic / Size / Colour control changed (v3.4: they used to
 *  wait for an "Apply style" button, so changing the weight looked like it did
 *  nothing).  With the word open for typing, restyle the editor so you see
 *  what you will get — text and style commit together on Enter.  Otherwise
 *  restyle the selected run straight away. */
function editTextStyleChanged() {
  if (!_etActive()) return;
  const E = _etEntry;
  if (E && !E.block) {
    const item = E.item;
    const rl = _etChosenFont(item) || item.rl_font || 'Helvetica';
    const st = _pageBlocks.get(_etPage);
    const s  = st ? st.renderScale * zoomLevel : 1;
    const sz = parseFloat(_ctlVal('at-et-size', '')) || _etEm(item);
    E.el.style.font = _ptFontCss(rl, Math.max(9, sz * s));
    const col = _ctlVal('at-et-color', '');
    if (/^#[0-9a-f]{6}$/i.test(col)) _etEntryColours(E.el, col);
    try { E.el.dispatchEvent(new Event('input')); } catch (_) {}   // refit width
    if (E.el.focus) E.el.focus();
    return;
  }
  if (_etReselect) {           // a restyle is still being written
    _etStyleAgain = {
      font: _ctlVal('at-et-font', ''), size: _ctlVal('at-et-size', ''),
      color: _ctlVal('at-et-color', ''),
      bold: !!document.getElementById('at-et-bold')?.checked,
      italic: !!document.getElementById('at-et-italic')?.checked,
    };
    return;
  }
  if (!_etSel) return;
  const item = _etItems.find(i => i.id === _etSel);
  const style = _etStyleFromPanel(item);
  if (!Object.keys(style).length) return;
  _etReselectAfter(item);
  _etCommit(_etSel, 'style', style);
}

// Kept for anything still calling the old button's handler.
function editTextRestyleSelected() { editTextStyleChanged(); }

function _etKey(e) {
  if (!_etActive() || _etEntry) return;
  const t = e.target;
  if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' ||
            t.tagName === 'SELECT' || t.isContentEditable)) return;
  if (e.key === 'Escape') _etHideCtx();
  // While a row/area box is up, Enter and Escape belong to it.
  if (_etBlock) {
    if (e.key === 'Enter')  { e.preventDefault(); _etOpenBlockEntry(); }
    if (e.key === 'Escape') { e.preventDefault(); _etCancelBlock(); }
    return;
  }
  if ((e.key === 'Delete' || e.key === 'Backspace') && _etSel) {
    e.preventDefault(); editTextDeleteSelected(); return;
  }
  if (e.key === 'Enter' && _etSel) {
    const item = _etItems.find(i => i.id === _etSel);
    if (item) { e.preventDefault(); _etOpenEntry(item); }
  }
}

// ── right-click menu on a run ───────────────────────────────────────────────

let _etCtxItem = null;

function _etShowCtx(e, item) {
  e.preventDefault();
  e.stopPropagation();          // not the viewer's own tool menu
  if (_etEntry) _etCommitEntry();
  _etSelect(item);
  _etCtxItem = item;
  const menu = document.getElementById('et-ctx-menu');
  if (!menu) return;
  menu.style.display = 'block';
  const mw = menu.offsetWidth || 200, mh = menu.offsetHeight || 120;
  menu.style.left = Math.min(e.clientX, window.innerWidth  - mw - 8) + 'px';
  menu.style.top  = Math.min(e.clientY, window.innerHeight - mh - 8) + 'px';
  document.addEventListener('mousedown', _etCtxOutside, true);
}

function _etHideCtx() {
  const menu = document.getElementById('et-ctx-menu');
  if (menu) menu.style.display = 'none';
  document.removeEventListener('mousedown', _etCtxOutside, true);
}

function _etCtxOutside(e) {
  const menu = document.getElementById('et-ctx-menu');
  if (menu && menu.contains && menu.contains(e.target)) return;
  _etHideCtx();
}

function etCtxEdit()   { const it = _etCtxItem; _etHideCtx(); if (it) _etOpenEntry(it); }
function etCtxBlock()  { const it = _etCtxItem; _etHideCtx(); if (it) _etStartBlock(it); }
function etCtxDelete() { const it = _etCtxItem; _etHideCtx(); if (it) { _etSelect(it); editTextDeleteSelected(); } }

// ── editing a row, or an area spanning rows, as one block ───────────────────
//
// v2.24's editor had this as "Merge row" and the merge into the viewer lost
// it: select a word, ask for its row, and an adjustable box appears around the
// words on that line.  Drag the box or its handles to take words in or leave
// them out — across as many rows as you like — then edit the whole lot as one
// paragraph.  The server replaces those runs with ONE wrapped block of text
// (/api/viewer/edit_block), which is one Ctrl+Z.
//
// The box is kept in the ITEM frame (PDF y-up, the same frame as _etItems),
// because that is what the server's apply step takes the replaced words in.

let _etBlock = null;    // {x1, y1, x2, y2} while the box is up
let _etBlockDrag = null;

/** The x-contiguous run of words on *item*'s line: the seed for the box.
 *  A gap much wider than a word space is a jump to another column, so a label
 *  and a far right-aligned value on the same baseline stay apart. */
function _etRowRun(item) {
  const h = Math.max(1, item.y2 - item.y);
  const cy = (item.y + item.y2) / 2;
  const line = _etItems
    .filter(t => Math.abs((t.y + t.y2) / 2 - cy) <= h * 0.6)
    .sort((a, b) => a.x - b.x);
  const gap = h * 2.2;
  let i = line.findIndex(t => t.id === item.id);
  if (i < 0) return [item];
  let lo = i, hi = i;
  while (lo > 0 && line[lo].x - line[lo - 1].x2 <= gap) lo--;
  while (hi < line.length - 1 && line[hi + 1].x - line[hi].x2 <= gap) hi++;
  return line.slice(lo, hi + 1);
}

/** Runs whose centre is inside the box, in reading order. */
function _etBlockItems() {
  const b = _etBlock;
  if (!b) return [];
  const inside = _etItems.filter(t => {
    const cx = (t.x + t.x2) / 2, cy = (t.y + t.y2) / 2;
    return cx >= b.x1 && cx <= b.x2 && cy >= b.y1 && cy <= b.y2;
  });
  const hs = inside.map(t => Math.max(1, t.y2 - t.y)).sort((a, c) => a - c);
  const band = (hs[Math.floor(hs.length / 2)] || 8) * 0.6;
  return inside.sort((a, c) => {
    const dy = (c.y + c.y2) / 2 - (a.y + a.y2) / 2;     // higher on the page first
    return Math.abs(dy) > band ? dy : a.x - c.x;
  });
}

function _etBlockText(items) {
  return items.map(t => t.text).join(' ').replace(/\s+/g, ' ').trim();
}

function _etStartBlock(item) {
  _etCloseEntry();
  const seed = _etRowRun(item || _etItems.find(i => i.id === _etSel));
  if (!seed.length || !seed[0]) {
    showToast(window.t('toast.select_a_text_word_first'), 'error');
    return;
  }
  const pad = 2;
  _etBlock = {
    x1: Math.min(...seed.map(t => t.x))  - pad, y1: Math.min(...seed.map(t => t.y))  - pad,
    x2: Math.max(...seed.map(t => t.x2)) + pad, y2: Math.max(...seed.map(t => t.y2)) + pad,
  };
  _etRenderOverlays();
}

function editTextBlockSelected() {
  const it = _etItems.find(i => i.id === _etSel);
  if (it) _etStartBlock(it);
}

function _etCancelBlock() {
  _etBlockDrag = null;
  document.removeEventListener('mousemove', _etBlockDragMove);
  document.removeEventListener('mouseup',   _etBlockDragEnd);
  document.removeEventListener('mousedown', _etBlockOutside, true);
  if (!_etBlock) return;
  _etBlock = null;
  _etRenderOverlays();
}

function _etBlockOutside(e) {
  if (!_etBlock) return;
  const ov = document.getElementById('et-ov-' + _etPage);
  const el = ov && ov.querySelector ? ov.querySelector('.et-block') : null;
  const hint = ov && ov.querySelector ? ov.querySelector('.et-block-hint') : null;
  if ((el && el.contains && el.contains(e.target)) ||
      (hint && hint.contains && hint.contains(e.target))) return;
  if (_etEntry && _etEntry.wrap.contains && _etEntry.wrap.contains(e.target)) return;
  _etCancelBlock();
}

const _ET_HANDLES = ['nw', 'n', 'ne', 'e', 'se', 's', 'sw', 'w'];

function _etDrawBlock(ov, st) {
  const b = _etBlock;
  const r = _etBoxPx(st, b.x1, b.y1, b.x2, b.y2);
  const box = document.createElement('div');
  box.className = 'et-block';
  box.style.cssText = `left:${r.left.toFixed(1)}px;top:${r.top.toFixed(1)}px;` +
                      `width:${r.width.toFixed(1)}px;height:${r.height.toFixed(1)}px;`;
  box.addEventListener('mousedown', (e) => _etBlockGrab(e, null));
  box.addEventListener('dblclick', (e) => { e.preventDefault(); _etOpenBlockEntry(); });
  for (const k of _ET_HANDLES) {
    const hd = document.createElement('div');
    hd.className = 'et-bh et-bh-' + k;
    hd.addEventListener('mousedown', (e) => _etBlockGrab(e, k));
    box.appendChild(hd);
  }
  ov.appendChild(box);

  // Say what will be edited, and how — above the box, or below it near the top.
  const items = _etBlockItems();
  const hint = document.createElement('div');
  hint.className = 'et-block-hint';
  const pv = document.createElement('div');
  pv.className = 'et-block-preview';
  pv.textContent = _etBlockText(items) || window.t('toast.no_text_inside_the_box');
  const how = document.createElement('div');
  how.className = 'et-block-how';
  how.textContent = window.t('et_block.hint');
  hint.appendChild(pv);
  hint.appendChild(how);
  hint.style.cssText = `left:${r.left.toFixed(1)}px;` +
    (r.top > 60 ? `bottom:${(ov.offsetHeight || Math.round(_logicalH(st) * zoomLevel)) - r.top + 6}px;`
                : `top:${(r.top + r.height + 6).toFixed(1)}px;`);
  ov.appendChild(hint);

  document.removeEventListener('mousedown', _etBlockOutside, true);
  document.addEventListener('mousedown', _etBlockOutside, true);
}

function _etBlockGrab(e, handle) {
  if (e.button !== 0) return;
  e.preventDefault();
  e.stopPropagation();
  _etBlockDrag = { handle, sx: e.clientX, sy: e.clientY, orig: Object.assign({}, _etBlock) };
  document.addEventListener('mousemove', _etBlockDragMove);
  document.addEventListener('mouseup',   _etBlockDragEnd);
}

function _etBlockDragMove(e) {
  const d = _etBlockDrag;
  const st = _pageBlocks.get(_etPage);
  if (!d || !st) return;
  const s = st.renderScale * zoomLevel;
  const dx = (e.clientX - d.sx) / s, dy = -(e.clientY - d.sy) / s;   // PDF y is up
  const o = d.orig;
  let { x1, y1, x2, y2 } = o;
  if (!d.handle) { x1 += dx; x2 += dx; y1 += dy; y2 += dy; }
  else {
    if (d.handle.includes('w')) x1 = o.x1 + dx;
    if (d.handle.includes('e')) x2 = o.x2 + dx;
    if (d.handle.includes('n')) y2 = o.y2 + dy;           // north = top = larger y
    if (d.handle.includes('s')) y1 = o.y1 + dy;
  }
  _etBlock = { x1: Math.min(x1, x2), x2: Math.max(x1, x2),
               y1: Math.min(y1, y2), y2: Math.max(y1, y2) };
  _etRenderOverlays();
}

function _etBlockDragEnd() {
  _etBlockDrag = null;
  document.removeEventListener('mousemove', _etBlockDragMove);
  document.removeEventListener('mouseup',   _etBlockDragEnd);
}

/** *items* split into rows (top of the page first), each left to right. */
function _etRows(items) {
  const hs = items.map(t => Math.max(1, t.y2 - t.y)).sort((a, b) => a - b);
  const band = (hs[Math.floor(hs.length / 2)] || 8) * 0.6;
  const rows = [];
  for (const t of [...items].sort((a, b) => b.y2 - a.y2)) {
    const row = rows.find(r => Math.abs(r[0].y2 - t.y2) <= band);
    if (row) row.push(t); else rows.push([t]);
  }
  return rows.map(r => r.sort((a, b) => a.x - b.x));
}

/** Median distance between the tops of successive rows, in points, or null
 *  for a single row — the same measure the server uses for the block. */
function _etRowPitch(items) {
  const hs = items.map(t => Math.max(1, t.y2 - t.y)).sort((a, b) => a - b);
  const band = (hs[Math.floor(hs.length / 2)] || 8) * 0.6;
  const tops = items.map(t => t.y2).sort((a, b) => b - a);
  const rows = [];
  for (const y of tops) {
    if (rows.length && rows[rows.length - 1][rows[rows.length - 1].length - 1] - y <= band) {
      rows[rows.length - 1].push(y);
    } else rows.push([y]);
  }
  if (rows.length < 2) return null;
  const means = rows.map(r => r.reduce((a, b) => a + b, 0) / r.length);
  const gaps = means.slice(1).map((m, i) => means[i] - m).sort((a, b) => a - b);
  return gaps[Math.floor(gaps.length / 2)];
}

/** How the captured rows were aligned: {align, x} with x the shared right
 *  edge or centre (item frame), or {align:'left', x:null}.  The same rule the
 *  server applies (viewer.py _block_alignment) — this copy only drives the
 *  preview, the server decides what is written. */
function _etAlign(items, em) {
  const rows = _etRows(items);
  if (rows.length < 2) return { align: 'left', x: null };
  const lefts   = rows.map(r => Math.min(...r.map(t => t.x)));
  const rights  = rows.map(r => Math.max(...r.map(t => t.x2)));
  const centres = lefts.map((l, i) => (l + rights[i]) / 2);
  const spread = v => Math.max(...v) - Math.min(...v);
  const cands = [
    { raw: spread(lefts),   bias: 0,   align: 'left',   x: null },
    { raw: spread(rights),  bias: 0.5, align: 'right',  x: Math.max(...rights) },
    { raw: spread(centres), bias: 0.5, align: 'center',
      x: centres.reduce((a, b) => a + b, 0) / centres.length },
  ].sort((a, b) => (a.raw + a.bias) - (b.raw + b.bias));
  return cands[0].raw > Math.max(2, em * 0.3) ? { align: 'left', x: null } : cands[0];
}

/** Scale *em* so the captured rows, re-set in *rl*, measure what they did on
 *  the page (mirrors the server's calibration; clamped to 0.85–1.05). */
function _etCalibratedEm(items, rl, em) {
  const ratios = [];
  for (const row of _etRows(items)) {
    const natural = _etMeasure(_etBlockText(row), _ptFontCss(rl, em));
    const span = Math.max(...row.map(t => t.x2)) - Math.min(...row.map(t => t.x));
    if (natural > 1 && span > 1) ratios.push(span / natural);
  }
  if (!ratios.length) return em;
  ratios.sort((a, b) => a - b);
  return em * Math.max(0.85, Math.min(1.05, ratios[Math.floor(ratios.length / 2)]));
}

function _etMode(items, key, dflt) {
  const c = {};
  for (const t of items) { const v = t[key] || dflt; c[v] = (c[v] || 0) + 1; }
  return Object.keys(c).sort((a, b) => c[b] - c[a])[0] || dflt;
}

/** Open the paragraph editor over the box: the captured words as one text,
 *  in their own font, size and colour, wrapping where the result will. */
function _etOpenBlockEntry() {
  const items = _etBlockItems();
  if (!items.length) {
    showToast(window.t('toast.no_text_inside_the_box'), 'error');
    return;
  }
  const st = _pageBlocks.get(_etPage);
  const block = document.getElementById('page-block-' + _etPage);
  if (!st?.rendered || !block) return;
  _etCloseEntry();
  const s = st.renderScale * zoomLevel;
  const b = Object.assign({}, _etBlock);
  const ems = items.map(_etEm).sort((a, c) => a - c);
  const rl = _etMode(items, 'rl_font', 'Helvetica');
  const em = _etCalibratedEm(items, rl, ems[Math.floor(ems.length / 2)]);
  const al = _etAlign(items, em);
  const color = _etMode(items, 'color', '#000000');
  const pitch = Math.max(em * 0.8, Math.min(em * 2.5, _etRowPitch(items) || em * 1.35));
  const multiRow = _etRowPitch(items) != null;
  // A single row grows to the right as it is edited, up to the page margin, and
  // only then wraps; several rows stay a paragraph.  Its width is the box — but
  // never narrower than the widest ORIGINAL row set in our font: the box hugs
  // the scanned glyphs, and re-set at the estimated em a row can come out a
  // hair wider than its own footprint, which wrapped a two-line header cell
  // ("Unit Price / Excl. VAT") into three before a single letter was changed.
  const o = _etOff(st);
  const pageRight = o.x + st.pageW - 4;
  const emFont = _ptFontCss(rl, em);
  const widestRow = Math.max(0, ..._etRows(items).map(
    row => _etMeasure(_etBlockText(row), emFont)));
  const wrapW = multiRow ? Math.max(b.x2 - b.x1, widestRow + 1)
                         : Math.max(b.x2 - b.x1, pageRight - b.x1);
  const fontPx = Math.max(9, em * s);
  const font = _ptFontCss(rl, fontPx);
  const r = _etBoxPx(st, b.x1, b.y1, b.x2, b.y2);
  const PAD = 3.5;

  const wrap = document.createElement('div');
  wrap.className = 'et-entry et-entry-block';
  const el = document.createElement('textarea');
  el.className = 'et-entry-input';
  el.value = _etBlockText(items);
  el.style.font = font;
  el.style.lineHeight = (pitch * s).toFixed(1) + 'px';
  el.style.textAlign = al.align;
  _etEntryColours(el, color);
  el.setAttribute('spellcheck', 'false');
  const fit = () => {
    const widest = Math.max(...String(el.value).split('\n').map(l => _etMeasure(l, font)));
    // The text area wraps where the committed block will: at wrapW.
    const wPx = multiRow ? wrapW * s
                         : Math.min(wrapW * s, Math.max(r.width, widest + fontPx * 0.6));
    const nLines = _ptWrap(el.value, _ptFontCss(rl, em), wrapW).length;
    // Hang the field off the rows' shared edge, so the preview lines up
    // where the committed block will.
    let left = r.left;
    if (al.x != null) {
      const ax = _etBoxPx(st, al.x, b.y1, al.x, b.y2).left;
      left = al.align === 'right' ? ax - wPx : ax - wPx / 2;
    }
    wrap.style.cssText =
      `left:${(left - PAD).toFixed(1)}px;top:${(r.top - PAD).toFixed(1)}px;` +
      `width:${(wPx + PAD * 2).toFixed(1)}px;` +
      `height:${(Math.max(1, nLines) * pitch * s + PAD * 2 + 4).toFixed(1)}px;`;
  };
  fit();
  el.addEventListener('input', fit);
  wrap.appendChild(el);
  block.appendChild(wrap);
  const original = el.value;
  _etEntry = { el, wrap, item: null, block: { items, b, rl, em, wrapW, original } };

  el.onkeydown = (e) => {
    if (e.key === 'Escape') { e.preventDefault(); _etCloseEntry(); _etCancelBlock(); return; }
    // Enter finishes, like the one-word editor; Shift+Enter starts a new line.
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); _etCommitEntry(); }
  };
  if (el.focus) el.focus();
  if (el.select) el.select();
  document.addEventListener('mousedown', _etOutside, true);
}

function _etCommitBlock(E) {
  const { items, b, rl, em, wrapW, original } = E.block;
  const text = String(E.el.value || '').replace(/[ \t]+/g, ' ').trim();
  _etCancelBlock();
  if (text === original) return;             // an unchanged editor commits nothing
  // Wrapped HERE, with the face the server embeds, for the same reason as
  // Add text's box: only the client can measure what it previews.
  const lines = text ? _ptWrap(text, _ptFontCss(rl, em), wrapW) : [];
  const widest = Math.max(0, ...lines.map(l => _etMeasure(l, _ptFontCss(rl, em))));
  const box = { x1: b.x1, y1: b.y1, y2: b.y2, x2: Math.max(b.x2, b.x1 + widest + 2) };
  _etSel = null;
  return _etPost('/api/viewer/edit_block', _etPage, {
    session_id: SESSION_ID, page_id: _etPage,
    ids: items.map(t => t.id), expect: items.map(t => t.text), text, lines, box,
  });
}

// ── Add text: stamp real text into the page ─────────────────────────────────
//
// NOT the annotation Text tool.  That one lays a FreeText object on top of the
// page which can be selected and deleted afterwards; this writes into the page
// content, where it is indistinguishable from the document's own text.  The
// panel groups them apart and names them differently for exactly that reason.
//
// One tool (Add text), two shapes, one endpoint:
//   click — type one line, Enter to place.
//   drag  — a box: type, Ctrl+Enter to place; the text is wrapped to the box
//           HERE, because only the client can measure the font it is
//           previewing with.
//
// Clicking away commits; only Escape discards.  That is the rule every other
// text entry in this app follows (CLAUDE.md, "Editor text entry"), and it is
// how people expect to finish an edit.

let _ptEntry = null;   // {kind, page_id, st, el, wrap, geom, done}

function _ptParams() {
  return {
    size:    parseFloat(_ctlVal('at-pt-size', '12')) || 12,
    color:   _ctlVal('at-pt-color', '#000000') || '#000000',
    rl_font: _ctlVal('at-pt-font', 'Helvetica') || 'Helvetica',
  };
}

/** Measure-only canvas: the viewer must not borrow the editor's, which only
 *  exists once the editor panel has been opened. */
let _ptMeasureCtx = null;
function _ptWrap(text, fontStr, maxPx) {
  if (!_ptMeasureCtx) {
    _ptMeasureCtx = document.createElement('canvas').getContext('2d');
  }
  const ctx2 = _ptMeasureCtx;
  ctx2.font = fontStr;
  const out = [];
  for (const para of String(text || '').split('\n')) {
    let line = '';
    for (const word of para.split(' ')) {
      const test = line ? line + ' ' + word : word;
      if (ctx2.measureText(test).width > maxPx && line) { out.push(line); line = word; }
      else line = test;
    }
    out.push(line);
  }
  return out;
}

function _ptFontCss(rl, sizePx) {
  const l = String(rl || '').toLowerCase();
  const weight = l.includes('bold') ? 'bold' : 'normal';
  const style  = (l.includes('italic') || l.includes('oblique')) ? 'italic' : 'normal';
  // The bundled faces first — the SAME fonts the server embeds (viewer.css
  // declares them), so what is measured and previewed here is what lands.
  // The editor's cssFontFor did this; the viewer's copy fell back to Helvetica
  // for Calibri, which is noticeably wider and wrapped text boxes early.
  const family = l.startsWith('calibri')    ? "'PWCalibri',sans-serif"
               : l.startsWith('arial')      ? "'PWArial',Arial,sans-serif"
               : l.startsWith('timesnr')    ? "'PWTimes','Times New Roman',serif"
               : l.startsWith('couriernew') ? "'PWCourier','Courier New',monospace"
               : l.includes('times') || l.includes('roman') ? 'Times New Roman,serif'
               : l.includes('courier') ? 'Courier New,monospace'
               : 'Helvetica,Arial,sans-serif';
  return `${style} ${weight} ${sizePx}px ${family}`;
}

function _ptCancelEntry() {
  if (_ptEntry && _ptEntry.wrap && _ptEntry.wrap.parentNode) {
    _ptEntry.wrap.parentNode.removeChild(_ptEntry.wrap);
  }
  _ptEntry = null;
  document.removeEventListener('mousedown', _ptOutside, true);
}

function _ptOutside(e) {
  if (!_ptEntry) return;
  if (_ptEntry.wrap.contains && _ptEntry.wrap.contains(e.target)) return;
  // The style controls are outside the overlay — adjusting them mid-edit must
  // not count as clicking away.
  const panel = document.getElementById('at-pagetext-props');
  if (panel && panel.contains && panel.contains(e.target)) return;
  _ptCommit();
}

function _ptBeginEntry(kind, page_id, st, block, cssRect, geom) {
  _ptCancelEntry();
  const p = _ptParams();
  const sizePx = p.size * st.renderScale * zoomLevel;

  const wrap = document.createElement('div');
  wrap.className = 'pt-entry';
  wrap.style.cssText =
    `left:${cssRect.x}px;top:${cssRect.y}px;` +
    `width:${cssRect.w}px;height:${cssRect.h}px;`;

  const el = document.createElement(kind === 'box' ? 'textarea' : 'input');
  if (kind !== 'box') el.type = 'text';
  el.className = 'pt-entry-input';
  el.style.font      = _ptFontCss(p.rl_font, sizePx);
  el.style.fontSize  = sizePx + 'px';
  el.style.color     = p.color;
  el.style.lineHeight = kind === 'box' ? '1.35' : '';
  el.setAttribute('spellcheck', 'false');
  wrap.appendChild(el);
  block.appendChild(wrap);

  _ptEntry = { kind, page_id, st, el, wrap, geom, done: false };

  el.onkeydown = (e) => {
    if (e.key === 'Escape') { e.preventDefault(); _ptCancelEntry(); return; }
    if (e.key === 'Enter') {
      if (kind === 'box' ? (e.ctrlKey || e.metaKey) : true) {
        e.preventDefault();
        _ptCommit();
      }
    }
  };
  if (el.focus) el.focus();
  document.addEventListener('mousedown', _ptOutside, true);
}

/** Add text, clicked: a one-line entry whose baseline is where you clicked. */
function _ptOpenLine(page_id, st, block, xPx, yPx) {
  const s = st.renderScale * zoomLevel;
  const p = _ptParams();
  const sizePx = p.size * s;
  const boxH = Math.round(sizePx * 1.6 + 8);
  const boxW = 320;
  const top  = Math.max(0, Math.round(yPx - boxH / 2));
  // Match the editor's baseline correction: the input centres text vertically,
  // but the PDF draws from the alphabetic baseline, ~20% of the size lower.
  const baselinePx = top + Math.round(boxH / 2) + Math.round(sizePx * 0.2);
  _ptBeginEntry('line', page_id, st, block,
                { x: xPx, y: top, w: boxW, h: boxH },
                { x: xPx / s, y: st.pageH - baselinePx / s });
}

/** Add text, dragged: the drag gives the box; x,y is its TOP-LEFT in page points. */
function _ptOpenBox(page_id, rect) {
  const st = _pageBlocks.get(page_id);
  const block = document.getElementById('page-block-' + page_id);
  if (!st?.rendered || !block) return;
  const s = st.renderScale * zoomLevel;
  _ptBeginEntry('box', page_id, st, block,
                { x: rect.x1 * s, y: (st.pageH - rect.y2) * s,
                  w: (rect.x2 - rect.x1) * s, h: (rect.y2 - rect.y1) * s },
                { x: rect.x1, y: rect.y2,
                  boxW: rect.x2 - rect.x1, boxH: rect.y2 - rect.y1 });
}

function _ptCommit() {
  const E = _ptEntry;
  if (!E || E.done) return;
  E.done = true;
  const text = (E.el.value || '').trim();
  const p = _ptParams();
  const { page_id, geom } = E;
  _ptCancelEntry();
  if (!text) return;               // nothing typed — not an edit

  const item = { text, size: p.size, color: p.color, rl_font: p.rl_font,
                 x: geom.x, y: geom.y };
  if (E.kind === 'box') {
    const s = E.st.renderScale * zoomLevel;
    item.multiline = true;
    item.boxW = geom.boxW;
    item.boxH = geom.boxH;
    // Wrap to the box in the same units the backend will lay the lines out in.
    item.lines = _ptWrap(text, _ptFontCss(p.rl_font, p.size * s),
                         geom.boxW * s - 6);
  }
  return _ptSend(page_id, item);
}

function _ptSend(page_id, item) {
  return _queueAnnotOp(() => _vFetch('/api/viewer/add_text', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id: SESSION_ID, page_id, item}),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    _invalidateViewerPage(page_id);
    if (data.thumbnail) {
      const pg = allPages.find(p2 => p2.id === page_id);
      if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
    }
    showToast(window.t('toast.text_placed'), 'success');
  })
  .catch(err => showToast(err.message || String(err), 'error')));
}

// ── Crop: set the page's CropBox ────────────────────────────────────────────
//
// The only page tool that changes the page's SIZE, which is the whole of its
// extra complexity.  Everything that describes a page's dimensions has to be
// updated together — the page-list metadata the opening zoom is fitted to, and
// the per-block state the overlays are positioned against — or the page is laid
// out at the size it used to be.
//
// The block itself needs no help: it has no explicit height (buildPageColumn
// sizes a placeholder, _buildPageBlockDOM then replaces the block's contents
// wholesale), so it reflows to whatever the new canvas measures.

function _applyPageSize(page_id, w, h) {
  if (!w || !h) return;
  const pg = allPages.find(p => p.id === page_id);
  if (pg) { pg.width_pts = w; pg.height_pts = h; }
  const st = _pageBlocks.get(page_id);
  if (st) { st.pageW = w; st.pageH = h; }
  if (page_id === currentPageId) { pageW = w; pageH = h; }
  // A page that shrank may no longer be the widest in the document, and one
  // that grew may now exceed the zoom the document was fitted to.
  if (typeof _docWidestWidthPts === 'function') {
    _fitWidestPts = Math.max(w, _docWidestWidthPts());
  }
}

function _cropApply(page_id, rect) {
  return _cropRequest({ session_id: SESSION_ID, page_id,
                        remove: !!(document.getElementById('at-crop-remove') || {}).checked,
                        rect: { x: rect.x1, y: rect.y1,
                                x2: rect.x2, y2: rect.y2 } },
                      window.t('toast.crop_applied'));
}

function clearViewerCrop() {
  if (!SESSION_ID || !currentPageId) return;
  return _cropRequest({ session_id: SESSION_ID, page_id: currentPageId,
                        clear: true },
                      window.t('toast.crop_cleared'));
}

function _cropRequest(body, okMsg) {
  const page_id = body.page_id;
  return _queueAnnotOp(() => _vFetch('/api/viewer/crop', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    _applyPageSize(page_id, data.width_pts, data.height_pts);
    _invalidateViewerPage(page_id);
    if (data.thumbnail) {
      const pg = allPages.find(p => p.id === page_id);
      if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
    }
    // Removing what was cut off takes comments, links and fields with it.
    if (body.remove) _reloadPageObjects();
    if (data.left_outside) showToast(window.t('toast.crop_left_outside'), 'error');
    else showToast(okMsg, 'success');
  })
  .catch(err => showToast(err.message || String(err), 'error')));
}

// Comments, form fields and links again, after a rewrite that may have removed some.
function _reloadPageObjects() {
  hideAnnotTooltip();
  loadAllAnnotations();
  loadFormFields();
  loadAllLinks();
}

// Everything the screen shows of pages the server has just rewritten.
// data: a reply with `pages` [{id, thumbnail}] and the undo counts.
function _showRewritten(data) {
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
  vRefreshHistory(data);
  (data.pages || []).forEach(u => {
    const pg = allPages.find(p => p.id === u.id);
    if (pg && u.thumbnail) pg.thumbnail = u.thumbnail;
    _invalidateViewerPage(u.id);
    _etInvalidate(u.id);
  });
  renderThumbList();
  _reloadPageObjects();
}

// ── Redact: burn a box into the page ────────────────────────────────────────
//
// Destructive on the server (pdf/erase.py takes out the letters, picture pixels,
// drawn shapes, comments, links and fields, then checks), so it is NOT a draft and there is
// nothing to select afterwards.  It is still one Ctrl+Z, because the viewer's
// undo stack snapshots page bytes.
//
function _rxApply(page_id, rect) {
  return _queueAnnotOp(() => _vFetch('/api/viewer/redact', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      session_id: SESSION_ID, page_id,
      rect: { x: rect.x1, y: rect.y1, x2: rect.x2, y2: rect.y2 },
    }),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    _rxDone(data);
  })
  .catch(err => showToast(err.message || String(err), 'error')));
}

function _rxDone(data) {
  _showRewritten(data);
  if (data.flattened)  showToast(window.t('toast.redaction_flattened'), 'info');
  else if (data.notes) showToast(window.t('toast.redaction_applied_notes', { count: data.notes }), 'success');
  else                 showToast(window.t('toast.redaction_applied'), 'success');
}

function _ffDelete(page_id, field_id) {
  return _queueAnnotOp(() => _vFetch('/api/viewer/delete_form_field', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id: SESSION_ID, page_id, field_id}),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    _allFormFields[page_id] = (_allFormFields[page_id] || [])
      .filter(f => f.id !== field_id);
    _ffFillPanel();
    const st = _pageBlocks.get(page_id);
    if (st?.rendered) _populateFormOverlay(page_id, st);
  })
  .catch(err => showToast(err.message || String(err), 'error')));
}

async function loadFormFields() {
  if (!SESSION_ID) return;
  await _flushFF();        // values typed just before a tab change, either way
  try {
    const res  = await _vFetch('/api/viewer/form_fields', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_id: SESSION_ID})
    });
    const data = await res.json();
    _allFormFields = data.fields_by_page || {};
  } catch(_) {
    _allFormFields = {};
  }
  // Draw overlays on any already-rendered page blocks
  _pageBlocks.forEach((st, pid) => { if (st.rendered) _populateFormOverlay(pid, st); });
}
