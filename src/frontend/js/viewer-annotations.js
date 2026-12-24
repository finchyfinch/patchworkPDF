/* Drawing, editing and undoing annotations, stamps and signatures. */

// ── Select / edit / delete existing annotations (lift-to-draft) ──────────────
// Clicking a committed annotation (in pointer mode) re-opens it as a live draft
// using the same machinery as drawing: the original is removed from the page and
// the draft is committed afresh on click-away.  Delete removes it permanently.

async function loadEditableAnnots(page_id) {
  try {
    const res  = await _vFetch('/api/viewer/editable_annotations', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, page_id })
    });
    const data = await res.json();
    _editableAnnots[page_id] = data.annotations || [];
  } catch (_) { _editableAnnots[page_id] = []; }
  drawEditableHitAreas(page_id);
}

// Edit hit-areas are only "live" in pointer mode with no draw tool armed and no
// draft in progress — otherwise drawing/selection would conflict.
function _editSelectActive() {
  return viewerTool === 'pointer' && !_activeAnnotTool && !_draft;
}

function drawEditableHitAreas(page_id) {
  const st = _pageBlocks.get(page_id);
  if (!st || !st.editOv) return;
  const ov = st.editOv;
  while (ov.firstChild) ov.removeChild(ov.firstChild);
  ov.style.pointerEvents = 'none';        // root never blocks; child hit-areas opt-in
  const active = _editSelectActive();
  const list = _editableAnnots[page_id] || [];
  if (!list.length || !st.rendered) return;
  const scale = st.renderScale * zoomLevel, pageH = st.pageH;

  list.forEach(info => {
    // Text markup: one hit-area per line.  A press only NOTES the markup; the
    // marquee still starts underneath, and _onViewerMouseUp selects the markup
    // only if the press did not turn into a drag — so text that is already
    // highlighted can still be selected (and copied, or marked up again).
    if (info.tool === 'textmarkup') {
      (info.quads || []).forEach(q => {
        // Padded: a line of text at a low zoom is only a few pixels tall,
        // and an underline sits at its very bottom — an exact-fit target is
        // missed by a click a couple of pixels off.  At least 14px, centred.
        const lh  = (q[3] - q[1]) * scale;
        const hh  = Math.max(14, lh + 6);
        const hit = document.createElementNS(NS_SVG, 'rect');
        hit.setAttribute('class', 'tm-hit');
        hit.setAttribute('x', q[0] * scale - 2);
        hit.setAttribute('y', (pageH - q[3]) * scale - (hh - lh) / 2);
        hit.setAttribute('width', (q[2] - q[0]) * scale + 4);
        hit.setAttribute('height', hh);
        hit.setAttribute('fill', 'transparent');
        hit.style.pointerEvents = active ? 'all' : 'none';
        hit.style.cursor = 'pointer';
        hit.addEventListener('mousedown', () => {
          if (_editSelectActive()) _tmPending = { info, page_id };
        });
        ov.appendChild(hit);
      });
      return;
    }
    // Comments (sticky notes + comment-list FreeText) keep their text/author
    // popup — only non-comment markup uses lift-to-draft editing.
    if (info.tool === 'sticky') return;
    if (info.tool === 'text' && info.is_comment) return;
    let el;
    if ((info.tool === 'polygon' && info.vertices) || (info.tool === 'pen' && info.strokes)) {
      const lists = info.tool === 'pen' ? info.strokes : [info.vertices];
      el = document.createElementNS(NS_SVG, 'path');
      el.setAttribute('d', lists.map(fl => {
        const pts = [];
        for (let i = 0; i + 1 < fl.length; i += 2) pts.push((fl[i] * scale) + ',' + ((pageH - fl[i + 1]) * scale));
        return 'M' + pts.join(' L') + (info.tool === 'polygon' && info.closed ? ' Z' : '');
      }).join(' '));
      el.setAttribute('stroke', 'transparent');
      el.setAttribute('stroke-width', Math.max(10, (info.border_width || 1) * scale + 6));
      el.setAttribute('fill', info.tool === 'polygon' && info.closed ? 'transparent' : 'none');
    } else if (_isLineTool(info.tool)) {
      if (!info.line) return;
      const [x1, y1, x2, y2] = info.line;
      el = document.createElementNS(NS_SVG, 'line');
      el.setAttribute('x1', x1 * scale); el.setAttribute('y1', (pageH - y1) * scale);
      el.setAttribute('x2', x2 * scale); el.setAttribute('y2', (pageH - y2) * scale);
      el.setAttribute('stroke', 'transparent');
      el.setAttribute('stroke-width', '10');
    } else {
      if (!info.rect) return;
      const r = info.rect;
      const rx1 = Math.min(r[0], r[2]), ry1 = Math.min(r[1], r[3]);
      const rx2 = Math.max(r[0], r[2]), ry2 = Math.max(r[1], r[3]);
      el = document.createElementNS(NS_SVG, 'rect');
      el.setAttribute('x', rx1 * scale); el.setAttribute('y', (pageH - ry2) * scale);
      el.setAttribute('width', (rx2 - rx1) * scale);
      el.setAttribute('height', (ry2 - ry1) * scale);
      el.setAttribute('fill', 'transparent');
    }
    el.style.pointerEvents = active ? 'all' : 'none';
    el.style.cursor = 'pointer';
    el.addEventListener('mousedown', (e) => {
      if (!_editSelectActive()) return;
      e.preventDefault(); e.stopPropagation();
      selectAnnotation(info, page_id);
    });
    ov.appendChild(el);
  });
  // A re-render rebuilt this overlay: put the selected markup's ring back.
  if (_tmSel && _tmSel.mode === 'markup' && _tmSel.page_id === page_id) _tmDrawRing();
}

function selectAnnotation(info, page_id) {
  liftAnnotation(info, page_id);   // sticky notes are filtered out before reaching here
}

// Lift = remove the committed annotation + re-render the page, THEN rebuild it as
// a live draft. We build the draft only after re-render because re-rendering
// wipes the page block (which would destroy a draft overlay attached to it).
function liftAnnotation(info, page_id) {
  const st = _pageBlocks.get(page_id);
  if (!st || !st.rendered) return;
  // Image stamps: the embedded image is fetched on demand (kept out of the bulk
  // editable payload). Load it first, then re-enter to build the draft.
  if (info.tool === 'image' && !info.imageData) {
    _vFetch('/api/viewer/stamp_image', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, page_id, annot_idx: info.annot_idx })
    })
    .then(r => r.json())
    .then(d => {
      if (d.error || !d.image) throw apiErr(d.error ? d : { error_key: 'err.no_image_found' });
      info.imageData = d.image;
      liftAnnotation(info, page_id);
    })
    .catch(err => showToast(window.t('toast.could_not_edit_image') + err.message, 'error'));
    return;
  }
  commitDraft();                            // commit any other in-progress draft first
  _pendingLift = { info, page_id };         // built once the page re-renders
  if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);

  _queueAnnotOp(() => _vFetch('/api/viewer/delete_annotation', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: SESSION_ID, page_id, annot_idx: info.annot_idx })
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    vRefreshHistory(data);
    _editableAnnots[page_id] = data.editable || [];
    allAnnotations[page_id]  = data.annotations || [];
    if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
    _invalidateViewerPage(page_id);         // re-render → img.onload builds the draft
  }))
  .catch(err => { _pendingLift = null; showToast(window.t('toast.could_not_edit') + err.message, 'error'); });
}

// Build the live draft for a lifted annotation. Called from renderPageBlock's
// onload once the page (minus the original) has re-rendered.
function _buildLiftedDraft(info, page_id) {
  const st = _pageBlocks.get(page_id);
  if (!st || !st.rendered) return;
  const scale = st.renderScale * zoomLevel, pageH = st.pageH;
  const isLine = _isLineTool(info.tool);

  const svg = document.createElementNS(NS_SVG, 'svg');
  svg.setAttribute('class', 'annot-draft');
  svg.style.cssText = 'position:absolute;top:0;left:0;z-index:500;pointer-events:none';
  svg.setAttribute('width',  st.block.offsetWidth);
  svg.setAttribute('height', st.block.offsetHeight);
  st.block.appendChild(svg);

  const style = {
    textColor: info.text_color || [0, 0, 0],
    fontSize:  info.font_size || 11,
    lineColor: info.border_color || (info.tool === 'highlight' ? [1, 0.92, 0] : [1, 0, 0]),
    lineWidth: (info.border_width != null ? info.border_width : 1),
    lineStyle: info.border_style || 'solid',
    textBox:   (info.tool === 'text' ? (info.border_width || 0) > 0 : true),   // callout: always
    fillOn:    !!info.fill_color,                 // restore rect/ellipse interior fill
    fillColor: info.fill_color || [1, 1, 0],
    font:      info.font || 'Helvetica',
    lineStart: (info.line_ends || [])[0] || 'none',
    lineEnd:   (info.line_ends || [])[1] || 'none',
    closed:    info.tool === 'polygon' ? !!info.closed : true,
    highlighter: !!info.highlighter,
  };

  _draft = {
    tool: info.tool, page_id, st, block: st.block,
    scale, kind: isLine ? 'line' : 'box',
    x: 0, y: 0, w: 0, h: 0, x1: 0, y1: 0, x2: 0, y2: 0,
    svg, style, textInput: null,
    isComment: (info.tool === 'text' ? !!info.is_comment : false),
    author: info.author || '',
    created: info.created || null,                      // keeps its creation date
    replies: info.replies || [],                        // ...and its thread
    imageData: info.imageData || null,                  // image stamps: re-editable
    lifted: true, fromIdx: null, fromPageId: page_id,   // original already deleted
    tx: 0, ty: 0,
  };
  if (info.tool === 'callout' && info.tip) {
    _draft.tx = info.tip[0] * scale; _draft.ty = (pageH - info.tip[1]) * scale;
  }
  if (info.tool === 'polygon' && info.vertices) {
    _draft.kind = 'poly';
    _draft.verts = [];
    for (let i = 0; i + 1 < info.vertices.length; i += 2)
      _draft.verts.push([info.vertices[i] * scale, (pageH - info.vertices[i + 1]) * scale]);
  }
  if (info.tool === 'pen' && info.strokes) {
    _draft.kind = 'ink';
    _draft.strokes = info.strokes.map(st => {
      const out = [];
      for (let i = 0; i + 1 < st.length; i += 2) out.push([st[i] * scale, (pageH - st[i + 1]) * scale]);
      return out;
    });
  }
  if (info.tool === 'stamp' && info.stamp) {
    _draft.stamp = Object.assign({}, info.stamp);
    // The panel shows the lifted stamp's kind and colour; picking another
    // preset restyles this stamp (selectStampPreset -> _stampRestyleDraft).
    _stampKey = info.stamp.key || 'custom';
    document.querySelectorAll('#at-stamp-props .at-stamp-opt').forEach(b =>
      b.classList.toggle('active', b.dataset.key === _stampKey));
    const cust = document.getElementById('at-stamp-custom-row');
    if (cust) cust.style.display = _stampKey === 'custom' ? '' : 'none';
    const ce = document.getElementById('at-stamp-custom');
    if (ce && _stampKey === 'custom') ce.value = info.stamp.label || '';
    const toHex = (c) => '#' + c.map(v => Math.round(v * 255).toString(16).padStart(2, '0')).join('');
    const colEl = document.getElementById('at-stamp-color');
    if (colEl && info.stamp.color) colEl.value = toHex(info.stamp.color);
  }

  if (isLine) {
    _draft.x1 = info.line[0] * scale; _draft.y1 = (pageH - info.line[1]) * scale;
    _draft.x2 = info.line[2] * scale; _draft.y2 = (pageH - info.line[3]) * scale;
  } else {
    const r = info.rect;
    const rx1 = Math.min(r[0], r[2]), ry1 = Math.min(r[1], r[3]);
    const rx2 = Math.max(r[0], r[2]), ry2 = Math.max(r[1], r[3]);
    _draft.x = rx1 * scale; _draft.y = (pageH - ry2) * scale;
    _draft.w = (rx2 - rx1) * scale; _draft.h = (ry2 - ry1) * scale;
  }

  _syncToolControlsFromStyle(style, info.tool);   // reflect the lifted style in the panel
  if (_isTextBoxTool(info.tool)) {
    _attachTextInput();
    if (_draft.textInput) { _draft.textInput.value = info.text || ''; _fitTextHeight(); }
  }
  // Snapshot for Esc-restore (revert any edits back to the original).
  _draft.snap = {
    x: _draft.x, y: _draft.y, w: _draft.w, h: _draft.h,
    x1: _draft.x1, y1: _draft.y1, x2: _draft.x2, y2: _draft.y2,
    tx: _draft.tx, ty: _draft.ty,
    stamp: _draft.stamp ? JSON.parse(JSON.stringify(_draft.stamp)) : null,
    verts: _draft.verts ? _draft.verts.map(p => p.slice()) : null,
    strokes: _draft.strokes ? _draft.strokes.map(st => st.map(p => p.slice())) : null,
    style: JSON.parse(JSON.stringify(style)), text: info.text || '',
  };
  _draftRender(); _syncTextInput();
  _updateAnnotDeleteBtn();
}

// Push a lifted annotation's style into the docked tool controls so subsequent
// live edits start from its current values.
function _syncToolControlsFromStyle(style, tool) {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
  const toHex = (c) => '#' + c.map(x => Math.round(Math.max(0, Math.min(1, x)) * 255)
                                       .toString(16).padStart(2, '0')).join('');
  if (_isTextBoxTool(tool)) {
    set('at-text-color', toHex(style.textColor));
    set('at-text-size', Math.round(style.fontSize));
    if (style.font) set('at-text-font', style.font);
    const box = document.getElementById('at-text-box');
    if (box) box.checked = !!style.textBox;
  }
  // Stroke controls only matter for tools that actually draw a stroke. A
  // strokeless lifted annotation (image stamp, or a no-box text) reports
  // lineWidth 0 — never copy that into the shared Line weight, or every shape
  // drawn afterwards would commit with weight 0 (→ no stroke colour → black).
  if (tool !== 'image' && style.lineWidth > 0) {
    set('at-line-color',  toHex(style.lineColor));
    set('at-line-weight', style.lineWidth);
    set('at-line-style',  style.lineStyle || 'solid');
  }
  set('at-line-start', style.lineStart || 'none');
  set('at-line-end',   style.lineEnd   || 'none');
  const pc = document.getElementById('at-poly-closed');
  if (pc && tool === 'polygon') pc.checked = style.closed !== false;
  const ph = document.getElementById('at-pen-hl');
  if (ph && tool === 'pen') ph.checked = !!style.highlighter;
  // Fill (rect/ellipse) — reflect the lifted shape's interior so a re-commit keeps it.
  const fillOnEl = document.getElementById('at-fill-on');
  if (fillOnEl) fillOnEl.checked = !!style.fillOn;
  if (style.fillColor) set('at-fill-color', toHex(style.fillColor));
}

// Permanently delete the selected/lifted annotation (already removed server-side
// on lift, so we just discard the draft without re-committing).
function deleteSelectedAnnotation() {
  if (!_draft) return false;
  const pid = _draft.fromPageId || _draft.page_id;
  const idx = _draft.fromIdx;
  _removeDraft();
  // If the lift's background delete hasn't completed yet, do it now.
  if (idx != null && pid) {
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    _queueAnnotOp(() => _vFetch('/api/viewer/delete_annotation', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, page_id: pid, annot_idx: idx })
    }).then(r => r.json()).then(data => {
      if (!data.error) {
        vRefreshHistory(data);
        _editableAnnots[pid] = data.editable || [];
        allAnnotations[pid] = data.annotations || [];
        _invalidateViewerPage(pid);
      }
    })).catch(() => {});
  }
  showToast(window.t('toast.annotation_deleted'), 'success');
  return true;
}

// ── Annotation drawing tools (live draw → edit → commit) ─────────────────────
// A drawn shape becomes a LIVE draft (client-side SVG with move/resize handles)
// whose style updates live from the docked tool panel.  It is committed to the
// PDF as a real annotation only when the user clicks away (another tool, empty
// page area, or any UI outside the tool panel).  Shapes (Square/Circle/Line)
// are intentionally not added to the comments table — only FreeText text notes.
const NS_SVG = 'http://www.w3.org/2000/svg';
let _activeAnnotTool = null;   // 'text'|'ellipse'|'rect'|'line'|'arrow'|'darrow'|null
let _draft           = null;   // live draft being drawn/edited
let _drawing         = null;   // transient state while dragging out a new shape
// EVERY annotation mutation is serialized through this promise chain — draws,
// sticky notes, signatures, popup edits, deletes, lifts, pastes, and undo/redo
// itself.  Two reasons, and the second one is what made undo look broken:
//
//  * a boolean re-entrancy guard silently DROPS the commit when the user starts
//    the next shape while the previous POST is still in flight (fast
//    draw-draw-draw), leaving the old draft live so the new drag mutates or
//    deletes it.  The chain never drops work.
//  * the server records one undo step per mutation in ARRIVAL order, so
//    anything fired without queueing can overtake a commit that is still in
//    flight.  Drawing a shape and immediately pressing Ctrl+Z did exactly that:
//    commitDraft() only QUEUES the add, so the undo POST overtook it and
//    reversed the PREVIOUS annotation while the new one landed on top — the
//    "undo removed lines out of order" report.  (The server holds the session
//    lock across each mutation, so nothing is corrupted either way; what this
//    chain buys is that the order matches what the user did.)
let _commitChain     = Promise.resolve();

// Queue one annotation mutation behind every mutation already in flight.
// Returns the caller's own promise so it can await/catch its result; the chain
// itself swallows failures so one bad request can't wedge everything after it.
function _queueAnnotOp(fn) {
  const run = _commitChain.then(fn, fn);
  _commitChain = run.then(() => {}, () => {});
  return run;
}

// Annotation tools, then the page tools.  A PAGE tool changes the page itself
// rather than laying an object on top of it, so it does not go through the
// draft/commitDraft machinery — see _annotMouseDown, which hands 'formfield'
// off to its own drag before any draft is created.
const _TOOL_IDS = ['text', 'callout', 'stamp', 'ellipse', 'rect', 'line', 'polygon', 'pen', 'highlight', 'sticky', 'image', 'signature',
                   'formfield', 'redact', 'watermark', 'crop',
                   'pagetext', 'edittext'];
// Watermark is a page tool but NOT a drag tool: it takes no geometry (the
// server positions it from the page's own centre), so it is not in
// _PAGE_TOOL_DRAG and _annotMouseDown must not start a drag for it.
const _PAGE_TOOL_IDS = ['formfield', 'redact', 'watermark', 'crop',
                        'pagetext', 'edittext'];
function _isPageTool(tool) { return _PAGE_TOOL_IDS.indexOf(tool) !== -1; }

// The three two-endpoint tools: plain line, single arrowhead, double-ended
// arrow. They share one draft shape ('line' kind) and one PDF subtype (/Line),
// differing only in which ends carry a head.
function _isLineTool(tool) {
  return tool === 'line' || tool === 'arrow' || tool === 'darrow';
}

// Tools whose draft is a text box with the inline editor: Text, and Callout
// (a text box plus a leader line to a tip point, _draft.tx/ty in block px).
function _isTextBoxTool(tool) { return tool === 'text' || tool === 'callout'; }

// Callout leader — MUST match viewer.py _callout_leader (the preview is the
// result).  PDF points, y up: box [x1,y1,x2,y2], tip [x,y] → {end, knee}.  The
// leader leaves the middle of the box side facing the tip (left/right when the
// tip is beside the box, else top/bottom); the knee stands 12pt out from it.
const _CALLOUT_KNEE_PT = 12;
function _calloutLeader(box, tip) {
  const [x1, y1, x2, y2] = box, [tx, ty] = tip;
  const xm = (x1 + x2) / 2, ym = (y1 + y2) / 2, k = _CALLOUT_KNEE_PT;
  if (tx < x1) return { end: [x1, ym], knee: [x1 - k, ym] };
  if (tx > x2) return { end: [x2, ym], knee: [x2 + k, ym] };
  if (ty > y2) return { end: [xm, y2], knee: [xm, y2 + k] };
  return { end: [xm, y1], knee: [xm, y1 - k] };
}

// The same leader for a live draft, in block px (y down).
function _calloutLeaderPx(d) {
  const sc = d.scale, H = d.st.pageH;
  const box = [d.x / sc, H - (d.y + d.h) / sc, (d.x + d.w) / sc, H - d.y / sc];
  const L = _calloutLeader(box, [d.tx / sc, H - d.ty / sc]);
  const px = (p) => [p[0] * sc, (H - p[1]) * sc];
  return { end: px(L.end), knee: px(L.knee) };
}

// ── Review stamps (v3.5) ─────────────────────────────────────────────────────
// APPROVED, REJECTED, ... drawn by the server as a vector /Stamp (see viewer.py
// "Review stamps").  The label is the UI language's (stamp.<key>), so a German
// reviewer stamps GENEHMIGT; Custom takes the typed text.  The second line is
// the Name field and today's date, baked in when the stamp is placed — the
// way every viewer's "dynamic" stamps work.
const _STAMP_PRESETS = [
  ['approved',        [0.12, 0.55, 0.23]],
  ['rejected',        [0.78, 0.16, 0.16]],
  ['reviewed',        [0.08, 0.40, 0.75]],
  ['revised',         [0.94, 0.42, 0.00]],
  ['for_construction',[0.12, 0.55, 0.23]],
  ['for_information', [0.08, 0.40, 0.75]],
  ['draft',           [0.33, 0.43, 0.48]],
  ['confidential',    [0.78, 0.16, 0.16]],
  ['void',            [0.78, 0.16, 0.16]],
  ['custom',          [0.08, 0.40, 0.75]],
];
let _stampKey = 'approved';

function _stampPresetColor(key) {
  const p = _STAMP_PRESETS.find(x => x[0] === key);
  return p ? p[1].slice() : [0.08, 0.40, 0.75];
}

// Today's date in the user's own format (no time: a stamp says WHEN, not to
// the minute).
function _stampDate() {
  try { return new Date().toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }); }
  catch (_) { return new Date().toISOString().slice(0, 10); }
}

// The stamp the panel describes right now, or null (Custom with no text).
function _stampFromPanel() {
  const key = _stampKey;
  const label = (key === 'custom'
    ? (_ctlVal('at-stamp-custom', '') || '').trim()
    : window.t('stamp.' + key)).toUpperCase();
  if (!label) return null;
  const withSub = !!(document.getElementById('at-stamp-sub') || {}).checked;
  const who = _reviewer();
  const sub = withSub ? (who ? who + ' \u00b7 ' + _stampDate() : _stampDate()) : '';
  const col = _hexToRgb01(_ctlVal('at-stamp-color', '#1e8c3a'));
  return { key, label, sub, color: col };
}

// Picking a preset: remember it, set its colour, show the Custom box when
// needed — and, if a stamp is being edited, restyle THAT stamp (keeping its
// name/date line: re-dating an old approval would be wrong).
function selectStampPreset(key) {
  _stampKey = key;
  document.querySelectorAll('#at-stamp-props .at-stamp-opt').forEach(b =>
    b.classList.toggle('active', b.dataset.key === key));
  const toHex = (c) => '#' + c.map(x => Math.round(x * 255).toString(16).padStart(2, '0')).join('');
  const colEl = document.getElementById('at-stamp-color');
  if (colEl) colEl.value = toHex(_stampPresetColor(key));
  const cust = document.getElementById('at-stamp-custom-row');
  if (cust) cust.style.display = key === 'custom' ? '' : 'none';
  _stampRestyleDraft();
}

function _stampRestyleDraft() {
  if (!_draft || _draft.tool !== 'stamp') return;
  const st = _stampFromPanel();
  if (!st) return;
  _draft.stamp = Object.assign({}, _draft.stamp || {}, { key: st.key, label: st.label,
                                                          color: st.color });
  _draftRender();
}

// Default size for a click: wide enough for the label at a readable size.
function _stampDefaultSizePt(st) {
  const len = (st.label || '').length;
  const w = Math.max(110, Math.min(240, len * 13 + 40));
  return { w, h: st.sub ? 46 : 36 };
}

function _hexToRgb01(hex) {
  const m = /^#?([0-9a-fA-F]{6})$/.exec(hex || '');
  if (!m) return [0, 0, 0];
  const n = parseInt(m[1], 16);
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}
function _rgbCss(c) {
  return `rgb(${Math.round(c[0]*255)},${Math.round(c[1]*255)},${Math.round(c[2]*255)})`;
}
function _ctlVal(id, def) {
  const el = document.getElementById(id);
  return el ? el.value : def;
}
function _toolStyle() {
  const boxEl  = document.getElementById('at-text-box');
  const fillEl = document.getElementById('at-fill-on');
  return {
    textColor: _hexToRgb01(_ctlVal('at-text-color', '#000000')),
    fontSize:  Math.min(96, Math.max(4, parseFloat(_ctlVal('at-text-size', '11')) || 11)),
    lineColor: _hexToRgb01(_ctlVal('at-line-color', '#ff0000')),
    lineWidth: Math.min(20, Math.max(0.5, parseFloat(_ctlVal('at-line-weight', '1')) || 0.5)),
    lineStyle: _ctlVal('at-line-style', 'solid'),   // 'solid'|'dashed'|'dotted'
    textBox:   !!(boxEl && boxEl.checked),   // draw a border box around text?
    fillOn:    !!(fillEl && fillEl.checked), // fill rect/ellipse interior?
    fillColor: _hexToRgb01(_ctlVal('at-fill-color', '#ffff00')),
    font:      _ctlVal('at-text-font', 'Helvetica'),
    lineStart: _ctlVal('at-line-start', 'none'),     // Line / polyline ends
    lineEnd:   _ctlVal('at-line-end',   'none'),
    closed:    !!(document.getElementById('at-poly-closed') || {}).checked,
    highlighter: !!(document.getElementById('at-pen-hl') || {}).checked,
  };
}

// Map a PDF base-14 font name → CSS for the inline text-editor preview.
function _pdfFontToCss(name) {
  const n = String(name || 'Helvetica');
  let family = 'Helvetica, Arial, sans-serif';
  if (/^Times/.test(n))   family = '"Times New Roman", Times, serif';
  else if (/^Courier/.test(n)) family = '"Courier New", Courier, monospace';
  const weight = /Bold/.test(n) ? '700' : '400';
  const style  = /(Italic|Oblique)/.test(n) ? 'italic' : 'normal';
  return { family, weight, style };
}

// Button click: toggle off if same tool, else commit current draft and arm.
function selectAnnotTool(tool) {
  if (_blockedByRestriction()) return;
  if (tool === 'image') { _pickImage(); return; }   // choose a file first, then arm
  if (_activeAnnotTool === tool) { commitDraft(); _disarmTool(); return; }
  commitDraft();
  _armTool(tool);
}

// Image tool: pick a file, then arm so the next drag places it as a Stamp.
let _pendingImage = null;        // {dataUrl, aspect} once a file is chosen
function _pickImage() {
  const inp = document.getElementById('at-image-input');
  if (!inp) return;
  inp.value = '';
  inp.onchange = () => {
    const file = inp.files && inp.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const img = new Image();
      img.onload = () => {
        _pendingImage = { dataUrl: reader.result,
                          aspect: img.naturalWidth / (img.naturalHeight || 1) };
        commitDraft();
        _armTool('image');
      };
      img.onerror = () => showToast(window.t('toast.could_not_read_that_image'), 'error');
      img.src = reader.result;
    };
    reader.onerror = () => showToast(window.t('toast.could_not_read_that_file'), 'error');
    reader.readAsDataURL(file);
  };
  inp.click();
}

// ── Paste an image from the system clipboard ────────────────────────────────
// Ctrl+V with a bitmap on the clipboard drops it onto the page as a live image
// draft — the same object the Image tool builds after a drag — so it moves,
// resizes, Escapes and commits through the existing draft machinery. Nothing
// reaches the PDF until the draft is committed (click away / Enter).

// A pasted image spans at most this fraction of the page in either axis. The
// cap is the point of the conversion below: a 4K screenshot is ~2880pt wide and
// would otherwise land mostly off a 612pt page with its handles unreachable.
const _PASTE_PAGE_FILL = 0.92;

// The clipboard bitmap, or null. Chromium exposes a copied bitmap through
// `items`; a file copied in Explorer/Finder arrives through `files` instead.
function _clipboardImageFile(e) {
  const dt = e.clipboardData;
  if (!dt) return null;
  for (const it of (dt.items || [])) {
    if (it.kind === 'file' && /^image\//.test(it.type || '')) {
      const f = it.getAsFile();
      if (f) return f;
    }
  }
  for (const f of (dt.files || [])) {
    if (/^image\//.test(f.type || '')) return f;
  }
  return null;
}

// Decode the blob, then hand its natural pixel size to _placePastedImage.
function _pasteImageFile(file) {
  const reader = new FileReader();
  reader.onload = () => {
    const img = new Image();
    img.onload  = () => _placePastedImage(reader.result, img.naturalWidth, img.naturalHeight);
    img.onerror = () => showToast(window.t('toast.could_not_read_that_image'), 'error');
    img.src = reader.result;
  };
  reader.onerror = () => showToast(window.t('toast.could_not_read_that_file'), 'error');
  reader.readAsDataURL(file);
}

function _placePastedImage(dataUrl, natW, natH) {
  if (!SESSION_ID || !allPages.length) {
    showToast(window.t('toast.open_a_document_first'), 'error'); return;
  }
  if (!natW || !natH) {
    showToast(window.t('toast.could_not_read_that_image'), 'error'); return;
  }

  // Target = the page under the cursor, else the current page (centred).
  let page_id = null, cx = null, cy = null;
  const pb = _lastMouse && _hitTestPageBlock(_lastMouse.x, _lastMouse.y);
  if (pb) {
    const pid = pb.dataset.pageId;
    if (_pageBlocks.get(pid)?.rendered) {
      const r = pb.getBoundingClientRect();
      page_id = pid;
      cx = _lastMouse.x - r.left; cy = _lastMouse.y - r.top;
    }
  }
  if (!page_id) page_id = currentPageId;
  const st = _pageBlocks.get(page_id);
  if (!st?.rendered || !st.block) {
    showToast(window.t('toast.paste_failed') + 'page not ready', 'error'); return;
  }

  commitDraft();          // accept whatever was being edited first
  _clearAreaSelection();  // selection rings would sit under the new draft

  // The page block is exactly the canvas box, so its offset dims ARE the page
  // in display px — draft geometry lives in that same frame.
  const blockW = st.block.offsetWidth, blockH = st.block.offsetHeight;
  const scale  = st.renderScale * zoomLevel;
  // Clipboard bitmaps are screen pixels; read them as 96 dpi → PDF points,
  // then into display px.
  let w = natW * 0.75 * scale, h = natH * 0.75 * scale;
  // Shrink (never enlarge) to fit the page, aspect preserved — a small icon
  // keeps its natural size, an oversized capture is scaled down to fit.
  const fit = Math.min(1, (blockW * _PASTE_PAGE_FILL) / w,
                          (blockH * _PASTE_PAGE_FILL) / h);
  w *= fit; h *= fit;

  // Centre on the cursor, then clamp so the whole box (and its handles) is on
  // the page.
  let x = (cx !== null ? cx : blockW / 2) - w / 2;
  let y = (cy !== null ? cy : blockH / 2) - h / 2;
  x = Math.min(Math.max(x, 0), Math.max(0, blockW - w));
  y = Math.min(Math.max(y, 0), Math.max(0, blockH - h));

  const svg = document.createElementNS(NS_SVG, 'svg');
  svg.setAttribute('class', 'annot-draft');
  svg.style.cssText = 'position:absolute;top:0;left:0;z-index:500;pointer-events:none';
  svg.setAttribute('width', blockW); svg.setAttribute('height', blockH);
  st.block.appendChild(svg);

  _draft = {
    tool: 'image', page_id, st, block: st.block, scale, kind: 'box',
    x, y, w, h, x1: 0, y1: 0, x2: 0, y2: 0,
    svg, style: _toolStyle(), textInput: null,
    isComment: false, imageData: dataUrl,
  };
  _draftRender();
  // Bring the target page into view — the cursor may be nowhere near it when
  // the paste fell back to the current page.
  const tIdx = allPages.findIndex(pg => pg.id === page_id);
  if (tIdx >= 0 && page_id !== currentPageId) goToPage(tIdx);
  showToast(window.t('toast.image_pasted_drag_to_place'), 'success');
}

// Sticky note colour-name → PDF rgb (0..1). Mirrors editor's ANNOT_COLOR_MAP.
const _STICKY_COLORS = {
  yellow: [1.0, 0.92, 0.0],
  green:  [0.0, 0.80, 0.2],
  blue:   [0.36, 0.73, 1.0],
  red:    [1.0, 0.30, 0.3],
  purple: [0.70, 0.30, 1.0],
};

function _armTool(tool) {
  // Arming a drawing tool must run under the pointer tool. The hand tool's
  // mousedown starts a pan drag on the same left-button press that begins the
  // shape, so both fire at once and the page slides around while you draw.
  // Switch to pointer so _onViewerMouseDown defers to _annotMouseDown.
  if (viewerTool !== 'pointer') setViewerTool('pointer');
  if (_tmSel) _tmHide();
  _activeAnnotTool = tool;
  if (_rightMode !== _tabForTool(tool)) setRightMode(_tabForTool(tool));
  if (tool !== 'image') _pendingImage = null;   // image keeps its picked file
  _TOOL_IDS.forEach(t => {
    const btn = document.getElementById('at-tool-' + t);
    if (btn) btn.classList.toggle('active', t === tool);
  });
  // Sticky / Signature tools expose their own fields; both place on a click.
  const stickyProps = document.getElementById('at-sticky-props');
  if (stickyProps) stickyProps.style.display = (tool === 'sticky') ? '' : 'none';
  const sigProps = document.getElementById('at-sig-props');
  if (sigProps) sigProps.style.display = (tool === 'signature') ? '' : 'none';
  if (tool === 'signature') _sigPreview();
  const ffProps = document.getElementById('at-ff-props');
  if (ffProps) ffProps.style.display = (tool === 'formfield') ? '' : 'none';
  _ffRefreshOverlays();
  if (tool === 'formfield') document.addEventListener('keydown', _ffKey);
  else                      document.removeEventListener('keydown', _ffKey);
  const rxProps = document.getElementById('at-redact-props');
  if (rxProps) rxProps.style.display = (tool === 'redact') ? '' : 'none';
  const wmProps = document.getElementById('at-wm-props');
  if (wmProps) wmProps.style.display = (tool === 'watermark') ? '' : 'none';
  if (tool === 'watermark') { wmViewerOpacityLabel(); wmViewerPreview(); }
  else _wmClearPreview();
  const crProps = document.getElementById('at-crop-props');
  if (crProps) crProps.style.display = (tool === 'crop') ? '' : 'none';
  const ptProps = document.getElementById('at-pagetext-props');
  if (ptProps) ptProps.style.display = (tool === 'pagetext') ? '' : 'none';
  const etProps = document.getElementById('at-edittext-props');
  if (etProps) etProps.style.display = (tool === 'edittext') ? '' : 'none';
  if (tool === 'edittext') _etArm(); else _etDisarm();
  _refreshStyleRows();
  const area = document.getElementById('canvas-area');
  area.classList.add('annot-draw-mode');
  area.addEventListener('mousedown', _annotMouseDown);
  document.addEventListener('keydown', _annotEscKey);
  _clearAreaSelection();         // selection rings would conflict with drawing
  _refreshEditHitAreas();        // disable select hit-areas while a tool is armed
  _refreshLinkOverlays();        // ...and links, so a drag over one still draws
  const armKey = { sticky: 'toast.arm_sticky', image: 'toast.arm_image',
                   signature: 'toast.arm_signature', formfield: 'toast.arm_formfield',
                   redact: 'toast.arm_redact', watermark: 'toast.arm_watermark',
                   crop: 'toast.arm_crop', pagetext: 'toast.arm_pagetext',
                   edittext: 'toast.arm_edittext',
                   callout: 'toast.arm_callout',
                   stamp: 'toast.arm_stamp',
                   polygon: 'toast.arm_polygon', pen: 'toast.arm_pen' }[tool] || 'toast.arm_draw';
  showToast(window.t(armKey), 'info');
}

function _disarmTool() {
  _activeAnnotTool = null;
  _pendingImage = null;
  _TOOL_IDS.forEach(t => {
    const btn = document.getElementById('at-tool-' + t);
    if (btn) btn.classList.remove('active');
  });
  const stickyProps = document.getElementById('at-sticky-props');
  if (stickyProps) stickyProps.style.display = 'none';
  const sigProps = document.getElementById('at-sig-props');
  if (sigProps) sigProps.style.display = 'none';
  const ffProps = document.getElementById('at-ff-props');
  if (ffProps) ffProps.style.display = 'none';
  _ffSel = null;
  document.removeEventListener('keydown', _ffKey);
  _ffRefreshOverlays();
  const rxProps = document.getElementById('at-redact-props');
  if (rxProps) rxProps.style.display = 'none';
  const wmProps = document.getElementById('at-wm-props');
  if (wmProps) wmProps.style.display = 'none';
  _wmClearPreview();
  const crProps = document.getElementById('at-crop-props');
  if (crProps) crProps.style.display = 'none';
  const ptProps = document.getElementById('at-pagetext-props');
  if (ptProps) ptProps.style.display = 'none';
  const etProps = document.getElementById('at-edittext-props');
  if (etProps) etProps.style.display = 'none';
  _etDisarm();
  _ptCancelEntry();
  _refreshStyleRows();
  const area = document.getElementById('canvas-area');
  area.classList.remove('annot-draw-mode');
  area.removeEventListener('mousedown', _annotMouseDown);
  document.removeEventListener('keydown', _annotEscKey);
  _refreshEditHitAreas();        // re-enable select hit-areas
  _refreshLinkOverlays();        // ...and links
}

function _annotEscKey(e) {
  if (e.key !== 'Escape') return;
  if (!_draft) { _disarmTool(); showToast(window.t('toast.tool_off'), 'info'); }
}

// Redraw editable hit-areas on all rendered pages (their active/inactive state
// depends on the current tool/draft mode).
function _refreshEditHitAreas() {
  _pageBlocks.forEach((st, pid) => { if (st.rendered) drawEditableHitAreas(pid); });
}

// Global keys for a live draft: Esc cancels (restores original if lifted),
// Enter commits/accepts, Delete/Backspace removes it. Ignored while typing in
// the inline text editor (there Enter is a newline; click away or Esc instead).
document.addEventListener('keydown', (e) => {
  // Esc with no draft: dismiss any area selection of annotations.
  if (e.key === 'Escape' && !_draft && _areaSelection) { _clearAreaSelection(); return; }
  if (!_draft) return;
  const ae = document.activeElement;
  const typing = ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.isContentEditable);
  if (e.key === 'Escape') {
    e.preventDefault();
    if (_draft.lifted) { _restoreLiftedOriginal(); showToast(window.t('toast.edit_cancelled'), 'info'); }
    else               { _removeDraft(); showToast(window.t('toast.cancelled'), 'info'); }
  } else if (e.key === 'Enter' && !typing) {
    e.preventDefault();
    commitDraft();                 // accept the placement / edit
  } else if ((e.key === 'Delete' || e.key === 'Backspace') && !typing) {
    e.preventDefault();
    deleteSelectedAnnotation();
  }
});

function _restoreLiftedOriginal() {
  if (!_draft || !_draft.snap) { _removeDraft(); return; }
  const sn = _draft.snap;
  Object.assign(_draft, { x: sn.x, y: sn.y, w: sn.w, h: sn.h,
                          x1: sn.x1, y1: sn.y1, x2: sn.x2, y2: sn.y2,
                          tx: sn.tx, ty: sn.ty,
                          stamp: sn.stamp, verts: sn.verts, strokes: sn.strokes,
                          style: JSON.parse(JSON.stringify(sn.style)) });
  if (_draft.textInput) _draft.textInput.value = sn.text;
  commitDraft();   // re-create the original unchanged
}

// The shared Text / Line / Fill style rows, and the tools each one styles.  They
// follow the armed tool, or — with nothing armed — the annotation being edited,
// so the panel never shows controls that do nothing (and Add text, which has its
// own font controls, never shows a second Font row under them).
const _STYLE_ROWS = {
  'at-text-props': ['text', 'callout'],
  // The Text tool's Box checkbox borrows the Line colour & weight; a
  // callout's box and leader are drawn in them.
  'at-line-props': ['text', 'callout', 'ellipse', 'rect', 'line', 'arrow', 'darrow',
                    'cloud', 'highlight', 'polygon', 'pen'],
  'at-fill-props': ['rect', 'ellipse', 'polygon'],
  'at-ends-props': ['line', 'polygon'],
  'at-poly-props': ['polygon'],
  'at-pen-props':  ['pen'],
  'at-stamp-props': ['stamp'],
};
// A highlight has a colour but no stroke to weigh or dash.
const _STROKE_ONLY = ['at-line-weight-fld', 'at-line-style-fld'];

function _refreshStyleRows() {
  const tool = _activeAnnotTool || (_draft && _draft.tool) || null;
  for (const [id, tools] of Object.entries(_STYLE_ROWS)) {
    const el = document.getElementById(id);
    if (el) el.style.display = tools.indexOf(tool) !== -1 ? '' : 'none';
  }
  _STROKE_ONLY.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.display = tool === 'highlight' ? 'none' : '';
  });
  // Polygon: an open one (a polyline) has ends and no fill; a closed one the
  // reverse.  Cloud is a style for rectangles and closed polygons only.
  const closed = !!(document.getElementById('at-poly-closed') || {}).checked;
  if (tool === 'polygon') {
    const endsRow = document.getElementById('at-ends-props');
    if (endsRow) endsRow.style.display = closed ? 'none' : '';
    const fillRow = document.getElementById('at-fill-props');
    if (fillRow) fillRow.style.display = closed ? '' : 'none';
  }
  const styleSel = document.getElementById('at-line-style');
  const cloudOk  = tool === 'rect' || (tool === 'polygon' && closed);
  const cloudOpt = styleSel && styleSel.querySelector ? styleSel.querySelector('option[value="cloud"]') : null;
  if (cloudOpt) cloudOpt.hidden = !cloudOk;
  if (styleSel && !cloudOk && styleSel.value === 'cloud' && tool) styleSel.value = 'solid';
  const styleFld = document.getElementById('at-line-style-fld');
  if (styleFld && tool === 'pen') styleFld.style.display = 'none';
  // A callout's box is always drawn, so the Text tool's Box option is not offered.
  const boxChk = document.getElementById('at-text-box');
  const boxLbl = boxChk && boxChk.closest ? boxChk.closest('label') : null;
  if (boxLbl) boxLbl.style.display = tool === 'callout' ? 'none' : '';
  const hint = document.getElementById('at-idle-hint');
  if (hint) hint.style.display = (tool || _rightMode !== 'comment') ? 'none' : '';
}

function _updateAnnotDeleteBtn() {
  _refreshStyleRows();
  const btn = document.getElementById('at-delete-btn');
  if (btn) btn.style.display = _draft ? '' : 'none';
  // A live draft means the user is drawing or editing an annotation; its delete
  // button and style controls belong to its tool's tab, so bring that forward
  // (an image lifted from the page while the Comment tab is showing, say).
  if (_draft && _rightMode !== _tabForTool(_draft.tool)) setRightMode(_tabForTool(_draft.tool));
}

// One-time wiring of live style controls → re-render active draft.
function _initAnnotToolControls() {
  ['at-text-color', 'at-text-size', 'at-line-color', 'at-line-weight', 'at-line-style', 'at-text-box',
   'at-text-font', 'at-fill-on', 'at-fill-color', 'at-line-start', 'at-line-end',
   'at-poly-closed', 'at-pen-hl']
    .forEach(id => {
      const el = document.getElementById(id);
      if (el && !el._annotBound) {
        el._annotBound = true;
        const handler = () => {
          if (!_draft) return;
          _draft.style = _toolStyle();
          _syncTextInput();
          // Text: re-fit height to the new font/size (re-renders); others render directly.
          if (_isTextBoxTool(_draft.tool) && _draft.textInput) _fitTextHeight();
          else _draftRender();
        };
        el.addEventListener('input', handler);
        el.addEventListener('change', handler);   // checkboxes
      }
    });
  // Close shape changes which rows apply, with or without a draft.
  const pc = document.getElementById('at-poly-closed');
  if (pc && !pc._rowsBound) { pc._rowsBound = true; pc.addEventListener('change', _refreshStyleRows); }
  // Highlighter: a wide yellow nib; plain pen: back to a thin red one.
  const hl = document.getElementById('at-pen-hl');
  if (hl && !hl._penBound) {
    hl._penBound = true;
    hl.addEventListener('change', () => {
      const wt = document.getElementById('at-line-weight'), col = document.getElementById('at-line-color');
      if (hl.checked) { if (wt) wt.value = 12; if (col) col.value = '#ffd400'; }
      else { if (wt && +wt.value >= 8) wt.value = 2; if (col && col.value === '#ffd400') col.value = '#ff0000'; }
      if (_draft) { _draft.style = _toolStyle(); _draftRender(); }
    });
  }
}
// ── Your name: the author of everything the user adds ──────────────────────
// One field for the whole Comment tab (it used to be the Sticky tool's alone),
// persisted server-side by /api/reviewer_name — see entry.py for why not
// localStorage.  Stamped on new comments and markup, replies and statuses.
let _reviewerName = '';
function _reviewer() { return _reviewerName; }
function _initReviewerName() {
  const inp = document.getElementById('at-author-name');
  if (!inp || inp._reviewerBound) return;
  inp._reviewerBound = true;
  inp.addEventListener('input', () => { _reviewerName = inp.value.trim(); });
  inp.addEventListener('change', () => {
    _reviewerName = inp.value.trim();
    try {
      apiFetch('/api/reviewer_name', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: _reviewerName }),
      }).catch(() => {});
    } catch (_) {}
  });
  try {
    apiFetch('/api/reviewer_name').then(r => r.json()).then(d => {
      if (d && typeof d.name === 'string' && !inp.value) {
        inp.value = d.name; _reviewerName = d.name;
      }
    }).catch(() => {});
  } catch (_) {}
}

function _initAnnotPanel() { _initAnnotToolControls(); _refreshStyleRows(); _initReviewerName(); }
if (document.readyState !== 'loading') _initAnnotPanel();
else document.addEventListener('DOMContentLoaded', _initAnnotPanel);

// Place a sticky note: prompt for its text, then create a /Text annotation at
// the clicked point (an 18pt icon). Editable later via its popup.
async function _placeSticky(page_id, px, py) {
  const text   = (_ctlVal('at-sticky-text', '') || '').trim();
  const author = _reviewer();
  const colKey = _ctlVal('at-sticky-color', 'yellow');
  const fill_color = _STICKY_COLORS[colKey] || _STICKY_COLORS.yellow;
  const rect = [px, py - 18, px + 18, py];   // 18pt icon box
  try {
    const res  = await _queueAnnotOp(() => _vFetch('/api/viewer/add_annotation', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, page_id,
                             subtype: 'Text', rect, text, author, fill_color })
    }));
    const data = await res.json();
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    allAnnotations[page_id] = data.annotations || [];
    if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
    drawPageAnnotations(page_id);
    _invalidateViewerPage(page_id);
    renderComments();
    showToast(window.t('toast.sticky_note_added'), 'success');
  } catch (err) {
    showToast(window.t('toast.failed') + err.message, 'error');
  }
}

// ── Signature (typed name rasterised in a script font → image /Stamp) ─────────
function _sigPreview() {
  const el = document.getElementById('at-sig-preview');
  if (!el) return;
  const name = (_ctlVal('at-sig-name', '') || '').trim() || window.t('ui.sig_placeholder');
  el.textContent      = name;
  el.style.fontFamily = _ctlVal('at-sig-font', "'Segoe Script', cursive");
  el.style.fontStyle  = 'italic';
  el.style.fontSize   = Math.min(28, Math.max(12, parseInt(_ctlVal('at-sig-size', '24'), 10) || 24)) + 'px';
  el.style.color      = _ctlVal('at-sig-color', '#1a1a80');
}

// Render the name to an offscreen canvas and return {dataUrl, w, h} (px).
function _renderSignaturePng(name, fontFamily, sizePx, colorHex) {
  const ss = 4;                                  // supersample for crisp output
  const c  = document.createElement('canvas');
  let ctx  = c.getContext('2d');
  const font = `italic ${sizePx * ss}px ${fontFamily}`;
  ctx.font = font;
  const m   = ctx.measureText(name);
  const asc = m.actualBoundingBoxAscent  || sizePx * ss * 0.8;
  const dsc = m.actualBoundingBoxDescent || sizePx * ss * 0.35;
  const pad = Math.round(sizePx * ss * 0.25);
  c.width   = Math.max(1, Math.ceil(m.width) + pad * 2);
  c.height  = Math.max(1, Math.ceil(asc + dsc) + pad * 2);
  ctx = c.getContext('2d');                       // re-fetch after resize
  ctx.font         = font;
  ctx.textBaseline = 'alphabetic';
  ctx.fillStyle    = colorHex;
  ctx.fillText(name, pad, pad + asc);
  return { dataUrl: c.toDataURL('image/png'), w: c.width, h: c.height };
}

async function _placeSignature(page_id, px, py) {
  const name = (_ctlVal('at-sig-name', '') || '').trim();
  if (!name) { showToast(window.t('toast.type_a_name_in_the_signature'), 'error'); return; }
  const font  = _ctlVal('at-sig-font', "'Segoe Script', cursive");
  const sizePt = Math.min(96, Math.max(8, parseInt(_ctlVal('at-sig-size', '24'), 10) || 24));
  const color = _ctlVal('at-sig-color', '#1a1a80');
  const img   = _renderSignaturePng(name, font, sizePt, color);
  // Place the image at its natural aspect; height ≈ the chosen point size × 1.4.
  const pdfH = sizePt * 1.4;
  const pdfW = pdfH * (img.w / img.h);
  const rect = [px, py - pdfH, px + pdfW, py];    // top-left at the click point
  try {
    const res  = await _queueAnnotOp(() => _vFetch('/api/viewer/add_annotation', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID, page_id,
                             subtype: 'Stamp', rect, image: img.dataUrl })
    }));
    const data = await res.json();
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    allAnnotations[page_id] = data.annotations || [];
    if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
    drawPageAnnotations(page_id);
    _invalidateViewerPage(page_id);
    showToast(window.t('toast.signature_placed'), 'success');
  } catch (err) {
    showToast(window.t('toast.failed') + err.message, 'error');
  }
}

// ── Starting a new shape ──────────────────────────────────────────────────────
function _annotMouseDown(e) {
  if (e.button !== 0 || !_activeAnnotTool) return;
  // Interactions on the live draft (body/handles) are handled by their own
  // listeners — don't start a new shape.
  if (e.target.closest && e.target.closest('.annot-draft')) return;
  // Nor inside an open Add-text entry: that click places the caret.
  if (e.target.closest && e.target.closest('.pt-entry')) return;
  const block = e.target.closest('.page-block');
  if (!block) {                                        // click on empty canvas → commit only
    if (_polyDraw) _polyFinish(); else if (_draft) commitDraft();
    return;
  }
  const page_id = block.dataset.pageId;
  const st = _pageBlocks.get(page_id);
  if (!st?.rendered) return;
  e.preventDefault();

  // Polygon: each click is a vertex of the shape being built (that draft
  // must NOT be committed by the click, as every other tool's would be).
  if (_activeAnnotTool === 'polygon') {
    const bR = block.getBoundingClientRect();
    _polyClick(page_id, st, block, e.clientX - bR.left, e.clientY - bR.top, e.detail || 1);
    return;
  }

  // Clicking the page with a draft already live → commit it first.
  if (_draft) commitDraft();

  const bRect  = block.getBoundingClientRect();
  const startX = e.clientX - bRect.left;
  const startY = e.clientY - bRect.top;

  // Sticky notes & signatures are point annotations — placed on a single click.
  if (_activeAnnotTool === 'sticky') {
    const scale = st.renderScale * zoomLevel;
    const px = startX / scale;
    const py = st.pageH - startY / scale;
    _placeSticky(page_id, px, py);
    return;
  }
  if (_activeAnnotTool === 'signature') {
    const scale = st.renderScale * zoomLevel;
    _placeSignature(page_id, startX / scale, st.pageH - startY / scale);
    return;
  }

  // The Pointer works entirely through its own hit-area overlay.
  if (_activeAnnotTool === 'edittext') return;

  // Page tools never become a draft: they change the page itself rather than
  // laying an annotation object on top of it, so there is nothing for
  // commitDraft to write.  Each runs its own drag and posts to its own endpoint.
  if (_isPageTool(_activeAnnotTool)) {
    _pageToolDragStart(_activeAnnotTool, page_id, st, block, bRect, startX, startY);
    return;
  }

  const isLine = _isLineTool(_activeAnnotTool);

  _drawing = { tool: _activeAnnotTool, page_id, st, block, bRect, startX, startY, isLine };
  // Pen: the stroke is the draft from the first point; it is written on release.
  if (_activeAnnotTool === 'pen') {
    _draft = _makeDraftFrom(_drawing);
    _draft.kind = 'ink';
    _draft.strokes = [[[startX, startY]]];
    _drawing.previewing = true;
    _draftRender();
  }
  document.addEventListener('mousemove', _annotMouseMove);
  document.addEventListener('mouseup',   _annotMouseUp);
}

function _annotMouseMove(e) {
  if (!_drawing) return;
  const d = _drawing;
  const cx = e.clientX - d.bRect.left, cy = e.clientY - d.bRect.top;
  if (d.tool === 'pen' && _draft && _draft.kind === 'ink') {
    const st = _draft.strokes[0], last = st[st.length - 1];
    if (Math.hypot(cx - last[0], cy - last[1]) >= 1.5) { st.push([cx, cy]); _draftRender(); }
    return;
  }
  if (!d.previewing) {
    if (Math.abs(cx - d.startX) < 3 && Math.abs(cy - d.startY) < 3) return;
    d.previewing = true;
  }
  d.curX = cx; d.curY = cy;
  // Live preview using a temporary draft object
  if (!_draft) _draft = _makeDraftFrom(d);
  _updateDraftGeomFromDrawing();
  _draftRender();
}

function _annotMouseUp(e) {
  document.removeEventListener('mousemove', _annotMouseMove);
  document.removeEventListener('mouseup',   _annotMouseUp);
  const d = _drawing; _drawing = null;
  if (!d) return;

  const cx = e.clientX - d.bRect.left, cy = e.clientY - d.bRect.top;
  d.curX = cx; d.curY = cy;

  // Pen: simplify the stroke and write it; the pen stays in the hand.
  if (d.tool === 'pen') {
    if (_draft && _draft.kind === 'ink') {
      const st = _draft.strokes[0];
      if (Math.hypot(cx - st[st.length - 1][0], cy - st[st.length - 1][1]) >= 0.5) st.push([cx, cy]);
      _draft.strokes = [_simplifyStroke(st, 0.8)];
      commitDraft();
    }
    return;
  }

  if (!_draft) _draft = _makeDraftFrom(d);
  _updateDraftGeomFromDrawing();

  // A stamp: a click stamps a default-size stamp centred on it; a drag stamps
  // the dragged box.  Either way it is written straight away (like Signature)
  // and the tool stays armed, so a run of pages can be stamped in turn.
  if (d.tool === 'stamp') {
    const st = _stampFromPanel();
    if (!st) { _removeDraft(); showToast(window.t('toast.type_stamp_text'), 'error'); return; }
    _draft.stamp = st;
    if (!d.previewing || _draft.w < 12 || _draft.h < 8) {
      const sz = _stampDefaultSizePt(st), sc = _draft.scale;
      _draft.w = sz.w * sc; _draft.h = sz.h * sc;
      _draft.x = d.startX - _draft.w / 2; _draft.y = d.startY - _draft.h / 2;
    }
    commitDraft();
    return;
  }

  // Reject negligible drags. Text only needs a width — its height is auto-fitted
  // to the content, so a wide, flat drag (a single-line box) is valid.  A
  // callout needs a real drag (tip -> box): with the tool still armed, a bare
  // click on the page is how the previous draft is accepted, and must not
  // start another callout.
  const tooSmall = d.tool === 'callout' ? !d.previewing : d.isLine
    ? (Math.hypot(_draft.x2 - _draft.x1, _draft.y2 - _draft.y1) < 8)
    : (d.tool === 'text' ? _draft.w < 8 : (_draft.w < 8 || _draft.h < 8));
  if (tooSmall) { _removeDraft(); return; }

  if (_isTextBoxTool(_draft.tool)) _attachTextInput();
  // Attaching the entry fits the box height to its text (growing downward):
  // put the callout box back on the point it was placed at.
  if (_draft && _draft.tool === 'callout') {
    _draft.y = cy - _draft.h / 2;
    _syncTextInput();
  }
  _draftRender();
}

function _makeDraftFrom(d) {
  const svg = document.createElementNS(NS_SVG, 'svg');
  svg.setAttribute('class', 'annot-draft');
  svg.style.cssText = 'position:absolute;top:0;left:0;z-index:500;pointer-events:none';
  svg.setAttribute('width',  d.block.offsetWidth);
  svg.setAttribute('height', d.block.offsetHeight);
  d.block.appendChild(svg);
  return {
    tool: d.tool, page_id: d.page_id, st: d.st, block: d.block,
    scale: d.st.renderScale * zoomLevel, kind: d.isLine ? 'line' : 'box',
    x: 0, y: 0, w: 0, h: 0, x1: 0, y1: 0, x2: 0, y2: 0, tx: 0, ty: 0,
    svg, style: _toolStyle(), textInput: null,
    isComment: false,             // only pre-v3.2 Add-Note text was a comment
    author: _reviewer(),
    imageData: (d.tool === 'image' && _pendingImage) ? _pendingImage.dataUrl : null,
    stamp: d.tool === 'stamp' ? _stampFromPanel() : null,
  };
}

// Default callout box: 150pt wide, one line tall (the height then fits the
// text as it is typed).
function _calloutBoxAt(dr, cx, cy) {
  const sc = dr.scale, s = dr.style;
  const w = 150 * sc;
  const h = (2 * _textPadPt(s.fontSize) + _textLhPt(s.fontSize)) * sc;
  dr.w = dr.w || w; dr.h = dr.h || h;
  dr.x = (cx >= dr.tx) ? cx : cx - dr.w;
  dr.y = cy - dr.h / 2;
}

// ── Polygon building (v3.5) ──────────────────────────────────────────────────
// Click = a vertex; double-click, Enter, or a click on the first point (when
// closed) finishes and writes it; Backspace drops the last point; Esc cancels.
// The tool stays armed for the next shape, like Pen and Stamp.
let _polyDraw = null;            // { page_id, block } while a shape is being built

function _polyClick(page_id, st, block, x, y, detail) {
  if (!_polyDraw) {
    if (_draft) commitDraft();
    _draft = _makeDraftFrom({ tool: 'polygon', page_id, st, block, isLine: false });
    _draft.kind = 'poly';
    _draft.verts = [[x, y]];
    _draft.cursor = [x, y];
    _draft.drawing = true;
    _polyDraw = { page_id, block };
    document.addEventListener('mousemove', _polyMove);
    _draftRender();
    return;
  }
  if (_polyDraw.page_id !== page_id || !_draft) { _polyFinish(); return; }
  const v = _draft.verts, first = v[0], last = v[v.length - 1];
  if (detail >= 2) { _polyFinish(); return; }          // the 2nd click of a double-click
  if (_draft.style.closed && v.length >= 3 && Math.hypot(x - first[0], y - first[1]) < 14) {
    _polyFinish(); return;
  }
  if (Math.hypot(x - last[0], y - last[1]) < 3) return; // no zero-length edges
  v.push([x, y]);
  _draft.cursor = [x, y];
  _draftRender();
}

function _polyMove(e) {
  if (!_polyDraw || !_draft || !_draft.drawing) return;
  const r = _polyDraw.block.getBoundingClientRect();
  _draft.cursor = [e.clientX - r.left, e.clientY - r.top];
  _draftRender();
}

function _polyStop() {
  document.removeEventListener('mousemove', _polyMove);
  _polyDraw = null;
}

function _polyFinish() {
  if (!_draft || _draft.kind !== 'poly') { _polyStop(); return; }
  _polyStop();
  _draft.drawing = false;
  _draft.cursor = null;
  const need = _draft.style.closed ? 3 : 2;
  if (_draft.verts.length < need) {
    _removeDraft();
    showToast(window.t('toast.polygon_needs_points'), 'info');
    return;
  }
  commitDraft();
}

// Keys while a shape is being built — capture phase, ahead of the general
// draft keys (Enter would commit half a shape, Delete would discard it).
document.addEventListener('keydown', (e) => {
  if (!_polyDraw || !_draft || _draft.kind !== 'poly') return;
  if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); _polyFinish(); }
  else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); _polyStop(); _removeDraft(); }
  else if (e.key === 'Backspace' || e.key === 'Delete') {
    e.preventDefault(); e.stopPropagation();
    if (_draft.verts.length > 1) { _draft.verts.pop(); _draftRender(); }
    else { _polyStop(); _removeDraft(); }
  }
}, true);

// Ramer–Douglas–Peucker: drop points within *eps* px of the line through
// their neighbours.  A freehand stroke samples every mousemove; most of those
// points add nothing but size to the PDF.
function _simplifyStroke(pts, eps) {
  if (pts.length < 3) return pts.slice();
  const keep = new Array(pts.length).fill(false);
  keep[0] = keep[pts.length - 1] = true;
  const stack = [[0, pts.length - 1]];
  while (stack.length) {
    const [a, b] = stack.pop();
    const [ax, ay] = pts[a], [bx, by] = pts[b];
    const L = Math.hypot(bx - ax, by - ay) || 1e-9;
    let best = -1, bi = -1;
    for (let i = a + 1; i < b; i++) {
      const d = Math.abs((bx - ax) * (ay - pts[i][1]) - (ax - pts[i][0]) * (by - ay)) / L;
      if (d > best) { best = d; bi = i; }
    }
    if (best > eps) { keep[bi] = true; stack.push([a, bi], [bi, b]); }
  }
  return pts.filter((_, i) => keep[i]);
}

function _updateDraftGeomFromDrawing() {
  const d = _drawing; if (!d || !_draft) return;
  if (d.tool === 'callout') {
    _draft.tx = d.startX; _draft.ty = d.startY;
    _calloutBoxAt(_draft, d.curX, d.curY);
    return;
  }
  if (d.isLine) {
    _draft.x1 = d.startX; _draft.y1 = d.startY;
    _draft.x2 = d.curX;   _draft.y2 = d.curY;
  } else {
    _draft.x = Math.min(d.startX, d.curX);
    _draft.y = Math.min(d.startY, d.curY);
    _draft.w = Math.abs(d.curX - d.startX);
    _draft.h = Math.abs(d.curY - d.startY);
  }
}

// ── Rendering the live draft (shape + handles) ──────────────────────────────
// Dash pattern for the preview stroke — mirrors the server's /BS /D patterns
// (dashed = [3w,3w], dotted = [w,2w], scaled to display px). null = solid.
function _dashArray(style, swDisp) {
  if (style.lineStyle === 'dashed') return `${swDisp * 3} ${swDisp * 3}`;
  if (style.lineStyle === 'dotted') return `${swDisp} ${swDisp * 2}`;
  return null;
}

function _draftRender() {
  if (!_draft) return;
  _updateAnnotDeleteBtn();
  const svg = _draft.svg, s = _draft.style;
  while (svg.firstChild) svg.removeChild(svg.firstChild);
  const stroke = _rgbCss(s.lineColor);
  const swDisp = Math.max(1, s.lineWidth * _draft.scale);
  const dashes = _dashArray(s, swDisp);

  if (_draft.kind === 'line') {
    const ln = document.createElementNS(NS_SVG, 'line');
    ln.setAttribute('x1', _draft.x1); ln.setAttribute('y1', _draft.y1);
    ln.setAttribute('x2', _draft.x2); ln.setAttribute('y2', _draft.y2);
    ln.setAttribute('stroke', stroke);
    ln.setAttribute('stroke-width', swDisp);
    ln.setAttribute('stroke-linecap', 'round');
    if (dashes) ln.setAttribute('stroke-dasharray', dashes);
    ln.style.pointerEvents = 'stroke';
    ln.style.cursor = 'move';
    ln.addEventListener('mousedown', ev => _draftStartDrag(ev, 'move'));
    svg.appendChild(ln);
    const ends = _draftLineEnds(_draft);
    _drawLineEnd(svg, ends[1], _draft.x2, _draft.y2, _draft.x1, _draft.y1, stroke, swDisp);
    _drawLineEnd(svg, ends[0], _draft.x1, _draft.y1, _draft.x2, _draft.y2, stroke, swDisp);
    _addHandle(svg, _draft.x1, _draft.y1, 'p1');
    _addHandle(svg, _draft.x2, _draft.y2, 'p2');
    return;
  }

  // Polygon / polyline (v3.5): click-built vertices, then vertex handles.
  if (_draft.kind === 'poly') {
    const v = _draft.verts || [], closed = !!s.closed;
    const pts = _draft.drawing && _draft.cursor ? v.concat([_draft.cursor]) : v;
    if (!pts.length) return;
    // While building, a closed cloud previews as the cloud it will be (with
    // the closing edge to the pointer) — straight lines read as "Cloud not working".
    const cloud = closed && s.lineStyle === 'cloud' && pts.length >= 3;
    const path = document.createElementNS(NS_SVG, 'path');
    path.setAttribute('d', cloud ? _cloudPolyD(pts, _cloudArcPx(pts, _draft.scale))
      : 'M' + pts.map(p => p[0] + ',' + p[1]).join(' L') + (closed ? ' Z' : ''));
    path.setAttribute('fill', (closed && !cloud && !_draft.drawing && s.fillOn && s.fillColor)
                              ? _rgbCss(s.fillColor) : 'none');
    path.setAttribute('stroke', stroke);
    path.setAttribute('stroke-width', swDisp);
    path.setAttribute('stroke-linejoin', 'round');
    path.setAttribute('stroke-linecap', 'round');
    if (dashes && !cloud) path.setAttribute('stroke-dasharray', dashes);
    path.style.pointerEvents = _draft.drawing ? 'none' : (closed ? 'all' : 'stroke');
    path.style.cursor = 'move';
    if (!_draft.drawing) path.addEventListener('mousedown', ev => _draftStartDrag(ev, 'move'));
    svg.appendChild(path);
    if (!closed && pts.length >= 2) {
      const n = pts.length;
      _drawLineEnd(svg, s.lineStart, pts[0][0], pts[0][1], pts[1][0], pts[1][1], stroke, swDisp);
      _drawLineEnd(svg, s.lineEnd, pts[n - 1][0], pts[n - 1][1], pts[n - 2][0], pts[n - 2][1], stroke, swDisp);
    }
    if (!_draft.drawing) v.forEach((p, i) => _addHandle(svg, p[0], p[1], 'v' + i));
    else if (v.length) {
      // The first corner, while building: a big CLOSE target.  It used to be a
      // draggable handle, so clicking it dragged the corner instead of closing.
      const c = document.createElementNS(NS_SVG, 'circle');
      c.setAttribute('cx', v[0][0]); c.setAttribute('cy', v[0][1]);
      c.setAttribute('r', closed && v.length >= 3 ? 9 : 5);
      c.setAttribute('class', 'poly-close-target');
      c.setAttribute('fill', closed && v.length >= 3 ? 'rgba(46,204,113,0.35)' : '#fff');
      c.setAttribute('stroke', closed && v.length >= 3 ? '#2ecc71' : stroke);
      c.setAttribute('stroke-width', 2);
      c.style.pointerEvents = 'all';
      c.style.cursor = closed && v.length >= 3 ? 'pointer' : 'crosshair';
      c.addEventListener('mousedown', ev => {
        ev.preventDefault(); ev.stopPropagation();
        if (_draft && _draft.style.closed && _draft.verts.length >= 3) _polyFinish();
      });
      svg.appendChild(c);
    }
    return;
  }

  // Pen (v3.5): freehand strokes; the highlighter is wide and translucent.
  if (_draft.kind === 'ink') {
    (_draft.strokes || []).forEach(st => {
      if (!st.length) return;
      const pl = document.createElementNS(NS_SVG, 'polyline');
      const pts = st.length === 1 ? [st[0], [st[0][0] + 0.01, st[0][1]]] : st;
      pl.setAttribute('points', pts.map(p => p[0] + ',' + p[1]).join(' '));
      pl.setAttribute('fill', 'none');
      pl.setAttribute('stroke', stroke);
      pl.setAttribute('stroke-width', swDisp);
      pl.setAttribute('stroke-linecap', 'round');
      pl.setAttribute('stroke-linejoin', 'round');
      if (s.highlighter) pl.setAttribute('stroke-opacity', '0.35');
      pl.style.pointerEvents = _drawing ? 'none' : 'stroke';
      pl.style.cursor = 'move';
      pl.addEventListener('mousedown', ev => _draftStartDrag(ev, 'move'));
      svg.appendChild(pl);
    });
    return;
  }

  // Box tools (rect / ellipse / text / cloud / highlight / image)
  const x = _draft.x, y = _draft.y, w = _draft.w, h = _draft.h;

  // Image stamp — render the picked image filling the box, with resize handles.
  if (_draft.tool === 'image' && _draft.imageData) {
    const im = document.createElementNS(NS_SVG, 'image');
    im.setAttributeNS('http://www.w3.org/1999/xlink', 'href', _draft.imageData);
    im.setAttribute('href', _draft.imageData);
    im.setAttribute('x', x);     im.setAttribute('y', y);
    im.setAttribute('width', Math.max(0, w)); im.setAttribute('height', Math.max(0, h));
    im.setAttribute('preserveAspectRatio', 'none');   // matches the server's BBox scale
    im.style.pointerEvents = 'all';
    im.style.cursor = 'move';
    im.addEventListener('mousedown', ev => _draftStartDrag(ev, 'move'));
    svg.appendChild(im);
    _addHandle(svg, x,     y,     'nw');
    _addHandle(svg, x + w, y,     'ne');
    _addHandle(svg, x,     y + h, 'sw');
    _addHandle(svg, x + w, y + h, 'se');
    return;
  }

  // Callout leader: tip → knee → the box side facing the tip, open arrowhead
  // at the tip (drawn first, under the box).
  if (_draft.tool === 'callout') {
    const L = _calloutLeaderPx(_draft);
    const pl = document.createElementNS(NS_SVG, 'polyline');
    pl.setAttribute('points', `${_draft.tx},${_draft.ty} ${L.knee[0]},${L.knee[1]} ${L.end[0]},${L.end[1]}`);
    pl.setAttribute('fill', 'none');
    pl.setAttribute('stroke', stroke);
    pl.setAttribute('stroke-width', swDisp);
    pl.setAttribute('stroke-linecap', 'round');
    pl.setAttribute('stroke-linejoin', 'round');
    pl.style.pointerEvents = 'stroke';
    pl.style.cursor = 'move';
    pl.addEventListener('mousedown', ev => _draftStartDrag(ev, 'move'));
    svg.appendChild(pl);
    _drawArrowHead(svg, L.knee[0], L.knee[1], _draft.tx, _draft.ty, stroke, swDisp);
  }

  // Review stamp: frame + label + line 2, approximating the server's layout
  // (the PDF is the truth; this is the preview while placing / editing).
  if (_draft.tool === 'stamp' && _draft.stamp) {
    const sp = _draft.stamp, col = _rgbCss(sp.color || [0.12, 0.55, 0.23]);
    const fr = document.createElementNS(NS_SVG, 'rect');
    const lw = Math.max(1.2, Math.min(4, (h / _draft.scale) * 0.05)) * _draft.scale;
    fr.setAttribute('x', x + lw / 2); fr.setAttribute('y', y + lw / 2);
    fr.setAttribute('width', Math.max(0, w - lw)); fr.setAttribute('height', Math.max(0, h - lw));
    fr.setAttribute('rx', Math.min(h * 0.18, w * 0.1, 10 * _draft.scale));
    fr.setAttribute('fill', 'rgba(255,255,255,0.001)');
    fr.setAttribute('stroke', col); fr.setAttribute('stroke-width', lw);
    fr.style.pointerEvents = 'all'; fr.style.cursor = 'move';
    fr.addEventListener('mousedown', ev => _draftStartDrag(ev, 'move'));
    svg.appendChild(fr);
    const lines = [[sp.label, sp.sub ? 0.46 : 0.6, '700']];
    if (sp.sub) lines.push([sp.sub, 0.2, '400']);
    const s1 = h * lines[0][1], s2 = sp.sub ? Math.min(h * 0.2, s1 * 0.55) : 0;
    const gap = sp.sub ? s1 * 0.3 : 0;
    const block = s1 * 0.72 + (sp.sub ? gap + s2 * 0.72 : 0);
    const base1 = y + (h - block) / 2 + s1 * 0.72;
    [[sp.label, s1, '700', base1], sp.sub ? [sp.sub, s2, '400', base1 + gap + s2 * 0.72] : null]
      .filter(Boolean).forEach(([txt, size, weight, base]) => {
        const t = document.createElementNS(NS_SVG, 'text');
        t.setAttribute('x', x + w / 2); t.setAttribute('y', base);
        t.setAttribute('text-anchor', 'middle');
        t.setAttribute('font-family', 'Helvetica, Arial, sans-serif');
        t.setAttribute('font-weight', weight);
        t.setAttribute('font-size', size);
        t.setAttribute('fill', col);
        // Never wider than the frame — the server fits the same way.
        t.setAttribute('textLength', Math.max(1, w - 2 * (lw + Math.max(4 * _draft.scale, h * 0.14))));
        t.setAttribute('lengthAdjust', 'spacingAndGlyphs');
        t.style.pointerEvents = 'none';
        t.textContent = txt;
        svg.appendChild(t);
        // textLength STRETCHES short text too; only squeeze when it overflows.
        try {
          const natural = t.getComputedTextLength ? t.getComputedTextLength() : 0;
          if (natural && natural <= parseFloat(t.getAttribute('textLength'))) {
            t.removeAttribute('textLength'); t.removeAttribute('lengthAdjust');
          }
        } catch (_) {}
      });
    _addHandle(svg, x,     y,     'nw');
    _addHandle(svg, x + w, y,     'ne');
    _addHandle(svg, x,     y + h, 'sw');
    _addHandle(svg, x + w, y + h, 'se');
    return;
  }

  // Interior fill — rect & ellipse only (cloud is stroke-only; text/highlight
  // manage their own fill). Mirrors the server's /IC handling.
  const fillCss = (s.fillOn && s.fillColor) ? _rgbCss(s.fillColor) : 'none';
  let shape;
  if (_draft.tool === 'ellipse') {
    shape = document.createElementNS(NS_SVG, 'ellipse');
    shape.setAttribute('cx', x + w / 2); shape.setAttribute('cy', y + h / 2);
    shape.setAttribute('rx', w / 2);     shape.setAttribute('ry', h / 2);
    shape.setAttribute('fill', fillCss);
    shape.setAttribute('stroke', stroke);
    shape.setAttribute('stroke-width', swDisp);
    if (dashes) shape.setAttribute('stroke-dasharray', dashes);
  } else if (_draft.tool === 'cloud' || (_draft.tool === 'rect' && s.lineStyle === 'cloud')) {
    shape = document.createElementNS(NS_SVG, 'path');
    const arc = Math.max(8, Math.min(28, Math.min(w, h) / 4)) || 12;
    shape.setAttribute('d', _cloudPathD(x, y, w, h, arc));
    shape.setAttribute('fill', 'none');
    shape.setAttribute('stroke', stroke);
    shape.setAttribute('stroke-width', swDisp);
    shape.setAttribute('stroke-linejoin', 'round');
  } else if (_draft.tool === 'highlight') {
    shape = document.createElementNS(NS_SVG, 'rect');
    shape.setAttribute('x', x); shape.setAttribute('y', y);
    shape.setAttribute('width', w); shape.setAttribute('height', h);
    shape.setAttribute('fill', stroke);
    shape.setAttribute('fill-opacity', '0.35');
    shape.setAttribute('stroke', 'none');
  } else {
    shape = document.createElementNS(NS_SVG, 'rect');
    shape.setAttribute('x', x); shape.setAttribute('y', y);
    shape.setAttribute('width', w); shape.setAttribute('height', h);
    shape.setAttribute('fill', _isTextBoxTool(_draft.tool) ? 'rgba(0,0,0,0.001)' : fillCss);
    // A callout's box is always drawn (in the line colour and weight).
    if (_draft.tool === 'text' && !s.textBox) {
      // No box requested → show a faint dashed guide while editing only
      // (this guide is NOT part of the committed annotation).
      shape.setAttribute('stroke', 'rgba(120,120,140,0.9)');
      shape.setAttribute('stroke-width', '1');
      shape.setAttribute('stroke-dasharray', '4,3');
    } else {
      // Border: shapes always; text only when "Box" is ticked. The Style
      // (dash) option applies to drawn rectangles, not text boxes.
      shape.setAttribute('stroke', stroke);
      shape.setAttribute('stroke-width', swDisp);
      if (dashes && _draft.tool === 'rect') shape.setAttribute('stroke-dasharray', dashes);
    }
  }
  shape.style.pointerEvents = 'all';
  shape.style.cursor = 'move';
  shape.addEventListener('mousedown', ev => _draftStartDrag(ev, 'move'));
  svg.appendChild(shape);

  // Fat invisible "grab band" hugging the outline. For the text tool the inline
  // <textarea> sits on top of the box and covers all but a sliver of the border,
  // making the move cursor almost impossible to hit. This band extends outward
  // past the box edge (clear of the textarea) so there's a comfortable target
  // on and just outside the outline. Added before the handles so corner
  // resize still wins at the corners.
  _addMoveFrame(svg, x, y, w, h);

  // Resize handles. Text boxes auto-manage their height (it tracks the wrapped
  // text), so they expose left/right WIDTH handles only — changing the width
  // re-wraps the text and the height re-fits. Every other box tool keeps the
  // 4 corner handles for free width+height resizing.
  if (_isTextBoxTool(_draft.tool)) {
    _addHandle(svg, x,     y + h / 2, 'w');
    _addHandle(svg, x + w, y + h / 2, 'e');
    // The callout's tip moves on its own; moving the box leaves it anchored.
    if (_draft.tool === 'callout') _addHandle(svg, _draft.tx, _draft.ty, 'tip');
  } else {
    _addHandle(svg, x,     y,     'nw');
    _addHandle(svg, x + w, y,     'ne');
    _addHandle(svg, x,     y + h, 'sw');
    _addHandle(svg, x + w, y + h, 'se');
  }
}

// Revision-cloud outline as an SVG path 'd' (display coords). Bumps bulge
// outward from the box centre; mirrors the server-side cloud algorithm so the
// preview matches the committed appearance.
function _cloudPathD(bx, by, w, h, arc) {
  const x1 = bx, y1 = by, x2 = bx + w, y2 = by + h;
  const cx = (x1 + x2) / 2, cy = (y1 + y2) / 2;
  const segs = [];
  let p;
  for (p = x1; p < x2; p += arc * 2) segs.push(['h', p, y1, Math.min(p + arc * 2, x2), y1]);
  for (p = y1; p < y2; p += arc * 2) segs.push(['v', x2, p, x2, Math.min(p + arc * 2, y2)]);
  for (p = x2; p > x1; p -= arc * 2) segs.push(['h', p, y2, Math.max(p - arc * 2, x1), y2]);
  for (p = y2; p > y1; p -= arc * 2) segs.push(['v', x1, p, x1, Math.max(p - arc * 2, y1)]);
  if (!segs.length) return `M${x1},${y1} L${x2},${y1} L${x2},${y2} L${x1},${y2} Z`;
  let d = `M${segs[0][1].toFixed(2)},${segs[0][2].toFixed(2)}`;
  segs.forEach(([kind, sx, sy, ex, ey]) => {
    const mx = (sx + ex) / 2, my = (sy + ey) / 2;
    const r = Math.hypot(ex - sx, ey - sy) / 2;
    if (r < 0.5) { d += ` L${ex.toFixed(2)},${ey.toFixed(2)}`; return; }
    let nx, ny;
    if (kind === 'h') { nx = 0; ny = (my > cy ? 1 : -1); }
    else              { nx = (mx > cx ? 1 : -1); ny = 0; }
    const dl = Math.hypot(ex - sx, ey - sy) || 1;
    const tx = (ex - sx) / dl, ty = (ey - sy) / dl;
    const bulge = r * 0.75, tang = r * 0.5;
    const c1x = sx + tx * tang + nx * bulge, c1y = sy + ty * tang + ny * bulge;
    const c2x = ex - tx * tang + nx * bulge, c2y = ey - ty * tang + ny * bulge;
    d += ` C${c1x.toFixed(2)},${c1y.toFixed(2)} ${c2x.toFixed(2)},${c2y.toFixed(2)} ${ex.toFixed(2)},${ey.toFixed(2)}`;
  });
  return d + ' Z';
}

// The ends a line-like draft carries: the Line tool's own choice, or the
// fixed heads of the pre-v3.5 Arrow / Dbl Arrow drafts.
function _draftLineEnds(d) {
  if (d.tool === 'arrow')  return ['none', 'open'];
  if (d.tool === 'darrow') return ['open', 'open'];
  return [d.style.lineStart || 'none', d.style.lineEnd || 'none'];
}

// Preview of a line end at (tx,ty), the line arriving from (fx,fy) — mirrors
// viewer.py _line_end_ops (closed shapes filled in the line colour).
function _drawLineEnd(svg, kind, tx, ty, fx, fy, stroke, sw) {
  if (!kind || kind === 'none') return;
  if (kind === 'open') { _drawArrowHead(svg, fx, fy, tx, ty, stroke, sw); return; }
  const size = Math.max(10, sw * 4);
  const ang = Math.atan2(ty - fy, tx - fx);
  const mk = (tag, attrs) => {
    const el = document.createElementNS(NS_SVG, tag);
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v));
    el.style.pointerEvents = 'none';
    svg.appendChild(el);
  };
  if (kind === 'closed') {
    const sp = 28 * Math.PI / 180;
    const a = [tx - size * Math.cos(ang + sp), ty - size * Math.sin(ang + sp)];
    const b = [tx - size * Math.cos(ang - sp), ty - size * Math.sin(ang - sp)];
    mk('polygon', { points: `${tx},${ty} ${a[0]},${a[1]} ${b[0]},${b[1]}`, fill: stroke,
                    stroke, 'stroke-width': sw, 'stroke-linejoin': 'round' });
  } else if (kind === 'circle') {
    mk('circle', { cx: tx, cy: ty, r: size * 0.35, fill: stroke });
  } else if (kind === 'square') {
    const r = size * 0.35;
    mk('rect', { x: tx - r, y: ty - r, width: 2 * r, height: 2 * r, fill: stroke,
                 transform: `rotate(${ang * 180 / Math.PI} ${tx} ${ty})` });
  } else if (kind === 'slash') {
    const a2 = ang + Math.PI / 3, h = size * 0.5;
    mk('line', { x1: tx - h * Math.cos(a2), y1: ty - h * Math.sin(a2),
                 x2: tx + h * Math.cos(a2), y2: ty + h * Math.sin(a2),
                 stroke, 'stroke-width': sw, 'stroke-linecap': 'round' });
  }
}

// Revision cloud along a closed polygon (px) — mirrors viewer.py
// _cloud_polygon_ops: bumps face OUTWARD whichever way round it was drawn.
function _cloudPolyD(pts, arc) {
  const n = pts.length;
  let a2 = 0;
  for (let i = 0; i < n; i++) {
    const p = pts[i], q = pts[(i + 1) % n];
    a2 += p[0] * q[1] - q[0] * p[1];
  }
  const sgn = a2 > 0 ? 1 : -1;
  const segs = [];
  for (let i = 0; i < n; i++) {
    const [sx, sy] = pts[i], [ex, ey] = pts[(i + 1) % n];
    const L = Math.hypot(ex - sx, ey - sy);
    if (L < 1e-6) continue;
    const k = Math.max(1, Math.round(L / (arc * 2)));
    for (let j = 0; j < k; j++) {
      segs.push([sx + (ex - sx) * j / k, sy + (ey - sy) * j / k,
                 sx + (ex - sx) * (j + 1) / k, sy + (ey - sy) * (j + 1) / k]);
    }
  }
  if (!segs.length) return '';
  let d = `M${segs[0][0].toFixed(2)},${segs[0][1].toFixed(2)}`;
  segs.forEach(([sx, sy, ex, ey]) => {
    const dl = Math.hypot(ex - sx, ey - sy) || 1;
    const tx = (ex - sx) / dl, ty = (ey - sy) / dl;
    const nx = ty * sgn, ny = -tx * sgn, r = dl / 2, bulge = r * 0.75, tang = r * 0.5;
    d += ` C${(sx + tx * tang + nx * bulge).toFixed(2)},${(sy + ty * tang + ny * bulge).toFixed(2)}` +
         ` ${(ex - tx * tang + nx * bulge).toFixed(2)},${(ey - ty * tang + ny * bulge).toFixed(2)}` +
         ` ${ex.toFixed(2)},${ey.toFixed(2)}`;
  });
  return d + ' Z';
}

// Cloud arc for a point set: viewer.py _cloud_arc_for, in px.
function _cloudArcPx(pts, scale) {
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const m = Math.min(Math.max(...xs) - Math.min(...xs), Math.max(...ys) - Math.min(...ys)) / scale;
  return Math.max(6, Math.min(16, m / 4 || 10)) * scale;
}

// Every point of a vertex / ink draft (px).
function _draftPoints(d) {
  if (d.kind === 'poly') return d.verts || [];
  if (d.kind === 'ink')  return [].concat(...(d.strokes || []));
  return [];
}

function _drawArrowHead(svg, x1, y1, x2, y2, stroke, sw) {
  const ang = Math.atan2(y2 - y1, x2 - x1);
  const len = Math.max(10, sw * 4);
  const spread = 28 * Math.PI / 180;
  [+1, -1].forEach(sgn => {
    const hx = x2 - len * Math.cos(ang + sgn * spread);
    const hy = y2 - len * Math.sin(ang + sgn * spread);
    const l = document.createElementNS(NS_SVG, 'line');
    l.setAttribute('x1', x2); l.setAttribute('y1', y2);
    l.setAttribute('x2', hx); l.setAttribute('y2', hy);
    l.setAttribute('stroke', stroke); l.setAttribute('stroke-width', sw);
    l.setAttribute('stroke-linecap', 'round');
    svg.appendChild(l);
  });
}

// Transparent thick-stroked rect that acts as a generous "move" hit target on
// and just outside the box outline. pointer-events:'stroke' makes only the band
// (not the interior) catch the mouse, so clicking inside a text draft still
// reaches the textarea for caret placement. Inflated by `out` so the band sits
// mostly outside the box, clear of the overlaid textarea.
function _addMoveFrame(svg, x, y, w, h) {
  const out = 3, band = 12;   // band spans ~9px outside to ~3px inside the edge
  const f = document.createElementNS(NS_SVG, 'rect');
  f.setAttribute('x', x - out); f.setAttribute('y', y - out);
  f.setAttribute('width',  Math.max(0, w + out * 2));
  f.setAttribute('height', Math.max(0, h + out * 2));
  f.setAttribute('fill', 'none');
  f.setAttribute('stroke', 'transparent');
  f.setAttribute('stroke-width', band);
  f.style.pointerEvents = 'stroke';
  f.style.cursor = 'move';
  f.addEventListener('mousedown', ev => _draftStartDrag(ev, 'move'));
  svg.appendChild(f);
}

function _addHandle(svg, cx, cy, key) {
  const r = document.createElementNS(NS_SVG, 'rect');
  const sz = 9;
  r.setAttribute('x', cx - sz / 2); r.setAttribute('y', cy - sz / 2);
  r.setAttribute('width', sz); r.setAttribute('height', sz);
  r.setAttribute('rx', 2);
  r.setAttribute('class', 'draft-handle');
  r.style.pointerEvents = 'all';
  r.style.cursor = (key === 'nw' || key === 'se') ? 'nwse-resize'
                 : (key === 'ne' || key === 'sw') ? 'nesw-resize'
                 : (key === 'w'  || key === 'e')  ? 'ew-resize' : 'crosshair';
  r.addEventListener('mousedown', ev => _draftStartDrag(ev, 'handle', key));
  svg.appendChild(r);
}

// ── Alignment guides while moving/resizing a draft ──────────────────────────
// Four page-spanning lines pinned to the draft's extents (left/right/top/bottom),
// mirroring the editor's drag guides (editor.js computeAlignmentGuides). They
// live in their own overlay rather than _draft.svg because _draftRender() wipes
// that element on every frame. Block-relative px, same space as _draft.x/y/w/h.
const GUIDE_COLOR = '#ff0099';
let _guideSvg = null;

function _showDragGuides() {
  if (!_draft || _guideSvg) return;
  const svg = document.createElementNS(NS_SVG, 'svg');
  svg.setAttribute('class', 'annot-guides');
  svg.style.cssText = 'position:absolute;top:0;left:0;z-index:499;pointer-events:none';
  svg.setAttribute('width',  _draft.block.offsetWidth);
  svg.setAttribute('height', _draft.block.offsetHeight);
  for (let i = 0; i < 4; i++) {
    const ln = document.createElementNS(NS_SVG, 'line');
    ln.setAttribute('stroke', GUIDE_COLOR);
    ln.setAttribute('stroke-width', 1);
    ln.setAttribute('shape-rendering', 'crispEdges');
    svg.appendChild(ln);
  }
  _draft.block.appendChild(svg);
  _guideSvg = svg;
  _updateDragGuides();
}

function _updateDragGuides() {
  if (!_guideSvg || !_draft) return;
  // Lines are a bbox for both kinds: endpoint extents for line/arrow drafts,
  // the box itself for everything else.
  let left   = _draft.kind === 'line' ? Math.min(_draft.x1, _draft.x2) : _draft.x;
  let right  = _draft.kind === 'line' ? Math.max(_draft.x1, _draft.x2) : _draft.x + _draft.w;
  let top    = _draft.kind === 'line' ? Math.min(_draft.y1, _draft.y2) : _draft.y;
  let bottom = _draft.kind === 'line' ? Math.max(_draft.y1, _draft.y2) : _draft.y + _draft.h;
  const pts = _draftPoints(_draft);
  if (pts.length) {
    left = Math.min(...pts.map(p => p[0])); right  = Math.max(...pts.map(p => p[0]));
    top  = Math.min(...pts.map(p => p[1])); bottom = Math.max(...pts.map(p => p[1]));
  }

  const pw = _guideSvg.getAttribute('width'), ph = _guideSvg.getAttribute('height');
  // Half-pixel offsets keep the 1px strokes on a device pixel (no blur).
  const at = [
    [Math.round(left)  + 0.5, 0, Math.round(left)  + 0.5, ph],
    [Math.round(right) + 0.5, 0, Math.round(right) + 0.5, ph],
    [0, Math.round(top)    + 0.5, pw, Math.round(top)    + 0.5],
    [0, Math.round(bottom) + 0.5, pw, Math.round(bottom) + 0.5],
  ];
  _guideSvg.childNodes.forEach((ln, i) => {
    ln.setAttribute('x1', at[i][0]); ln.setAttribute('y1', at[i][1]);
    ln.setAttribute('x2', at[i][2]); ln.setAttribute('y2', at[i][3]);
  });
}

function _hideDragGuides() {
  if (_guideSvg) { _guideSvg.remove(); _guideSvg = null; }
}

// ── Move / resize the live draft ────────────────────────────────────────────
function _draftStartDrag(e, mode, key) {
  if (!_draft) return;
  e.preventDefault(); e.stopPropagation();
  const snap = { x: _draft.x, y: _draft.y, w: _draft.w, h: _draft.h,
                 x1: _draft.x1, y1: _draft.y1, x2: _draft.x2, y2: _draft.y2,
                 tx: _draft.tx, ty: _draft.ty,
                 verts: _draft.verts ? _draft.verts.map(p => p.slice()) : null,
                 strokes: _draft.strokes ? _draft.strokes.map(st => st.map(p => p.slice())) : null };
  const mx = e.clientX, my = e.clientY;
  function mm(ev) {
    const dx = ev.clientX - mx, dy = ev.clientY - my;
    _applyDrag(mode, key, snap, dx, dy);
    // Text: a width change re-wraps the text, so re-fit the height live; a move
    // just repositions. _fitTextHeight() re-renders for us. Other tools render
    // directly.
    if (_isTextBoxTool(_draft.tool) && _draft.textInput) { _syncTextInput(); _fitTextHeight(); }
    else { _draftRender(); _syncTextInput(); }
    // After the refit above, so the guides track the final height.
    _showDragGuides();
    _updateDragGuides();
  }
  function mu() {
    _hideDragGuides();
    document.removeEventListener('mousemove', mm);
    document.removeEventListener('mouseup', mu);
  }
  document.addEventListener('mousemove', mm);
  document.addEventListener('mouseup', mu);
}

function _applyDrag(mode, key, g, dx, dy) {
  if (_draft.kind === 'poly' || _draft.kind === 'ink') {
    const mv = (p) => [p[0] + dx, p[1] + dy];
    if (mode === 'move') {
      if (g.verts)   _draft.verts   = g.verts.map(mv);
      if (g.strokes) _draft.strokes = g.strokes.map(st => st.map(mv));
    } else if (key && key[0] === 'v' && g.verts) {
      const i = +key.slice(1);
      _draft.verts = g.verts.map((p, j) => j === i ? mv(p) : p.slice());
    }
    return;
  }
  if (_draft.kind === 'line') {
    if (mode === 'move') {
      _draft.x1 = g.x1 + dx; _draft.y1 = g.y1 + dy;
      _draft.x2 = g.x2 + dx; _draft.y2 = g.y2 + dy;
    } else if (key === 'p1') {
      _draft.x1 = g.x1 + dx; _draft.y1 = g.y1 + dy;
    } else {
      _draft.x2 = g.x2 + dx; _draft.y2 = g.y2 + dy;
    }
    return;
  }
  if (key === 'tip') {                   // callout: only the tip moves
    _draft.tx = g.tx + dx; _draft.ty = g.ty + dy;
    return;
  }
  let left = g.x, top = g.y, right = g.x + g.w, bottom = g.y + g.h;
  if (mode === 'move') {
    left += dx; right += dx; top += dy; bottom += dy;
  } else {
    if (key === 'nw') { left += dx; top += dy; }
    if (key === 'ne') { right += dx; top += dy; }
    if (key === 'sw') { left += dx; bottom += dy; }
    if (key === 'se') { right += dx; bottom += dy; }
    if (key === 'w')  { left  += dx; }   // text: width-only (height auto-fits)
    if (key === 'e')  { right += dx; }
  }
  _draft.x = Math.min(left, right); _draft.w = Math.abs(right - left);
  _draft.y = Math.min(top, bottom); _draft.h = Math.abs(bottom - top);
}

// ── Inline text editor for the Text tool ────────────────────────────────────
function _attachTextInput() {
  if (!_draft || !_isTextBoxTool(_draft.tool)) return;
  const ta = document.createElement('textarea');
  ta.className = 'annot-draft annot-text-input';
  ta.value = '';
  ta.placeholder = window.t('annot_tools.type_text_ph');
  _draft.block.appendChild(ta);
  _draft.textInput = ta;
  ta.addEventListener('mousedown', e => e.stopPropagation());
  ta.addEventListener('input', _fitTextHeight);   // grow/shrink height while typing
  _syncTextInput();
  _fitTextHeight();                                // snap to the one-line floor on attach
  setTimeout(() => ta.focus(), 0);
}

function _syncTextInput() {
  const ta = _draft && _draft.textInput;
  if (!ta) return;
  // Padding mirrors the server's FreeText appearance (viewer.py: max(3, size*.35))
  // so the on-screen box and the committed PDF lay text out identically.
  const s = _draft.style, pad = _textPadPt(s.fontSize) * _draft.scale;
  const f = _pdfFontToCss(s.font);
  ta.style.cssText =
    `position:absolute;z-index:501;box-sizing:border-box;` +
    `left:${_draft.x}px;top:${_draft.y}px;` +
    `width:${_draft.w}px;height:${_draft.h}px;` +
    `padding:${pad}px;margin:0;border:none;outline:none;resize:none;` +
    `background:transparent;overflow:hidden;line-height:1.35;` +
    `font-family:${f.family};font-weight:${f.weight};font-style:${f.style};` +
    `font-size:${s.fontSize * _draft.scale}px;color:${_rgbCss(s.textColor)};`;
}

// Text-box padding & line height in PDF points — kept in lockstep with the
// server's _generate_freetext_ap so the editor box matches the committed output.
function _textPadPt(fontSize) { return Math.max(3, fontSize * 0.35); }
function _textLhPt(fontSize)  { return fontSize * 1.35; }

// Mirror the server's word-wrap (chars-per-line) to count how many display lines
// a paragraph needs at the given width — used so the auto-fitted box is never
// shorter than the committed appearance will be.
function _wrapCount(para, cpl) {
  if (!para) return 1;
  const words = para.split(' ');
  let lines = 1, cur = 0;
  for (const w of words) {
    if (cur === 0) cur = w.length;
    else if (cur + 1 + w.length <= cpl) cur += 1 + w.length;
    else { lines++; cur = w.length; }
  }
  return lines;
}

// Auto-fit a text draft's HEIGHT to its content: one line minimum (the "floor"),
// growing downward as the text wraps within the current width. Width is left
// untouched (the user controls it via the drag / side handles). Re-renders the
// box + handles so they track the new height.
function _fitTextHeight() {
  if (!_draft || !_isTextBoxTool(_draft.tool) || !_draft.textInput) return;
  const ta = _draft.textInput, s = _draft.style, scale = _draft.scale;
  const padPt = _textPadPt(s.fontSize), lhPt = _textLhPt(s.fontSize);

  // Server-projected height: word-wrap to the box width with the server's
  // chars-per-line estimate, so the committed PDF can't overflow the box.
  const boxWpt = _draft.w / scale;
  const cpl    = Math.max(1, Math.floor((boxWpt - 2 * padPt) / (s.fontSize * 0.55)));
  let nLines = 0;
  for (const para of (ta.value || '').replace(/\r\n?/g, '\n').split('\n')) {
    nLines += _wrapCount(para, cpl);
  }
  nLines = Math.max(1, nLines);
  const serverHpx = (2 * padPt + nLines * lhPt) * scale;

  // Browser-measured height: what the user actually sees with real font metrics
  // (covers fonts where the server's estimate wraps fewer lines than reality).
  ta.style.height = '0px';
  const domHpx = ta.scrollHeight;

  _draft.h = Math.round(Math.max(serverHpx, domHpx));
  ta.style.height = _draft.h + 'px';
  _draftRender();
}

function _removeDraft() {
  _hideDragGuides();   // a draft torn down mid-drag must not strand its guides
  if (_polyDraw) _polyStop();
  if (!_draft) return;
  if (_draft.svg)       _draft.svg.remove();
  if (_draft.textInput) _draft.textInput.remove();
  _draft = null;
  _updateAnnotDeleteBtn();
  _refreshEditHitAreas();
}

// ── The live draft as an add_annotation body ────────────────────────────────
// Geometry converted from display px to PDF points. Session/page are NOT set —
// the caller decides which page it lands on, so a copied draft can be pasted
// onto a different one (mirrors _annotInfoToAddBody). Returns null when the
// draft holds nothing worth writing (an empty text note, an image with no
// bitmap); the caller decides what that means.
function _draftToAddBody(d) {
  const s = d.style;
  const scale = d.scale, pageH = d.st.pageH;

  const subtypeMap = { text:'FreeText', callout:'FreeText', rect:'Square', ellipse:'Circle',
                       line:'Line', arrow:'Line', darrow:'Line', cloud:'Polygon',
                       highlight:'Highlight', image:'Stamp', stamp:'Stamp',
                       polygon:'Polygon', pen:'Ink' };
  const subtype = subtypeMap[d.tool];
  if (!subtype) return null;
  if (d.tool === 'stamp' && !(d.stamp && d.stamp.label)) return null;

  const body = {
    subtype, border_color: s.lineColor, border_width: s.lineWidth,
  };
  if (d.author) body.author = d.author;   // preserve author across lift-edit
  // A lifted annotation's thread was deleted with it; send it back to be
  // re-attached, along with the original creation date.
  if (d.created) body.created = d.created;
  if (d.replies && d.replies.length) body.replies = d.replies;

  if (d.tool === 'text') {
    const text = (d.textInput ? d.textInput.value : '').trim();
    if (!text) return null;                  // don't create empty notes
    body.rect       = [d.x/scale, pageH - (d.y + d.h)/scale,
                       (d.x + d.w)/scale, pageH - d.y/scale];
    body.text       = text;
    body.text_color = s.textColor;
    body.font_size  = s.fontSize;
    body.font       = s.font || 'Helvetica';
    // Border box only when "Box" is ticked (weight clamped to ≥1); else none.
    body.border_width = s.textBox ? Math.max(1, s.lineWidth) : 0;
    body.is_comment = !!d.isComment;   // false → "dumb text", kept out of list
  } else if (d.tool === 'callout') {
    const text = (d.textInput ? d.textInput.value : '').trim();
    if (!text) return null;                  // an empty callout points at nothing
    body.rect        = [d.x/scale, pageH - (d.y + d.h)/scale,
                        (d.x + d.w)/scale, pageH - d.y/scale];
    body.callout_tip = [d.tx/scale, pageH - d.ty/scale];
    body.text        = text;
    body.text_color  = s.textColor;
    body.font_size   = s.fontSize;
    body.font        = s.font || 'Helvetica';
    body.border_width = Math.max(0.5, s.lineWidth);
    body.is_comment  = false;
  } else if (d.tool === 'polygon') {
    const closed = !!s.closed;
    if (!d.verts || d.verts.length < (closed ? 3 : 2)) return null;
    body.subtype  = closed ? 'Polygon' : 'PolyLine';
    body.vertices = [].concat(...d.verts.map(p => [p[0] / scale, pageH - p[1] / scale]));
    const cloud = closed && s.lineStyle === 'cloud';
    body.border_style = cloud ? 'cloud' : (s.lineStyle === 'cloud' ? 'solid' : (s.lineStyle || 'solid'));
    if (closed && !cloud && s.fillOn && s.fillColor) body.fill_color = s.fillColor;
    if (!closed) body.line_ends = [s.lineStart || 'none', s.lineEnd || 'none'];
  } else if (d.tool === 'pen') {
    const strokes = (d.strokes || []).filter(st => st.length);
    if (!strokes.length) return null;
    body.ink = strokes.map(st => [].concat(...st.map(p => [p[0] / scale, pageH - p[1] / scale])));
    body.highlighter = !!s.highlighter;
  } else if (_isLineTool(d.tool)) {
    body.line  = [d.x1/scale, pageH - d.y1/scale, d.x2/scale, pageH - d.y2/scale];
    body.line_ends   = _draftLineEnds(d);
    body.arrow       = body.line_ends[1] !== 'none';
    body.arrow_start = body.line_ends[0] !== 'none';
    body.border_style = s.lineStyle === 'cloud' ? 'solid' : (s.lineStyle || 'solid');
  } else {
    body.rect = [d.x/scale, pageH - (d.y + d.h)/scale,
                 (d.x + d.w)/scale, pageH - d.y/scale];
    // Dash style + interior fill — rect & ellipse only.  Cloud is a
    // rectangle style (the server writes the rectangle cloud), never filled.
    if (d.tool === 'rect' || d.tool === 'ellipse') {
      const cloud = d.tool === 'rect' && s.lineStyle === 'cloud';
      body.border_style = cloud ? 'cloud' : (s.lineStyle === 'cloud' ? 'solid' : (s.lineStyle || 'solid'));
      if (s.fillOn && s.fillColor && !cloud) body.fill_color = s.fillColor;
    }
    // Image stamp — send the picked image; server embeds it as a /Stamp.
    if (d.tool === 'image') {
      if (!d.imageData) return null;
      body.image = d.imageData;
    }
    if (d.tool === 'stamp') body.stamp = Object.assign({}, d.stamp);
  }
  return body;
}

// ── Commit the live draft to the PDF ────────────────────────────────────────
function commitDraft() {
  if (!_draft) return;
  const d = _draft;

  const body = _draftToAddBody(d);
  if (!body) { _removeDraft(); return; }   // nothing worth writing
  body.session_id = SESSION_ID;
  body.page_id    = d.page_id;

  const page_id   = d.page_id;
  const wasLifted  = !!d.lifted;
  // A lifted annotation's pre-edit state was already snapshotted by the lift's
  // delete, so the re-commit must not snapshot again — keeps a move/restyle to a
  // single undo step.
  if (wasLifted) body.no_snapshot = true;
  _removeDraft();   // remove the live overlay immediately for snappy feedback

  // Everything the POST needs was captured synchronously above, so queueing the
  // network call is safe even if the user is already drawing the next shape.
  _queueAnnotOp(() => _vFetch('/api/viewer/add_annotation', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  .then(r => r.json())
  .then(data => {
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    allAnnotations[page_id] = data.annotations || [];
    if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
    drawPageAnnotations(page_id);
    _invalidateViewerPage(page_id);
    if (data.thumbnail) {
      const pg = allPages.find(p => p.id === page_id);
      if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
    }
    renderComments();
    showToast(window.t(wasLifted ? 'toast.updated'
                       : body.subtype === 'FreeText' ? 'toast.text_added'
                       : 'toast.added_listed'), 'success');
  })
  // Swallow errors inside the chain (after surfacing a toast) so one failed
  // commit can't wedge every commit that follows it.
  .catch(err => showToast(window.t('toast.failed') + err.message, 'error')));
}

// Commit when the user clicks anywhere outside the page area and the tool panel
// (e.g. a toolbar button or menu) — "click elsewhere locks it in".
document.addEventListener('mousedown', e => {
  if (!_draft) return;
  if (e.target.closest && (e.target.closest('#canvas-area') ||
      e.target.closest('#annot-tools') || e.target.closest('.annot-draft'))) return;
  commitDraft();
}, true);

// ── Annotation undo / redo ───────────────────────────────────────────────────
// History lives server-side (page-bytes snapshots, see viewer.py). The client
// drives it via /api/viewer/undo|redo and keeps the toolbar buttons in sync from
// the undo_count/redo_count every annotation response carries.
let _vUndoCount = 0, _vRedoCount = 0;

function _vUpdateUndoButtons() {
  const u = document.getElementById('v-btn-undo');
  const r = document.getElementById('v-btn-redo');
  if (u) {
    u.disabled = !_vUndoCount;
    u.title = _vUndoCount ? `${window.t('v_btn_undo.undo')} (${_vUndoCount})  Ctrl+Z` : window.t('v_btn_undo.nothing_to_undo_tip');
  }
  if (r) {
    r.disabled = !_vRedoCount;
    r.title = _vRedoCount ? `${window.t('v_btn_redo.redo')} (${_vRedoCount})  Ctrl+Y` : window.t('v_btn_redo.nothing_to_redo_tip');
  }
}

// Update button state from any annotation response that carries history counts.
function vRefreshHistory(data) {
  if (!data) return;
  if (typeof data.undo_count === 'number') _vUndoCount = data.undo_count;
  if (typeof data.redo_count === 'number') _vRedoCount = data.redo_count;
  _vUpdateUndoButtons();
}

function viewerUndo() { _viewerHistory('undo'); }
function viewerRedo() { _viewerHistory('redo'); }

function _viewerHistory(which) {
  if (!SESSION_ID) return;
  // Lock in any in-progress draft first so it becomes part of the history.
  // commitDraft only QUEUES its POST, so this has to queue behind it rather
  // than fire now — otherwise the undo reverses the annotation BEFORE the one
  // the user just drew, and the draw then lands on top of the undone state.
  if (_draft) commitDraft();
  return _queueAnnotOp(() => _viewerHistoryNow(which));
}

async function _viewerHistoryNow(which) {
  try {
    const res  = await _vFetch('/api/viewer/' + which, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: SESSION_ID })
    });
    const data = await res.json();
    if (data.error) { showToast(errText(data), 'error'); return; }
    vRefreshHistory(data);
    if (!data.page_id) {
      showToast(window.t(which === 'undo' ? 'toast.nothing_to_undo' : 'toast.nothing_to_redo'), 'error');
      return;
    }
    const pid = data.page_id;
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    allAnnotations[pid]  = data.annotations || [];
    _editableAnnots[pid] = data.editable || [];
    if (pid === currentPageId) pageAnnotations = allAnnotations[pid];
    if (data.thumbnail) {
      const pg = allPages.find(p => p.id === pid);
      if (pg) { pg.thumbnail = data.thumbnail; renderThumbList(); }
    }
    // A restored snapshot can be a different SIZE — undoing a crop is exactly
    // that — so take the dimensions the server measured rather than leaving the
    // page laid out at the size the undo just replaced.
    _applyPageSize(pid, data.width_pts, data.height_pts);
    _invalidateViewerPage(pid);    // re-render the page raster
    // The restored bytes are different text: the Pointer's ids are stale.
    _etInvalidate(pid);
    drawPageAnnotations(pid);
    // A document-wide step (Layout's header/footer) restores other pages too.
    (data.also || []).forEach(o => {
      allAnnotations[o.page_id]  = o.annotations || [];
      _editableAnnots[o.page_id] = o.editable || [];
      if (o.page_id === currentPageId) pageAnnotations = allAnnotations[o.page_id];
      const pg = allPages.find(p => p.id === o.page_id);
      if (pg && o.thumbnail) pg.thumbnail = o.thumbnail;
      _applyPageSize(o.page_id, o.width_pts, o.height_pts);
      _invalidateViewerPage(o.page_id);
      _etInvalidate(o.page_id);
      drawPageAnnotations(o.page_id);
    });
    if (data.also && data.also.length) renderThumbList();
    renderComments();
    _scrollPageIntoView(pid);
    showToast(window.t(which === 'undo' ? 'toast.undone' : 'toast.redone'), 'success');
  } catch (err) {
    showToast(window.t(which === 'undo' ? 'toast.undo_failed' : 'toast.redo_failed')
              + err.message, 'error');
  }
}

// Bring the page an undo/redo touched into view (it may be off-screen) so the
// change is visible. No-op if it's already the current page.
function _scrollPageIntoView(page_id) {
  if (page_id === currentPageId) return;
  const block = document.getElementById('page-block-' + page_id);
  if (block) block.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// Keyboard: Ctrl/Cmd+Z = undo, Ctrl/Cmd+Y or Ctrl/Cmd+Shift+Z = redo.
// Only while the viewer panel is active and focus isn't in a text field (so it
// doesn't hijack typing in the comment box, search, or a text-annotation editor).
document.addEventListener('keydown', function(e) {
  if (!(e.ctrlKey || e.metaKey)) return;
  const k = (e.key || '').toLowerCase();
  if (k !== 'z' && k !== 'y') return;
  const pv = document.getElementById('panel-viewer');
  if (!pv || pv.style.display === 'none') return;
  const tag = (document.activeElement && document.activeElement.tagName) || '';
  if (/^(INPUT|TEXTAREA|SELECT)$/.test(tag) || document.activeElement?.isContentEditable)
    return;
  if (k === 'z' && !e.shiftKey) { e.preventDefault(); viewerUndo(); }
  else                          { e.preventDefault(); viewerRedo(); }  // Ctrl+Y / Ctrl+Shift+Z
});

// True while the viewer owns the clipboard keys: its panel is up and the user
// isn't typing (a field must keep the native copy/paste).
function _viewerClipboardContext() {
  const pv = document.getElementById('panel-viewer');
  if (!pv || pv.style.display === 'none') return false;
  const ae = document.activeElement;
  const tag = (ae && ae.tagName) || '';
  if (/^(INPUT|TEXTAREA|SELECT)$/.test(tag) || ae?.isContentEditable) return false;
  return true;
}

// Ctrl/Cmd+C copies whichever annotation selection is live, and there are two
// kinds. Clicking one annotation LIFTS it into a draft — that is what "selected"
// means for a single annotation, so copy it; a marquee round several yields an
// area selection. Without the first case the obvious gesture (click a shape,
// Ctrl+C) was a silent no-op even though the shape looked selected.
//
// Text copy is untouched: it happens eagerly at selection time in
// _selectTextInRect, and while a text note is being typed focus sits in the
// inline <textarea>, so _viewerClipboardContext() defers to the native copy.
document.addEventListener('keydown', function(e) {
  if (!(e.ctrlKey || e.metaKey)) return;
  if ((e.key || '').toLowerCase() !== 'c') return;
  if (!_viewerClipboardContext()) return;
  if (_draft) { e.preventDefault(); _copyLiveDraft(); return; }
  if (!_areaSelection?.items.length) return;
  e.preventDefault();
  _copyAreaSelection();
});

// Snapshot the live draft onto the annotation clipboard, in the same shape
// _copyAreaSelection produces so Ctrl+V handles both identically. The draft
// itself is left alone — Ctrl+V commits it before pasting, so a click-copy-paste
// keeps the original and adds the copy.
function _copyLiveDraft() {
  const body = _draftToAddBody(_draft);
  if (!body) { showToast(window.t('toast.nothing_to_copy'), 'error'); return; }
  // A copy is a new item: it starts its own history, and does not bring the
  // original's discussion with it (a lifted draft carries both).
  delete body.replies; delete body.created;
  let g = body.rect || body.line;
  if (!g) {                                   // vertex shapes and ink: their points' bbox
    const fl = body.vertices || [].concat(...(body.ink || []));
    const xs = fl.filter((_, i) => i % 2 === 0), ys = fl.filter((_, i) => i % 2 === 1);
    g = [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
  }
  _annotClipboard = { items: [body], bbox: {
    x1: Math.min(g[0], g[2]), y1: Math.min(g[1], g[3]),
    x2: Math.max(g[0], g[2]), y2: Math.max(g[1], g[3]) } };
  showToast(1 + window.t('toast.annots_copied'), 'success');
}

// Ctrl/Cmd+V, in two halves, and the split is deliberate.
//
// The in-app annotation clipboard is pasted from KEYDOWN, because it needs no
// access to the system clipboard at all — the bodies are already in memory. It
// must not be made to depend on a `paste` event: that event is delivered only
// when the embedder allows clipboard access AND the browser picks a paste
// target, neither of which this feature ever needed. (Routing it through
// `paste` in v2.23 is exactly what stopped it working.)
document.addEventListener('keydown', function(e) {
  if (!(e.ctrlKey || e.metaKey)) return;
  if ((e.key || '').toLowerCase() !== 'v') return;
  if (!_viewerClipboardContext()) return;
  if (!_annotClipboard?.items.length) return;   // nothing copied → leave the
  e.preventDefault();                           // key for the paste handler
  if (_draft) commitDraft();   // accept any in-progress edit first
  _pasteAnnotClipboard();
});

// A bitmap on the SYSTEM clipboard is only readable from the `paste` event, so
// image paste lives here. It is reached only when the keydown above declined —
// i.e. when nothing has been copied in-app — so an in-app copy keeps the
// precedence it has always had and an image paste can never double-fire.
document.addEventListener('paste', function(e) {
  if (!_viewerClipboardContext()) return;
  const file = _clipboardImageFile(e);
  if (!file) return;
  e.preventDefault();
  if (_blockedByRestriction()) return;
  _pasteImageFile(file);
});
