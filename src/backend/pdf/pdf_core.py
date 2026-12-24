"""
pdf_core.py — shared document/session core for Patchwork PDF.

Holds everything that is not specific to one UI panel: the in-memory session
store, document ingestion/conversion, thumbnail rendering, metadata/outlines,
encryption, save/merge helpers, the recent-files (MRU) list, and the shared
document API routes (upload/open/save/rotate/compress/metadata/session
lifecycle/encryption).  entry.py imports the state and helpers it needs and
calls register_core_routes(); layout.py builds on these helpers too.

This module imports nothing from entry.py (or layout/viewer/editor), so the
dependency graph stays acyclic: entry -> {pdf_core, layout, viewer, editor}.
"""

import os
import io
import base64
import shutil
import tempfile
import time
import threading
import json as _json
import logging

import pypdf
from bootstrap import recovery as _recovery

logger = logging.getLogger(__name__)

# ── Shared mutable state ──────────────────────────────────────────────────────
# In-memory session storage (session_id -> {pages, first_file_path, ...}).
sessions = {}

# Scratch dir for browser uploads.  Files here are copies, not the user's real
# file, so _is_temp_path() treats them as having no source folder.
# The name carries our process id so a later launch can tell a folder left by a
# crash from one that another running copy is still using.
_UPLOAD_PREFIX = 'patchworkpdf-upload-'
UPLOAD_FOLDER = tempfile.mkdtemp(prefix=f'{_UPLOAD_PREFIX}{os.getpid()}-')


def remove_upload_folder():
    """Delete this run's copies of opened files (clean exit)."""
    shutil.rmtree(UPLOAD_FOLDER, ignore_errors=True)


def remove_stale_upload_folders():
    """Delete copies left behind by runs that crashed or were killed."""
    try:
        import psutil
        parent = os.path.dirname(UPLOAD_FOLDER)
        for name in os.listdir(parent):
            if not name.startswith(_UPLOAD_PREFIX):
                continue
            pid = name[len(_UPLOAD_PREFIX):].split('-')[0]
            if pid.isdigit() and int(pid) != os.getpid() and not psutil.pid_exists(int(pid)):
                shutil.rmtree(os.path.join(parent, name), ignore_errors=True)
    except Exception as e:
        logger.info(f'[upload] stale folder clean-up skipped: {e}')


def _discard_upload(path):
    """Delete one uploaded copy once its pages are in memory."""
    if path and _is_temp_path(path):
        try:
            os.remove(path)
        except OSError:
            pass                        # still open elsewhere; goes on exit

# Last directory used in a native open/save dialog.  One-element list so both
# entry.py's WindowApi and get_save_dir() can read/write it without `global`.
LAST_DIR = ['']

# Temporary storage for encrypted files awaiting a password from the client.
# Maps ref_id -> {'path': str, 'filename': str}
_encrypted_refs = {}

# ── Progress reporting ────────────────────────────────────────────────────────
# Long multi-page operations (loading documents, exporting) write per-page
# progress here under a client-supplied job id; the client polls /api/progress
# to drive a real "page X of Y" indicator.  Flask runs threaded, so the poll
# requests are served while the worker request is still processing.
_PROGRESS = {}
_PROGRESS_LOCK = threading.Lock()


def set_progress(pid, current, total, label=''):
    """Record progress for job *pid* (no-op when pid is falsy).

    *label* is a locale key ('progress.*'), never a sentence: the page words it
    in the user's language, with {n} = current and {total}."""
    if not pid:
        return
    with _PROGRESS_LOCK:
        _PROGRESS[pid] = {'current': int(current), 'total': int(total),
                          'label': label}


def get_progress(pid):
    """Return the current progress dict for *pid*, or {} if none."""
    with _PROGRESS_LOCK:
        return dict(_PROGRESS.get(pid) or {})


def clear_progress(pid):
    """Drop any progress recorded for job *pid*."""
    if not pid:
        return
    with _PROGRESS_LOCK:
        _PROGRESS.pop(pid, None)


# ── Session lifecycle: per-session locks + LRU memory backstop ────────────────
# Flask runs threaded, so several request handlers can touch the SAME session
# concurrently (e.g. the viewer firing per-page renders while an edit is applied).
# `sessions` is a plain dict with no coordination, so multi-step read-modify-write
# sequences on session['pages'] and the annotation undo/redo stacks can interleave
# and lose or corrupt updates.  get_session_lock() hands out a reentrant per-
# session lock that mutating handlers hold around those sequences.
#
# Separately, a session holds all of a document's page bytes, thumbnails, undo
# history and (for scans) an OCR-source copy, and nothing frees it unless the tab
# is explicitly closed.  touch_session() keeps an access-ordered list and evicts
# the least-recently-used *saved* sessions once the resident count exceeds a
# generous cap — a backstop against unbounded growth from tabs that were never
# closed (or whose close cleanup never reached the server).
_SESSIONS_LOCK = threading.RLock()      # guards sessions-dict structure + order
_SESSION_ORDER = []                     # session_ids, most-recently-used LAST
_MAX_SESSIONS  = 32                     # resident-document backstop cap


def get_session_lock(session):
    """Return the session's reentrant lock, creating it on first use.  Hold it
    around any multi-step read-modify-write of session['pages'] or the annotation
    undo/redo stacks.  Reentrant, so nested acquisitions within one request (and
    the native-render lock acquired *inside* the critical section) are safe — no
    code path acquires these in the opposite order, so there is no deadlock."""
    lk = session.get('_lock')
    if lk is None:
        with _SESSIONS_LOCK:
            lk = session.get('_lock')
            if lk is None:
                lk = threading.RLock()
                session['_lock'] = lk
    return lk


def touch_session(session_id):
    """Mark *session_id* most-recently-used and evict the least-recently-used
    resident sessions beyond _MAX_SESSIONS.  Never evicts a session with unsaved
    working changes (recovery.has_pending), so an actively-edited tab is safe."""
    if not session_id or session_id not in sessions:
        return
    with _SESSIONS_LOCK:
        try:
            _SESSION_ORDER.remove(session_id)
        except ValueError:
            pass
        _SESSION_ORDER.append(session_id)
        while len(_SESSION_ORDER) > _MAX_SESSIONS:
            victim = None
            for sid in list(_SESSION_ORDER):
                sess = sessions.get(sid)
                if sess is None:
                    _SESSION_ORDER.remove(sid)          # already gone
                    continue
                if sid == session_id:
                    continue                            # never the one just used
                if _recovery.has_pending(sess):
                    continue                            # unsaved — keep it
                victim = sid
                break
            if victim is None:
                break                                   # nothing safe to drop
            _SESSION_ORDER.remove(victim)
            sessions.pop(victim, None)
            logger.info(f"[session LRU] evicted saved session {victim} "
                        f"(resident cap {_MAX_SESSIONS})")


def forget_session(session_id):
    """Drop a session's slot in the LRU order (call when a session is cleared)."""
    with _SESSIONS_LOCK:
        try:
            _SESSION_ORDER.remove(session_id)
        except ValueError:
            pass


# ── Robust per-character boxes (pdfium glyph-bbox repair) ─────────────────────
def corrected_char_boxes(textpage):
    """Return ``[(x1, y1, x2, y2, eff_size), …]`` — one tight box per character
    on a pdfium text page, in PDF user space (y=0 at the bottom).

    Why this exists.  Selection, hit-testing and area-select-copy all depend on
    per-glyph boxes that actually hug the glyph.  pdfium's ``get_charbox`` /
    ``FPDFText_GetCharBox`` normally does, but for some fonts it reports garbage:

      • **Type3 fonts with a ``/FontMatrix`` of ``[1 0 0 1 0 0]``** (instead of
        the usual ``[0.001 …]``).  pdfium then measures every glyph as the full
        ``/FontBBox`` em-square — e.g. a 24pt glyph as a ~480×480pt box *centred
        on the pen origin* — so hundreds of glyph boxes overlap the whole page.
        See ``docs/edit_problem.pdf``.
      • Occasional zero-size boxes with a mis-read font size of 1.0.

    Either way the pen **origin** (``FPDFText_GetCharOrigin``) and the glyph
    **advance** stay correct, so we rebuild a bad box from the origin plus the
    effective font size (Tf size × text-matrix scale):

        left = origin_x   right = next glyph's origin_x on the same baseline
        bottom = baseline (origin_y)   top = baseline + eff_size

    Boxes that already look sane (height ≲ 2.2× the font size) are returned
    untouched, so ordinary PDFs are completely unaffected.
    """
    import pypdfium2.raw as C
    import ctypes as ct
    import math

    raw_tp = getattr(textpage, 'raw', textpage)
    n = C.FPDFText_CountChars(raw_tp)

    boxes   = []   # [x1, y1, x2, y2] or None
    sizes   = []   # effective font size in pts (0 if unknown)
    origins = []   # (ox, oy) or None
    for i in range(n):
        L = ct.c_double(); R = ct.c_double(); B = ct.c_double(); T = ct.c_double()
        if C.FPDFText_GetCharBox(raw_tp, i, ct.byref(L), ct.byref(R),
                                 ct.byref(B), ct.byref(T)):
            boxes.append([L.value, B.value, R.value, T.value])
        else:
            boxes.append(None)

        fs = float(C.FPDFText_GetFontSize(raw_tp, i) or 0.0)
        m  = C.FS_MATRIX()
        if C.FPDFText_GetMatrix(raw_tp, i, ct.byref(m)):
            sc = math.hypot(m.a, m.b)
            if sc > 0:
                fs *= sc
        sizes.append(fs)

        ox = ct.c_double(); oy = ct.c_double()
        if C.FPDFText_GetCharOrigin(raw_tp, i, ct.byref(ox), ct.byref(oy)):
            origins.append((ox.value, oy.value))
        else:
            origins.append(None)

    # A size ≤ 1.5pt is almost always a pdfium mis-read (not a real 1pt glyph);
    # the page median is a safe stand-in for those glyphs' vertical extent.
    good = sorted(s for s in sizes if s > 1.5)
    median_size = good[len(good) // 2] if good else 0.0

    def _is_bad(box, fs):
        if box is None:
            return True
        x1, y1, x2, y2 = box
        if x2 - x1 <= 0 or y2 - y1 <= 0:
            return True
        # A single glyph's box is never much taller than its font size; a box
        # more than ~2.2× the size is the giant em-square pathology above.
        if fs > 0 and (y2 - y1) > fs * 2.2:
            return True
        return False

    out = []
    run_size = median_size          # last reliable size seen (per reading order)
    for i in range(n):
        box, fs, origin = boxes[i], sizes[i], origins[i]
        eff = fs if fs > 1.5 else (run_size or median_size)
        if fs > 1.5:
            run_size = fs
        if _is_bad(box, fs) and origin and eff > 0:
            ox, oy = origin
            rx2 = None
            nxt = origins[i + 1] if i + 1 < n else None
            # Advance to the next glyph on the same baseline — but only if it is a
            # plausible single-glyph step.  A large jump means the next glyph is a
            # different column / line-wrapped run, not this glyph's width, so we
            # fall back to a size-based estimate instead of a page-spanning box.
            if (nxt is not None and abs(nxt[1] - oy) < eff * 0.5
                    and ox < nxt[0] <= ox + eff * 3.0):
                rx2 = nxt[0]
            if rx2 is None:
                rx2 = ox + eff * 0.5              # size-based estimate
            out.append((ox, oy, rx2, oy + eff, eff))
        elif box is None:
            out.append((0.0, 0.0, 0.0, 0.0, eff))
        else:
            x1, y1, x2, y2 = box
            out.append((x1, y1, x2, y2, eff))
    return out


def text_is_unmappable(text):
    """Decide whether a page's *native* text is unusable because its font
    encoding is broken — pdfium hands back control codes / replacement glyphs
    instead of real characters.

    This happens with subsetted Type3 / CID fonts that ship no usable
    ``/ToUnicode`` and use arbitrary glyph names (see ``docs/edit_problem.pdf``,
    whose "text" extracts as ``\\x04\\x05\\x06…``).  Such text can't be searched,
    copied or edited, so callers OCR the page instead.

    Correctly-encoded text contains essentially *zero* C0 control characters
    (tab / newline / form-feed aside), so even a modest fraction of them is a
    reliable broken-font signal.  ``text`` is the raw string returned by pdfium's
    ``get_text_range`` for the page.
    """
    considered = bad = 0
    for ch in text or '':
        if ch in ' \t\r\n\f\v\xa0':
            continue                                  # ignore whitespace
        considered += 1
        o = ord(ch)
        # C0 controls, C1 controls, U+FFFD replacement, and the Private Use Area
        # (where broken CID fonts commonly dump unmapped glyphs).
        if o < 0x20 or 0x7f <= o <= 0x9f or o == 0xfffd or 0xe000 <= o <= 0xf8ff:
            bad += 1
    if considered < 8:
        return False                                  # too little text to judge
    return (bad / considered) >= 0.15


def native_text_is_unmappable(pdf_bytes):
    """True when page 0 carries native text whose encoding is unusable (see
    :func:`text_is_unmappable`).  False for image-only pages (no native text —
    those are handled by the existing scanned-page path) and for normal text."""
    try:
        import pypdfium2 as pdfium
        from pdf.ocr_utils import _NATIVE_LOCK
        with _NATIVE_LOCK:
            doc = pdfium.PdfDocument(pdf_bytes)
            try:
                tp = doc[0].get_textpage()
                if tp.count_chars() == 0:
                    return False
                txt = tp.get_text_range()
            finally:
                doc.close()
    except Exception:
        return False
    return text_is_unmappable(txt)


# ── Recent files (MRU) ────────────────────────────────────────────────────────
# Persisted to %LOCALAPPDATA%\PatchworkPDF\recent_files.json so the viewer's
# empty state can offer one-click reopening of recently used documents.
_MRU_MAX = 8


def _create_blank_page_bytes(width_pts, height_pts):
    """Return a single blank white PDF page as bytes using pypdf."""
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=width_pts, height=height_pts)
    buf = io.BytesIO()
    writer.write(buf)
    buf.seek(0)
    return buf.read()


def _rotated_dims(w, h, rotate):
    """Swap the axes for a page displayed at /Rotate 90 or 270."""
    return (h, w) if (int(rotate) % 360) in (90, 270) else (w, h)


def _page_rotate(page):
    """A page's effective /Rotate, honouring inheritance from the /Pages tree."""
    try:
        rot = page.get_inherited('/Rotate', 0)
    except Exception:
        rot = page.get('/Rotate', 0)
    try:
        return int(rot or 0) % 360
    except (TypeError, ValueError):
        return 0


def _page_dimensions(reader, page_index=0):
    """Return (width_pts, height_pts) for a page *as displayed*.

    /Rotate 90 or 270 swaps the axes: a portrait MediaBox with /Rotate 90 is a
    landscape page on screen.  These numbers have to agree with pdfium's
    page.get_width()/get_height() — which are rotation-aware — because the
    viewer mixes the two: it fits the zoom to the widest page in the document
    using this metadata, then lays each page out at the size the renderer
    reports.  A portrait number for a landscape page opens the document zoomed
    past the viewport, the wide page overflowing to the right.
    """
    try:
        page = reader.pages[page_index]
        # The CROPBOX, not the MediaBox: pdfium renders the CropBox, so that is
        # what "as displayed" means and what these numbers have to agree with.
        # They are the same on the overwhelming majority of pages (CropBox
        # defaults to MediaBox), which is why the difference went unnoticed — but
        # on a cropped page the MediaBox over-reports, and after the viewer's own
        # Crop tool runs it would disagree with the page the user is looking at.
        box  = page.cropbox
        w, h = _rotated_dims(float(box.width), float(box.height), _page_rotate(page))
        return round(w, 2), round(h, 2)
    except Exception:
        return 595.28, 841.89  # A4 fallback


def _is_temp_path(p):
    """True if p lives inside our upload tempdir (i.e. not a real source path)."""
    try:
        return os.path.abspath(p).startswith(os.path.abspath(UPLOAD_FOLDER) + os.sep)
    except Exception:
        return False


def get_save_dir(session):
    """Best directory to save into: the document's real source folder when known,
    else the last directory used in a native dialog, else home.  Files added by
    browser upload / drag-drop live in the temp upload folder and have no real
    source path, so those are ignored here."""
    first_path = session.get('first_file_path')
    if first_path and not _is_temp_path(first_path):
        d = os.path.dirname(os.path.abspath(first_path))
        # Probe through _fs_path (a deep folder is invisible to a plain isdir)
        # but hand back the plain path — this one goes to the save dialog.
        if os.path.isdir(_fs_path(d)) and os.access(_fs_path(d), os.W_OK):
            return d
    if LAST_DIR[0] and os.path.isdir(_fs_path(LAST_DIR[0])):
        return LAST_DIR[0]
    return os.path.expanduser('~')


def get_save_filename(session):
    """Return a suggested save filename.  Once the user has saved the document
    under a chosen name, reuse that name so a subsequent save keeps it; otherwise
    derive '<source>_edited.pdf' from the first page's source file."""
    saved = session.get('save_name')
    if saved:
        return saved
    first = next(
        (p['filename'] for p in session.get('pages', []) if p.get('filename')),
        'document.pdf',
    )
    base = os.path.splitext(first)[0]
    return base + '_edited.pdf'


def _fs_path(path):
    """Filesystem-callable form of a user-supplied path (see platform_paths)."""
    from platform_io.platform_paths import fs_path
    return fs_path(path)


def _mru_file():
    from platform_io import platform_paths
    return os.path.join(platform_paths.user_data_dir(), 'recent_files.json')


def _mru_load():
    try:
        with open(_mru_file(), 'r', encoding='utf-8') as f:
            data = _json.load(f)
        return [e for e in data if isinstance(e, dict) and e.get('path')]
    except Exception:
        return []


def _mru_record(path):
    """Remember a successfully opened real file (most recent first).  Browser
    uploads land in the temp folder and are copies, not the user's file — skip."""
    try:
        if not path or _is_temp_path(path) or not os.path.isfile(_fs_path(path)):
            return
        path  = os.path.abspath(path)
        items = [e for e in _mru_load()
                 if os.path.normcase(e['path']) != os.path.normcase(path)]
        items.insert(0, {'path': path, 'name': os.path.basename(path),
                         'when': time.time()})
        with open(_mru_file(), 'w', encoding='utf-8') as f:
            _json.dump(items[:_MRU_MAX], f, indent=1)
    except Exception as e:
        logger.info(f"mru: could not record {path}: {e}")


def render_page_thumbnail(pdf_bytes, page_index, width=200):
    """Render a single page thumbnail — opens and closes its own document.
    Used for one-off renders (e.g. after rotation).  For bulk rendering of
    many pages use _thumbnail_image() with a shared document.

    Takes _NATIVE_LOCK itself: upload, open-paths and page edits call this from
    Flask threads while the viewer renders on others (routes/viewer.py)."""
    import pypdfium2 as pdfium
    from pdf.ocr_utils import _NATIVE_LOCK
    with _NATIVE_LOCK:
        doc = pdfium.PdfDocument(pdf_bytes)
        try:
            image = _thumbnail_image(doc, page_index, width)
        finally:
            doc.close()
    return _encode_thumbnail(image)


def _thumbnail_image(doc, page_index, width=200):
    """One page of an open pypdfium2 document as a small picture.  A copy, so
    nothing of pdfium's is left to free once the caller drops _NATIVE_LOCK."""
    page = doc[page_index]
    return page.render(scale=width / page.get_width(), rotation=0).to_pil().copy()


def _encode_thumbnail(image):
    buf = io.BytesIO()
    image.save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode('utf-8')
