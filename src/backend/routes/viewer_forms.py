"""Viewer routes for form fields: list, place, change, delete, fill in."""
from flask import jsonify, request
from pdf import form_utils as _form_utils
from bootstrap import recovery as _recovery
from pdf.page_geometry import _field_rect_to_display, _field_rect_to_raw, _page_display_frame
from pdf.undo_history import _annot_counts, _annot_push_undo, _pdf_bytes_from_session
from routes.session_guard import serialised_on_session


def register_viewer_forms_routes(app, sessions):
    """Called from register_viewer_routes."""
    _serialised_on_session = serialised_on_session(sessions)

    @app.route('/api/viewer/form_fields', methods=['POST'])
    def viewer_form_fields():
        """Return all AcroForm widget field data for every page, keyed by page_id."""
        data       = request.json
        session_id = data.get('session_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        fields_by_page = {}
        for page_rec in session['pages']:
            fields = page_rec.get('form_fields', [])
            if not fields:
                continue
            # Stored geometry is absolute user space with a MediaBox page_h;
            # the viewer draws in the display frame.  Translate per page — and
            # only for pages that actually have fields, so the pdfium open this
            # costs is not paid by every page of the document.
            pdf_bytes = page_rec.get('pdf_bytes', b'')
            if pdf_bytes:
                rot, rW, rH, ox, oy = _page_display_frame(pdf_bytes)
                fields = [_field_rect_to_display(f, rot, rW, rH, ox, oy)
                          for f in fields]
            fields_by_page[page_rec['id']] = fields

        return jsonify({'fields_by_page': fields_by_page})

    def _page_and_frame(session, page_id):
        """(page_rec, frame) for a page, or (None, None)."""
        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return None, None
        return page_rec, _page_display_frame(pdf_bytes)

    def _counts(session):
        u, r = _annot_counts(session)
        return {'undo_count': u, 'redo_count': r}

    def _settle(session, field, skip_id):
        """Clean what the panel sent, and keep names apart.  Only radio buttons may
        share a name (that is their group), and then each has its own choice."""
        others = [f for p in session['pages'] for f in p.get('form_fields') or []
                  if f['id'] != skip_id]
        field['name'] = str(field.get('name') or '').strip().replace('.', '_')[:100] or field['type']
        field['label'] = str(field.get('label') or '')[:200]
        field['required'] = bool(field.get('required'))
        field['options'] = [str(o).strip()[:200] for o in field.get('options') or []
                            if str(o).strip()][:500]
        if field['type'] == 'radio':
            taken = {f.get('choice') for f in others
                     if f['type'] == 'radio' and f['name'] == field['name']}
            first = _form_utils._sanitize_state_name(field.get('choice')) if field.get('choice') else 'Choice1'
            field['choice'] = next(c for c in _numbered(first) if c not in taken)
            clash = {f['name'] for f in others if f['type'] != 'radio'}
        else:
            field.pop('choice', None)
            clash = {f['name'] for f in others}
        field['name'] = next(n for n in _numbered(field['name']) if n not in clash)

    def _numbered(name):
        yield name
        stem = name.rstrip('0123456789')
        n = int(name[len(stem):] or 1)
        while True:
            n += 1
            yield f'{stem}{n}'

    @app.route('/api/viewer/add_form_field', methods=['POST'])
    @_serialised_on_session
    def viewer_add_form_field():
        """Place a new form-field widget from the viewer's Field tool.

        Body: {session_id, page_id, field: {type, x1, y1, x2, y2, …}} with the
        rect in DISPLAY-frame coordinates.  Echoes the stored field back in the
        same frame so the caller can draw it without a reload.
        """
        import uuid as _uuid
        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        field      = dict(data.get('field') or {})
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        if not field.get('type'):
            return jsonify({'error': 'No field type supplied'}), 400

        page_rec, frame = _page_and_frame(session, page_id)
        if page_rec is None:
            return jsonify({'error': 'Page not found'}), 404
        rot, rW, rH, ox, oy = frame

        stored = _field_rect_to_raw(field, rot, rW, rH, ox, oy)
        stored['id']     = str(_uuid.uuid4())
        stored['source'] = 'new'

        _settle(session, stored, None)
        _annot_push_undo(session, page_id)
        page_rec['form_fields'] = page_rec.get('form_fields', []) + [stored]
        page_rec['pdf_bytes'] = _form_utils.add_field_to_page_pdf(
            page_rec['pdf_bytes'], stored)
        _recovery.mark_dirty(session, page_id)
        return jsonify({'success': True, **_counts(session),
                        'field': _field_rect_to_display(stored, rot, rW, rH, ox, oy)})

    @app.route('/api/viewer/update_form_field', methods=['POST'])
    @_serialised_on_session
    def viewer_update_form_field():
        """Move / resize / rename a field.  Geometry in `updates` is display-frame."""
        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        field_id   = data.get('field_id', '')
        updates    = dict(data.get('updates') or {})
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        page_rec, frame = _page_and_frame(session, page_id)
        if page_rec is None:
            return jsonify({'error': 'Page not found'}), 404
        rot, rW, rH, ox, oy = frame

        target = next((f for f in page_rec.get('form_fields', [])
                       if f['id'] == field_id), None)
        if target is None:
            return jsonify({'error': 'Field not found',
                            'error_key': 'err.field_not_found'}), 404

        moved = bool({'x1', 'y1', 'x2', 'y2'} & set(updates))
        if moved:
            # Convert only the geometry, and only when all four corners are
            # present — a partial rect cannot be transformed meaningfully.
            merged = {k: updates.get(k, target.get(k)) for k in
                      ('x1', 'y1', 'x2', 'y2')}
            raw = _field_rect_to_raw(merged, rot, rW, rH, ox, oy)
            updates.update({k: raw[k] for k in ('x1', 'y1', 'x2', 'y2')})
        updates.pop('page_h', None)

        changed = {**target, **updates, 'id': target['id']}
        if moved or ({'name', 'type', 'options', 'font_size', 'label', 'required',
                      'choice'} & set(updates)):
            _settle(session, changed, target['id'])
            _annot_push_undo(session, page_id)
            page_rec['pdf_bytes'] = _form_utils.delete_field_from_page_pdf(
                page_rec['pdf_bytes'], target)
            page_rec['pdf_bytes'] = _form_utils.add_field_to_page_pdf(
                page_rec['pdf_bytes'], changed)
            _recovery.mark_dirty(session, page_id)
        page_rec['form_fields'] = [changed if f is target else f
                                   for f in page_rec['form_fields']]
        return jsonify({'success': True, **_counts(session),
                        'field': _field_rect_to_display(changed, rot, rW, rH, ox, oy)})

    @app.route('/api/viewer/delete_form_field', methods=['POST'])
    @_serialised_on_session
    def viewer_delete_form_field():
        """Remove a field.  No geometry, so no frame conversion."""
        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        field_id   = data.get('field_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404

        fields = page_rec.get('form_fields', [])
        target = next((f for f in fields if f['id'] == field_id), None)
        if target is None:
            return jsonify({'error': 'Field not found',
                            'error_key': 'err.field_not_found'}), 404
        _annot_push_undo(session, page_id)
        page_rec['pdf_bytes'] = _form_utils.delete_field_from_page_pdf(
            page_rec['pdf_bytes'], target)
        page_rec['form_fields'] = [f for f in fields if f['id'] != field_id]
        _recovery.mark_dirty(session, page_id)
        return jsonify({'success': True, **_counts(session)})

    @app.route('/api/viewer/fill_form', methods=['POST'])
    def viewer_fill_form():
        """Update form field values in the session.
        Body: {session_id, values: {field_id: value_string}}
        """
        data       = request.json
        session_id = data.get('session_id', '')
        values     = data.get('values', {})
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        updated, chosen = 0, []
        for page_rec in session['pages']:
            for field in page_rec.get('form_fields', []):
                if field['id'] in values:
                    field['value'] = values[field['id']]
                    updated += 1
                    if field['type'] == 'radio' and field['value'] == 'on':
                        chosen.append(field)

        for on in chosen:                       # one button per group
            for page_rec in session['pages']:
                for field in page_rec.get('form_fields', []):
                    if (field['type'] == 'radio' and field['name'] == on['name']
                            and field is not on):
                        field['value'] = 'off'
        if updated:
            # Filled values are session state written into the PDF only at save
            # time — snapshot them so a crash does not lose the filled form.
            _recovery.mark_meta_dirty(session)
        return jsonify({'success': True, 'updated': updated})
