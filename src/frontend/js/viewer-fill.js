/* Signatures, ticks, crosses and dates; measuring distances and areas. */

// Write one finished item straight away (nothing to adjust first).
async function _placeItem(page_id, body, doneKey) {
  try {
    const res  = await _queueAnnotOp(() => _vFetch('/api/viewer/add_annotation', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ session_id: SESSION_ID, page_id }, body))
    }));
    const data = await res.json();
    if (data.error) throw apiErr(data);
    if (typeof pwSetDocDirty === 'function') pwSetDocDirty(true);
    vRefreshHistory(data);
    allAnnotations[page_id] = data.annotations || [];
    if (page_id === currentPageId) pageAnnotations = allAnnotations[page_id];
    drawPageAnnotations(page_id);
    _invalidateViewerPage(page_id);
    showToast(window.t(doneKey), 'success');
  } catch (err) {
    showToast(window.t('toast.failed') + err.message, 'error');
  }
}

// ── Tick, cross and date ─────────────────────────────────────────────────────
// Page content, like a signature: not in the Comments list, but it can be
// picked up again and moved.  Points of the mark in a box of side 1, y up.
const _FILL_MARKS = {
  tick:  [[[0, .45], [.35, .08], [1, .95]]],
  cross: [[[.08, .08], [.92, .92]], [[.08, .92], [.92, .08]]],
};
function _isMarkTool(tool) { return tool === 'tick' || tool === 'cross'; }
function _markSizePt() {
  return Math.min(200, Math.max(4, parseFloat(_ctlVal('at-mark-size', '14')) || 14));
}
function _markWidthPt() { return Math.max(.5, Math.round(_markSizePt() * 1.2) / 10); }

function _placeMark(page_id, tool, px, py) {
  const s = _markSizePt();
  return _placeItem(page_id, {
    subtype: 'Ink', fill_mark: tool === 'tick' ? 'Tick' : 'Cross',
    ink: _FILL_MARKS[tool].map(st => [].concat(
      ...st.map(([x, y]) => [px + (x - .5) * s, py + (y - .5) * s]))),
    border_color: _hexToRgb01(_ctlVal('at-mark-color', '#000000')), border_width: _markWidthPt(),
  }, 'toast.fill_placed');
}

// A new size for the mark being edited: the strokes grow about their middle.
function _markSizeChanged() {
  if (!_draft || !_isMarkTool(_draft.tool)) return;
  const pts = _draftPoints(_draft);
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const cx = (Math.min(...xs) + Math.max(...xs)) / 2, cy = (Math.min(...ys) + Math.max(...ys)) / 2;
  const now = Math.max(Math.max(...xs) - Math.min(...xs), Math.max(...ys) - Math.min(...ys));
  const k = _markSizePt() * _draft.scale * (_draft.tool === 'cross' ? .84 : 1) / (now || 1);
  _draft.strokes = _draft.strokes.map(st => st.map(p => [cx + (p[0] - cx) * k, cy + (p[1] - cy) * k]));
  _draft.style = _toolStyle();
  _draftRender();
}

// The size of a mark picked up from the page, for the panel.
function _markSizeOf(info) {
  const xs = [].concat(...info.strokes.map(st => st.filter((_, i) => !(i % 2))));
  return Math.round((Math.max(...xs) - Math.min(...xs)) / (info.tool === 'cross' ? .84 : 1));
}

function _today() {
  let lang = (window.I18N && I18N.lang && I18N.lang()) || undefined;
  // The system's own form of that language, if it has one: en-GB writes 24/12.
  const own = (typeof navigator !== 'undefined' && navigator.languages) || [];
  lang = own.find(l => String(l).split('-')[0] === lang && l !== lang) || lang;
  return new Date().toLocaleDateString(lang, { day: '2-digit', month: '2-digit', year: 'numeric' });
}
function _dateFill() {
  const el = document.getElementById('at-date-text');
  if (el && !el.value.trim()) el.value = _today();
}
function _placeDate(page_id, px, py) {
  const text = (_ctlVal('at-date-text', '') || '').trim() || _today();
  const s = _toolStyle(), pad = _textPadPt(s.fontSize);
  // As wide as the server's own estimate of a line, so it never wraps.
  const w = 2 * pad + (text.length + 1) * s.fontSize * .55, h = 2 * pad + _textLhPt(s.fontSize);
  return _placeItem(page_id, {
    subtype: 'FreeText', fill_mark: 'Date', text, rect: [px - pad, py - h / 2, px - pad + w, py + h / 2],
    text_color: s.textColor, font_size: s.fontSize, font: s.font, border_width: 0, is_comment: false,
  }, 'toast.fill_placed');
}

// ── Signature: typed, drawn or a picture → an image on the page ──────────────
let _sigStrokes = [];            // Draw: [[x, y], …] per stroke, px of the pad
let _sigPic     = null;          // Picture: the image as chosen
let _sigPicked  = null;          // the signature in hand: {dataUrl, w, h} (px)
let _sigKept    = null;          // signatures kept for next time

function _sigMode() { return _ctlVal('at-sig-mode', 'type') || 'type'; }

// Show the settings of the way chosen, and the signature it gives.
function _sigPreview() {
  const mode = _sigMode();
  const show = (id, on) => { const el = document.getElementById(id); if (el) el.style.display = on ? '' : 'none'; };
  show('at-sig-type', mode === 'type');
  show('at-sig-draw', mode === 'draw');
  show('at-sig-image', mode === 'image');
  show('at-sig-color-fld', mode !== 'image');
  show('at-sig-preview', mode === 'type' || (mode === 'image' && _sigPicked));
  if (mode === 'draw') _sigPadDraw();
  const el = document.getElementById('at-sig-preview');
  if (!el) return;
  el.textContent = '';
  if (mode === 'image') {
    if (_sigPicked) {
      const im = document.createElement('img');
      im.src = _sigPicked.dataUrl;
      im.alt = window.t('at_tool_signature.sign');
      el.appendChild(im);
    }
    return;
  }
  el.textContent      = (_ctlVal('at-sig-name', '') || '').trim() || window.t('ui.sig_placeholder');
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

function _sigPadPaint(ctx, strokes, k, dx, dy) {
  ctx.strokeStyle = ctx.fillStyle = _ctlVal('at-sig-color', '#1a1a80');
  ctx.lineWidth = 2.4 * k;
  ctx.lineCap = ctx.lineJoin = 'round';
  strokes.forEach(st => {
    ctx.beginPath();
    ctx.moveTo((st[0][0] - dx) * k, (st[0][1] - dy) * k);
    // Curves through the midpoints: a mouse gives corners, a hand does not.
    for (let i = 1; i < st.length - 1; i++) {
      const [x, y] = st[i], [nx, ny] = st[i + 1];
      ctx.quadraticCurveTo((x - dx) * k, (y - dy) * k, ((x + nx) / 2 - dx) * k, ((y + ny) / 2 - dy) * k);
    }
    const e = st[st.length - 1];
    ctx.lineTo((e[0] - dx) * k + (st.length === 1 ? .1 : 0), (e[1] - dy) * k);
    ctx.stroke();
  });
}

function _sigPadDraw() {
  const c = document.getElementById('at-sig-pad');
  if (!c) return;
  const k = window.devicePixelRatio || 1;
  c.width = Math.round((c.clientWidth || 230) * k);
  c.height = Math.round((c.clientHeight || 90) * k);
  _sigPadPaint(c.getContext('2d'), _sigStrokes, k, 0, 0);
}
function sigPadClear() { _sigStrokes = []; _sigPadDraw(); }

function _sigPadDown(e) {
  if (e.button) return;
  const c = e.currentTarget, r = c.getBoundingClientRect();
  const at = ev => [ev.clientX - r.left, ev.clientY - r.top];
  e.preventDefault();
  if (c.setPointerCapture && e.pointerId != null) c.setPointerCapture(e.pointerId);
  const st = [at(e)];
  _sigStrokes.push(st);
  const move = ev => { st.push(at(ev)); _sigPadDraw(); };
  const up = () => { c.removeEventListener('pointermove', move); c.removeEventListener('pointerup', up);
                     c.removeEventListener('pointercancel', up); };
  c.addEventListener('pointermove', move);
  c.addEventListener('pointerup', up);
  c.addEventListener('pointercancel', up);
  _sigPadDraw();
}

// The drawing, trimmed to its ink.
function _sigDrawnPng() {
  const pts = [].concat(..._sigStrokes);
  if (pts.length < 2) return null;
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]), pad = 4, k = 4;
  const x = Math.min(...xs) - pad, y = Math.min(...ys) - pad;
  const c = document.createElement('canvas');
  c.width  = Math.ceil((Math.max(...xs) - x + pad) * k);
  c.height = Math.ceil((Math.max(...ys) - y + pad) * k);
  _sigPadPaint(c.getContext('2d'), _sigStrokes, k, x, y);
  return { dataUrl: c.toDataURL('image/png'), w: c.width, h: c.height };
}

function sigPickImage() {
  const inp = document.getElementById('at-sig-file');
  if (!inp) return;
  inp.value = '';
  inp.onchange = () => {
    const file = inp.files && inp.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const img = new Image();
      img.onload = () => { _sigPic = img; sigImageChanged(); };
      img.onerror = () => showToast(window.t('toast.could_not_read_that_image'), 'error');
      img.src = reader.result;
    };
    reader.onerror = () => showToast(window.t('toast.could_not_read_that_file'), 'error');
    reader.readAsDataURL(file);
  };
  inp.click();
}

// Paper to nothing: light pixels go clear, ink keeps its colour.  In place;
// returns the box that still has ink, [x1, y1, x2, y2), or null.
function _clearPaper(px, w, h) {
  let x1 = w, y1 = h, x2 = 0, y2 = 0;
  for (let i = 0, n = 0; i < px.length; i += 4, n++) {
    const light = Math.min(px[i], px[i + 1], px[i + 2]);
    px[i + 3] = Math.round(px[i + 3] * Math.min(1, Math.max(0, (225 - light) / 70)));
    if (px[i + 3] > 40) {
      const x = n % w, y = (n / w) | 0;
      if (x < x1) x1 = x;
      if (x >= x2) x2 = x + 1;
      if (y < y1) y1 = y;
      if (y >= y2) y2 = y + 1;
    }
  }
  return x2 > x1 && y2 > y1 ? [x1, y1, x2, y2] : null;
}

function sigImageChanged() {
  if (!_sigPic) return;
  const k = Math.min(1, 1200 / Math.max(_sigPic.naturalWidth, _sigPic.naturalHeight, 1));
  let c = document.createElement('canvas');
  c.width  = Math.max(1, Math.round(_sigPic.naturalWidth * k));
  c.height = Math.max(1, Math.round(_sigPic.naturalHeight * k));
  const ctx = c.getContext('2d');
  ctx.drawImage(_sigPic, 0, 0, c.width, c.height);
  if ((document.getElementById('at-sig-nobg') || {}).checked) {
    const d = ctx.getImageData(0, 0, c.width, c.height);
    const box = _clearPaper(d.data, c.width, c.height);
    if (box) {
      ctx.putImageData(d, 0, 0);
      const cut = document.createElement('canvas');
      cut.width = box[2] - box[0]; cut.height = box[3] - box[1];
      cut.getContext('2d').drawImage(c, -box[0], -box[1]);
      c = cut;
    }
  }
  _sigPicked = { dataUrl: c.toDataURL('image/png'), w: c.width, h: c.height };
  _sigPreview();
}

// The signature the panel describes, or null after saying what is missing.
function _sigCurrent() {
  const mode = _sigMode();
  let sig = null;
  if (mode === 'draw') sig = _sigDrawnPng();
  else if (mode === 'image') sig = _sigPicked;
  else {
    const name = (_ctlVal('at-sig-name', '') || '').trim();
    const size = Math.min(96, Math.max(8, parseInt(_ctlVal('at-sig-size', '24'), 10) || 24));
    if (name) sig = _renderSignaturePng(name, _ctlVal('at-sig-font', "'Segoe Script', cursive"),
                                        size, _ctlVal('at-sig-color', '#1a1a80'));
  }
  if (!sig) showToast(window.t({ draw: 'toast.sig_draw_first', image: 'toast.sig_pick_first' }[mode]
                               || 'toast.type_a_name_in_the_signature'), 'error');
  return sig;
}

async function _placeSignature(page_id, px, py) {
  const img = _sigCurrent();
  if (!img) return;
  const size = Math.min(96, Math.max(8, parseInt(_ctlVal('at-sig-size', '24'), 10) || 24));
  // The picture's own shape; as high as the chosen size × 1.4.
  const h = size * 1.4, w = h * (img.w / img.h);
  await _placeItem(page_id, { subtype: 'Stamp', rect: [px, py - h, px + w, py], image: img.dataUrl },
                   'toast.signature_placed');
}

// Signatures kept for next time (this computer only; services/signatures.py).
async function _sigLoadKept(body) {
  try {
    const res = await apiFetch('/api/signatures', body && {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const data = await res.json();
    if (data.error) throw apiErr(data);
    _sigKept = data.signatures || [];
    _sigShowKept();
    return true;
  } catch (err) {
    if (body) showToast(window.t('toast.failed') + err.message, 'error');
    return false;
  }
}
async function sigKeep() {
  const sig = _sigCurrent();
  if (sig && await _sigLoadKept({ image: sig.dataUrl })) showToast(window.t('toast.sig_kept'), 'success');
}
function _sigShowKept() {
  const box = document.getElementById('at-sig-kept');
  if (!box) return;
  box.innerHTML = '';
  box.style.display = _sigKept && _sigKept.length ? '' : 'none';
  (_sigKept || []).forEach(row => {
    const cell = document.createElement('div');
    cell.className = 'sig-kept';
    const use = document.createElement('button');
    use.className = 'sig-kept-use';
    use.title = window.t('at_sig_props.use_tip');
    use.setAttribute('aria-label', use.title);
    const im = document.createElement('img');
    im.src = row.image; im.alt = '';
    use.appendChild(im);
    use.onclick = () => _sigUse(row.image);
    const del = document.createElement('button');
    del.className = 'sig-kept-del';
    del.textContent = '×';
    del.title = window.t('at_sig_props.forget_tip');
    del.setAttribute('aria-label', del.title);
    del.onclick = () => _sigLoadKept({ forget: row.id });
    cell.appendChild(use); cell.appendChild(del);
    box.appendChild(cell);
  });
}
function _sigUse(dataUrl) {
  const img = new Image();
  img.onload = () => {
    _sigPic = null;                    // already as it should look
    _sigPicked = { dataUrl, w: img.naturalWidth, h: img.naturalHeight };
    const mode = document.getElementById('at-sig-mode');
    if (mode) mode.value = 'image';
    _sigPreview();
  };
  img.src = dataUrl;
}
function _sigArm() {
  const pad = document.getElementById('at-sig-pad');
  if (pad && !pad._bound) { pad._bound = true; pad.addEventListener('pointerdown', _sigPadDown); }
  _sigPreview();
  if (!_sigKept) _sigLoadKept();
}

// ── Measuring ────────────────────────────────────────────────────────────────
// The number is worded here for the preview and by pdf/measure.py for the page;
// tests/js/viewer_fill_tools.test.mjs and tests/test_measure.py share their cases.
const _MM_PER_UNIT = { mm: 1, cm: 10, m: 1000, in: 25.4, ft: 304.8 };
function _measureParams() {
  const unit = _ctlVal('at-ms-unit', 'mm');
  const ratio = parseFloat(_ctlVal('at-ms-ratio', '1'));
  return { ratio: ratio > 0 && isFinite(ratio) ? ratio : 1, unit: _MM_PER_UNIT[unit] ? unit : 'mm' };
}
// pts: PDF points.  '12.50 m' along them, '3.20 m²' inside them when closed.
function _measureLabel(pts, closed, ratio, unit) {
  const k = 25.4 / 72 * ratio / _MM_PER_UNIT[unit];
  if (closed) {
    const a = pts.reduce((s, p, i) => {
      const q = pts[(i + 1) % pts.length];
      return s + p[0] * q[1] - q[0] * p[1];
    }, 0);
    return (Math.abs(a) / 2 * k * k).toFixed(2) + ' ' + unit + '²';
  }
  let L = 0;
  for (let i = 1; i < pts.length; i++) L += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
  return (L * k).toFixed(2) + ' ' + unit;
}
function _measureMode() { return _ctlVal('at-ms-mode', 'distance') === 'area' ? 'area' : 'distance'; }

// The number on a measurement still being drawn or adjusted.
function _measureDrawLabel(svg, d, pts) {
  const closed = d.kind === 'poly';
  if (pts.length < (closed ? 3 : 2)) return;
  const m = _measureParams();
  const text = _measureLabel(pts.map(p => [p[0] / d.scale, p[1] / d.scale]), closed, m.ratio, m.unit);
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const cx = (Math.min(...xs) + Math.max(...xs)) / 2, cy = (Math.min(...ys) + Math.max(...ys)) / 2;
  const fs = 9 * d.scale, w = text.length * fs * .56 + 6 * d.scale, h = fs + 4 * d.scale;
  const mk = (tag, at) => {
    const el = document.createElementNS(NS_SVG, tag);
    for (const k in at) el.setAttribute(k, at[k]);
    el.style.pointerEvents = 'none';
    svg.appendChild(el);
    return el;
  };
  mk('rect', { x: cx - w / 2, y: cy - h / 2, width: w, height: h, fill: '#fff' });
  mk('text', { x: cx, y: cy + fs * .34, 'text-anchor': 'middle', 'font-size': fs, class: 'ms-label',
               'font-family': 'Helvetica, Arial, sans-serif', fill: _rgbCss(d.style.lineColor) })
    .textContent = text;
}

function measureChanged() {
  _measureRows();
  if (_draft && _draft.tool === 'measure') _draftRender();
}
// "This line is really … long" is offered while there is a line to say it of.
function _measureRows() {
  const row = document.getElementById('at-ms-real-row');
  if (row) row.style.display = _draft && _draft.tool === 'measure' && _draft.kind === 'line' ? '' : 'none';
}
function measureSetReal() {
  const el = document.getElementById('at-ms-real'), d = _draft;
  const real = el ? parseFloat(el.value) : 0;
  if (!(real > 0) || !d || d.tool !== 'measure' || d.kind !== 'line') return;
  const mm = Math.hypot(d.x2 - d.x1, d.y2 - d.y1) / d.scale * 25.4 / 72;
  if (!mm) return;
  const ratio = document.getElementById('at-ms-ratio');
  if (ratio) ratio.value = +(real * _MM_PER_UNIT[_measureParams().unit] / mm).toPrecision(6);
  el.value = '';
  measureChanged();
}
function _measureSync(info) {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
  set('at-ms-mode', info.line ? 'distance' : 'area');
  set('at-ms-ratio', info.measure.ratio);
  set('at-ms-unit', info.measure.unit);
}
