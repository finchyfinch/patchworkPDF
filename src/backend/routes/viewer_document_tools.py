"""Viewer routes for whole pages and whole documents: copy and extract pages,
make scans searchable, flatten, links, and the signatures the user keeps."""
import copy
import logging
import os
import uuid

from flask import jsonify, request

from bootstrap import recovery as _recovery
from pdf import flatten as _flatten
from pdf import form_utils as _form_utils
from pdf import page_links as _page_links
from pdf import searchable as _searchable
from pdf.page_geometry import _page_display_frame
from pdf.page_render import _render_thumb_b64
from pdf.page_rewrite import raw_rect
from pdf.page_text import _drop_words_under_chars, _get_page_chars, _is_mixed_scan
from pdf.pdf_core import clear_progress, get_session_lock, set_progress
from pdf.undo_history import (_annot_counts, _annot_push_undo, _annot_push_undo_group,
                              _pdf_bytes_from_session)
from routes.session_guard import serialised_on_session
from services import error_text as _error_text
from services import signatures as _signatures

logger = logging.getLogger(__name__)

_FEW_CHARS = 5           # fewer characters than this and the page is a picture


def register_viewer_document_tools_routes(app, sessions):
    """Called from register_viewer_routes."""
    _serialised_on_session = serialised_on_session(sessions)

    def _session():
        return sessions.get((request.get_json(silent=True) or {}).get('session_id', ''))

    def _rewritten(session, recs, **more):
        u, r = _annot_counts(session)
        return jsonify({'success': True, 'undo_count': u, 'redo_count': r, **more,
                        'pages': [{'id': p['id'], 'thumbnail': p.get('thumbnail')}
                                  for p in recs]})

    def _put(session, rec, new_bytes):
        rec['pdf_bytes'] = new_bytes
        thumb = _render_thumb_b64(new_bytes)
        if thumb:
            rec['thumbnail'] = thumb
        _recovery.mark_dirty(session, rec['id'])

    def _copy_of(page):
        """A page record that shares nothing with the original but its bytes."""
        new = {k: copy.deepcopy(v) if k != 'pdf_bytes' else v for k, v in page.items()}
        return new

    # ── Copy and extract ─────────────────────────────────────────────────────
    @app.route('/api/duplicate_page', methods=['POST'])
    @_serialised_on_session
    def duplicate_page():
        """Put a copy of a page right after it."""
        session = _session()
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        page_id = request.json.get('page_id')
        at = next((i for i, p in enumerate(session['pages']) if p['id'] == page_id), None)
        if at is None:
            return jsonify({'error': 'Page not found'}), 404
        new = _copy_of(session['pages'][at])
        new['id'] = str(uuid.uuid4())
        # Two fields of one name are one field: the copy would fill in the original.
        taken = {f['name'] for p in session['pages'] for f in p.get('form_fields') or []}
        renamed = {}
        for f in new.get('form_fields') or []:
            old = dict(f)
            f['id'] = str(uuid.uuid4())
            if f['name'] not in renamed:
                n = 2
                while f"{f['name']}_{n}" in taken:
                    n += 1
                renamed[f['name']] = f"{f['name']}_{n}"
                taken.add(renamed[f['name']])
            f['name'] = renamed[f['name']]
            new['pdf_bytes'] = _form_utils.add_field_to_page_pdf(
                _form_utils.delete_field_from_page_pdf(new['pdf_bytes'], old), f)
        session['pages'].insert(at + 1, new)
        _recovery.mark_dirty(session, new['id'])
        return jsonify({'success': True, 'page': {
            k: v for k, v in new.items() if not isinstance(v, bytes) and k != 'form_fields'}})

    @app.route('/api/extract_pages', methods=['POST'])
    @_serialised_on_session
    def extract_pages():
        """Copy pages into a new, unsaved document.  This one keeps them."""
        session = _session()
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        wanted = set(request.json.get('page_ids') or [])
        pages = [_copy_of(p) for p in session['pages'] if p['id'] in wanted]
        if not pages:
            return jsonify({'error': 'Page not found'}), 404
        stem, _ext = os.path.splitext(os.path.basename(
            str(pages[0].get('filename') or 'Document')))
        name = request.json.get('name') or f'{stem} (pages).pdf'
        for p in pages:
            p['filename'] = os.path.basename(str(name))[:200]
        ids = {p['id'] for p in pages}
        new_sid = str(uuid.uuid4())
        sessions[new_sid] = {
            'pages': pages, 'first_file_path': None, 'comments': {},
            'bookmarks': [dict(b) for b in session.get('bookmarks') or []
                          if b.get('page_id') in ids],
            'metadata': dict(session.get('metadata') or {}),
        }
        if session.get('password'):             # a copy of a protected page
            sessions[new_sid]['password'] = session['password']
        _recovery.mark_dirty(sessions[new_sid])
        return jsonify({'success': True, 'session_id': new_sid, 'count': len(pages)})

    # ── Searchable scans ─────────────────────────────────────────────────────
    @app.route('/api/viewer/make_searchable', methods=['POST'])
    def make_searchable():
        """Read every scanned page and lay its words over it, unseen.  One undo
        step.  The reading holds no session lock (a page can take seconds); a page
        changed meanwhile is left alone."""
        from pdf.ocr_utils import is_ocr_available, ocr_page_words
        session = _session()
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        if not is_ocr_available():
            return jsonify({'error': 'OCR is not available',
                            'error_key': 'err.ocr_unavailable'}), 400
        pid = request.json.get('progress_id', '')
        todo = []
        try:
            pages = list(session['pages'])
            for n, rec in enumerate(pages, 1):
                set_progress(pid, n, len(pages), 'progress.reading_page')
                before = rec['pdf_bytes']
                chars = _get_page_chars(before)
                if _searchable.has_layer(before) or (
                        len(chars) >= _FEW_CHARS and not _is_mixed_scan(before)):
                    continue
                words = _drop_words_under_chars(ocr_page_words(before) or [], chars)
                new = _searchable.add_layer(before, words) if words else before
                if new is not before:
                    todo.append((rec, before, new))
        finally:
            clear_progress(pid)
        with get_session_lock(session):
            live = {id(p) for p in session['pages']}
            todo = [t for t in todo if id(t[0]) in live and t[0]['pdf_bytes'] is t[1]]
            if todo:
                _annot_push_undo_group(session, [t[0] for t in todo])
            for rec, _before, new in todo:
                rec['pdf_bytes'] = new
                _recovery.mark_dirty(session, rec['id'])
            return _rewritten(session, [t[0] for t in todo])

    # ── Flatten ──────────────────────────────────────────────────────────────
    @app.route('/api/viewer/flatten', methods=['POST'])
    @_serialised_on_session
    def flatten():
        """Draw comments, signatures and field values into the pages.  One undo step."""
        session = _session()
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pid = request.json.get('progress_id', '')
        try:
            recs = [p for p in session['pages'] if _flatten.has_work(p)]
            new = []
            for n, rec in enumerate(recs, 1):     # all of them before changing any
                set_progress(pid, n, len(recs), 'progress.n_of')
                new.append(_flatten.flatten_page(session, rec))
            _annot_push_undo_group(session, recs)
            for rec, data in zip(recs, new):
                rec['form_fields'] = []
                _put(session, rec, data)
        except Exception as exc:
            logger.exception('[flatten] failed')
            return jsonify(_error_text.describe(exc)), 500
        finally:
            clear_progress(pid)
        return _rewritten(session, recs)

    # ── Links ────────────────────────────────────────────────────────────────
    @app.route('/api/viewer/set_link', methods=['POST'])
    @_serialised_on_session
    def set_link():
        """Add ({rect}), change ({annot_idx}) or remove ({annot_idx, remove}) a link.

        With annot_idx, `expect` is what the caller thinks it points at."""
        session = _session()
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        data = request.json
        pdf_bytes, rec = _pdf_bytes_from_session(session, data.get('page_id', ''))
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        idx = data.get('annot_idx')
        if idx is not None:
            old = next((k for k in _page_links.list_links(pdf_bytes)
                        if k['annot_idx'] == idx), None)
            if old is None or (old.get('url') or old.get('dest')) != data.get('expect'):
                return jsonify({'error': 'Link not found', 'error_key': 'err.link_not_found'}), 409
        if data.get('remove') and idx is not None:
            target = None
        elif data.get('dest'):
            if not any(p['id'] == data['dest'] for p in session['pages']):
                return jsonify({'error': 'Page not found'}), 404
            target = {'dest': data['dest']}
        else:
            url = _page_links.clean_url(data.get('url'))
            if not url:
                return jsonify({'error': 'Not a web address',
                                'error_key': 'err.link_address'}), 400
            target = {'url': url}
        try:
            rect = raw_rect(_page_display_frame(pdf_bytes), data['rect']) if idx is None else None
        except (KeyError, TypeError, ValueError):
            return jsonify({'error': 'Bad rect'}), 400
        new = _page_links.write_link(pdf_bytes, target, rect, idx)
        _annot_push_undo(session, rec['id'])
        _put(session, rec, new)
        u, r = _annot_counts(session)
        return jsonify({'success': True, 'links': _page_links.list_links(new),
                        'undo_count': u, 'redo_count': r})

    # ── Signatures kept for next time ────────────────────────────────────────
    @app.route('/api/signatures', methods=['GET', 'POST'])
    def signatures():
        """GET the list; POST {image} keeps one, {forget: id} drops one."""
        if request.method == 'GET':
            return jsonify({'signatures': _signatures.kept()})
        data = request.get_json(silent=True) or {}
        rows = _signatures.forget(data['forget']) if data.get('forget') \
            else _signatures.keep(data.get('image'))
        if rows is None:
            return jsonify({'error': 'No image data', 'error_key': 'err.no_image_data'}), 400
        return jsonify({'signatures': rows})
