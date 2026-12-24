"""diagnostics.py — the About > Diagnostics window's backend (v3.6).

Read-only views of the running app for troubleshooting, plus three small
actions (log level, free memory, support bundle).  Everything here is behind
the normal /api/ origin + token checks in entry.py; nothing takes a path from
the page except the support-bundle destination the user picked in the native
Save dialog.

  GET  /api/diagnostics/info       environment: versions, paths, OCR, platform
  GET  /api/diagnostics/stats      memory per process / per open document,
                                   pdfium lock wait, slow requests
  GET  /api/diagnostics/log        tail of logfile.log (incremental by offset)
  POST /api/diagnostics/log_level  {level: 'DEBUG'|'INFO'} for this run only
  POST /api/diagnostics/gc         run the garbage collector, report the change
  POST /api/diagnostics/open_log_folder
  GET  /api/diagnostics/bundle     support bundle (.zip) as a download
  POST /api/diagnostics/bundle     {path} → write the bundle there (native app)

Memory per TAB cannot come from the OS: every tab shares one Python process and
one WebView renderer.  What is reported per document is the data the server
holds for it — page bytes, thumbnails, undo/redo snapshots, caches — which is
what actually grows with a document.  Process totals come from psutil.
"""

import collections
import gc
import io
import json
import logging
import os
import platform
import sys
import threading
import time
import zipfile

from flask import g, jsonify, request, send_file

logger = logging.getLogger(__name__)

try:
    import psutil as _psutil
except Exception:                 # optional: the window degrades without it
    _psutil = None

_START_TIME = time.time()

# ── Request timing ────────────────────────────────────────────────────────────
_REQ_LOCK = threading.Lock()
_REQ_RECENT = collections.deque(maxlen=300)   # (t, method, path, status, ms)
_REQ_SLOWEST = []                             # top-N since launch, slowest first
_REQ_SLOWEST_N = 12
_REQ_COUNTERS = {'total': 0, 'errors': 0, 'throttled': 0}

_LOG_INITIAL_BYTES = 256 * 1024     # first read: the last 256 KB of the log
_LOG_MAX_CHUNK = 512 * 1024         # cap on any one incremental read


def _record_request(method, path, status, ms):
    with _REQ_LOCK:
        _REQ_COUNTERS['total'] += 1
        if status == 429:
            _REQ_COUNTERS['throttled'] += 1
        elif status >= 500:
            _REQ_COUNTERS['errors'] += 1
        if ms is None:
            return
        entry = (time.time(), method, path, status, round(ms, 1))
        _REQ_RECENT.append(entry)
        if len(_REQ_SLOWEST) < _REQ_SLOWEST_N or ms > _REQ_SLOWEST[-1][4]:
            _REQ_SLOWEST.append(entry)
            _REQ_SLOWEST.sort(key=lambda e: -e[4])
            del _REQ_SLOWEST[_REQ_SLOWEST_N:]


def _request_stats():
    with _REQ_LOCK:
        recent = list(_REQ_RECENT)
        slowest = list(_REQ_SLOWEST)
        counters = dict(_REQ_COUNTERS)
    now = time.time()
    last_min = [e for e in recent if now - e[0] <= 60]
    recent_slow = sorted(recent, key=lambda e: -e[4])[:8]

    def row(e):
        return {'age_s': round(now - e[0], 1), 'method': e[1], 'path': e[2],
                'status': e[3], 'ms': e[4]}

    return {
        **counters,
        'last_minute': len(last_min),
        'last_minute_avg_ms': (round(sum(e[4] for e in last_min) / len(last_min), 1)
                               if last_min else 0.0),
        'recent_slowest': [row(e) for e in recent_slow],
        'slowest_since_launch': [row(e) for e in slowest],
    }


# ── Sizes ─────────────────────────────────────────────────────────────────────
def _deep_bytes(obj, _depth=0, _seen=None):
    """Approximate bytes of document DATA held in *obj*: the lengths of every
    bytes/str inside dicts, lists, tuples and sets.  Container overhead is left
    out on purpose — page bytes and images dwarf it, and a cheap, stable figure
    is more use here than an exact one."""
    if _seen is None:
        _seen = set()
    if _depth > 8 or id(obj) in _seen:
        return 0
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return len(obj)
    if isinstance(obj, str):
        return len(obj)
    if callable(getattr(obj, 'size', None)):      # page_search.SearchIndex
        return obj.size()
    if isinstance(obj, dict):
        _seen.add(id(obj))
        return sum(_deep_bytes(v, _depth + 1, _seen) for k, v in obj.items()
                   if k != '_lock')
    if isinstance(obj, (list, tuple, set, frozenset, collections.deque)):
        _seen.add(id(obj))
        return sum(_deep_bytes(v, _depth + 1, _seen) for v in obj)
    return 0


def _dir_size(path, cap_files=20000):
    total = files = 0
    if not path or not os.path.isdir(path):
        return {'path': path or '', 'bytes': 0, 'files': 0}
    for root, _dirs, names in os.walk(path):
        for n in names:
            files += 1
            if files > cap_files:
                break
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return {'path': path, 'bytes': total, 'files': files}


def _session_label(sess):
    name = sess.get('save_name') or ''
    if not name and sess.get('first_file_path'):
        name = os.path.basename(sess['first_file_path'])
    if not name:
        pages = sess.get('pages') or []
        if pages:
            name = pages[0].get('filename') or ''
    return name


def _session_rows(sessions):
    from pdf import pdf_core
    try:
        from bootstrap import recovery
    except Exception:
        recovery = None
    order = list(getattr(pdf_core, '_SESSION_ORDER', []))
    rows = []
    for sid, sess in list(sessions.items()):
        if not isinstance(sess, dict):
            continue
        pages = list(sess.get('pages') or [])
        page_bytes = thumb_bytes = ocr_src = other_page = 0
        for p in pages:
            for k, v in list(p.items()):
                n = _deep_bytes(v)
                if k == 'pdf_bytes':
                    page_bytes += n
                elif k == 'thumbnail':
                    thumb_bytes += n
                elif k == 'ocr_source_bytes':
                    ocr_src += n
                else:
                    other_page += n
        undo = list(sess.get('annot_undo') or [])
        redo = list(sess.get('annot_redo') or [])
        undo_bytes = _deep_bytes(undo) + _deep_bytes(redo)
        cache_bytes = sum(_deep_bytes(v) for k, v in list(sess.items())
                          if k.endswith('_cache'))
        known = {'pages', 'annot_undo', 'annot_redo', '_lock'}
        other = sum(_deep_bytes(v) for k, v in list(sess.items())
                    if k not in known and not k.endswith('_cache'))
        pending = False
        if recovery is not None:
            try:
                pending = bool(recovery.has_pending(sess))
            except Exception:
                pending = False
        rows.append({
            'session_id': sid,
            'label': _session_label(sess),
            'pages': len(pages),
            'page_bytes': page_bytes,
            'thumbnail_bytes': thumb_bytes,
            'ocr_source_bytes': ocr_src,
            'undo_entries': len(undo),
            'redo_entries': len(redo),
            'undo_bytes': undo_bytes,
            'cache_bytes': cache_bytes,
            'other_bytes': other + other_page,
            'total_bytes': (page_bytes + thumb_bytes + ocr_src + undo_bytes
                            + cache_bytes + other + other_page),
            'unsaved_recovery': pending,
            'lru_rank': (len(order) - order.index(sid)) if sid in order else None,
        })
    rows.sort(key=lambda r: -r['total_bytes'])
    return rows


# ── Processes ─────────────────────────────────────────────────────────────────
def _proc_mem(p):
    try:
        mi = p.memory_info()
        out = {'rss': mi.rss}
        # Private bytes is the honest "this process's own memory" on Windows;
        # USS (needs a heavier call) elsewhere is skipped to keep polling cheap.
        priv = getattr(mi, 'private', None)
        if priv:
            out['private'] = priv
        return out
    except Exception:
        return {'rss': 0}


def _process_stats():
    if _psutil is None:
        return {'available': False}
    me = _psutil.Process(os.getpid())
    with me.oneshot():
        main = _proc_mem(me)
        try:
            main['threads'] = me.num_threads()
        except Exception:
            pass
        try:
            main['handles'] = (me.num_handles() if hasattr(me, 'num_handles')
                               else me.num_fds())
        except Exception:
            pass
        try:
            main['cpu_percent'] = me.cpu_percent(interval=None)
        except Exception:
            pass
    children = []
    try:
        kids = me.children(recursive=True)
    except Exception:
        kids = []
    for c in kids:
        try:
            name = c.name()
        except Exception:
            name = '?'
        m = _proc_mem(c)
        children.append({'pid': c.pid, 'name': name, **m})
    web = [c for c in children if 'webview' in c['name'].lower()
           or 'webkit' in c['name'].lower()]
    vm = _psutil.virtual_memory()
    return {
        'available': True,
        'main': main,
        'children': sorted(children, key=lambda c: -c['rss'])[:25],
        'children_count': len(children),
        'children_rss': sum(c['rss'] for c in children),
        'webview_count': len(web),
        'webview_rss': sum(c['rss'] for c in web),
        'webview_private': sum(c.get('private', 0) for c in web),
        'system_total': vm.total,
        'system_available': vm.available,
        'system_percent': vm.percent,
    }


# ── Environment ───────────────────────────────────────────────────────────────
_INFO_CACHE = {}


def _pkg_version(mod_name, attr='__version__'):
    try:
        mod = __import__(mod_name)
        return str(getattr(mod, attr, '') or '')
    except Exception:
        return ''


def _dist_version(dist):
    try:
        from importlib.metadata import version
        return version(dist)
    except Exception:
        return ''


def _webview2_runtime_version():
    """WebView2 Evergreen runtime version from the registry (Windows only)."""
    if not sys.platform.startswith('win'):
        return ''
    try:
        import winreg
    except Exception:
        return ''
    guid = r'{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\\' + guid),
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\EdgeUpdate\Clients\\' + guid),
        (winreg.HKEY_CURRENT_USER, r'Software\Microsoft\EdgeUpdate\Clients\\' + guid),
    ]
    for hive, path in keys:
        try:
            with winreg.OpenKey(hive, path.replace('\\\\', '\\')) as k:
                v, _ = winreg.QueryValueEx(k, 'pv')
                if v and v != '0.0.0.0':
                    return str(v)
        except OSError:
            continue
    return ''


def _ocr_info():
    out = {'available': False, 'reason': '', 'path': '', 'version': '',
           'languages': [], 'ready': False}
    try:
        from pdf import ocr_utils
    except Exception as e:
        out['reason'] = str(e)
        return out
    out['ready'] = bool(getattr(ocr_utils, '_INIT_DONE', False))
    out['available'] = bool(getattr(ocr_utils, '_OCR_AVAILABLE', False))
    out['reason'] = str(getattr(ocr_utils, '_OCR_UNAVAILABLE_REASON', '') or '')
    pt = getattr(ocr_utils, '_pytesseract', None)
    if pt is not None:
        try:
            out['path'] = str(pt.pytesseract.tesseract_cmd)
        except Exception:
            pass
        if out['available']:
            if 'tess_version' not in _INFO_CACHE:
                try:
                    with ocr_utils.hidden_console():
                        _INFO_CACHE['tess_version'] = str(pt.get_tesseract_version())
                except Exception:
                    _INFO_CACHE['tess_version'] = ''
            out['version'] = _INFO_CACHE['tess_version']
    try:
        d = ocr_utils._bundled_tessdata_dir()
        if d and os.path.isdir(d):
            out['tessdata_dir'] = d
            out['languages'] = sorted(n[:-len('.traineddata')] for n in os.listdir(d)
                                      if n.endswith('.traineddata'))
    except Exception:
        pass
    return out


def _environment(app_dir, app_version):
    from platform_io import platform_paths
    from bootstrap import log_config
    try:
        from routes import editor
        heavy = bool(getattr(editor, '_INIT_DONE', False))
    except Exception:
        heavy = False
    try:
        import pypdfium2
        pdfium_v = f"{pypdfium2.PYPDFIUM_INFO} (pdfium {pypdfium2.PDFIUM_INFO})"
    except Exception:
        pdfium_v = ''
    frozen = bool(getattr(sys, 'frozen', False))
    if platform_paths.is_flatpak():
        build = 'flatpak'
    elif frozen:
        build = 'installed'
    else:
        build = 'source'
    from pdf import pdf_core
    user_dir = platform_paths.user_data_dir()
    log_path = log_config.LOG_PATH or ''
    return {
        'app_version': app_version,
        'build': build,
        'frozen': frozen,
        'pid': os.getpid(),
        'port': request.host.rsplit(':', 1)[-1] if ':' in request.host else '',
        'started': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(_START_TIME)),
        'os': f"{platform.system()} {platform.release()} ({platform.version()})",
        'machine': platform.machine(),
        'cpu_count': os.cpu_count() or 0,
        'python': sys.version.split()[0],
        'webview_backend': {'win32': 'edgechromium (WebView2)',
                            'darwin': 'cocoa (WKWebView)'}.get(sys.platform,
                                                                'gtk (WebKitGTK)'),
        'webview2_runtime': _webview2_runtime_version(),
        'libraries': {
            'pywebview': _dist_version('pywebview'),
            'flask': _dist_version('flask'),
            'pypdf': _pkg_version('pypdf'),
            'pypdfium2': pdfium_v,
            'pikepdf': _pkg_version('pikepdf'),
            'Pillow': _dist_version('Pillow'),
            'numpy': _pkg_version('numpy'),
            'pdfplumber': _pkg_version('pdfplumber'),
            'reportlab': _pkg_version('reportlab', 'Version'),
            'psutil': _pkg_version('psutil'),
        },
        'heavy_deps_loaded': heavy,
        'ocr': _ocr_info(),
        'paths': {
            'app_dir': app_dir,
            'log_file': log_path,
            'user_data': user_dir,
            'upload_temp': pdf_core.UPLOAD_FOLDER,
        },
        'log_level': logging.getLevelName(logging.getLogger().level),
    }


def _log_path():
    from bootstrap import log_config
    return log_config.LOG_PATH


def _read_log(offset):
    """Return (text, new_offset, size, rotated).  offset < 0 → the tail.

    Only whole lines are returned; new_offset is the file position just after
    the last one, so a line still being written is picked up by the next call.
    A file shorter than the offset has rotated: read the new one from the top."""
    path = _log_path()
    if not path or not os.path.isfile(path):
        return '', 0, 0, False
    size = os.path.getsize(path)
    rotated = False
    skip_partial = False
    if offset is None or offset < 0:
        start = max(0, size - _LOG_INITIAL_BYTES)
        skip_partial = start > 0         # landed mid-line: drop that fragment
    elif offset > size:
        start, rotated = 0, True
    else:
        start = offset
    end = min(size, start + _LOG_MAX_CHUNK)
    with open(path, 'rb') as f:
        f.seek(start)
        data = f.read(end - start)
    pos = start
    if skip_partial:
        nl = data.find(b'\n')
        if nl < 0:
            return '', start, size, rotated
        data = data[nl + 1:]
        pos += nl + 1
    last_nl = data.rfind(b'\n')
    if last_nl < 0:
        return '', pos, size, rotated
    data = data[:last_nl + 1]
    return data.decode('utf-8', errors='replace'), pos + len(data), size, rotated


def _bundle_bytes(app_dir, app_version, client_info=None):
    """Zip of both newest log files plus the environment and current stats.
    Holds NO documents.  Log lines do carry file names and paths."""
    buf = io.BytesIO()
    path = _log_path()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for p in (path, (path + '.1') if path else None):
            if p and os.path.isfile(p):
                try:
                    z.write(p, os.path.basename(p))
                except OSError:
                    pass
        try:
            env = _environment(app_dir, app_version)
        except Exception as e:
            env = {'error': str(e)}
        z.writestr('environment.json', json.dumps(env, indent=2, default=str))
        if client_info:
            z.writestr('webview.json', json.dumps(client_info, indent=2, default=str))
    return buf.getvalue()


# ── Routes ────────────────────────────────────────────────────────────────────
def register_diagnostics_routes(app, sessions, app_dir_fn, app_version_fn):

    @app.before_request
    def _diag_timer_start():
        if request.path.startswith('/api/'):
            g._diag_t0 = time.perf_counter()

    @app.after_request
    def _diag_timer_stop(resp):
        path = request.path
        if path.startswith('/api/') and not path.startswith('/api/diagnostics/'):
            t0 = g.get('_diag_t0')
            ms = (time.perf_counter() - t0) * 1000.0 if t0 else None
            _record_request(request.method, path, resp.status_code, ms)
        return resp

    @app.route('/api/diagnostics/info')
    def diagnostics_info():
        return jsonify(_environment(app_dir_fn(), app_version_fn()))

    @app.route('/api/diagnostics/stats')
    def diagnostics_stats():
        from pdf import pdf_core
        from pdf.ocr_utils import _NATIVE_LOCK
        from platform_io import platform_paths
        lock = _NATIVE_LOCK.stats() if hasattr(_NATIVE_LOCK, 'stats') else {}
        rows = _session_rows(sessions)
        user_dir = platform_paths.user_data_dir()
        return jsonify({
            'uptime_s': round(time.time() - _START_TIME),
            'process': _process_stats(),
            'sessions': rows,
            'sessions_total_bytes': sum(r['total_bytes'] for r in rows),
            'session_cap': getattr(pdf_core, '_MAX_SESSIONS', None),
            'render_lock': lock,
            'requests': _request_stats(),
            'threads': threading.active_count(),
            'storage': {
                'upload_temp': _dir_size(pdf_core.UPLOAD_FOLDER),
                'recovery': _dir_size(os.path.join(user_dir, 'recovery')),
            },
            'log_level': logging.getLevelName(logging.getLogger().level),
        })

    @app.route('/api/diagnostics/log')
    def diagnostics_log():
        try:
            offset = int(request.args.get('offset', '-1'))
        except ValueError:
            offset = -1
        text, new_off, size, rotated = _read_log(offset)
        return jsonify({'text': text, 'offset': new_off, 'size': size,
                        'rotated': rotated, 'initial': offset < 0})

    @app.route('/api/diagnostics/log_level', methods=['POST'])
    def diagnostics_log_level():
        level = str((request.json or {}).get('level', '')).upper()
        if level not in ('DEBUG', 'INFO'):
            return jsonify({'error': 'level must be DEBUG or INFO'}), 400
        logging.getLogger().setLevel(getattr(logging, level))
        logger.info(f"[DIAG] log level set to {level} for this run")
        return jsonify({'level': level})

    @app.route('/api/diagnostics/gc', methods=['POST'])
    def diagnostics_gc():
        before = after = None
        if _psutil is not None:
            before = _psutil.Process(os.getpid()).memory_info().rss
        collected = gc.collect()
        if _psutil is not None:
            after = _psutil.Process(os.getpid()).memory_info().rss
        logger.info(f"[DIAG] gc.collect(): {collected} objects, "
                    f"rss {before} -> {after}")
        return jsonify({'collected': collected, 'rss_before': before,
                        'rss_after': after})

    @app.route('/api/diagnostics/open_log_folder', methods=['POST'])
    def diagnostics_open_log_folder():
        from platform_io import platform_paths
        path = _log_path()
        folder = os.path.dirname(path) if path else ''
        if not folder or not os.path.isdir(folder):
            return jsonify({'error': 'log folder not found'}), 404
        ok = platform_paths.open_path_in_default_app(folder)
        return jsonify({'ok': bool(ok), 'folder': folder})

    @app.route('/api/diagnostics/bundle', methods=['GET', 'POST'])
    def diagnostics_bundle():
        data = request.json if request.method == 'POST' else None
        client = (data or {}).get('client') if isinstance(data, dict) else None
        blob = _bundle_bytes(app_dir_fn(), app_version_fn(), client)
        name = time.strftime('PatchworkPDF-support-%Y%m%d-%H%M%S.zip')
        if request.method == 'GET':
            return send_file(io.BytesIO(blob), mimetype='application/zip',
                             as_attachment=True, download_name=name)
        dest = str((data or {}).get('path') or '')
        if not dest.lower().endswith('.zip'):
            return jsonify({'error': 'destination must be a .zip file'}), 400
        try:
            with open(dest, 'wb') as f:
                f.write(blob)
        except OSError as e:
            return jsonify({'error': str(e)}), 500
        logger.info(f"[DIAG] support bundle written: {dest} ({len(blob)} bytes)")
        return jsonify({'ok': True, 'path': dest, 'bytes': len(blob)})
