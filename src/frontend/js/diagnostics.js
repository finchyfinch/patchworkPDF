// ─── Diagnostics window (About > Diagnostics, v3.6) ──────────────────────────
// Live memory / performance figures and the tail of logfile.log, for
// troubleshooting.  Backend: services/diagnostics.py (/api/diagnostics/*).
//
// It is a modal, not a tab: every tab is a document (loading, unsaved flags,
// crash recovery and the session cap all assume so), and a native second
// window brings back the WebView2 focus traps.  It polls ONLY while open, and
// not while the window is hidden; at ~1.2 requests a second it is far inside
// the rate limit.
//
// Memory per tab: the OS cannot attribute memory to a tab — all tabs share one
// Python process and one WebView renderer.  The table shows the data the server
// holds for each document, which is what grows with it.

let _diagOpen       = false;
let _diagPrevFocus  = null;
let _diagStatsTimer = null;
let _diagLogTimer   = null;
let _diagLogOffset  = -1;          // -1 → next read is the initial tail
let _diagLogLines   = [];          // [{text, level}]
let _diagInfo       = null;        // last /api/diagnostics/info
let _diagStats      = null;        // last /api/diagnostics/stats
let _diagClient     = null;        // what the page itself can tell (GPU, screen)
let _diagBusy       = { stats: false, log: false };

const _DIAG_STATS_MS   = 2000;
const _DIAG_LOG_MS     = 1500;
const _DIAG_MAX_LINES  = 5000;
const _DIAG_LEVEL_RE   = /^\S+ \S+\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL)\b/;

function _dT(key, en, params) {
  let s = (typeof window.t === 'function') ? window.t(key, params) : key;
  if (!s || s === key) {
    s = en;
    if (params) s = s.replace(/\{(\w+)\}/g, (m, k) => (params[k] != null ? String(params[k]) : m));
  }
  return s;
}

function _diagFmtBytes(n) {
  if (n == null || isNaN(n)) return '—';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0, v = Number(n);
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return (i === 0 ? v.toFixed(0) : v.toFixed(v >= 100 ? 0 : 1)) + ' ' + u[i];
}

function _diagFmtDuration(s) {
  s = Math.max(0, Math.round(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return (h ? h + 'h ' : '') + (h || m ? m + 'm ' : '') + sec + 's';
}

function _diagEl(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

// key/value rows into a .diag-kv container — textContent only (file names and
// paths come from the user's disk, never inject them as HTML).
function _diagKv(container, rows) {
  if (!container) return;
  container.textContent = '';
  for (const r of rows) {
    if (!r) continue;
    container.appendChild(_diagEl('div', 'k', r[0]));
    const v = _diagEl('div', 'v' + (r[2] ? ' ' + r[2] : ''), r[1] == null || r[1] === '' ? '—' : String(r[1]));
    if (r[3]) v.title = r[3];
    container.appendChild(v);
  }
}

// ── What only the page can tell: GPU, screen, JS heap ─────────────────────────
function _diagClientInfo() {
  const out = {
    user_agent: navigator.userAgent,
    language: (window.I18N && window.I18N.lang) || document.documentElement.lang || '',
    device_pixel_ratio: window.devicePixelRatio || 1,
    screen: (screen && screen.width) ? (screen.width + '×' + screen.height) : '',
    viewport: window.innerWidth + '×' + window.innerHeight,
    gpu_renderer: '', gpu_vendor: '', webgl: false,
  };
  try {
    const c = document.createElement('canvas');
    const gl = c.getContext('webgl') || c.getContext('experimental-webgl');
    if (gl) {
      out.webgl = true;
      const ext = gl.getExtension('WEBGL_debug_renderer_info');
      out.gpu_renderer = String(ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER));
      out.gpu_vendor   = String(ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL)   : gl.getParameter(gl.VENDOR));
      const lose = gl.getExtension('WEBGL_lose_context');
      if (lose) lose.loseContext();
    }
  } catch (e) { /* no WebGL: reported as software */ }
  return out;
}

function _diagSoftwareGpu(r) {
  return !r || /swiftshader|llvmpipe|softpipe|software|basic render/i.test(r);
}

function _diagJsHeap() {
  const m = performance && performance.memory;   // Chromium (WebView2) only
  return m ? { used: m.usedJSHeapSize, total: m.totalJSHeapSize } : null;
}

// ── Open / close ──────────────────────────────────────────────────────────────
function _diagFocusables() {
  const box = document.querySelector('#diag-modal .diag-box');
  if (!box) return [];
  return Array.from(box.querySelectorAll('button, input, select, [tabindex]:not([tabindex="-1"])'))
    .filter(el => el.offsetParent !== null && !el.disabled);
}

function _diagKey(e) {
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeDiagnostics(); return; }
  if (e.key !== 'Tab') return;
  const f = _diagFocusables();
  if (!f.length) return;
  const first = f[0], last = f[f.length - 1], a = document.activeElement;
  if (e.shiftKey) { if (a === first || !f.includes(a)) { e.preventDefault(); last.focus(); } }
  else            { if (a === last  || !f.includes(a)) { e.preventDefault(); first.focus(); } }
}

function openDiagnostics() {
  const m = document.getElementById('diag-modal');
  if (!m || _diagOpen) return;
  _diagOpen = true;
  _diagPrevFocus = document.activeElement;
  m.style.display = 'flex';
  document.addEventListener('keydown', _diagKey, true);
  document.addEventListener('visibilitychange', _diagVisibility);
  _diagClient = _diagClientInfo();
  _diagLogOffset = -1;
  _diagLogLines = [];
  const log = document.getElementById('diag-log');
  if (log) log.textContent = '';
  const follow = document.getElementById('diag-log-follow');
  if (follow) follow.checked = true;
  _diagLoadInfo();
  _diagStartPolling();
  const f = _diagFocusables();
  const close = f.find(b => b.classList && b.classList.contains('btn-accent'));
  (close || f[0] || m).focus && (close || f[0] || m).focus();
}

function closeDiagnostics() {
  const m = document.getElementById('diag-modal');
  if (!m) return;
  _diagOpen = false;
  _diagStopPolling();
  m.style.display = 'none';
  document.removeEventListener('keydown', _diagKey, true);
  document.removeEventListener('visibilitychange', _diagVisibility);
  if (_diagPrevFocus && _diagPrevFocus.focus) _diagPrevFocus.focus();
  _diagPrevFocus = null;
  _diagLogLines = [];                       // don't keep 5000 lines alive
  const log = document.getElementById('diag-log');
  if (log) log.textContent = '';
}

function _diagStartPolling() {
  _diagStopPolling();
  _diagPollStats();
  _diagPollLog();
  _diagStatsTimer = setInterval(_diagPollStats, _DIAG_STATS_MS);
  _diagLogTimer   = setInterval(_diagPollLog, _DIAG_LOG_MS);
}

function _diagStopPolling() {
  clearInterval(_diagStatsTimer); _diagStatsTimer = null;
  clearInterval(_diagLogTimer);   _diagLogTimer = null;
}

function _diagVisibility() {
  if (!_diagOpen) return;
  if (document.hidden) _diagStopPolling();
  else _diagStartPolling();
}

// ── Data ──────────────────────────────────────────────────────────────────────
async function _diagLoadInfo() {
  try {
    const r = await apiFetch('/api/diagnostics/info');
    if (!r.ok) return;
    _diagInfo = await r.json();
    _diagRenderEnv();
    const dbg = document.getElementById('diag-log-debug');
    if (dbg) dbg.checked = _diagInfo.log_level === 'DEBUG';
  } catch (e) { /* leave the section empty */ }
}

async function _diagPollStats() {
  if (!_diagOpen || _diagBusy.stats) return;
  _diagBusy.stats = true;
  try {
    const r = await apiFetch('/api/diagnostics/stats');
    if (r.ok) {
      _diagStats = await r.json();
      _diagRenderMemory();
      _diagRenderPerf();
      _diagRenderDocs();
    }
  } catch (e) { /* next tick */ }
  finally { _diagBusy.stats = false; }
}

async function _diagPollLog() {
  if (!_diagOpen || _diagBusy.log) return;
  _diagBusy.log = true;
  try {
    const r = await apiFetch('/api/diagnostics/log?offset=' + encodeURIComponent(_diagLogOffset));
    if (!r.ok) return;
    const d = await r.json();
    if (!_diagOpen) return;
    if (d.rotated) _diagAppendLines(['— ' + _dT('diag.log_rotated', 'log file rotated') + ' —']);
    _diagLogOffset = d.offset;
    if (d.text) _diagAppendLines(d.text.replace(/\n$/, '').split('\n'));
  } catch (e) { /* next tick */ }
  finally { _diagBusy.log = false; }
}

// ── Rendering ─────────────────────────────────────────────────────────────────
function _diagRenderMemory() {
  const s = _diagStats; if (!s) return;
  const p = s.process || {};
  const rows = [];
  if (!p.available) {
    rows.push([_dT('diag.memory', 'Memory'), _dT('diag.no_psutil', 'Process details are not available in this build.'), 'bad']);
  } else {
    const main = p.main || {};
    rows.push([_dT('diag.mem_app', 'App (Python)'),
               _diagFmtBytes(main.private || main.rss) + (main.private ? '  (RSS ' + _diagFmtBytes(main.rss) + ')' : '')]);
    rows.push([_dT('diag.mem_webview', 'Display (WebView)'),
               _diagFmtBytes(p.webview_private || p.webview_rss) + '  · ' +
               _dT('diag.processes_other', '{count} processes', { count: p.webview_count })]);
    const other = (p.children_count || 0) - (p.webview_count || 0);
    if (other > 0) rows.push([_dT('diag.mem_other', 'Other helpers'),
               _diagFmtBytes(p.children_rss - p.webview_rss) + '  · ' +
               _dT('diag.processes_other', '{count} processes', { count: other })]);
    rows.push([_dT('diag.mem_total', 'Total'),
               _diagFmtBytes((main.private || main.rss) + (p.webview_private || p.webview_rss) +
                             Math.max(0, (p.children_rss || 0) - (p.webview_rss || 0)))]);
  }
  const heap = _diagJsHeap();
  if (heap) rows.push([_dT('diag.mem_js', 'Page scripts (JS heap)'), _diagFmtBytes(heap.used)]);
  rows.push([_dT('diag.mem_docs', 'Document data'), _diagFmtBytes(s.sessions_total_bytes)]);
  if (p.available) {
    rows.push([_dT('diag.mem_system', 'System memory'),
               _dT('diag.mem_system_value', '{free} free of {total}',
                   { free: _diagFmtBytes(p.system_available), total: _diagFmtBytes(p.system_total) }),
               p.system_percent > 90 ? 'bad' : '']);
    const main = p.main || {};
    rows.push([_dT('diag.threads', 'Threads'), main.threads != null ? main.threads : s.threads]);
    if (main.handles != null) rows.push([_dT('diag.handles', 'Open handles'), main.handles]);
  }
  rows.push([_dT('diag.uptime', 'Running for'), _diagFmtDuration(s.uptime_s)]);
  _diagKv(document.getElementById('diag-memory'), rows);
}

function _diagRenderPerf() {
  const s = _diagStats; if (!s) return;
  const L = s.render_lock || {}, R = s.requests || {}, st = s.storage || {};
  const rows = [
    [_dT('diag.render_wait', 'Waiting for the renderer'),
     _dT('diag.render_wait_value', 'avg {avg} ms · max {max} ms · {waited} of {total} waited',
         { avg: L.recent_wait_avg_ms, max: L.recent_wait_max_ms,
           waited: L.contended, total: L.acquisitions }),
     L.recent_wait_avg_ms > 250 ? 'bad' : '',
     _dT('diag.render_wait_tip', 'All PDF rendering runs one job at a time. High waits mean pages queue behind other work (OCR, saving, other pages).')],
    [_dT('diag.render_time', 'Time rendering'),
     _dT('diag.ms_avg_max', 'avg {avg} ms · max {max} ms',
         { avg: L.recent_hold_avg_ms, max: L.recent_hold_max_ms })],
    [_dT('diag.requests', 'Requests (last minute)'),
     _dT('diag.requests_value', '{count} · avg {avg} ms', { count: R.last_minute, avg: R.last_minute_avg_ms })],
    [_dT('diag.requests_problems', 'Failed / slowed down'),
     (R.errors || 0) + ' / ' + (R.throttled || 0), (R.errors || R.throttled) ? 'bad' : ''],
    [_dT('diag.storage_temp', 'Temporary files'),
     _diagFmtBytes((st.upload_temp || {}).bytes), '', (st.upload_temp || {}).path],
    [_dT('diag.storage_recovery', 'Recovery snapshots'),
     _diagFmtBytes((st.recovery || {}).bytes), '', (st.recovery || {}).path],
  ];
  const slow = (R.recent_slowest || []).slice(0, 4);
  slow.forEach((q, i) => rows.push([i === 0 ? _dT('diag.slowest', 'Slowest recent') : '',
                                    q.ms + ' ms  ' + q.method + ' ' + q.path,
                                    q.status >= 400 ? 'bad' : '']));
  _diagKv(document.getElementById('diag-perf'), rows);
}

function _diagTabLabels() {
  const map = {};
  const tabs = (typeof _tabs !== 'undefined' && Array.isArray(_tabs)) ? _tabs : [];
  tabs.forEach((t, i) => { if (t && t.session_id) map[t.session_id] = { label: t.label, idx: i }; });
  return map;
}

function _diagRenderDocs() {
  const host = document.getElementById('diag-docs');
  const s = _diagStats; if (!host || !s) return;
  host.textContent = '';
  const rows = s.sessions || [];
  if (!rows.length) { host.appendChild(_diagEl('div', 'diag-note', _dT('diag.documents_none', 'No documents open.'))); return; }
  const tabs = _diagTabLabels();
  const active = (typeof SESSION_ID !== 'undefined') ? SESSION_ID : null;
  const tbl = _diagEl('table', 'diag-table');
  const head = document.createElement('tr');
  [[_dT('diag.doc_name', 'Document'), ''],
   [_dT('diag.doc_pages', 'Pages'), 'num'],
   [_dT('diag.doc_page_data', 'Page data'), 'num'],
   [_dT('diag.doc_thumbs', 'Thumbnails'), 'num'],
   [_dT('diag.doc_undo', 'Undo history'), 'num'],
   [_dT('diag.doc_other', 'Other'), 'num'],
   [_dT('diag.doc_total', 'Total'), 'num']].forEach(([t, c]) => head.appendChild(_diagEl('th', c, t)));
  tbl.appendChild(head);
  for (const r of rows) {
    const tr = document.createElement('tr');
    const tab = tabs[r.session_id];
    const name = (tab && tab.label) || r.label || r.session_id.slice(0, 8);
    const td = _diagEl('td', 'name', name);
    td.title = r.label || '';
    if (r.session_id === active) td.style.fontWeight = '700';
    if (!tab) td.style.color = 'var(--text-dim)';
    if (r.unsaved_recovery) td.appendChild(_diagEl('span', 'diag-tag', _dT('diag.doc_unsaved', 'unsaved')));
    tr.appendChild(td);
    tr.appendChild(_diagEl('td', 'num', r.pages));
    tr.appendChild(_diagEl('td', 'num', _diagFmtBytes(r.page_bytes + r.ocr_source_bytes)));
    tr.appendChild(_diagEl('td', 'num', _diagFmtBytes(r.thumbnail_bytes)));
    tr.appendChild(_diagEl('td', 'num', _diagFmtBytes(r.undo_bytes) + ' (' + (r.undo_entries + r.redo_entries) + ')'));
    tr.appendChild(_diagEl('td', 'num', _diagFmtBytes(r.cache_bytes + r.other_bytes)));
    tr.appendChild(_diagEl('td', 'num', _diagFmtBytes(r.total_bytes)));
    tbl.appendChild(tr);
  }
  host.appendChild(tbl);
  if (s.session_cap) host.appendChild(_diagEl('div', 'diag-note',
    _dT('diag.documents_cap', '{count} held in memory (limit {cap}; older saved documents are dropped first and reload when you return to them).',
        { count: rows.length, cap: s.session_cap })));
}

function _diagRenderEnv() {
  const i = _diagInfo; if (!i) return;
  const c = _diagClient || {};
  const lib = i.libraries || {}, ocr = i.ocr || {}, paths = i.paths || {};
  const build = { installed: _dT('diag.build_installed', 'Installed'),
                  source: _dT('diag.build_source', 'Run from source'),
                  flatpak: 'Flatpak' }[i.build] || i.build;
  const gpu = _diagSoftwareGpu(c.gpu_renderer)
    ? _dT('diag.gpu_off', 'Software rendering') + (c.gpu_renderer ? ' (' + c.gpu_renderer + ')' : '')
    : _dT('diag.gpu_on', 'Hardware accelerated') + ' (' + c.gpu_renderer + ')';
  const ocrVal = ocr.available
    ? _dT('diag.ocr_yes', 'Available') + (ocr.version ? ' — Tesseract ' + ocr.version : '')
    : (ocr.ready ? _dT('diag.ocr_no', 'Not available') + (ocr.reason ? ' (' + ocr.reason + ')' : '')
                 : _dT('diag.ocr_loading', 'Still loading…'));
  const rows = [
    [_dT('diag.version', 'Version'), i.app_version + ' · ' + build],
    [_dT('diag.os', 'Operating system'), i.os + ' · ' + i.machine],
    [_dT('diag.cpu', 'Processor cores'), i.cpu_count],
    [_dT('diag.graphics', 'Graphics'), gpu, _diagSoftwareGpu(c.gpu_renderer) ? 'bad' : ''],
    [_dT('diag.display', 'Display'), (c.screen || '') + ' @ ' + c.device_pixel_ratio + 'x · ' + c.viewport],
    [_dT('diag.ocr', 'Text recognition (OCR)'), ocrVal, ocr.available ? '' : 'bad', ocr.path],
    [_dT('diag.ocr_languages', 'OCR languages'), (ocr.languages || []).join(', ')],
    ['WebView', i.webview_backend + (i.webview2_runtime ? ' ' + i.webview2_runtime : '')],
    ['Python', i.python],
    ['pdfium', lib.pypdfium2],
    ['pypdf · pikepdf', (lib.pypdf || '—') + ' · ' + (lib.pikepdf || '—')],
    ['pywebview · Flask', (lib.pywebview || '—') + ' · ' + (lib.flask || '—')],
    [_dT('diag.process_id', 'Process · port'), i.pid + ' · ' + (i.port || '—')],
    [_dT('diag.started', 'Started'), i.started],
    [_dT('diag.log_file', 'Log file'), paths.log_file],
    [_dT('diag.data_folder', 'Settings folder'), paths.user_data],
  ];
  _diagKv(document.getElementById('diag-env'), rows);
}

// ── Log view ──────────────────────────────────────────────────────────────────
function _diagLineLevel(text) {
  const m = _DIAG_LEVEL_RE.exec(text);
  if (!m) return null;                         // continuation (traceback) line
  return { DEBUG: 'debug', INFO: 'info', WARNING: 'warn', ERROR: 'error', CRITICAL: 'error' }[m[1]];
}

function _diagLineVisible(line) {
  const sel = document.getElementById('diag-log-level');
  const want = sel ? sel.value : 'all';
  if (want === 'warn' && !(line.level === 'warn' || line.level === 'error')) return false;
  if (want === 'error' && line.level !== 'error') return false;
  const q = (document.getElementById('diag-log-search') || {}).value || '';
  return !q || line.text.toLowerCase().indexOf(q.toLowerCase()) >= 0;
}

function _diagLineEl(line) {
  return _diagEl('div', 'ln ' + line.level, line.text);
}

function _diagAppendLines(texts) {
  const box = document.getElementById('diag-log');
  if (!box) return;
  let lastLevel = _diagLogLines.length ? _diagLogLines[_diagLogLines.length - 1].level : 'info';
  const frag = document.createDocumentFragment();
  for (const t of texts) {
    const lv = _diagLineLevel(t);
    const line = { text: t, level: lv || lastLevel };   // tracebacks keep their entry's level
    lastLevel = line.level;
    _diagLogLines.push(line);
    if (_diagLineVisible(line)) frag.appendChild(_diagLineEl(line));
  }
  box.appendChild(frag);
  if (_diagLogLines.length > _DIAG_MAX_LINES) {
    _diagLogLines.splice(0, _diagLogLines.length - _DIAG_MAX_LINES);
    while (box.childElementCount > _DIAG_MAX_LINES) box.removeChild(box.firstChild);
  }
  _diagFollowIfOn();
}

function _diagFollowIfOn() {
  const box = document.getElementById('diag-log');
  const follow = document.getElementById('diag-log-follow');
  if (box && follow && follow.checked) {
    box._diagAutoScroll = true;
    box.scrollTop = box.scrollHeight;
  }
}

function diagLogFilterChanged() {
  const box = document.getElementById('diag-log');
  if (!box) return;
  box.textContent = '';
  const frag = document.createDocumentFragment();
  for (const line of _diagLogLines) if (_diagLineVisible(line)) frag.appendChild(_diagLineEl(line));
  box.appendChild(frag);
  _diagFollowIfOn();
}

// Scrolling up to read stops following; scrolling back to the bottom resumes.
function diagLogScrolled() {
  const box = document.getElementById('diag-log');
  const follow = document.getElementById('diag-log-follow');
  if (!box || !follow) return;
  if (box._diagAutoScroll) { box._diagAutoScroll = false; return; }
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
  follow.checked = atBottom;
}

function diagFollowChanged() { _diagFollowIfOn(); }

async function diagDebugChanged() {
  const cb = document.getElementById('diag-log-debug');
  if (!cb) return;
  try {
    const r = await apiFetch('/api/diagnostics/log_level', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ level: cb.checked ? 'DEBUG' : 'INFO' }) });
    if (!r.ok) throw new Error(r.status);
  } catch (e) { cb.checked = !cb.checked; }
}

// ── Actions ───────────────────────────────────────────────────────────────────
async function diagFreeMemory() {
  try {
    const r = await apiFetch('/api/diagnostics/gc', { method: 'POST' });
    const d = await r.json();
    const freed = (d.rss_before != null && d.rss_after != null) ? Math.max(0, d.rss_before - d.rss_after) : 0;
    showToast(_dT('diag.freed', 'Released {size}.', { size: _diagFmtBytes(freed) }));
    _diagPollStats();
  } catch (e) { /* nothing to report */ }
}

async function diagOpenLogFolder() {
  try {
    const r = await apiFetch('/api/diagnostics/open_log_folder', { method: 'POST' });
    if (!r.ok) throw new Error(r.status);
  } catch (e) { showToast(_dT('diag.open_failed', 'Could not open the log folder.'), 'error'); }
}

// Plain-text report for a bug report.  Deliberately English: it is read by
// whoever fixes the bug, not by the person sending it.
function _diagReportText() {
  const i = _diagInfo || {}, s = _diagStats || {}, c = _diagClient || {};
  const p = s.process || {}, main = p.main || {}, L = s.render_lock || {}, R = s.requests || {};
  const lib = i.libraries || {}, ocr = i.ocr || {};
  const out = [];
  out.push('Patchwork PDF ' + (i.app_version || '?') + ' (' + (i.build || '?') + ')');
  out.push('OS: ' + (i.os || '?') + ' ' + (i.machine || '') + ', ' + (i.cpu_count || '?') + ' cores');
  out.push('Python ' + (i.python || '?') + ', ' + (i.webview_backend || '') + ' ' + (i.webview2_runtime || ''));
  out.push('Libraries: ' + Object.keys(lib).map(k => k + ' ' + (lib[k] || '—')).join(', '));
  out.push('OCR: ' + (ocr.available ? 'yes, Tesseract ' + (ocr.version || '?') : 'no' + (ocr.reason ? ' (' + ocr.reason + ')' : ''))
           + '; languages ' + (ocr.languages || []).join(','));
  out.push('Graphics: ' + (c.gpu_renderer || 'none') + (c.gpu_vendor ? ' / ' + c.gpu_vendor : '')
           + '; screen ' + c.screen + ' @' + c.device_pixel_ratio + 'x; UI language ' + c.language);
  out.push('Uptime: ' + _diagFmtDuration(s.uptime_s) + '; log level ' + (s.log_level || i.log_level || '?'));
  if (p.available) {
    out.push('Memory: app ' + _diagFmtBytes(main.private || main.rss) + ' (rss ' + _diagFmtBytes(main.rss) + '), webview '
             + _diagFmtBytes(p.webview_private || p.webview_rss) + ' in ' + p.webview_count + ' processes, threads '
             + main.threads + ', system ' + _diagFmtBytes(p.system_available) + ' free of ' + _diagFmtBytes(p.system_total));
  }
  out.push('Documents (' + (s.sessions || []).length + '): ' + (s.sessions || []).map(r =>
    r.pages + 'p ' + _diagFmtBytes(r.total_bytes) + (r.unsaved_recovery ? ' unsaved' : '')).join('; '));
  out.push('Renderer lock: ' + (L.acquisitions || 0) + ' jobs, ' + (L.contended || 0) + ' waited; recent wait avg '
           + L.recent_wait_avg_ms + ' ms max ' + L.recent_wait_max_ms + ' ms; hold avg ' + L.recent_hold_avg_ms
           + ' ms max ' + L.recent_hold_max_ms + ' ms');
  out.push('Requests: ' + (R.total || 0) + ' total, ' + (R.errors || 0) + ' errors, ' + (R.throttled || 0) + ' throttled');
  (R.slowest_since_launch || []).slice(0, 5).forEach(q =>
    out.push('  slow: ' + q.ms + ' ms ' + q.method + ' ' + q.path + ' → ' + q.status));
  const errs = _diagLogLines.filter(l => l.level === 'error' || l.level === 'warn').slice(-15);
  if (errs.length) { out.push('Recent warnings/errors:'); errs.forEach(l => out.push('  ' + l.text)); }
  return out.join('\n');
}

async function diagCopy() {
  const text = _diagReportText();
  let ok = false;
  // The async clipboard API can leave its promise pending forever when the
  // window is not the focused one (measured in WebView2), so it gets a
  // deadline and the execCommand path below is the fallback.
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      ok = await Promise.race([
        navigator.clipboard.writeText(text).then(() => true, () => false),
        new Promise(res => setTimeout(() => res(false), 1500)),
      ]);
    }
  } catch (e) { ok = false; }
  if (!ok) {
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    ta.remove();
  }
  showToast(ok ? _dT('diag.copied', 'Diagnostics copied to the clipboard.')
               : _dT('diag.copy_failed', 'Could not copy to the clipboard.'), ok ? undefined : 'error');
}

async function diagSaveBundle() {
  const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '');
  const name = 'PatchworkPDF-support-' + stamp + '.zip';
  const client = Object.assign({}, _diagClient || {}, { js_heap: _diagJsHeap() });
  try {
    if (typeof isNativeApp === 'function' && isNativeApp() && window.pywebview.api.pick_bundle_path) {
      let path;
      try { path = await window.pywebview.api.pick_bundle_path(name); }
      finally { if (typeof restoreWebFocus === 'function') restoreWebFocus(); }
      if (!path) return;                                   // cancelled
      if (!/\.zip$/i.test(path)) path += '.zip';
      const r = await apiFetch('/api/diagnostics/bundle', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path, client }) });
      if (!r.ok) throw new Error(r.status);
    } else {
      const r = await apiFetch('/api/diagnostics/bundle');
      if (!r.ok) throw new Error(r.status);
      const url = URL.createObjectURL(await r.blob());
      const a = document.createElement('a');
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
    }
    showToast(_dT('diag.bundle_saved', 'Support bundle saved.'));
  } catch (e) {
    showToast(_dT('diag.bundle_failed', 'Could not save the support bundle.'), 'error');
  }
}

window.openDiagnostics  = openDiagnostics;
window.closeDiagnostics = closeDiagnostics;
