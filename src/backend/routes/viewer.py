"""
viewer.py — read-only PDF viewer routes for Patchwork PDF.

Registered into the Flask app via register_viewer_routes() called from entry.py.
Shares the same sessions dict as the main app so pages loaded on the entry page
are immediately visible in the viewer.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
IMPORTANT — NATIVE LIBRARY THREAD SAFETY (_NATIVE_LOCK)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Flask's development server (and production threaded WSGI servers) process
requests on concurrent threads.  When a multi-page PDF is opened, the viewer
frontend fires several /api/viewer/render requests simultaneously — one per
page — and Flask handles them on separate threads.

Two native C libraries are used here:

  • pypdfium2 / pdfium  — PDF rendering (render, text extraction, search)
  • pikepdf / QPDF      — PDF stream normalisation (strips image filter chains
                          that crash pdfium; see _normalize_page_for_pdfium)

The problem
-----------
When pikepdf is installed, loading it for the first time calls pikepdf's
delvewheel initialisation patch, which calls os.add_dll_directory() and loads
qpdf30.dll into the process.  Once qpdf30.dll is resident it shares the
Windows CRT heap (via msvcp140.dll) with pdfium's native binary.

Concurrent calls to pdfium from multiple render threads then cause Windows CRT
heap corruption: pdfium's FPDF_CloseDocument (doc.close()) writes to heap
metadata that was already corrupted by an earlier concurrent render, and the
CRT heap checker raises STATUS_BREAKPOINT / exit code 0x80000003 (-2147483645),
killing the entire Python process.

Note: before pikepdf was added to the project this worked fine because qpdf was
never loaded and pdfium's concurrent use of the heap was stable in isolation.
Adding qpdf changes the heap layout in a way that makes concurrent pdfium
unsafe, even though the two libraries never share data directly.

The fix
-------
_NATIVE_LOCK is defined in ocr_utils.py and imported here (and by editor.py)
so that all pdfium/pikepdf calls across the whole app share the same lock.
It must be acquired by EVERY function that calls into either library:

  _render_page()        — pdfium: PdfDocument → render → to_pil → close
  _get_page_chars()     — pdfium: PdfDocument → textpage → charbox → close
  _is_scanned_page()    — pdfium: PdfDocument → textpage → close
  _search_page()        — pdfium: PdfDocument → textpage → close
  _normalize_page_for_pdfium()  — pikepdf: open → scan/modify → save → close
  pdf_core.render_page_thumbnail() / _preload_file()  — pdfium thumbnails
      (both used to skip it; the loads they serve run on Flask threads)

The lock is an RLock, so a helper that takes it may be called by code already
holding it.

Only pure-Python work (PIL image encoding, base64, Python dicts) runs outside
the lock.  All C-level operations are serialised.

Rules for future maintenance
-----------------------------
1. If you add any new function that calls `import pypdfium2` or `import pikepdf`,
   wrap the entire native block with `with _NATIVE_LOCK:`.

2. PIL operations (bitmap.to_pil(), img.save()) may run outside the lock —
   to_pil() copies pixel data into a Python-owned PIL buffer and has no
   further dependency on pdfium memory.

3. Do NOT split acquire/release across try/finally manually; always use the
   `with _NATIVE_LOCK:` context manager so the lock is always released even
   if an exception is raised inside the native call.

4. The lock only serialises OUR threads.  Native start-up work we don't own —
   the .NET runtime and WinForms loading while pywebview creates the window —
   races pdfium just the same, so nothing touches pdfium off the main thread
   until the window is up (entry.main pre-loads a launch document before it).

5. If pikepdf is ever removed from the project, test whether the lock can be
   relaxed.  Without qpdf30.dll in the process, concurrent pdfium use is
   likely safe again — but measure before removing the lock.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import os
import sys
import logging

from flask import request, jsonify, Response

from pdf import pdf_core as _pdf_core
from pdf import save_pdf  # noqa: E402
from pdf.pdf_core import set_progress, clear_progress
from pdf.page_geometry import _page_display_frame, _raw_rect_to_display
from pdf.page_render import (VIEWER_SCALE, _MAX_RENDER_PIXELS, _MAX_RENDER_PIXELS_HI,
                             _render_page)
from pdf.page_text import (_SCANNED_CHAR_THRESHOLD, _drop_words_in_regions,
                           _drop_words_under_chars, _get_ocr_words_cached, _get_page_chars,
                           _is_mixed_scan, _ocr_source_words_for_mixed)
from pdf.page_search import prepare, search_document
from pdf.undo_history import _pdf_bytes_from_session
from routes.viewer_annotations import register_viewer_annotations_routes
from routes.viewer_bookmarks import register_viewer_bookmarks_routes
from routes.viewer_page_tools import register_viewer_page_tools_routes
from routes.viewer_forms import register_viewer_forms_routes
from routes.viewer_document_tools import register_viewer_document_tools_routes

logger = logging.getLogger(__name__)


def _get_base_dir():
    if getattr(sys, 'frozen', False):
        from platform_io import platform_paths
        return platform_paths.frozen_data_dir()
    # dev: this file is <root>/src/backend/routes/viewer.py — climb to <root>.
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))


def register_viewer_routes(app, sessions, inject_token=None):
    """Register all viewer routes.  Call this from entry.py after creating the app."""
    register_viewer_annotations_routes(app, sessions)
    register_viewer_bookmarks_routes(app, sessions)
    register_viewer_page_tools_routes(app, sessions)
    register_viewer_forms_routes(app, sessions)
    register_viewer_document_tools_routes(app, sessions)

    # ── Page serving ────────────────────────────────────────────────────────────

    @app.route('/viewer')
    def viewer_page():
        base     = _get_base_dir()
        html_path = os.path.join(base, 'src', 'frontend', 'viewer.html')
        with open(html_path, 'r', encoding='utf-8') as f:
            html = f.read()
        if inject_token:
            html = inject_token(html)
        return html, 200, {'Content-Type': 'text/html; charset=utf-8'}

    @app.route('/viewer.html')
    def serve_viewer_html():
        base      = _get_base_dir()
        html_path = os.path.join(base, 'src', 'frontend', 'viewer.html')
        with open(html_path, 'r', encoding='utf-8') as f:
            html = f.read()
        if inject_token:
            html = inject_token(html)
        return html, 200, {'Content-Type': 'text/html; charset=utf-8'}

    # ── Render a single page ────────────────────────────────────────────────────

    @app.route('/api/viewer/render', methods=['POST'])
    def viewer_render():
        """Return a base64 PNG of the requested page plus its dimensions."""
        data       = request.json
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        _pdf_core.touch_session(session_id)   # keep an actively-viewed tab resident

        # Optional `scale` requests a sharper render of the focused page for
        # zoom-in (re-rasterized from vector, not upscaled).  Absent/<=base →
        # the base render; clients calibrate overlay coordinates to the base
        # scale and only use a higher returned scale to size the source bitmap.
        try:
            req_scale = float(data.get('scale') or 0)
        except (TypeError, ValueError):
            req_scale = 0.0
        if req_scale > VIEWER_SCALE:
            scale, max_px = req_scale, _MAX_RENDER_PIXELS_HI
        else:
            scale, max_px = VIEWER_SCALE, _MAX_RENDER_PIXELS

        logger.info(f"[TRANSITION] page {page_id} opened in VIEWER (session={session_id})")
        image_b64, page_w, page_h, actual_scale = _render_page(
            pdf_bytes, scale=scale, max_pixels=max_px)
        return jsonify({
            'image':  image_b64,
            'page_w': page_w,
            'page_h': page_h,
            'scale':  actual_scale,
        })

    # ── Page list (thumbnails) for the left panel ───────────────────────────────

    @app.route('/api/viewer/pages', methods=['POST'])
    def viewer_pages():
        data       = request.json
        session_id = data.get('session_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pages = [{
            'id':          p['id'],
            'filename':    p['filename'],
            'page_num':    p['page_num'],
            'total_pages': p['total_pages'],
            'thumbnail':   p['thumbnail'],
            'width_pts':   p.get('width_pts',  595.28),
            'height_pts':  p.get('height_pts', 841.89),
        } for p in session['pages']]
        enc_path = session.get('encrypted_file_path', '')
        enc_name = os.path.basename(enc_path) if enc_path else ''
        return jsonify({
            'pages':          pages,
            'needs_password': session.get('needs_password', False),
            'filename':       enc_name,
            'is_protected':   bool(session.get('password', '')),
            # Opened read-only: the document's owner password is unknown, so its
            # permissions forbid editing until the operator supplies it.
            'restricted':     session.get('restricted', False),
        })

    # ── Annotations (sticky notes) ─────────────────────────────────────────────


    # ── All annotations (sticky notes) across all pages ───────────────────────


    # ── Links (clickable URLs in the document) ────────────────────────────────


    # ── Update annotation contents ─────────────────────────────────────────────


    # ── Add new annotation drawn by the user (text or shape) ──────────────────


    # ── Review threads: reply, set status, delete a reply ─────────────────────


    # ── Editable annotations (select / lift-to-edit / delete) ──────────────────


    # ── Undo / redo (annotation history) ────────────────────────────────────────


    # ── Bookmarks (document outline) ────────────────────────────────────────────
    # Stored as session metadata: {id, title, page_id, y, level}.  Written into
    # the PDF /Outlines tree at save time (see entry.py _write_outlines).


    @app.route('/api/viewer/prepare_search', methods=['POST'])
    def viewer_prepare_search():
        """The user has clicked into the search box: get a head start."""
        session = sessions.get((request.get_json(silent=True) or {}).get('session_id', ''))
        if session:
            prepare(session)
        return jsonify({'ok': bool(session)})

    # ── Full-document text search ───────────────────────────────────────────────

    @app.route('/api/viewer/search', methods=['POST'])
    def viewer_search():
        """Search *query* across every page in the session.

        Returns a list of match objects, each with:
          page_idx  — 0-based index into the session pages list
          page_id   — UUID of the page
          rects     — list of {x, y, w, h} in PDF user-space points (y=0 at bottom)
        """
        data       = request.json
        session_id = data.get('session_id', '')
        query      = (data.get('query') or '').strip()
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        if not query:
            return jsonify({'matches': [], 'total_rects': 0})

        matches = search_document(session, query)
        if matches is None:
            return jsonify({'matches': [], 'total_rects': 0, 'superseded': True})
        return jsonify({'matches': matches, 'ocr_used': True,
                        'total_rects': sum(len(m['rects']) for m in matches)})

    # ── Full-document PDF for printing ─────────────────────────────────────────

    @app.route('/api/viewer/pdf', methods=['POST'])
    def viewer_pdf():
        """Merge session pages into a single PDF and return it for printing.

        An optional ``pages`` list of page IDs restricts the output to that
        selection (used by the in-app print dialog so the OS print preview only
        ever receives the chosen pages).  When omitted, every page is included
        as before.  Selected pages are emitted in document order regardless of
        the order the IDs arrive in, matching normal print behaviour.
        """
        data       = request.json
        session_id = data.get('session_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        wanted = data.get('pages')
        wanted = set(wanted) if wanted else None   # None ⇒ all pages

        # Assembled exactly as Save does it, minus the password and the shrinking.
        # The raw page bytes are NOT the document: filled form values are held on
        # the session, and printing from the bytes left them off the paper.
        with _pdf_core.get_session_lock(session):
            pages = [p for p in session.get('pages', [])
                     if wanted is None or p['id'] in wanted]
            if not pages:
                return jsonify({'error': 'Page not found'}), 404
            pdf = save_pdf._assemble_pdf(session, pages, include_outlines=False,
                                          optimise=False)

        return Response(
            pdf,
            mimetype='application/pdf',
            headers={'Content-Disposition': 'inline; filename="document.pdf"'},
        )

    # ── Page character data for pointer-tool text selection ───────────────────

    @app.route('/api/viewer/page_text', methods=['POST'])
    def viewer_page_text():
        """Return character-level text with positions for pointer-tool selection."""
        data       = request.json
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        progress_id = data.get('progress_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404

        chars = _get_page_chars(pdf_bytes)
        ocr_used = False

        # Is this page's native text broken-encoding garbage — control codes with
        # no usable ToUnicode (e.g. docs/edit_problem.pdf)?  Then it is useless for
        # selection / copy-to-clipboard, and OCR of the rendered page is the only
        # source of real, word-split text.
        unmappable_native = _pdf_core.native_text_is_unmappable(pdf_bytes)

        # A scanned page needs Tesseract before its text is selectable — slow, so
        # report the OCR sub-stages under progress_id for the loading overlay.  A
        # native page never OCRs, so nothing is registered and the overlay stays
        # hidden (the client poll only shows it once progress appears).
        def _ocr_pcb(cur, total, label):
            set_progress(progress_id, cur, total, label)

        try:
            if unmappable_native:
                # Discard the garbage native chars entirely and OCR the CURRENT
                # rendered page — its glyphs (including any edits baked into the
                # raster) become real, selectable words.
                words = _get_ocr_words_cached(session, page_id, pdf_bytes, progress_cb=_ocr_pcb)
                if words:
                    chars    = [{'c': w['text'], 'x': w['x'], 'y': w['y'],
                                  'w': w['w'],   'h': w['h']} for w in words]
                    ocr_used = True
                else:
                    chars = []   # OCR found nothing — better empty than gibberish
            else:
                # Edited scan (mixed scan+native): add untouched scanned text from
                # the pristine source so it stays selectable alongside native edits.
                src_words = _ocr_source_words_for_mixed(session, page_rec, progress_cb=_ocr_pcb)
                # A source that was itself reopened from a save already shows
                # the earlier edits in its pixels — don't copy those words twice.
                src_words = _drop_words_under_chars(src_words, chars)
                if src_words:
                    chars = chars + [{'c': w['text'], 'x': w['x'], 'y': w['y'],
                                      'w': w['w'],   'h': w['h']} for w in src_words]
                    ocr_used = True
                elif chars and _is_mixed_scan(pdf_bytes):
                    # A scan saved with edits in it and opened again: nothing in
                    # memory remembers it was a scan, and it has native chars, so
                    # the count test below says "text page" and only the edited
                    # words were selectable.  OCR what is on the page now and keep
                    # the native chars for the words that have them.
                    words = _get_ocr_words_cached(session, page_id, pdf_bytes, progress_cb=_ocr_pcb)
                    words = _drop_words_under_chars(words, chars)
                    words = _drop_words_in_regions(words, page_rec.get('merge_regions'))
                    if words:
                        chars = chars + [{'c': w['text'], 'x': w['x'], 'y': w['y'],
                                          'w': w['w'],   'h': w['h']} for w in words]
                        ocr_used = True
                elif len(chars) < _SCANNED_CHAR_THRESHOLD:
                    # Image-only page (no native text) — convert OCR word boxes into
                    # the char-box format the selection logic expects.
                    words = _get_ocr_words_cached(session, page_id, pdf_bytes, progress_cb=_ocr_pcb)
                    if words:
                        chars    = [{'c': w['text'], 'x': w['x'], 'y': w['y'],
                                      'w': w['w'],   'h': w['h']} for w in words]
                        ocr_used = True
        finally:
            clear_progress(progress_id)

        # Char boxes are in raw content space; the viewer renders (and measures
        # the page) in the rotated display frame.  Move the boxes so selection
        # lands on the text on /Rotate 90/180/270 pages — and on cropped pages,
        # where pdfium reports CropBox DIMENSIONS but absolute-user-space
        # charboxes, so the origin has to come off explicitly.
        rotate, raw_W, raw_H, off_x, off_y = _page_display_frame(pdf_bytes)
        if rotate or off_x or off_y:
            chars = [_raw_rect_to_display(c, rotate, raw_W, raw_H, off_x, off_y)
                     for c in chars]

        return jsonify({'chars': chars, 'has_text': len(chars) > 0,
                        'ocr_used': ocr_used})

    # ── Open a selected table in Excel ──────────────────────────────────────────

    @app.route('/api/viewer/open_table', methods=['POST'])
    def viewer_open_table():
        """Write the selected table rows to a temp spreadsheet and open it in the
        OS default handler (Excel).  The browser <a download> path that the
        client used before is silently ignored by the embedded WebView2 window,
        so the desktop app must open the file natively here instead.

        Returns {opened: True} when the file was launched (Windows desktop app),
        or {opened: False, ...} so the client can fall back to a CSV download in
        a plain browser / non-Windows session."""
        data = request.json or {}
        rows = data.get('rows') or []
        if not rows:
            return jsonify({'error': 'No table data', 'error_key': 'err.no_table_data'}), 400

        import tempfile
        try:
            try:
                from openpyxl import Workbook
                wb = Workbook()
                ws = wb.active
                for r in rows:
                    ws.append(['' if c is None else str(c) for c in r])
                # Words from a document are never a formula, whatever they start with.
                for row in ws.iter_rows():
                    for cell in row:
                        if cell.data_type == 'f':
                            cell.data_type = 's'
                fd, path = tempfile.mkstemp(prefix='patchwork_table_', suffix='.xlsx')
                os.close(fd)
                wb.save(path)
            except ImportError:
                # openpyxl missing — fall back to a CSV the OS can still open.
                import csv as _csv
                fd, path = tempfile.mkstemp(prefix='patchwork_table_', suffix='.csv')
                with os.fdopen(fd, 'w', newline='', encoding='utf-8-sig') as f:
                    _csv.writer(f).writerows(rows)
        except Exception as exc:
            logger.exception('[open_table] failed to build spreadsheet')
            return jsonify({'error': str(exc)}), 500

        # Open in the OS default handler for the extension — Excel or
        # LibreOffice/OpenOffice Calc, whatever owns .xlsx.  Cross-platform:
        # os.startfile (Windows), `open` (macOS), `xdg-open` (Linux, incl. the
        # Flatpak portal).
        from platform_io import platform_paths
        if platform_paths.open_path_in_default_app(path):
            return jsonify({'opened': True})
        # No app registered / launch failed (e.g. a PC with no spreadsheet app) —
        # drop the temp file; the client will offer a native "save as CSV" instead.
        logger.warning('[open_table] could not open %s in a default app', path)
        try:
            os.remove(path)          # drop the temp file we couldn't open
        except OSError:
            pass
        return jsonify({'opened': False})

    # ── Form fields (AcroForm) ──────────────────────────────────────────────────


    # ── Page tools (Redact, and the rest of Phase 1 as they land) ────────────
    #
    # A page tool rewrites the page's CONTENT rather than adding an annotation
    # object, so it cannot be undone by deleting something — but it does not
    # need to be.  The viewer's undo stack snapshots whole page bytes
    # (_annot_push_undo), so pushing one before the rewrite gives a redaction
    # full Undo/Redo through the toolbar buttons with no new machinery.
    #
    # The geometry arrives in the VIEWER DISPLAY FRAME, as everything from the
    # viewer does.  apply_edits wants the EDITOR's convention instead — which is
    # absolute user space on an unrotated page, and the display frame on a
    # rotated one, because _editor_display_orientation moves the origin there.
    # _page_tool_offset reproduces that decision rather than re-deriving it.


    # ── Editing the page's OWN text (the Pointer) ────────────────────────────
    #
    # The editor panel loads a whole element model plus a hi-res render; the
    # viewer needs only the text runs, because it already has the page on
    # screen.  Skipping the image keeps the payload ~250 KB smaller per page,
    # which matters when this is loaded on demand as the user scrolls.
    #
    # The client names an element by ID and says what changed.  The SERVER
    # re-extracts to build `original_elements` rather than trusting geometry
    # from the client: those bboxes are what apply_edits paints over to hide the
    # old glyphs, so a wrong one leaves the original text showing through the
    # replacement.  Extraction is deterministic for a given set of bytes and the
    # session lock holds across the whole handler, so the IDs the client quotes
    # still refer to the same runs.


    # ── Form-field placement from the viewer's Field tool ────────────────────
    #
    # The stored fields are in absolute PDF user space; the viewer speaks the
    # display frame.  The conversion happens here, once, on the way in and out
    # — one wire convention, not a route that speaks two (the drift that
    # displaced every annotation on a cropped page; see CLAUDE.md, "Viewer page
    # coordinates").  The Editor's own /api/editor/*_form_field routes, which
    # spoke user space, were removed with it in v3.1.
    #
    # These are serialised: a field write can land concurrently with an
    # annotation mutation on the same page bytes, and a bare read-modify-write
    # loses one of them.
