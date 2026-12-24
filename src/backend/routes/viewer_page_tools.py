"""Viewer routes that rewrite the page itself: redact, watermark, edit text,
add text, crop."""
import logging
import io
import re as _re
import uuid
import time
import pypdf as _pypdf
from flask import jsonify, request
from pdf.pdf_core import clear_progress, set_progress
from bootstrap import recovery as _recovery
from pdf.page_geometry import _display_page_size, _page_dims, _page_display_frame
from pdf.page_render import _render_thumb_b64
from pdf.page_text import _block_alignment, _block_row_pitch, _block_rows, _is_mixed_scan
from pdf import searchable as _searchable
from pdf import page_rewrite as _rewrite
from pdf.undo_history import (_annot_counts, _annot_push_undo, _annot_push_undo_group,
                              _pdf_bytes_from_session,
                              _refresh_page_size)
from routes.session_guard import serialised_on_session

logger = logging.getLogger(__name__)


def register_viewer_page_tools_routes(app, sessions):
    """Called from register_viewer_routes."""
    _serialised_on_session = serialised_on_session(sessions)

    def _page_tool_offset(rotate, off_x, off_y):
        """(dx, dy) to add to display-frame coords to get what apply_edits wants.

        Mirrors editor_open's page_left/page_top: the CropBox origin on an
        unrotated page, and nothing on a rotated one (where the editor moves its
        own origin to the display frame).  Only valid when the geometry is
        supported at all — see _page_tool_refusal.
        """
        if rotate:
            return 0.0, 0.0
        return off_x, off_y

    def _page_tool_refusal(pdf_bytes):
        """An error response when a page is geometry the edit pipeline cannot
        place content on, else None.

        A page that is cropped AND rotated is explicitly unsupported by
        apply_edits (routes/editor.py logs 'cropped+rotated page; leaving coords
        in raw space') and measurement puts content up to 100px out.  Redact
        does not go through apply_edits and works on such a page.

        So refuse.  The viewer's own annotation path handles this combination
        correctly (tests/test_crop_coords.py), so this is specifically about
        what apply_edits can be trusted with.
        """
        rot, _rW, _rH, ox, oy = _page_display_frame(pdf_bytes)
        if rot and (ox or oy):
            return jsonify({
                'error': 'This page is both cropped and rotated, which this tool '
                         'cannot place accurately. Reset the rotation or the crop '
                         'and try again.',
                'error_key': 'err.cropped_and_rotated',
            }), 400
        return None

    @app.route('/api/viewer/redact', methods=['POST'])
    @_serialised_on_session
    def viewer_redact():
        """Remove everything under a box and paint it black.

        Body: {session_id, page_id, rect: {x, y, x2, y2}} in DISPLAY-frame
        points (y-up), i.e. exactly what the viewer drew.

        pdf/erase.py takes out letters, picture pixels, shapes, comments, links
        and form fields, then checks that nothing readable is left.  Undo
        restores the snapshot pushed here, for as long as the document is open.
        """
        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        rect       = data.get('rect') or {}
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        try:
            rect = {k: float(rect.get(k, 0)) for k in ('x', 'y', 'x2', 'y2')}
        except (TypeError, ValueError):
            return jsonify({'error': 'Bad rect'}), 400
        if abs(rect['x2'] - rect['x']) < 1 or abs(rect['y2'] - rect['y']) < 1:
            return jsonify({'error': 'Redaction area too small'}), 400

        box = _rewrite.raw_rect(_page_display_frame(pdf_bytes), rect)
        return _redact_and_reply(session, [(page_rec, [box])])

    def _redact_and_reply(session, todo):
        before = [(rec, dict(rec)) for rec in session['pages']]
        for rec, _boxes in todo:
            _preserve_ocr_source(rec)
        if len(todo) == 1:
            _annot_push_undo(session, todo[0][0]['id'])
        else:
            _annot_push_undo_group(session, [rec for rec, _boxes in todo])
        try:
            done = _rewrite.redact_pages(session, todo)
        except Exception as exc:
            # All of it or none: half a redaction would look finished.
            logger.exception('[viewer_redact] failed')
            for rec, old in before:
                rec.clear()
                rec.update(old)
            session['annot_undo'].pop()
            return jsonify({'error': str(exc)}), 500
        u, r = _annot_counts(session)
        return jsonify({'success': True, 'thumbnail': todo[0][0].get('thumbnail'),
                        'pages': [{'id': rec['id'], 'thumbnail': rec.get('thumbnail'),
                                   'count': len(boxes)} for rec, boxes in todo],
                        'notes': done['notes'], 'flattened': done['flattened'],
                        'undo_count': u, 'redo_count': r})

    @app.route('/api/viewer/redact_matches', methods=['POST'])
    @_serialised_on_session
    def viewer_redact_matches():
        """Redact every place *query* occurs, or only count them (`count_only`).

        Searches the way the search box does, scans and comments included, so
        what is counted is what the user can see marked.  One undo step."""
        from pdf.page_search import search_document
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        query   = (data.get('query') or '').strip()
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        if len(query) < 2:
            return jsonify({'error': 'Type at least two letters',
                            'error_key': 'err.redact_query_short'}), 400
        found = search_document(session, query) or []
        count = sum(len(m['rects']) for m in found)
        if data.get('count_only') or not count:
            return jsonify({'success': True, 'count': count, 'page_count': len(found)})
        todo = []
        for m in found:
            page_rec = session['pages'][m['page_idx']]
            frame = _page_display_frame(page_rec['pdf_bytes'])
            boxes = [_rewrite.raw_rect(frame, {
                'x': r['x'] - .5, 'y': r['y'] - .5,
                'x2': r['x'] + r['w'] + .5, 'y2': r['y'] + r['h'] + .5}) for r in m['rects']]
            todo.append((page_rec, boxes))
        return _redact_and_reply(session, todo)

    _WM_LAYOUTS = ('center', 'tiled')

    def _clean_watermark(cfg):
        """Validate and clamp a watermark config, or return (None, message).

        The values reach a content stream, so every one is bounded here rather
        than trusted: an absurd size or step count is a way to make the server
        emit an enormous stream.
        """
        if not isinstance(cfg, dict):
            return None, 'No watermark supplied'
        text = str(cfg.get('text', '') or '').strip()
        if not text:
            return None, 'Enter some watermark text first'
        if len(text) > 120:
            text = text[:120]
        try:
            size = float(cfg.get('size', 60))
            opacity = float(cfg.get('opacity', 0.25))
            angle = float(cfg.get('angleDeg', 45))
        except (TypeError, ValueError):
            return None, 'Bad watermark settings'
        layout = str(cfg.get('layout', 'center'))
        if layout not in _WM_LAYOUTS:
            layout = 'center'
        colour = str(cfg.get('color', '#808080'))
        if not _re.fullmatch(r'#[0-9a-fA-F]{6}', colour):
            colour = '#808080'
        return {
            'text':     text,
            'color':    colour,
            'opacity':  max(0.05, min(0.95, opacity)),
            'size':     max(6.0, min(400.0, size)),
            'angleDeg': max(-360.0, min(360.0, angle)),
            'layout':   layout,
        }, None

    @app.route('/api/viewer/watermark', methods=['POST'])
    @_serialised_on_session
    def viewer_watermark():
        """Stamp a watermark across ONE page.

        Body: {session_id, page_id, watermark: {text, color, opacity, size,
        angleDeg, layout}}.

        Unlike the other page tools this takes NO geometry: apply_edits derives
        the page centre from the CropBox itself, which is why a watermark lands
        correctly on all eight {plain,cropped}x{0,90,180,270} combinations and
        needs neither _page_tool_offset nor _page_tool_refusal.  Measured, not
        assumed — see tests/test_viewer_watermark.py.

        All-pages watermarking is deliberately NOT here: N pages would push N
        byte snapshots against a 30-entry / 64 MB history and "undo" would
        half-revert the document.  It stays a document-level command, outside
        the undo stack and behind a confirmation (see the plan, §3.5).
        """
        from routes.editor import apply_edits

        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404

        cfg, err = _clean_watermark(data.get('watermark'))
        if err:
            return jsonify({'error': err, 'error_key': 'err.watermark_settings'}), 400

        rot, rW, rH, _ox, _oy = _page_display_frame(pdf_bytes)
        disp_w, disp_h = _display_page_size(rot, rW, rH)

        _preserve_ocr_source(page_rec)
        _annot_push_undo(session, page_id)
        try:
            minimal_edits = {
                'deleted_ids': [], 'moved': [], 'text_changed': [],
                'markup': [], 'redacts': [],
                'pdf_image_edits': [], 'original_elements': [],
                'watermark': cfg,
            }
            new_pdf, _ = apply_edits(pdf_bytes, minimal_edits, disp_w, disp_h)
            page_rec['pdf_bytes'] = new_pdf
            thumb = _render_thumb_b64(new_pdf)
            if thumb:
                page_rec['thumbnail'] = thumb
            _recovery.mark_dirty(session, page_id)
            u, r = _annot_counts(session)
            return jsonify({'success': True, 'thumbnail': thumb,
                            'undo_count': u, 'redo_count': r})
        except Exception as exc:
            logger.exception('[viewer_watermark] failed')
            return jsonify({'error': str(exc)}), 500

    _TEXT_MAX_CHARS = 4000

    def _page_elements(pdf_bytes, page_rec=None, progress_cb=None):
        """(text_items, page_top, page_left) for a page, using the editor's own
        extraction and origin rules so both panels agree on what a run is.

        **Edited text leaves a ghost.** apply_edits COVERS the original glyphs
        with a background-coloured rectangle rather than deleting them, so the
        old words are still in the content stream and extraction finds them
        again.  The editor deals with that by recording each covered bbox on the
        page record and filtering them out on re-open; this must do the same, or
        a second load offers the user the text they just replaced, sitting
        invisibly underneath its replacement.
        """
        from routes.editor import _extract_text_and_graphics
        from pdf.edit_items import _editor_display_orientation, _filter_covered_text_items
        # A scan we made searchable is edited as the scan it is.
        pdf_bytes = _searchable.without_layer(pdf_bytes)
        # On an edited scan, OCR the PRISTINE bytes and take native runs from
        # the current ones — otherwise the first edit hides the rest of the
        # page from the Pointer.  See _preserve_ocr_source.
        _w, page_h, _pt, _pb, text_items, _gi = _extract_text_and_graphics(
            pdf_bytes, _ocr_source_for(pdf_bytes, page_rec),
            progress_cb=progress_cb)
        if page_rec is not None:
            text_items = _filter_covered_text_items(
                text_items,
                page_rec.get('covered_text_bboxes', []),
                page_rec.get('merge_regions', []))
        cb = _pypdf.PdfReader(io.BytesIO(pdf_bytes)).pages[0].cropbox
        page_top, page_left = float(cb.top), float(cb.left)
        text_items, page_top, page_left = _editor_display_orientation(
            pdf_bytes, page_h, text_items, page_top, page_left)
        return text_items, page_top, page_left

    def _preserve_ocr_source(page_rec):
        """Stash a SCANNED page's pristine bytes before we inject native text.

        `_extract_text_and_graphics` decides whether to OCR from a char count,
        so the moment `apply_edits` writes one real Tj into a scan the page
        stops looking scanned: the next extraction takes the native path, finds
        only the run we just injected, and every OTHER word on the page becomes
        uneditable.  One edit and the Pointer goes dead for the rest of the
        page — measured on a 178-word invoice, where the second load returned 1
        item.  The editor already solved this by keeping the original and OCRing
        THAT (`ocr_source_bytes`, set in editor_apply); the viewer has to do the
        same, and at the same moment — before the first rewrite, while the bytes
        are still the scan.

        Storing None for a native page is deliberate: it is the "already
        checked" marker, so this costs one pdfium open per page, not one per
        mutation.
        """
        if 'ocr_source_bytes' in page_rec:
            return
        try:
            from routes.editor import is_image_only_page
            cur = _searchable.without_layer(page_rec.get('pdf_bytes', b''))
            # A MIXED page (a scan reopened with earlier edits in it) is kept
            # too: its pixels are the best record of the scan we will ever get,
            # and stashing them means its OCR is cached across this session's
            # edits instead of redone on every rewrite.
            page_rec['ocr_source_bytes'] = cur if (
                cur and (is_image_only_page(cur) or _is_mixed_scan(cur))) else None
        except Exception:
            logger.exception('[preserve_ocr_source] scanned-page check failed')
            page_rec['ocr_source_bytes'] = None

    def _ocr_source_for(pdf_bytes, page_rec):
        """The bytes `_extract_text_and_graphics` should OCR for this page, or
        None for a native page.

        The stash when there is one — unless the page has changed SIZE since
        (a crop), because OCR boxes from before it would land in the wrong
        place; text selection already refuses that case for the same reason.
        Otherwise the current bytes when the page is a mixed scan that simply
        was not stashed in this session: the reopen-after-save case.
        """
        src = (page_rec or {}).get('ocr_source_bytes')
        if src and src != pdf_bytes and _page_dims(src) != _page_dims(pdf_bytes):
            logger.info('[OCR_MIX] ignoring pre-crop OCR source for %s',
                        (page_rec or {}).get('id'))
            src = None
        if src is None and _is_mixed_scan(pdf_bytes):
            src = pdf_bytes
        return src

    def _all_erased(page_rec, items):
        """Whether every run is really out of the page, and there is no scan to
        read it from again."""
        return (not page_rec.get('ocr_source_bytes')
                and all(t.get('_erased') for t in items))

    def _only_covered(items):
        """Some of the document's own letters could not be taken out: say so."""
        return any(not t.get('ocr') and not t.get('_erased') for t in items)

    def _record_covered(page_rec, orig, new_text=None):
        """Remember that `orig`'s glyphs are now hidden under a cover rect.

        Mirrors what editor_apply stores, including superseding an earlier entry
        for the same spot so a run edited twice does not accumulate stale
        new_text values.
        """
        from pdf.edit_items import GHOST_OVERLAP_THRESH

        def _overlap_frac(a, b):
            # Same measure editor_apply uses: the fraction of A covered by B.
            # (Its own copy is nested inside that handler, so not importable.)
            ax1, ay1 = float(a.get('x', 0)), float(a.get('y', 0))
            ax2, ay2 = float(a.get('x2', ax1)), float(a.get('y2', ay1))
            bx1, by1 = float(b.get('x', 0)), float(b.get('y', 0))
            bx2, by2 = float(b.get('x2', bx1)), float(b.get('y2', by1))
            aw, ah = max(ax2 - ax1, 1.0), max(ay2 - ay1, 1.0)
            ox = max(0.0, min(bx2, ax2) - max(bx1, ax1))
            oy = max(0.0, min(by2, ay2) - max(by1, ay1))
            return (ox * oy) / (aw * ah)

        entry_ = {'x': float(orig.get('x', 0)), 'y': float(orig.get('y', 0)),
                  'x2': float(orig.get('x2', orig.get('x', 0))),
                  'y2': float(orig.get('y2', orig.get('y', 0)))}
        if new_text is not None:
            entry_['new_text'] = new_text
        prev = [b for b in page_rec.get('covered_text_bboxes', [])
                if _overlap_frac(b, entry_) < GHOST_OVERLAP_THRESH]
        page_rec['covered_text_bboxes'] = prev + [entry_]

    @app.route('/api/viewer/page_elements', methods=['POST'])
    def viewer_page_elements():
        """The page's editable text runs, for the Pointer's hit-areas.

        Read-only, so it is deliberately NOT serialised — it takes no lock and
        blocks nothing.  On a scanned page the underlying extraction runs OCR,
        which is why the client loads this for one page on demand rather than
        for everything on screen.
        """
        data       = request.json or {}
        session    = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, rec = _pdf_bytes_from_session(session, data.get('page_id', ''))
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        # "Read text in images" (v3.4): OCR a NATIVE page too, for text that
        # only exists as pixels — a screenshot or a scanned logo on an
        # otherwise native page.  The old Editor's Force OCR replaced the
        # page's real text with OCR words; this keeps every native run and
        # only ADDS the OCR words that are not under one.  It works by giving
        # the page an OCR source (its current bytes), which is exactly how an
        # edited scan is handled: _ocr_source_for → _extract_text_and_graphics'
        # mixed branch → _drop_ocr_under_native.  Session-only, like the scan
        # stash; a crop retires it (_ocr_source_for's size check).
        if data.get('read_images'):
            from routes import editor as _ed
            if not _ed._OCR_AVAILABLE:
                return jsonify({'error': 'OCR is not available',
                                'error_key': 'err.ocr_unavailable'}), 400
            if rec is not None and not rec.get('ocr_source_bytes'):
                rec['ocr_source_bytes'] = pdf_bytes
                logger.info('[READ_IMAGES] page %s: OCR source set', data.get('page_id', ''))
        # A scanned page is OCR'd here, which is seconds on a slow machine:
        # report the stages under progress_id so the client's loading overlay
        # shows them instead of the app looking frozen.  A native page (or a
        # cached OCR) reports nothing, so the overlay never flashes.
        progress_id = data.get('progress_id', '')

        def _pcb(cur, total, label):
            set_progress(progress_id, cur, total, label)

        _t = time.perf_counter()
        try:
            items, page_top, page_left = _page_elements(pdf_bytes, rec,
                                                        progress_cb=_pcb)
        except Exception as exc:
            logger.exception('[viewer_page_elements] extraction failed')
            return jsonify({'error': str(exc)}), 500
        finally:
            clear_progress(progress_id)
        # One line per Pointer load, so a "the first click takes ages" report
        # can be read straight off the log: a slow line with an [OCR_TIMING]
        # just above it is OCR; a slow line without one is not.
        logger.info('[ET_LOAD] page=%s items=%d ocr=%s took=%.2fs',
                    data.get('page_id', ''), len(items),
                    any(t.get('ocr') for t in items),
                    time.perf_counter() - _t)
        # Only what the overlay needs: geometry, the words, and the style the
        # panel shows when a run is selected.
        slim = [{'id': t.get('id'), 'text': t.get('text', ''),
                 'x': t.get('x'), 'y': t.get('y'),
                 'x2': t.get('x2'), 'y2': t.get('y2'),
                 'size': t.get('size'), 'font_size': t.get('font_size'),
                 'color': t.get('color', '#000000'),
                 'rl_font': t.get('rl_font', 'Helvetica'),
                 # The document's own font name (pdfium's), so the panel can
                 # say what the words are actually set in.
                 'font': (t.get('font') if t.get('font') not in (None, 'unknown')
                          else None)}
                for t in items
                if t.get('type') == 'text' and not t.get('deleted')
                and t.get('x') is not None]
        # Whether the panel should offer "Read text in images": OCR exists,
        # and nothing on this page is OCR'd yet (a scan, or already read).
        from routes import editor as _ed
        ocr_words = sum(1 for t in items if t.get('ocr'))
        return jsonify({'items': slim, 'page_top': page_top,
                        'page_left': page_left, 'ocr_words': ocr_words,
                        'can_read_images': bool(_ed._OCR_AVAILABLE) and ocr_words == 0})

    @app.route('/api/viewer/edit_text', methods=['POST'])
    @_serialised_on_session
    def viewer_edit_text():
        """Change, move, restyle or delete one of the page's own text runs.

        Body: {session_id, page_id, id, op, ...} where op is
          'text'   — {text}            replace the words
          'style'  — {size?, color?, rl_font?}
          'move'   — {x, y}            new bottom-left, DISPLAY frame
          'delete' —                   remove it

        One operation, one byte snapshot, one Ctrl+Z — the same contract as
        every other page tool, rather than the editor's stage-then-Apply model.
        """
        from routes.editor import apply_edits

        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        el_id      = data.get('id', '')
        op         = data.get('op', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404

        refusal = _page_tool_refusal(pdf_bytes)
        if refusal:
            return refusal

        try:
            items, _pt, _pl = _page_elements(pdf_bytes, page_rec)
        except Exception as exc:
            logger.exception('[viewer_edit_text] extraction failed')
            return jsonify({'error': str(exc)}), 500

        target = next((t for t in items if t.get('id') == el_id), None)
        if target is None:
            return jsonify({'error': 'That text is no longer on the page',
                            'error_key': 'err.text_run_gone'}), 404
        # Ids are positional, so after anything rewrites the page (an undo, a
        # rotate) a stale id can name a DIFFERENT run.  The client says what it
        # thinks it is editing; refuse rather than rewrite the wrong words.
        if 'expect' in data and str(data.get('expect')) != str(target.get('text', '')):
            return jsonify({'error': 'That text is no longer on the page',
                            'error_key': 'err.text_run_gone'}), 409

        rot, rW, rH, ox, oy = _page_display_frame(pdf_bytes)
        disp_w, disp_h = _display_page_size(rot, rW, rH)
        dx, dy = _page_tool_offset(rot, ox, oy)

        edits = {'deleted_ids': [], 'moved': [], 'text_changed': [],
                 'markup': [], 'redacts': [], 'pdf_image_edits': [],
                 'original_elements': items, 'watermark': None}

        if op == 'delete':
            edits['deleted_ids'] = [el_id]
        elif op == 'move':
            try:
                edits['moved'] = [{'id': el_id,
                                   'x': float(data['x']) + dx,
                                   'y': float(data['y']) + dy,
                                   # moving re-sets the words: keep them in
                                   # the document's own font when it can.
                                   '_keep_native': True}]
            except (KeyError, TypeError, ValueError):
                return jsonify({'error': 'Bad move'}), 400
        elif op in ('text', 'style'):
            ch = {'id': el_id,
                  'text': str(data.get('text', target.get('text', '')))[:_TEXT_MAX_CHARS],
                  'color': target.get('color') or '#000000',
                  'rl_font': target.get('rl_font') or 'Helvetica'}
            if op == 'text' and not ch['text'].strip():
                # Emptying a run is a delete; doing it as a text change would
                # leave a covered blank where the words were.
                edits['deleted_ids'] = [el_id]
            else:
                if data.get('color') and _re.fullmatch(r'#[0-9a-fA-F]{6}',
                                                       str(data['color'])):
                    ch['color'] = data['color']
                # No font asked for → set the new words in the DOCUMENT'S own
                # font where it has the glyphs (apply_edits' _NativeFont); the
                # mapped bundled face is only the fallback.  Choosing a font
                # or weight in the panel sends rl_font and opts out.
                if data.get('rl_font'):
                    ch['rl_font'] = str(data['rl_font'])
                else:
                    ch['_keep_native'] = True
                if data.get('size'):
                    try:
                        ch['size'] = max(4.0, min(400.0, float(data['size'])))
                    except (TypeError, ValueError):
                        pass
                edits['text_changed'] = [ch]
        else:
            return jsonify({'error': 'Unknown operation'}), 400

        _preserve_ocr_source(page_rec)
        _annot_push_undo(session, page_id)
        try:
            new_pdf, _inject = apply_edits(
                pdf_bytes, edits, disp_w, disp_h,
                covered_text_bboxes=page_rec.get('covered_text_bboxes'))
            page_rec['pdf_bytes'] = new_pdf
            # Words taken out of the page are gone.  Those still in its scan (or
            # that could only be covered) must not be offered again.
            still_there = not _all_erased(page_rec, [target])
            if not still_there:
                pass
            elif edits['text_changed']:
                _record_covered(page_rec, target, edits['text_changed'][0]['text'])
            else:
                _record_covered(page_rec, target)
            thumb = _render_thumb_b64(new_pdf)
            if thumb:
                page_rec['thumbnail'] = thumb
            _recovery.mark_dirty(session, page_id)
            u, r = _annot_counts(session)
            # apply_edits condenses a replacement that would not fit the space
            # its original occupied.  Report a SHRUNK one so the user is not
            # left wondering why the words came out smaller; mild condensing is
            # not visible and does not need saying.
            fitted = (edits['text_changed'][0].get('_fitted')
                      if edits['text_changed'] else None)
            body = {'success': True, 'thumbnail': thumb,
                    'undo_count': u, 'redo_count': r,
                    'only_covered': _only_covered([target])}
            if fitted and fitted.get('overflows'):
                body['too_long_for_space'] = fitted
            elif fitted and fitted['size'] < fitted['orig_size'] - 0.05:
                body['shrunk_to_fit'] = fitted
            return jsonify(body)
        except Exception as exc:
            logger.exception('[viewer_edit_text] failed')
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/edit_block', methods=['POST'])
    @_serialised_on_session
    def viewer_edit_block():
        """Replace several of the page's own text runs — a row, or an area
        spanning rows — with ONE wrapped block of text.  v2.24's editor called
        this "Merge row"; the merge into the viewer dropped it.

        Body: {session_id, page_id, ids: [...], text, lines: [...],
               box: {x1, y1, x2, y2}}
          ids    the runs the user's box captured (from page_elements)
          lines  `text` already wrapped by the client, which is the only side
                 that can measure the font it previews with (same contract as
                 the Text Box tool)
          box    the user's box, in the SAME frame as the page_elements items
                 (PDF y-up).  That is the frame apply_edits takes original
                 elements in, so nothing here is offset — the reverse of the
                 single-run move, whose client coordinates are the display
                 frame.

        Style is taken from the runs, not the client: median em size, the most
        common font and the most common colour, so a white header stays white.
        One byte snapshot, so one Ctrl+Z restores every word.
        """
        from routes.editor import apply_edits

        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        refusal = _page_tool_refusal(pdf_bytes)
        if refusal:
            return refusal

        ids = data.get('ids')
        if not isinstance(ids, list) or not ids or len(ids) > 2000:
            return jsonify({'error': 'Nothing selected',
                            'error_key': 'err.text_run_gone'}), 400
        ids = [str(i) for i in dict.fromkeys(ids)]
        try:
            items, _pt, _pl = _page_elements(pdf_bytes, page_rec)
        except Exception as exc:
            logger.exception('[viewer_edit_block] extraction failed')
            return jsonify({'error': str(exc)}), 500
        by_id = {t.get('id'): t for t in items if t.get('type') == 'text'}
        picked = [by_id[i] for i in ids if i in by_id]
        if len(picked) != len(ids):
            return jsonify({'error': 'That text is no longer on the page',
                            'error_key': 'err.text_run_gone'}), 404
        # Positional ids again (see viewer_edit_text): check they still name
        # the words the user boxed.
        expect = data.get('expect')
        if isinstance(expect, list) and (
                len(expect) != len(picked) or
                any(str(e) != str(t.get('text', '')) for e, t in zip(expect, picked))):
            return jsonify({'error': 'That text is no longer on the page',
                            'error_key': 'err.text_run_gone'}), 409

        text = str(data.get('text', '') or '')[:_TEXT_MAX_CHARS]
        edits = {'deleted_ids': list(ids), 'moved': [], 'text_changed': [],
                 'markup': [], 'redacts': [], 'pdf_image_edits': [],
                 'original_elements': items, 'watermark': None}

        # Footprint of the captured words — what gets covered, whatever the
        # user's (padded, adjustable) box looks like.
        fx1 = min(float(t['x']) for t in picked)
        fy1 = min(float(t['y']) for t in picked)
        fx2 = max(float(t['x2']) for t in picked)
        fy2 = max(float(t['y2']) for t in picked)
        cover = {'x1': fx1 - 1.5, 'y1': fy1 - 1.5, 'x2': fx2 + 1.5, 'y2': fy2 + 1.5}

        if text.strip():
            try:
                box = data.get('box') or {}
                bx1, by1 = float(box.get('x1', fx1)), float(box.get('y1', fy1))
                bx2, by2 = float(box.get('x2', fx2)), float(box.get('y2', fy2))
            except (TypeError, ValueError):
                return jsonify({'error': 'Bad box'}), 400
            bx1, bx2 = min(bx1, bx2), max(bx1, bx2)
            by1, by2 = min(by1, by2), max(by1, by2)

            sizes = sorted(float(t.get('font_size') or float(t.get('size') or 8) * 1.35)
                           for t in picked)
            size = max(4.0, min(400.0, round(sizes[len(sizes) // 2], 2)))

            def _mode(key, default):
                counts = {}
                for t in picked:
                    v = t.get(key) or default
                    counts[v] = counts.get(v, 0) + 1
                return max(counts, key=counts.get)

            rl_font = _mode('rl_font', 'Helvetica')
            color = _mode('color', '#000000')
            if not _re.fullmatch(r'#[0-9a-fA-F]{6}', str(color)):
                color = '#000000'

            lines = data.get('lines')
            if not isinstance(lines, list) or not lines:
                lines = text.split('\n')
            lines = [str(ln) for ln in lines][:400]

            # Anchor the first baseline to where the original top row's glyphs
            # actually sat (not the padded box top) — see apply_edits'
            # _capAnchor.  Stored as offsets from the box origin.
            heights = sorted(max(1.0, float(t['y2']) - float(t['y'])) for t in picked)
            band = heights[len(heights) // 2] * 0.6
            top_row = [t for t in picked if fy2 - float(t['y2']) <= band] or picked
            src_left = min(float(t['x']) for t in top_row)

            # Calibrate the size against the rows being replaced.  The em is an
            # estimate from OCR box heights and runs a few percent large on a
            # light face ("Line Amount" set 56.0pt wide where the original was
            # 53.3pt), which is visible beside untouched neighbours and pushes a
            # right-aligned block past its column's left edge.  Re-set the
            # original rows in our font and scale so they measure what they
            # measured on the page.  Clamped: a bad OCR box must not wreck it.
            from platform_io import font_assets as _fa
            ratios = []
            for row in _block_rows(picked, band):
                row = sorted(row, key=lambda t: float(t['x']))
                natural = _fa.string_width(rl_font, ' '.join(t.get('text', '') for t in row), size)
                span = max(float(t['x2']) for t in row) - min(float(t['x']) for t in row)
                if natural > 1.0 and span > 1.0:
                    ratios.append(span / natural)
            if ratios:
                ratios.sort()
                size = round(size * max(0.85, min(1.05, ratios[len(ratios) // 2])), 2)

            # Keep the original rows' pitch.  A default 1.35 em spread a tight
            # two-line table header well below its band.
            line_h = _block_row_pitch(picked, band) or size * 1.35
            line_h = max(size * 0.8, min(size * 2.5, line_h))
            # And the way they were aligned: a right-aligned or centred header
            # cell used to come back hard left.
            align, align_x = _block_alignment(picked, band, size)

            edits['markup'] = [{
                'id': 'mk_block_' + uuid.uuid4().hex[:12],
                'text': text, 'lines': lines, 'multiline': True,
                'x': bx1, 'y': by2,
                'boxW': round(bx2 - bx1, 2),
                'boxH': round(len(lines) * line_h + 2, 2),
                'lineH': round(line_h, 3),
                'size': size, 'color': color, 'rl_font': rl_font,
                '_coverRect': cover,
                '_srcOcr': any(t.get('ocr') for t in picked),
                '_capAnchor': True,
                '_anchorDX': round(src_left - bx1, 3),
                '_anchorDY': round(fy2 - by2, 3),
                'align': align,
            }]
            if align_x is not None:
                edits['markup'][0]['_alignDX'] = round(align_x - bx1, 3)

        _preserve_ocr_source(page_rec)
        _annot_push_undo(session, page_id)
        try:
            new_pdf, _inject = apply_edits(
                pdf_bytes, edits, *_display_page_size(*_page_display_frame(pdf_bytes)[:3]),
                covered_text_bboxes=page_rec.get('covered_text_bboxes'))
            page_rec['pdf_bytes'] = new_pdf
            if _all_erased(page_rec, picked):
                pass
            elif edits['markup']:
                # The footprint, not per-word ghost boxes: re-OCR can segment the
                # old words differently from the ids we deleted, and a per-word
                # box would also hide the new block's own line where it runs past
                # the words it replaced.  Mirrors editor_apply's merge_regions.
                page_rec['merge_regions'] = list(page_rec.get('merge_regions', [])) + [
                    [cover['x1'], cover['y1'], cover['x2'], cover['y2']]]
            else:
                for t in picked:
                    _record_covered(page_rec, t)
            thumb = _render_thumb_b64(new_pdf)
            if thumb:
                page_rec['thumbnail'] = thumb
            _recovery.mark_dirty(session, page_id)
            u, r = _annot_counts(session)
            return jsonify({'success': True, 'thumbnail': thumb,
                            'undo_count': u, 'redo_count': r,
                            'only_covered': _only_covered(picked)})
        except Exception as exc:
            logger.exception('[viewer_edit_block] failed')
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/add_text', methods=['POST'])
    @_serialised_on_session
    def viewer_add_text():
        """Stamp text into the page — the Text and Text Box tools.

        Body: {session_id, page_id, item: {...}} where `item` is a markup item in
        DISPLAY-frame coordinates:

          single line  {text, x, y, size, color, rl_font}
                       x,y is the text BASELINE.
          text box     {..., multiline: true, boxW, boxH, lines: [...]}
                       x,y is the box's TOP-LEFT, and `lines` is the text already
                       wrapped to the box width by the client, because only the
                       client can measure the font it is previewing with.

        This is page CONTENT, not a FreeText annotation: it cannot be selected or
        deleted afterwards, which is exactly what distinguishes it from the
        viewer's own Text annotation tool.  One byte snapshot, so one Ctrl+Z.
        """
        from routes.editor import apply_edits

        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        item       = dict(data.get('item') or {})
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404

        refusal = _page_tool_refusal(pdf_bytes)
        if refusal:
            return refusal

        text = str(item.get('text', '') or '').strip()
        if not text:
            return jsonify({'error': 'No text supplied',
                            'error_key': 'err.no_text'}), 400
        item['text'] = text[:_TEXT_MAX_CHARS]

        try:
            item['size'] = max(4.0, min(400.0, float(item.get('size', 12))))
            item['x'] = float(item.get('x', 0))
            item['y'] = float(item.get('y', 0))
        except (TypeError, ValueError):
            return jsonify({'error': 'Bad text placement'}), 400
        if not _re.fullmatch(r'#[0-9a-fA-F]{6}', str(item.get('color', ''))):
            item['color'] = '#000000'
        if not isinstance(item.get('rl_font'), str) or not item['rl_font']:
            item['rl_font'] = 'Helvetica'

        if item.get('multiline'):
            lines = item.get('lines')
            if not isinstance(lines, list) or not lines:
                # No usable wrap from the client — fall back to the raw text so
                # something lands rather than nothing.
                item['lines'] = text.split('\n')
            else:
                item['lines'] = [str(ln) for ln in lines][:400]

        rot, rW, rH, ox, oy = _page_display_frame(pdf_bytes)
        disp_w, disp_h = _display_page_size(rot, rW, rH)
        dx, dy = _page_tool_offset(rot, ox, oy)
        item['x'] += dx
        item['y'] += dy
        item.setdefault('id', 'mk_' + uuid.uuid4().hex[:12])

        _preserve_ocr_source(page_rec)
        _annot_push_undo(session, page_id)
        try:
            new_pdf, _ = apply_edits(pdf_bytes, {
                'deleted_ids': [], 'moved': [], 'text_changed': [],
                'markup': [item], 'redacts': [],
                'pdf_image_edits': [], 'original_elements': [],
                'watermark': None,
            }, disp_w, disp_h)
            page_rec['pdf_bytes'] = new_pdf
            thumb = _render_thumb_b64(new_pdf)
            if thumb:
                page_rec['thumbnail'] = thumb
            _recovery.mark_dirty(session, page_id)
            u, r = _annot_counts(session)
            return jsonify({'success': True, 'thumbnail': thumb,
                            'undo_count': u, 'redo_count': r})
        except Exception as exc:
            logger.exception('[viewer_add_text] failed')
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/crop', methods=['POST'])
    @_serialised_on_session
    def viewer_crop():
        """Set a page's CropBox from a box drawn in the viewer.

        Body: {session_id, page_id, rect: {x, y, x2, y2}} in DISPLAY-frame
        points (y-up), or {session_id, page_id, clear: true} to restore the full
        page.

        Unlike the other page tools this changes the page's SIZE, so the reply
        carries the new dimensions and the page record is updated with them —
        the client cannot lay the page out correctly otherwise.

        What is cropped off stays in the file unless `remove` is set; then it is
        taken out (pdf/erase.py) and the reply says when some text would not go
        (`left_outside`).  One undo step either way.
        """
        from routes.editor import apply_edits

        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404

        refusal = _page_tool_refusal(pdf_bytes)
        if refusal:
            return refusal

        rot, rW, rH, ox, oy = _page_display_frame(pdf_bytes)
        disp_w, disp_h = _display_page_size(rot, rW, rH)

        left_outside = False
        if data.get('clear'):
            # Restore the CropBox to the MediaBox.  Done here rather than through
            # apply_edits, which only ever narrows it.
            from pypdf.generic import NameObject, ArrayObject, FloatObject
            _annot_push_undo(session, page_id)
            try:
                reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
                writer = _pypdf.PdfWriter()
                writer.append(reader)
                pg = writer.pages[0]
                mb = pg.mediabox
                pg[NameObject('/CropBox')] = ArrayObject(
                    [FloatObject(mb.left), FloatObject(mb.bottom),
                     FloatObject(mb.right), FloatObject(mb.top)])
                out = io.BytesIO()
                writer.write(out)
                new_pdf = out.getvalue()
            except Exception as exc:
                logger.exception('[viewer_crop] clear failed')
                return jsonify({'error': str(exc)}), 500
        else:
            rect = data.get('rect') or {}
            try:
                x1, y1 = float(rect.get('x', 0)),  float(rect.get('y', 0))
                x2, y2 = float(rect.get('x2', 0)), float(rect.get('y2', 0))
            except (TypeError, ValueError):
                return jsonify({'error': 'Bad rect'}), 400
            # A crop smaller than this is almost certainly a stray drag, and a
            # near-zero CropBox makes the page unrenderable.
            if abs(x2 - x1) < 10 or abs(y2 - y1) < 10:
                return jsonify({'error': 'Crop area too small',
                                'error_key': 'err.crop_too_small'}), 400

            dx, dy = _page_tool_offset(rot, ox, oy)
            crop = {'x':  min(x1, x2) + dx, 'y':  min(y1, y2) + dy,
                    'x2': max(x1, x2) + dx, 'y2': max(y1, y2) + dy}

            _annot_push_undo(session, page_id)
            try:
                new_pdf, _ = apply_edits(pdf_bytes, {
                    'deleted_ids': [], 'moved': [], 'text_changed': [],
                    'markup': [], 'redacts': [],
                    'pdf_image_edits': [], 'original_elements': [],
                    'watermark': None, 'crop': crop,
                }, disp_w, disp_h)
                if data.get('remove'):
                    new_pdf, clean = _rewrite.trim_page(session, page_rec, new_pdf)
                    left_outside = not clean
            except Exception as exc:
                logger.exception('[viewer_crop] failed')
                return jsonify({'error': str(exc)}), 500

        page_rec['pdf_bytes'] = new_pdf
        w, h = _refresh_page_size(page_rec, new_pdf)
        thumb = _render_thumb_b64(new_pdf)
        if thumb:
            page_rec['thumbnail'] = thumb
        _recovery.mark_dirty(session, page_id)
        u, r = _annot_counts(session)
        return jsonify({'success': True, 'thumbnail': thumb,
                        'width_pts': w, 'height_pts': h, 'left_outside': left_outside,
                        'undo_count': u, 'redo_count': r})

    @app.route('/api/viewer/watermark_all', methods=['POST'])
    @_serialised_on_session
    def viewer_watermark_all():
        """Stamp a watermark across EVERY page — a document-level command.

        Deliberately not a panel tool and deliberately OUTSIDE the undo stack.
        One byte snapshot per page against a 30-entry / 64 MB history would be
        trimmed on any real document, so Ctrl+Z would half-revert it — worse
        than no undo at all (see the plan, §3.5).

        Because it cannot be undone it also CLEARS the history: leaving the
        earlier entries would let one Ctrl+Z restore a single page to a snapshot
        taken before the watermark, silently removing it from that page alone.
        The caller confirms first and is told both things.

        Applies ONCE per page.  The editor's sibling route was driven by a
        client loop that called it once per page while the route itself looped
        over every page, so an N-page document got N stacked watermarks on every
        page — measurably darker each time.  Do not reintroduce that shape.
        """
        from routes.editor import apply_edits

        data       = request.json or {}
        session_id = data.get('session_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404

        cfg, err = _clean_watermark(data.get('watermark'))
        if err:
            return jsonify({'error': err, 'error_key': 'err.watermark_settings'}), 400

        updated, failed = [], 0
        for page_rec in session.get('pages', []):
            pdf_bytes = page_rec.get('pdf_bytes', b'')
            if not pdf_bytes:
                continue
            try:
                _preserve_ocr_source(page_rec)
                rot, rW, rH, _ox, _oy = _page_display_frame(pdf_bytes)
                disp_w, disp_h = _display_page_size(rot, rW, rH)
                new_pdf, _ = apply_edits(pdf_bytes, {
                    'deleted_ids': [], 'moved': [], 'text_changed': [],
                    'markup': [], 'redacts': [],
                    'pdf_image_edits': [], 'original_elements': [],
                    'watermark': cfg,
                }, disp_w, disp_h)
                page_rec['pdf_bytes'] = new_pdf
                thumb = _render_thumb_b64(new_pdf)
                if thumb:
                    page_rec['thumbnail'] = thumb
                _recovery.mark_dirty(session, page_rec['id'])
                updated.append({'id': page_rec['id'], 'thumbnail': thumb or ''})
            except Exception as exc:
                failed += 1
                logger.warning('[viewer_watermark_all] page %s failed: %s',
                               page_rec.get('id'), exc)

        if updated:
            # Not undoable, so the history must not survive it (see docstring).
            session['annot_undo'] = []
            session['annot_redo'] = []
        u, r = _annot_counts(session)
        return jsonify({'success': True, 'updated': updated, 'failed': failed,
                        'undo_count': u, 'redo_count': r})
