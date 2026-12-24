"""Routes every panel shares: open, save, rotate, compress, properties,
passwords and session clean-up."""
from flask import jsonify
from flask import request
from flask import send_file
from services import error_text as _error_text
import base64
import io
import logging
import os
import pypdf
import uuid
from bootstrap import recovery as _recovery
from pdf.convert import NON_PDF_EXTENSIONS
from pdf.open_pdf import _ingest_document, _preload_file
from pdf.save_pdf import _build_merged_pdf, _resolve_save_pages, _write_file_atomic
from pdf.pdf_core import (UPLOAD_FOLDER, _MRU_MAX, _create_blank_page_bytes, _discard_upload,
                          _encrypted_refs, _fs_path, _mru_load, _mru_record, _rotated_dims,
                          clear_progress, forget_session, get_progress, get_save_dir,
                          get_save_filename, get_session_lock, render_page_thumbnail,
                          set_progress, touch_session)

logger = logging.getLogger(__name__)


def _compress_settings(data):
    """The Compress dialog's choice -> compress.settings_for(...)."""
    from pdf import compress as _compress
    preset = data.get('preset') or 'screen'
    if preset == 'custom':
        return _compress.settings_for('screen', dpi=data.get('dpi', 150),
                                      quality=data.get('quality', 65),
                                      bw=bool(data.get('bw')))
    return _compress.settings_for(preset if preset in _compress.PRESETS else 'screen',
                                  bw=bool(data.get('bw')))


def _build_failure(exc):
    out = _error_text.describe(exc)
    if out['error_key'] == 'err.unexpected':
        out['error_key'] = 'err.build_failed'
    out['error'] = f'Could not build the PDF: {exc}'
    return out


def _compress_targets(session, page_ids):
    ids = set(page_ids or [])
    return [p for p in session['pages'] if not ids or p['id'] in ids]


def _saved_size(session):
    """What Save would write for the whole document right now, in bytes."""
    return len(_build_merged_pdf(session, session['pages']))


def _richest_page(pages):
    """The page with the most picture data — the most telling preview."""
    import pikepdf
    from pdf.ocr_utils import _NATIVE_LOCK
    best, best_n = None, -1
    with _NATIVE_LOCK:
        for p in pages:
            n = 0
            try:
                with pikepdf.open(io.BytesIO(p['pdf_bytes'])) as pdf:
                    for name, img in pdf.pages[0].images.items():
                        n += int(img.get('/Length', 0) or 0)
            except Exception:
                pass
            if n > best_n:
                best, best_n = p, n
    return best


def _page_png_data_url(pdf_bytes, scale):
    from pdf.ocr_utils import _NATIVE_LOCK
    import pypdfium2 as _pdfium
    with _NATIVE_LOCK:
        doc = _pdfium.PdfDocument(pdf_bytes)
        try:
            img = doc[0].render(scale=scale).to_pil()
        finally:
            doc.close()
    buf = io.BytesIO()
    img.save(buf, 'PNG', optimize=False, compress_level=3)
    return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')


def register_core_routes(app, sessions, inject_token=None):
    """Register the shared document/session API routes (ingestion, save, rotate,
    compress, metadata, session lifecycle, encryption).  Called from entry.py
    after the Flask app is created.  The app-wide @app.before_request security
    hook in entry.py enforces the token/origin checks on all of these."""

    @app.route('/api/upload', methods=['POST'])
    def upload_pdf():
        session_id = request.form.get('session_id') or str(uuid.uuid4())
        if session_id not in sessions:
            sessions[session_id] = {'pages': [], 'first_file_path': None}
        session = sessions[session_id]

        files    = request.files.getlist('files')
        password = request.form.get('password', '')   # password for encrypted PDFs
        progress_id = request.form.get('progress_id', '')
        new_pages = []
        errors    = []
        password_required = []   # [{ref, filename}] for encrypted files needing a password

        try:
            for file in files:
                safe_name = os.path.basename(file.filename)
                ext = os.path.splitext(safe_name.lower())[1]
                if ext != '.pdf' and ext not in NON_PDF_EXTENSIONS:
                    continue

                tmp_path = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4()}_{safe_name}")
                file.save(tmp_path)
                if session['first_file_path'] is None:
                    session['first_file_path'] = tmp_path

                pages_, err, pw = _ingest_document(session, tmp_path, safe_name,
                                                   password, progress_id)
                if err:
                    errors.append(err)
                if pw:
                    password_required.append(pw)
                # Keep the copy only while a password may still need it.
                elif session.get('encrypted_file_path') != tmp_path:
                    _discard_upload(tmp_path)
                new_pages.extend(pages_)
        finally:
            clear_progress(progress_id)

        logger.info(f"[TRANSITION] upload complete: session={session_id} "
                    f"pages_added={len(new_pages)} errors={len(errors)}")
        return jsonify({
            'session_id':       session_id,
            'pages':            new_pages,
            'save_dir':         get_save_dir(session),
            'errors':           errors,
            'password_required': password_required,
        })

    @app.route('/api/open_paths', methods=['POST'])
    def open_paths():
        """Load files by their real OS path (from the native open dialog).  Unlike
        /api/upload, first_file_path is the genuine source path, so the save dialog
        can default to the folder the document was opened from."""
        data       = request.json or {}
        session_id = data.get('session_id') or str(uuid.uuid4())
        paths      = data.get('paths', []) or []
        password   = data.get('password', '')
        progress_id = data.get('progress_id', '')
        if session_id not in sessions:
            sessions[session_id] = {'pages': [], 'first_file_path': None}
        session = sessions[session_id]

        new_pages, errors, password_required = [], [], []
        try:
            for p in paths:
                if not p or not os.path.isfile(_fs_path(p)):
                    errors.append({'file': os.path.basename(p or ''), 'error': 'file not found',
                                   'error_key': 'err.file_gone'})
                    continue
                safe_name = os.path.basename(p)
                if session['first_file_path'] is None:
                    session['first_file_path'] = p          # real path → save_dir works
                pages_, err, pw = _ingest_document(session, p, safe_name,
                                                   password, progress_id)
                if err:
                    errors.append(err)
                if pw:
                    password_required.append(pw)
                if pages_:
                    _mru_record(p)
                new_pages.extend(pages_)
        finally:
            clear_progress(progress_id)

        logger.info(f"[TRANSITION] open_paths complete: session={session_id} "
                    f"pages_added={len(new_pages)} errors={len(errors)}")
        return jsonify({
            'session_id':       session_id,
            'pages':            new_pages,
            'save_dir':         get_save_dir(session),
            'errors':           errors,
            'password_required': password_required,
        })

    @app.route('/api/progress', methods=['GET'])
    def progress():
        """Poll endpoint for long multi-page operations.  Returns the current
        {current, total, label} for the given job id, or {} when nothing is
        in flight (operation not started yet, or already finished)."""
        return jsonify(get_progress(request.args.get('id', '')))

    @app.route('/api/recent_files', methods=['POST'])
    def recent_files():
        """Recently opened documents (existing files only) for the empty state."""
        items = [e for e in _mru_load() if os.path.isfile(_fs_path(e.get('path', '')))]
        return jsonify({'files': items[:_MRU_MAX]})

    @app.route('/api/rotate', methods=['POST'])
    def rotate_page():
        data = request.json
        session_id = data['session_id']
        page_id = data['page_id']
        direction = data.get('direction', 90)

        session = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        with get_session_lock(session):
            for page in session['pages']:
                if page['id'] == page_id:
                    page['rotation'] = (page['rotation'] + direction) % 360
                    # The recorded dimensions describe the page as displayed, so
                    # a quarter turn swaps them — otherwise the viewer keeps
                    # fitting the document to the pre-rotation width.
                    if direction % 180:
                        page['width_pts'], page['height_pts'] = _rotated_dims(
                            page.get('width_pts', 595.28), page.get('height_pts', 841.89), 90)
                    pdf_bytes = page['pdf_bytes']
                    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
                    writer = pypdf.PdfWriter()
                    p = reader.pages[0]
                    p.rotate(direction % 360 if direction > 0 else 360 + direction)
                    writer.add_page(p)
                    page_buf = io.BytesIO()
                    writer.write(page_buf)
                    new_bytes = page_buf.getvalue()
                    page['pdf_bytes'] = new_bytes
                    thumbnail = render_page_thumbnail(new_bytes, 0)
                    page['thumbnail'] = thumbnail
                    _recovery.mark_dirty(session, page_id)
                    return jsonify({'thumbnail': thumbnail, 'rotation': page['rotation']})

        return jsonify({'error': 'Page not found'}), 404

    @app.route('/api/new_document', methods=['POST'])
    def new_document():
        """Create a fresh session containing a single blank A4 page.
        Used by the viewer's 'New Doc' toolbar button (opens in a new tab)."""
        A4_W, A4_H = 595.28, 841.89
        new_session_id = str(uuid.uuid4())
        page_bytes = _create_blank_page_bytes(A4_W, A4_H)
        try:
            thumbnail = render_page_thumbnail(page_bytes, 0)
        except Exception:
            thumbnail = None
        page_id = str(uuid.uuid4())
        page_data = {
            'id':          page_id,
            'filename':    'New Document',
            'page_num':    1,
            'total_pages': 1,
            'rotation':    0,
            'thumbnail':   thumbnail,
            'pdf_bytes':   page_bytes,
            'form_fields': [],
            'width_pts':   A4_W,
            'height_pts':  A4_H,
        }
        sessions[new_session_id] = {'pages': [page_data], 'first_file_path': None,
                                    'comments': {}}
        return jsonify({
            'session_id': new_session_id,
            'page_id':    page_id,
            'pages':      [{k: v for k, v in page_data.items() if k != 'pdf_bytes'}],
        })

    @app.route('/api/save', methods=['POST'])
    def save_pdf():
        data = request.json
        session_id = data['session_id']
        requested_path = data.get('save_path', '').strip()
        page_ids = data.get('page_ids')          # optional subset (Save Selected Pages)

        session = sessions.get(session_id)
        if not session or not session['pages']:
            return jsonify({'error': 'No pages to save', 'error_key': 'err.no_pages_to_save'}), 400

        pages_to_save = _resolve_save_pages(session, page_ids)
        if not pages_to_save:
            return jsonify({'error': 'No pages to save', 'error_key': 'err.no_pages_to_save'}), 400

        # A full selection (every page checked) is a normal full-document save:
        # keep outlines/bookmarks and remember the chosen name.  Only a genuine
        # subset skips outlines (page indices wouldn't line up) and must not
        # hijack the document's save name.
        is_subset = len(pages_to_save) != len(session['pages'])
        if requested_path:
            save_path = requested_path
        else:
            save_dir = get_save_dir(session)
            save_path = os.path.join(save_dir, get_save_filename(session))

        # Held from reading the pages to dropping the recovery snapshot: an edit
        # landing in between would be in neither the file nor the snapshot.
        with get_session_lock(session):
            # Building the PDF can fail on an unusual document.  Report why instead
            # of letting Flask return an HTML 500 the client reads only as "failed".
            try:
                merged_bytes = _build_merged_pdf(session, pages_to_save,
                                                 include_outlines=not is_subset)
            except Exception as exc:
                logger.exception('[save] could not build the PDF')
                return jsonify(_build_failure(exc)), 500

            try:
                os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
                _write_file_atomic(_fs_path(save_path), merged_bytes)
                # Remember the chosen name so a later save (in any panel) defaults to
                # it — but only for full-document saves, so a one-off selection export
                # doesn't hijack the document's save name.
                if not is_subset:
                    session['save_name'] = os.path.basename(save_path)
                    session['save_path'] = os.path.abspath(save_path)   # /api/save_target
                    _recovery.clear(session)   # working state is now on disk
                return jsonify({'success': True, 'saved_to': save_path})
            except Exception as exc:
                # The bytes are fine, the disk write is not (permissions, a locked
                # file, a path that has gone away).  Log why — the streamed download
                # below is a silent fallback and would otherwise hide the reason.
                logger.exception(f'[save] could not write {save_path} — streaming a download instead')
                save_error = _error_text.describe(exc)
        resp = send_file(io.BytesIO(merged_bytes), mimetype='application/pdf',
                         as_attachment=True, download_name=get_save_filename(session))
        # Let a client that asked for a specific path tell the operator why it
        # did not get one, rather than reporting a bare failure.
        # (ASCII: a header cannot carry the path's own letters.)
        resp.headers['X-Save-Error'] = (save_error['error'].replace('\n', ' ')[:200]
                                        .encode('ascii', 'replace').decode())
        resp.headers['X-Save-Error-Key'] = save_error['error_key']
        return resp

    @app.route('/api/save_target', methods=['POST'])
    def save_target():
        """The file Save may write without asking: where this document was last
        saved in this session.  Nothing until it has been saved once, and nothing
        when that folder has gone (a USB stick, a dropped network drive), so the
        page falls back to asking."""
        session = sessions.get((request.get_json(silent=True) or {}).get('session_id'))
        path = (session or {}).get('save_path')
        if path and not os.path.isdir(_fs_path(os.path.dirname(path))):
            path = None
        return jsonify({'path': path})

    @app.route('/api/save_blob', methods=['POST'])
    def save_blob():
        """Return the merged PDF as a raw binary download (used by File System Access API)."""
        data = request.json
        session_id = data['session_id']
        page_ids = data.get('page_ids')          # optional subset (Save Selected Pages)
        session = sessions.get(session_id)
        if not session or not session['pages']:
            return jsonify({'error': 'No pages to save', 'error_key': 'err.no_pages_to_save'}), 400

        pages_to_save = _resolve_save_pages(session, page_ids)
        if not pages_to_save:
            return jsonify({'error': 'No pages to save', 'error_key': 'err.no_pages_to_save'}), 400

        # Full selection => full-document save (keep outlines); subset skips them.
        is_subset = len(pages_to_save) != len(session['pages'])
        try:
            with get_session_lock(session):
                merged_bytes = _build_merged_pdf(session, pages_to_save,
                                                 include_outlines=not is_subset)
        except Exception as exc:
            logger.exception('[save_blob] could not build the PDF')
            return jsonify(_build_failure(exc)), 500
        out_buf = io.BytesIO(merged_bytes)
        out_buf.seek(0)
        return send_file(out_buf, mimetype='application/pdf',
                         as_attachment=True, download_name=get_save_filename(session))

    # ── Compress (v3.6 rework; engine in pdf/compress.py) ─────────────────────
    # The dialog asks for an ESTIMATE first (real saved-file sizes for every
    # preset), can show a before/after PREVIEW of one page, then runs ONE
    # request for all ticked pages — the server owns the loop and reports
    # progress through /api/progress.  Sizes are always what Save would write
    # for the whole document, never sums of per-page bytes (those count every
    # shared font and picture once per page: 73 MB for a 9.8 MB manual).

    @app.route('/api/compress/estimate', methods=['POST'])
    def compress_estimate():
        from pdf import compress as _compress
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        with get_session_lock(session):
            targets = list(_compress_targets(session, data.get('page_ids')))
            current = _saved_size(session)
        names = list(_compress.PRESETS)
        settings = [_compress.settings_for(n) for n in names]
        custom = data.get('custom')
        if custom:
            settings.append(_compress_settings(dict(custom, preset='custom')))
        res = _compress.estimate(targets, settings)
        if res['scan_pages']:
            bw = [dict(st, bw=True) for st in settings]
            res_bw = _compress.estimate(targets, bw)['results']
        else:
            res_bw = None
        out = {}
        keys = names + (['custom'] if custom else [])
        for i, k in enumerate(keys):
            out[k] = {'size': max(0, current - res['results'][i]['saved'])}
            if res_bw:
                out[k]['size_bw'] = max(0, current - res_bw[i]['saved'])
        return jsonify({'current_size': current, 'presets': out,
                        'scan_pages': res['scan_pages'], 'images': res['images'],
                        'pages': len(targets)})

    @app.route('/api/compress/preview', methods=['POST'])
    def compress_preview():
        """Before/after renders of one page with the chosen settings — computed
        on a copy, nothing in the session changes."""
        from pdf import compress as _compress
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        settings = _compress_settings(data)
        with get_session_lock(session):
            targets = _compress_targets(session, data.get('page_ids'))
            page = next((p for p in targets if p['id'] == data.get('page_id')), None)
            if page is None:
                page = _richest_page(targets)
            if page is None:
                return jsonify({'error': 'No pages'}), 400
            before = page['pdf_bytes']
            index = next(i for i, p in enumerate(session['pages']) if p is page)
        copy_page = {'id': page['id'], 'pdf_bytes': before}
        _compress.run([copy_page], settings)
        after = copy_page['pdf_bytes']
        scale = max(1.0, min(3.0, float(data.get('scale', 1.5))))
        return jsonify({'page_id': page['id'], 'page_number': index + 1,
                        'before': _page_png_data_url(before, scale),
                        'after': _page_png_data_url(after, scale),
                        'changed': after is not before})

    @app.route('/api/compress', methods=['POST'])
    def compress_pdf():
        """Compress the ticked pages (all when page_ids is empty) in one go."""
        from pdf import compress as _compress
        data       = request.json or {}
        session    = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        settings = _compress_settings(data)
        pid      = data.get('progress_id') or ''
        try:
            with get_session_lock(session):
                targets = _compress_targets(session, data.get('page_ids'))
                if not targets:
                    return jsonify({'error': 'Page not found'}), 404
                res = _compress.run(
                    targets, settings,
                    progress=lambda d, t: set_progress(pid, d, t, ''),
                    thumbnail=render_page_thumbnail)
                for page_id, info in res['pages'].items():
                    if info['replaced']:
                        _recovery.mark_dirty(session, page_id)
                size_after = _saved_size(session)
        finally:
            clear_progress(pid)
        pages = [{'id': k, 'thumbnail': v['thumbnail'], 'replaced': v['replaced']}
                 for k, v in res['pages'].items()]
        return jsonify({'success': True, 'pages': pages, 'size_after': size_after,
                        'changed': sum(1 for v in res['pages'].values() if v['replaced']),
                        'kept': sum(1 for v in res['pages'].values() if v['reverted']),
                        'secs': res['secs']})

    @app.route('/api/session/pages', methods=['POST'])
    def session_pages():
        """Return existing session pages for entry.html to restore layout view."""
        data = request.json
        session_id = data.get('session_id', '')
        session = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        touch_session(session_id)
        pages = [{k: v for k, v in p.items() if k != 'pdf_bytes'}
                 for p in session['pages']]
        return jsonify({
            'pages': pages,
            'save_dir': get_save_dir(session),
        })

    @app.route('/api/clear', methods=['POST'])
    def clear_session():
        data = request.json
        session_id = data.get('session_id')
        sessions.pop(session_id, None)
        forget_session(session_id)
        return jsonify({'success': True})

    @app.route('/api/metadata', methods=['POST'])
    def metadata_endpoint():
        """Get or set PDF document metadata (title, author, subject, keywords).

        action='get' → return current session metadata
        action='set' → update session metadata (applied at save time)
        """
        data       = request.json
        session_id = data.get('session_id', '')
        action     = data.get('action', 'get')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        if action == 'get':
            return jsonify({'metadata': session.get('metadata', {
                'title': '', 'author': '', 'subject': '', 'keywords': ''
            })})

        if action == 'set':
            incoming = data.get('metadata', {})
            session['metadata'] = {
                'title':    str(incoming.get('title',    '') or ''),
                'author':   str(incoming.get('author',   '') or ''),
                'subject':  str(incoming.get('subject',  '') or ''),
                'keywords': str(incoming.get('keywords', '') or ''),
            }
            # Applied at save time, so until then the session differs from disk.
            _recovery.mark_meta_dirty(session)
            return jsonify({'success': True})

        return jsonify({'error': 'Unknown action'}), 400

    @app.route('/api/retry_encrypted', methods=['POST'])
    def retry_encrypted():
        """Process an encrypted file that was deferred during upload.
        Body: {ref, password, session_id}
        Returns the same shape as /api/upload for the single file.
        """
        data       = request.json
        ref        = data.get('ref', '')
        password   = data.get('password', '')
        session_id = data.get('session_id') or str(uuid.uuid4())

        # The reference is only used up by success, so a mistyped password can be
        # corrected in the same dialog.
        enc = _encrypted_refs.get(ref)
        if not enc:
            return jsonify({'error': 'Reference expired or invalid'}), 400
        if not password:
            return jsonify({'error': 'Incorrect password', 'error_key': 'err.incorrect_password'}), 400
        src_path = enc['path']

        existing = sessions.get(session_id)
        session  = existing or {'pages': [], 'first_file_path': None}
        new_pages, err, _pw = _ingest_document(session, src_path, enc['filename'], password)
        if err and err['error_key'] == 'err.incorrect_password':
            return jsonify({'error': 'Incorrect password', 'error_key': 'err.incorrect_password'}), 400
        if err or not new_pages:
            return jsonify(err or {'error': 'Could not load file',
                                   'error_key': 'err.could_not_load_file'}), 500

        if session.get('first_file_path') is None:
            session['first_file_path'] = src_path
        sessions[session_id] = session
        _encrypted_refs.pop(ref, None)
        if session.get('encrypted_file_path') != src_path:
            _discard_upload(src_path)

        return jsonify({
            'session_id': session_id,
            'pages':      new_pages,
            'save_dir':   get_save_dir(session),
            'errors':     [],
        })

    @app.route('/api/unlock_session', methods=['POST'])
    def unlock_session():
        """Unlock a session whose file is encrypted: either one that could not be
        opened at all without a password, or one already open read-only whose
        owner password lifts the editing restrictions.
        Body: {session_id, password}
        """
        data       = request.json
        session_id = data.get('session_id', '')
        password   = data.get('password', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        file_path = session.get('encrypted_file_path', '')
        if not file_path:
            return jsonify({'error': 'No encrypted file pending for this session'}), 400

        # A restricted document already has its pages loaded — clear them so the
        # reload does not append a second copy of every page, but keep a copy so
        # a rejected password leaves the operator's view exactly as it was.
        prev_pages       = session['pages']
        prev_restricted  = session.get('restricted', False)
        session['pages'] = []
        _preload_file(file_path, session_id, password=password)

        # Still restricted means the password opened the file with user rights
        # only, so it unlocked nothing — report that rather than do nothing.
        if not session['pages'] or session.get('restricted'):
            hard_failure     = not session['pages'] and not session.get('needs_password')
            session['pages'] = prev_pages
            if prev_pages:
                session['restricted']          = prev_restricted
                session['encrypted_file_path'] = file_path
                session.pop('needs_password', None)
                session.pop('wrong_password', None)
            if hard_failure and not prev_pages:
                return jsonify({'error': 'Could not load file',
                                'error_key': 'err.could_not_load_file'}), 500
            return jsonify({'error': 'Incorrect password',
                            'error_key': 'err.incorrect_password'}), 400

        first_page = session['pages'][0]
        return jsonify({
            'success':    True,
            'page_id':    first_page['id'],
            'filename':   first_page['filename'],
            'restricted': False,
        })

    @app.route('/api/set_password', methods=['POST'])
    def set_password():
        """Set or remove the save-time encryption password for a session.
        Body: {session_id, password}  — empty string removes protection.
        """
        data       = request.json
        session_id = data.get('session_id', '')
        password   = data.get('password', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        if password:
            session['password'] = password
            _recovery.clear(session)   # never keep decrypted bytes for a protected doc
        else:
            was_protected = bool(session.pop('password', None))
            if was_protected:
                # Snapshots were suppressed while the document was protected, so
                # there is nothing on disk for it — re-take the whole thing now
                # that plaintext is allowed again.
                _recovery.mark_dirty(session)
        return jsonify({'success': True, 'protected': bool(password)})
