"""Viewer routes for annotations, comment threads, links and undo."""
import logging
import io
import base64
import math
import re as _re
import uuid
import pypdf as _pypdf
from flask import jsonify, request
from bootstrap import recovery as _recovery
from pdf import measure as _measure
from pdf import page_links as _page_links
from pdf.page_geometry import (_display_rect_to_raw, _page_display_frame,
                               _page_rotation_and_raw_dims, _raw_rect_to_display,
                               _xform_pdf_points, _xform_pdf_rect)
from pdf.page_render import _render_thumb_b64
from pdf.annot_appearance import (_LINE_ENDS, _SHAPE_MAX_POINTS, _STAMP_LABEL_MAX,
                                  _STAMP_STD_NAMES, _STAMP_SUB_MAX, _TEXT_MARKUP,
                                  _TEXT_MARKUP_DEFAULT_RGB, _ap_upright_matrix, _clean_points,
                                  _display_quads_to_raw, _generate_callout_ap,
                                  _generate_freetext_ap, _generate_highlight_ap,
                                  _generate_ink_ap, _generate_review_stamp_ap,
                                  _generate_shape_ap, _generate_text_markup_ap,
                                  _generate_vertex_shape_ap, _is_text_markup,
                                  _make_image_xobject, _patch_freetext_ap_text,
                                  _quads_from_annot, _stamp_image_data_url)
from pdf.annot_read import (_LINK_SCHEMES, _REVIEW_STATES, _TS_mod, _freetext_is_markup,
                            _get_annotations, _get_editable_annotations, _get_links,
                            _irt_idnum, _is_review_state, _make_thread_annot,
                            _pdf_date_from_iso, _pdf_date_now, _read_color_arr,
                            _thread_positions)
from pdf.undo_history import (_annot_apply, _annot_counts, _annot_history_payload,
                              _annot_push_undo, _pdf_bytes_from_session)
from routes.session_guard import serialised_on_session

logger = logging.getLogger(__name__)


_FILL_MARKS = ('Tick', 'Cross', 'Date')


def register_viewer_annotations_routes(app, sessions):
    """Called from register_viewer_routes."""
    _serialised_on_session = serialised_on_session(sessions)

    @app.route('/api/viewer/annotations', methods=['POST'])
    def viewer_annotations():
        """Return /Text sticky-note annotations for a single page."""
        data       = request.json
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, _ = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        return jsonify({'annotations': _get_annotations(pdf_bytes)})

    @app.route('/api/viewer/all_annotations', methods=['POST'])
    def viewer_all_annotations():
        """Return /Text sticky-note annotations for every page in the session,
        keyed by page_id so the client can group and navigate by page."""
        data       = request.json
        session_id = data.get('session_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        result = {}
        for page_rec in session['pages']:
            pdf_bytes = page_rec['pdf_bytes']
            annotations = _get_annotations(pdf_bytes)
            if annotations:
                result[page_rec['id']] = annotations
        u, r = _annot_counts(session)
        return jsonify({'annotations_by_page': result,
                        'undo_count': u, 'redo_count': r})

    @app.route('/api/viewer/links', methods=['POST'])
    def viewer_links():
        """Every followable link in the session, keyed by page_id.

        One call per document, like /api/viewer/all_annotations, rather than one
        per page: the viewer's request budget is already tight enough that a
        fast scroll through a long document is the thing it has to survive (see
        CLAUDE.md).  `all_links` adds the jumps inside the document.
        """
        data       = request.json or {}
        session_id = data.get('session_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        result, placed = {}, {}
        for page_rec in session['pages']:
            links = _get_links(page_rec['pdf_bytes'])
            if links:
                result[page_rec['id']] = links
            # Jumps inside the document, and every link's place for the Link tool.
            if b'/Link' in page_rec['pdf_bytes']:
                every = _page_links.list_links(page_rec['pdf_bytes'])
                if every:
                    placed[page_rec['id']] = every
        return jsonify({'links_by_page': result, 'all_links': placed})

    @app.route('/api/viewer/open_link', methods=['POST'])
    def viewer_open_link():
        """Open link *idx* of *page_id* in the user's default browser.

        The page sends an index, never a URL.  The destination is re-read from
        the open document here, so the only thing this route can ever be made to
        open is a link that really is in the PDF in front of the user — a page
        bug, or anything that got a foothold in the renderer, cannot point it
        somewhere of its own choosing.  (entry.py's /api/open_external is the
        same concern from the other end: it answers only for the update prompt's
        fixed SourceForge destination, and stays that narrow.)
        """
        data       = request.json or {}
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        session    = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, _ = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        try:
            idx = int(data.get('idx', -1))
        except (TypeError, ValueError):
            idx = -1
        links = _get_links(pdf_bytes)
        if idx < 0 or idx >= len(links):
            return jsonify({'error': 'Link not found',
                            'error_key': 'err.link_not_found'}), 404
        url = links[idx]['url']
        # _get_links only ever returns vetted schemes; assert it rather than
        # trust it, because this is the line where a string becomes a shell call.
        if not url.lower().startswith(_LINK_SCHEMES):
            return jsonify({'error': 'Link not allowed'}), 400
        from platform_io import platform_paths
        if not platform_paths.open_url_in_default_browser(url):
            logger.info("open_link: no handler for %s", url)
            return jsonify({'error': 'Could not open link',
                            'error_key': 'err.link_open_failed'}), 500
        logger.info("open_link: opened %s", url)
        return jsonify({'ok': True, 'url': url})

    @app.route('/api/viewer/update_annotation', methods=['POST'])
    @_serialised_on_session
    def viewer_update_annotation():
        """Update /Contents and /T of an existing /Text or /FreeText annotation."""
        from pypdf.generic import NameObject as _N2, TextStringObject as _TS
        data       = request.json
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        annot_idx  = int(data.get('annot_idx', 0))
        new_text   = str(data.get('text',   '') or '')
        new_author = str(data.get('author', '') or '')
        do_delete  = bool(data.get('delete'))

        session = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        if not data.get('no_snapshot'):
            _annot_push_undo(session, page_id)

        try:
            reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
            writer = _pypdf.PdfWriter()
            writer.append(reader)

            page   = writer.pages[0]
            annots = page.get('/Annots')
            if annots is None:
                return jsonify({'error': 'No annotations on this page', 'error_key': 'err.no_annotations'}), 404
            if hasattr(annots, 'get_object'):
                annots = annots.get_object()

            editable_n = 0
            found = False
            for pos, item in enumerate(annots):
                ann_obj = item.get_object() if hasattr(item, 'get_object') else item
                subtype = str(ann_obj.get('/Subtype', ''))
                if subtype not in ('/Text', '/FreeText'):
                    continue
                # Must match _get_annotations' index basis (it skips dumb text
                # and replies).
                if subtype == '/FreeText' and _freetext_is_markup(ann_obj):
                    continue
                if ann_obj.get('/IRT') is not None:
                    continue
                if editable_n == annot_idx:
                    if do_delete:
                        # The thread goes with it: a reply to nothing is junk
                        # that other readers show as a stray note.
                        for p in sorted(_thread_positions(annots, pos) + [pos],
                                        reverse=True):
                            del annots[p]
                        found = True
                        break
                    ann_obj[_N2('/Contents')] = _TS(new_text)
                    ann_obj[_N2('/T')]        = _TS(new_author)
                    ann_obj[_N2('/M')]        = _TS(_pdf_date_now())
                    # Update appearance for FreeText: patch the BT..ET block in
                    # the existing /AP stream so font, size, bold, border, and
                    # background are all preserved.  Fall back to full generation
                    # if the annotation has no /AP (e.g. was never rendered).
                    if subtype == '/FreeText':
                        if not _patch_freetext_ap_text(ann_obj, new_text, writer):
                            rect_ref = ann_obj.get('/Rect')
                            if rect_ref is not None:
                                if hasattr(rect_ref, 'get_object'):
                                    rect_ref = rect_ref.get_object()
                                rv = [float(v) for v in rect_ref]
                                if len(rv) >= 4:
                                    # /Rect is raw; on a rotated page lay text out
                                    # upright in display dims + counter-rotate.
                                    rot, rW, rH = _page_rotation_and_raw_dims(pdf_bytes)
                                    if rot:
                                        dsp = _xform_pdf_rect(rv, _raw_rect_to_display,
                                                              rot, rW, rH)
                                        _generate_freetext_ap(
                                            ann_obj, new_text, rv, writer,
                                            layout_wh=(dsp[2] - dsp[0], dsp[3] - dsp[1]),
                                            ap_matrix=_ap_upright_matrix(rot))
                                    else:
                                        _generate_freetext_ap(ann_obj, new_text, rv, writer)
                    found = True
                    break
                editable_n += 1

            if not found:
                return jsonify({'error': 'Annotation not found'}), 404

            out = io.BytesIO()
            writer.write(out)
            page_rec['pdf_bytes'] = out.getvalue()
            thumb = _render_thumb_b64(page_rec['pdf_bytes'])
            if thumb:
                page_rec['thumbnail'] = thumb
            _recovery.mark_dirty(session, page_id)

            u, r = _annot_counts(session)
            return jsonify({
                'annotations': _get_annotations(page_rec['pdf_bytes']),
                'thumbnail':   thumb,
                'undo_count':  u,
                'redo_count':  r,
            })
        except Exception as exc:
            import traceback; traceback.print_exc()
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/add_annotation', methods=['POST'])
    @_serialised_on_session
    def viewer_add_annotation():
        """Create a new annotation drawn in the viewer.

        Supports:
          • FreeText        — rect + text, styled via text_color/font_size/
                              border_color/border_width.
          • Square / Circle — rect, styled via border_color/border_width and
                              optional fill_color.
          • Line (+arrow)   — line endpoints, styled via border_color/
                              border_width and the arrow / arrow_start flags
                              (both set = double-ended arrow).

        Shapes are listed in the Comments panel as markup (see
        _get_annotations) but get no comment popup — they are edited by lifting.
        """
        from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                                   FloatObject, TextStringObject as _TS2,
                                   NumberObject)
        data       = request.json
        session_id = data.get('session_id', '')
        page_id    = data.get('page_id', '')
        subtype    = str(data.get('subtype', 'FreeText') or 'FreeText')
        rect       = data.get('rect', [0, 0, 200, 80])
        line_pts   = data.get('line')                 # [x1,y1,x2,y2] for Line
        text       = str(data.get('text', '') or '')
        author     = str(data.get('author', '') or '')

        def _norm_rgb(v, default=None):
            """Accept [r,g,b] 0..1 list or None → list or default."""
            if v is None:
                return default
            try:
                rgb = [max(0.0, min(1.0, float(c))) for c in v][:3]
                return rgb if len(rgb) == 3 else default
            except Exception:
                return default

        text_color   = _norm_rgb(data.get('text_color'),   [0.0, 0.0, 0.0])
        border_color = _norm_rgb(data.get('border_color'), [1.0, 0.0, 0.0])
        fill_color   = _norm_rgb(data.get('fill_color'),   None)
        try:    border_width = max(0.0, float(data.get('border_width', 1.0)))
        except Exception: border_width = 1.0
        # Stroke dash style (shapes/lines): 'solid' (default) | 'dashed' | 'dotted'.
        border_style = str(data.get('border_style', 'solid') or 'solid')
        if border_style not in ('solid', 'dashed', 'dotted', 'cloud'):
            border_style = 'solid'
        _dw = max(border_width, 0.5)
        dashes = ([3.0 * _dw, 3.0 * _dw] if border_style == 'dashed'
                  else [_dw, 2.0 * _dw]  if border_style == 'dotted' else None)
        # A rectangle in Cloud style is the existing rectangle cloud.
        if subtype == 'Square' and border_style == 'cloud':
            subtype = 'Polygon'
            dashes = None
        try:    font_size = max(4.0, float(data.get('font_size', 11.0)))
        except Exception: font_size = 11.0
        arrow       = bool(data.get('arrow', False))        # head at endpoint 2
        arrow_start = bool(data.get('arrow_start', False))  # head at endpoint 1
        # v3.5: a style per end ('none','open','closed','circle','square',
        # 'slash'); the old arrow flags still mean 'open'.
        line_ends = data.get('line_ends')
        if isinstance(line_ends, (list, tuple)) and len(line_ends) == 2:
            line_ends = [str(e) if str(e) in _LINE_ENDS else 'none' for e in line_ends]
        else:
            line_ends = ['open' if arrow_start else 'none', 'open' if arrow else 'none']
        # FreeText drawn with the Text tool is decorative markup, not a comment.
        is_comment = bool(data.get('is_comment', True))
        # Font: restrict to the PDF base-14 families (no embedding needed).
        _BASE14 = {'Helvetica', 'Helvetica-Bold', 'Helvetica-Oblique',
                   'Helvetica-BoldOblique', 'Times-Roman', 'Times-Bold',
                   'Times-Italic', 'Times-BoldItalic', 'Courier', 'Courier-Bold',
                   'Courier-Oblique', 'Courier-BoldOblique'}
        font = str(data.get('font', 'Helvetica') or 'Helvetica')
        if font not in _BASE14:
            font = 'Helvetica'

        session = sessions.get(session_id)
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404

        # The frontend draws in the displayed (post-/Rotate) frame and sends
        # coords as if the page were unrotated.  A /Rect is interpreted in raw
        # user space and re-rotated by /Rotate at render time, so convert the
        # incoming geometry display→raw here (identity for /Rotate 0).  Keep the
        # display-frame box dims for FreeText/Stamp, whose appearance content is
        # laid out upright and counter-rotated via /Matrix.
        rotate, raw_W, raw_H, off_x, off_y = _page_display_frame(pdf_bytes)
        disp_rect = [float(v) for v in rect] if rect and len(rect) >= 4 else None
        # NB: not `if rotate` — on a CROPPED page the incoming coords are
        # relative to the CropBox and still need translating into user space,
        # rotated or not.  Writing them straight through is what displaced every
        # annotation on a cropped page (tests/test_crop_coords.py).  disp_rect is
        # only ever used for width/height below, which a translation leaves alone.
        if rotate or off_x or off_y:
            rect = _xform_pdf_rect(rect, _display_rect_to_raw,
                                   rotate, raw_W, raw_H, off_x, off_y)
            line_pts = _xform_pdf_points(line_pts, _display_rect_to_raw,
                                         rotate, raw_W, raw_H, off_x, off_y)

        # Lift-edit re-commits pass no_snapshot (the lift's delete already
        # snapshotted), so a move/restyle is a single undo step.
        if not data.get('no_snapshot'):
            _annot_push_undo(session, page_id)

        try:
            reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
            writer = _pypdf.PdfWriter()
            writer.append(reader)

            page = writer.pages[0]

            def _carr(rgb):
                return ArrayObject([FloatObject(c) for c in rgb])

            if subtype == 'FreeText' and data.get('callout_tip') and disp_rect:
                # Callout.  Geometry is decided in the DISPLAY frame (what the
                # user drew), then the union box and the leader points are
                # taken to raw space for /Rect, /CL and /RD.
                try:
                    tip_d = [float(v) for v in data.get('callout_tip')][:2]
                    if len(tip_d) != 2 or not all(math.isfinite(v) for v in tip_d):
                        raise ValueError
                except Exception:
                    return jsonify({'error': 'Bad callout point'}), 400
                box_d = [min(disp_rect[0], disp_rect[2]), min(disp_rect[1], disp_rect[3]),
                         max(disp_rect[0], disp_rect[2]), max(disp_rect[1], disp_rect[3])]
                tc = text_color or [0.0, 0.0, 0.0]
                annot = DictionaryObject({
                    NameObject('/Type'):     NameObject('/Annot'),
                    NameObject('/Subtype'):  NameObject('/FreeText'),
                    NameObject('/IT'):       NameObject('/FreeTextCallout'),
                    NameObject('/Contents'): _TS2(text),
                    NameObject('/DA'):       _TS2(f'/{font} {font_size:.2f} Tf '
                                                  f'{tc[0]:.4f} {tc[1]:.4f} {tc[2]:.4f} rg'),
                    NameObject('/F'):        NumberObject(4),
                    NameObject('/Q'):        NumberObject(0),
                    NameObject('/C'):        _carr(border_color or [1.0, 0.0, 0.0]),
                    NameObject('/BS'): DictionaryObject({
                        NameObject('/W'): FloatObject(max(0.5, border_width)),
                        NameObject('/S'): NameObject('/S')}),
                    NameObject('/LE'):       NameObject('/OpenArrow'),
                    NameObject('/PWKind'):   NameObject('/Markup'),
                })
                if fill_color:
                    annot[NameObject('/IC')] = _carr(fill_color)
                union_d, (end_d, knee_d) = _generate_callout_ap(
                    annot, text, box_d, tip_d, writer, rotate)
                to_raw_pts = lambda pts: (_xform_pdf_points(
                    list(pts), _display_rect_to_raw, rotate, raw_W, raw_H, off_x, off_y)
                    if (rotate or off_x or off_y) else list(pts))
                to_raw_rect = lambda r: (_xform_pdf_rect(
                    list(r), _display_rect_to_raw, rotate, raw_W, raw_H, off_x, off_y)
                    if (rotate or off_x or off_y) else list(r))
                u = to_raw_rect(union_d)
                b = to_raw_rect(box_d)
                u = [min(u[0], u[2]), min(u[1], u[3]), max(u[0], u[2]), max(u[1], u[3])]
                b = [min(b[0], b[2]), min(b[1], b[3]), max(b[0], b[2]), max(b[1], b[3])]
                annot[NameObject('/Rect')] = _carr(u)
                annot[NameObject('/RD')] = _carr([b[0] - u[0], b[1] - u[1],
                                                  u[2] - b[2], u[3] - b[3]])
                annot[NameObject('/CL')] = _carr(
                    to_raw_pts([tip_d[0], tip_d[1], knee_d[0], knee_d[1],
                                end_d[0], end_d[1]]))

            elif subtype == 'FreeText':
                rv = [float(v) for v in rect]
                tc = text_color or [0.0, 0.0, 0.0]
                da_str = (f'/{font} {font_size:.2f} Tf '
                          f'{tc[0]:.4f} {tc[1]:.4f} {tc[2]:.4f} rg')
                annot = DictionaryObject({
                    NameObject('/Type'):     NameObject('/Annot'),
                    NameObject('/Subtype'):  NameObject('/FreeText'),
                    NameObject('/Rect'):     ArrayObject([FloatObject(v) for v in rv]),
                    NameObject('/Contents'): _TS2(text),
                    NameObject('/T'):        _TS2(author),
                    NameObject('/DA'):       _TS2(da_str),
                    NameObject('/F'):        NumberObject(4),
                    NameObject('/Q'):        NumberObject(0),
                    NameObject('/BS'): DictionaryObject({
                        NameObject('/W'): NumberObject(border_width),
                        NameObject('/S'): NameObject('/S')}),
                })
                if fill_color:
                    annot[NameObject('/IC')] = _carr(fill_color)
                if border_width > 0 and border_color:
                    annot[NameObject('/C')] = _carr(border_color)
                if not is_comment:
                    # Private marker → listed as markup, not a comment (no popup).
                    annot[NameObject('/PWKind')] = NameObject('/Markup')
                # On a rotated page, lay the text out upright in the display-frame
                # box and counter-rotate via /Matrix so it isn't rendered sideways.
                if rotate and disp_rect:
                    _generate_freetext_ap(
                        annot, text, rv, writer,
                        layout_wh=(disp_rect[2] - disp_rect[0],
                                   disp_rect[3] - disp_rect[1]),
                        ap_matrix=_ap_upright_matrix(rotate))
                else:
                    _generate_freetext_ap(annot, text, rv, writer)

            elif subtype in ('Polygon', 'PolyLine') and data.get('vertices'):
                # Vertex shapes (v3.5).  Display-frame vertices in, raw out.
                flat = _clean_points(data.get('vertices'), _SHAPE_MAX_POINTS)
                if rotate or off_x or off_y:
                    flat = _xform_pdf_points(flat, _display_rect_to_raw,
                                             rotate, raw_W, raw_H, off_x, off_y)
                pts = list(zip(flat[0::2], flat[1::2]))
                closed = subtype == 'Polygon'
                if len(pts) < (3 if closed else 2):
                    return jsonify({'error': 'Not enough points',
                                    'error_key': 'err.not_enough_points'}), 400
                cloud = closed and border_style == 'cloud'
                style = {'border_color': border_color, 'fill_color': fill_color,
                         'border_width': border_width, 'dashes': None if cloud else dashes,
                         'cloud': cloud, 'line_ends': line_ends}
                bs = DictionaryObject({
                    NameObject('/W'): NumberObject(border_width),
                    NameObject('/S'): NameObject('/D' if (dashes and not cloud) else '/S')})
                if dashes and not cloud:
                    bs[NameObject('/D')] = ArrayObject([FloatObject(v) for v in dashes])
                annot = DictionaryObject({
                    NameObject('/Type'):     NameObject('/Annot'),
                    NameObject('/Subtype'):  NameObject('/' + subtype),
                    NameObject('/F'):        NumberObject(4),
                    NameObject('/BS'):       bs,
                    NameObject('/C'):        _carr(border_color or [1.0, 0.0, 0.0]),
                    NameObject('/Vertices'): _carr(flat),
                })
                if closed and fill_color:
                    annot[NameObject('/IC')] = _carr(fill_color)
                if cloud:
                    annot[NameObject('/IT')] = NameObject('/PolygonCloud')
                    annot[NameObject('/BE')] = DictionaryObject({
                        NameObject('/S'): NameObject('/C'),
                        NameObject('/I'): NumberObject(1)})
                if not closed and any(e != 'none' for e in line_ends):
                    annot[NameObject('/LE')] = ArrayObject(
                        [NameObject(_LINE_ENDS[e]) for e in line_ends])
                annot[NameObject('/Rect')] = _carr(
                    _generate_vertex_shape_ap(annot, closed, pts, style, writer))

            elif subtype == 'Ink':
                strokes = []
                budget = _SHAPE_MAX_POINTS
                for st_in in (data.get('ink') or [])[:200]:
                    flat = _clean_points(st_in, budget)
                    if not flat:
                        continue
                    budget -= len(flat) // 2
                    if rotate or off_x or off_y:
                        flat = _xform_pdf_points(flat, _display_rect_to_raw,
                                                 rotate, raw_W, raw_H, off_x, off_y)
                    strokes.append(flat)
                    if budget <= 0:
                        break
                if not strokes:
                    return jsonify({'error': 'Nothing drawn',
                                    'error_key': 'err.not_enough_points'}), 400
                hl = bool(data.get('highlighter'))
                lw = max(0.5, min(40.0, border_width))
                col = border_color or ([1.0, 0.92, 0.0] if hl else [1.0, 0.0, 0.0])
                annot = DictionaryObject({
                    NameObject('/Type'):    NameObject('/Annot'),
                    NameObject('/Subtype'): NameObject('/Ink'),
                    NameObject('/F'):       NumberObject(4),
                    NameObject('/C'):       _carr(col),
                    NameObject('/BS'): DictionaryObject({
                        NameObject('/W'): FloatObject(lw), NameObject('/S'): NameObject('/S')}),
                    NameObject('/InkList'): ArrayObject([_carr(st) for st in strokes]),
                })
                if hl:
                    annot[NameObject('/CA')] = FloatObject(0.35)
                    annot[NameObject('/PWKind')] = NameObject('/Highlighter')
                annot[NameObject('/Rect')] = _carr(
                    _generate_ink_ap(annot, strokes, col, lw, hl, writer))

            elif subtype in ('Square', 'Circle', 'Line', 'Polygon'):
                # Dash style applies to Square/Circle/Line (clouds stay solid).
                use_dashes = dashes if subtype != 'Polygon' else None
                style = {'border_color': border_color, 'fill_color': fill_color,
                         'border_width': border_width, 'arrow': arrow,
                         'arrow_start': arrow_start, 'dashes': use_dashes,
                         'line_ends': line_ends if subtype == 'Line' else None}
                geom = ([float(v) for v in line_pts] if subtype == 'Line'
                        else [float(v) for v in rect])
                bs = DictionaryObject({
                    NameObject('/W'): NumberObject(border_width),
                    NameObject('/S'): NameObject('/D' if use_dashes else '/S')})
                if use_dashes:
                    bs[NameObject('/D')] = ArrayObject(
                        [FloatObject(v) for v in use_dashes])
                annot = DictionaryObject({
                    NameObject('/Type'):    NameObject('/Annot'),
                    NameObject('/Subtype'): NameObject('/' + subtype),
                    NameObject('/F'):       NumberObject(4),
                    NameObject('/BS'):      bs,
                })
                if author:
                    annot[NameObject('/T')] = _TS2(author)
                if border_color:
                    annot[NameObject('/C')] = _carr(border_color)
                if fill_color and subtype in ('Square', 'Circle'):
                    annot[NameObject('/IC')] = _carr(fill_color)
                if subtype == 'Line':
                    annot[NameObject('/L')] = ArrayObject(
                        [FloatObject(v) for v in geom])
                    if any(e != 'none' for e in line_ends):
                        annot[NameObject('/LE')] = ArrayObject(
                            [NameObject(_LINE_ENDS[e]) for e in line_ends])
                if subtype == 'Polygon':     # revision cloud — record vertices
                    gx1, gy1, gx2, gy2 = geom
                    annot[NameObject('/Vertices')] = ArrayObject([FloatObject(v) for v in
                        (gx1, gy1, gx2, gy1, gx2, gy2, gx1, gy2)])
                    annot[NameObject('/IT')] = NameObject('/PolygonCloud')
                    annot[NameObject('/BE')] = DictionaryObject({
                        NameObject('/S'): NameObject('/C'), NameObject('/I'): NumberObject(1)})
                ap_rect = _generate_shape_ap(annot, subtype, geom, style, writer)
                annot[NameObject('/Rect')] = ArrayObject(
                    [FloatObject(v) for v in ap_rect])
                # Store the exact user-drawn box so lift-to-edit is pixel-exact
                # (the /Rect above is padded for the stroke/bumps).
                if subtype in ('Square', 'Circle', 'Polygon'):
                    annot[NameObject('/PWRect')] = _carr(geom)

            elif subtype in _TEXT_MARKUP and data.get('quads'):
                # From a text selection: one quad per line (display frame in,
                # raw out — see _display_quads_to_raw).
                quads = _display_quads_to_raw(data.get('quads') or [], rotate,
                                              raw_W, raw_H, off_x, off_y)
                if not quads:
                    return jsonify({'error': 'No text to mark up',
                                    'error_key': 'err.no_text_to_mark_up'}), 400
                mk_color = (_norm_rgb(data.get('border_color'))
                            or _TEXT_MARKUP_DEFAULT_RGB[subtype])
                annot = DictionaryObject({
                    NameObject('/Type'):       NameObject('/Annot'),
                    NameObject('/Subtype'):    NameObject('/' + subtype),
                    NameObject('/QuadPoints'): _carr([v for q in quads for v in q]),
                    NameObject('/C'):          _carr(mk_color),
                    NameObject('/F'):          NumberObject(4),
                    NameObject('/PWKind'):     NameObject('/TextMarkup'),
                })
                if subtype == 'Highlight':
                    annot[NameObject('/CA')] = FloatObject(1.0)
                # The marked-up words, as Acrobat's "copy selected text into
                # the comment" does — the Comments list then says what was marked.
                if text:
                    annot[NameObject('/Contents')] = _TS2(text[:20000])
                annot[NameObject('/Rect')] = _carr(
                    _generate_text_markup_ap(annot, subtype, quads, mk_color, writer))

            elif subtype == 'Highlight':
                rv = [float(v) for v in rect]
                lx1, ly1 = min(rv[0], rv[2]), min(rv[1], rv[3])
                lx2, ly2 = max(rv[0], rv[2]), max(rv[1], rv[3])
                hl_color = border_color or [1.0, 0.92, 0.0]
                annot = DictionaryObject({
                    NameObject('/Type'):    NameObject('/Annot'),
                    NameObject('/Subtype'): NameObject('/Highlight'),
                    NameObject('/Rect'):    _carr([lx1, ly1, lx2, ly2]),
                    # QuadPoints corner order per PDF spec: TL, TR, BL, BR
                    NameObject('/QuadPoints'): _carr(
                        [lx1, ly2, lx2, ly2, lx1, ly1, lx2, ly1]),
                    NameObject('/C'):       _carr(hl_color),
                    NameObject('/F'):       NumberObject(4),
                })
                if author:
                    annot[NameObject('/T')] = _TS2(author)
                _generate_highlight_ap(annot, [lx1, ly1, lx2, ly2], hl_color, writer)

            elif subtype == 'Text':                 # sticky note (point annotation)
                from pypdf.generic import (BooleanObject,
                                           DecodedStreamObject as _DSO)
                rv = [float(v) for v in rect]
                col = fill_color or [1.0, 0.92, 0.0]   # default sticky yellow
                annot = DictionaryObject({
                    NameObject('/Type'):     NameObject('/Annot'),
                    NameObject('/Subtype'):  NameObject('/Text'),
                    NameObject('/Rect'):     _carr(rv),
                    NameObject('/Contents'): _TS2(text),
                    NameObject('/Name'):     NameObject('/Comment'),
                    NameObject('/Open'):     BooleanObject(False),
                    NameObject('/C'):        _carr(col),
                    NameObject('/F'):        NumberObject(4),
                })
                if author:
                    annot[NameObject('/T')] = _TS2(author)
                # Empty appearance → pdfium renders nothing, so the viewer's own
                # folded-note overlay is the single icon (no duplicate).
                _xo = _DSO(); _xo.set_data(b'')
                _xo[NameObject('/Type')]    = NameObject('/XObject')
                _xo[NameObject('/Subtype')] = NameObject('/Form')
                _xo[NameObject('/BBox')]    = _carr([0.0, 0.0,
                                                     rv[2] - rv[0], rv[3] - rv[1]])
                annot[NameObject('/AP')] = writer._add_object(
                    DictionaryObject({NameObject('/N'): writer._add_object(_xo)}))
            elif subtype == 'Stamp' and isinstance(data.get('stamp'), dict):
                st_in = data.get('stamp') or {}
                label = ' '.join(str(st_in.get('label', '') or '').split())[:_STAMP_LABEL_MAX]
                sub = ' '.join(str(st_in.get('sub', '') or '').split())[:_STAMP_SUB_MAX]
                key = _re.sub(r'[^a-z_]', '', str(st_in.get('key', '') or 'custom'))[:32] or 'custom'
                if not label:
                    return jsonify({'error': 'Stamp has no text',
                                    'error_key': 'err.stamp_has_no_text'}), 400
                col = _norm_rgb(st_in.get('color'), [0.12, 0.55, 0.23])
                rv = [float(v) for v in rect]
                rx1, ry1 = min(rv[0], rv[2]), min(rv[1], rv[3])
                rx2, ry2 = max(rv[0], rv[2]), max(rv[1], rv[3])
                if rx2 - rx1 < 4 or ry2 - ry1 < 4:
                    return jsonify({'error': 'Stamp too small'}), 400
                annot = DictionaryObject({
                    NameObject('/Type'):    NameObject('/Annot'),
                    NameObject('/Subtype'): NameObject('/Stamp'),
                    NameObject('/Rect'):    _carr([rx1, ry1, rx2, ry2]),
                    NameObject('/F'):       NumberObject(4),
                    NameObject('/C'):       _carr(col),
                    NameObject('/Name'):    NameObject(_STAMP_STD_NAMES.get(key, '/PW' + ''.join(
                                                p.capitalize() for p in key.split('_')))),
                    NameObject('/Contents'): _TS2(label + (' - ' + sub if sub else '')),
                    NameObject('/PWKind'):  NameObject('/RubberStamp'),
                    NameObject('/PWStampKey'):   _TS2(key),
                    NameObject('/PWStampLabel'): _TS2(label),
                    NameObject('/PWStampSub'):   _TS2(sub),
                })
                ap_matrix = _ap_upright_matrix(rotate) if rotate and disp_rect else None
                if ap_matrix:
                    fw = abs(disp_rect[2] - disp_rect[0]); fh = abs(disp_rect[3] - disp_rect[1])
                else:
                    fw, fh = rx2 - rx1, ry2 - ry1
                _generate_review_stamp_ap(annot, label, sub, col, fw, fh, writer, ap_matrix)

            elif subtype == 'Stamp':                # imported image
                from pypdf.generic import DecodedStreamObject as _DSO2
                img_data = str(data.get('image', '') or '')
                if ',' in img_data:                 # strip data-URL prefix
                    img_data = img_data.split(',', 1)[1]
                try:
                    raw = base64.b64decode(img_data) if img_data else b''
                except Exception:
                    raw = b''
                if not raw:
                    return jsonify({'error': 'No image data', 'error_key': 'err.no_image_data'}), 400
                img_ref, iw, ih = _make_image_xobject(writer, raw)
                if img_ref is None:
                    return jsonify({'error': 'Image embed failed', 'error_key': 'err.image_embed_failed'}), 400
                rv = [float(v) for v in rect]
                rx1, ry1 = min(rv[0], rv[2]), min(rv[1], rv[3])
                rx2, ry2 = max(rv[0], rv[2]), max(rv[1], rv[3])
                bw, bh = rx2 - rx1, ry2 - ry1
                annot = DictionaryObject({
                    NameObject('/Type'):    NameObject('/Annot'),
                    NameObject('/Subtype'): NameObject('/Stamp'),
                    NameObject('/Rect'):    ArrayObject([FloatObject(rx1), FloatObject(ry1),
                                                         FloatObject(rx2), FloatObject(ry2)]),
                    NameObject('/F'):       NumberObject(4),
                })
                if author:
                    annot[NameObject('/T')] = _TS2(author)
                # On a rotated page, author the image upright in the display-frame
                # box and counter-rotate via /Matrix so it isn't rendered sideways
                # (the /Rect above is already in raw space).
                ap_matrix = _ap_upright_matrix(rotate) if rotate and disp_rect else None
                if ap_matrix:
                    fw, fh = (disp_rect[2] - disp_rect[0], disp_rect[3] - disp_rect[1])
                else:
                    fw, fh = bw, bh
                # Form XObject appearance draws the image scaled to the BBox.
                form = _DSO2()
                form.set_data(f'q {fw:.3f} 0 0 {fh:.3f} 0 0 cm /Im0 Do Q'.encode('latin-1'))
                form[NameObject('/Type')]    = NameObject('/XObject')
                form[NameObject('/Subtype')] = NameObject('/Form')
                form[NameObject('/BBox')]    = ArrayObject(
                    [FloatObject(0.0), FloatObject(0.0), FloatObject(fw), FloatObject(fh)])
                if ap_matrix:
                    form[NameObject('/Matrix')] = ArrayObject(
                        [FloatObject(v) for v in ap_matrix])
                form[NameObject('/Resources')] = DictionaryObject({
                    NameObject('/XObject'): DictionaryObject({
                        NameObject('/Im0'): img_ref})})
                annot[NameObject('/AP')] = writer._add_object(
                    DictionaryObject({NameObject('/N'): writer._add_object(form)}))

            else:
                return jsonify({'error': f'Unsupported subtype: {subtype}'}), 400

            scale = _measure.clean(data.get('measure')) if data.get('measure') else None
            if scale and subtype in ('Line', 'Polygon'):
                flat = [float(v) for v in annot['/L' if subtype == 'Line' else '/Vertices']]
                annot[NameObject('/Rect')] = _carr(_measure.attach(
                    annot, list(zip(flat[0::2], flat[1::2])), subtype == 'Polygon',
                    {'border_color': border_color, 'border_width': border_width,
                     'line_ends': line_ends}, *scale, rotate, writer))
            # Ticks, crosses and dates fill in a form: page content like a
            # signature, not review, so the Comments list leaves them out.
            if data.get('fill_mark') in _FILL_MARKS:
                annot[NameObject('/PWFill')] = NameObject('/' + data['fill_mark'])

            # Review metadata on everything the viewer writes.  A lifted
            # annotation re-commits with its original creation date.
            now = _pdf_date_now()
            annot[NameObject('/CreationDate')] = _TS2(
                _pdf_date_from_iso(data.get('created')) or now)
            annot[NameObject('/M')] = _TS2(now)
            annot[NameObject('/NM')] = _TS2(uuid.uuid4().hex)
            if author and '/T' not in annot:
                annot[NameObject('/T')] = _TS2(author)

            annot_ref = writer._add_object(annot)

            annots = page.get('/Annots')
            if annots is None:
                page[NameObject('/Annots')] = ArrayObject([annot_ref])
                annots = page['/Annots']
                if hasattr(annots, 'get_object'):
                    annots = annots.get_object()
            else:
                if hasattr(annots, 'get_object'):
                    annots = annots.get_object()
                annots.append(annot_ref)

            # A lifted annotation carries its thread back (see
            # _get_editable_annotations) — re-attach it to the new object.
            for r in (data.get('replies') or [])[:200]:
                if not isinstance(r, dict):
                    continue
                state = str(r.get('state') or '')
                if state and state not in _REVIEW_STATES:
                    continue
                annots.append(_make_thread_annot(
                    writer, annot_ref, annot['/Rect'],
                    str(r.get('author') or '')[:200], str(r.get('text') or '')[:20000],
                    state=state or None, created=r.get('created'),
                    modified=r.get('modified')))

            out = io.BytesIO()
            writer.write(out)
            page_rec['pdf_bytes'] = out.getvalue()
            thumb = _render_thumb_b64(page_rec['pdf_bytes'])
            if thumb:
                page_rec['thumbnail'] = thumb
            _recovery.mark_dirty(session, page_id)

            u, r = _annot_counts(session)
            return jsonify({
                'annotations': _get_annotations(page_rec['pdf_bytes']),
                'thumbnail':   thumb,
                'undo_count':  u,
                'redo_count':  r,
            })
        except Exception as exc:
            import traceback; traceback.print_exc()
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/comment_thread', methods=['POST'])
    @_serialised_on_session
    def viewer_comment_thread():
        """Reply to a listed item, set its review status, or delete a reply.

          action='reply'        annot_idx (the item), text, author
          action='status'       annot_idx (the item), state, author — replaces
                                the item's previous status; state 'None' clears
          action='delete_reply' annot_idx (the reply) — its own replies go too

        annot_idx is the raw /Annots position `_get_annotations` reports.  Each
        call is one undo step, like every other annotation mutation.
        """
        from pypdf.generic import NameObject as _N3
        data       = request.json or {}
        session    = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        page_id    = data.get('page_id', '')
        action     = str(data.get('action', ''))
        author     = str(data.get('author', '') or '').strip()[:200]
        text       = str(data.get('text', '') or '').strip()[:20000]
        state      = str(data.get('state', '') or '')
        try:    annot_idx = int(data.get('annot_idx', -1))
        except Exception: annot_idx = -1
        if action not in ('reply', 'status', 'delete_reply'):
            return jsonify({'error': 'Unknown action'}), 400
        if action == 'reply' and not text:
            return jsonify({'error': 'Empty reply', 'error_key': 'err.empty_reply'}), 400
        if action == 'status' and state not in _REVIEW_STATES:
            return jsonify({'error': 'Unknown status'}), 400
        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        try:
            reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
            writer = _pypdf.PdfWriter()
            writer.append(reader)
            page   = writer.pages[0]
            annots = page.get('/Annots')
            if hasattr(annots, 'get_object'):
                annots = annots.get_object()
            if not annots or annot_idx < 0 or annot_idx >= len(annots):
                return jsonify({'error': 'Annotation not found',
                                'error_key': 'err.comment_gone'}), 404
            target_ref = annots[annot_idx]
            target = target_ref.get_object() if hasattr(target_ref, 'get_object') else target_ref
            is_reply = target.get('/IRT') is not None
            # A thread hangs off an indirect object; a reply cannot be threaded
            # onto, and a delete_reply must name a reply.
            if (action == 'delete_reply') != is_reply or \
                    getattr(target_ref, 'idnum', None) is None:
                return jsonify({'error': 'Annotation not found',
                                'error_key': 'err.comment_gone'}), 404
            _annot_push_undo(session, page_id)

            if action == 'delete_reply':
                for p in sorted(_thread_positions(annots, annot_idx) + [annot_idx],
                                reverse=True):
                    del annots[p]
            else:
                rect = target.get('/Rect')
                if hasattr(rect, 'get_object'):
                    rect = rect.get_object()
                if action == 'status':
                    # One status per item: the new one replaces the old.
                    for p in sorted(_thread_positions(annots, annot_idx), reverse=True):
                        a = annots[p].get_object()
                        if _is_review_state(a) and _irt_idnum(a) == target_ref.idnum:
                            del annots[p]
                    if state != 'None':
                        annots.append(_make_thread_annot(
                            writer, target_ref, rect, author, state=state))
                else:
                    annots.append(_make_thread_annot(
                        writer, target_ref, rect, author, text=text))
                target[_N3('/M')] = _TS_mod(_pdf_date_now())

            out = io.BytesIO()
            writer.write(out)
            page_rec['pdf_bytes'] = out.getvalue()
            _recovery.mark_dirty(session, page_id)
            u, r = _annot_counts(session)
            return jsonify({
                'annotations': _get_annotations(page_rec['pdf_bytes']),
                'editable':    _get_editable_annotations(page_rec['pdf_bytes']),
                'undo_count':  u,
                'redo_count':  r,
            })
        except Exception as exc:
            import traceback; traceback.print_exc()
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/editable_annotations', methods=['POST'])
    def viewer_editable_annotations():
        """Enumerate all viewer-editable annotations on a page with geometry +
        style, so the frontend can draw selection hit-areas and lift-to-edit."""
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, _ = _pdf_bytes_from_session(session, data.get('page_id', ''))
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        return jsonify({'annotations': _get_editable_annotations(pdf_bytes)})

    @app.route('/api/viewer/stamp_image', methods=['POST'])
    def viewer_stamp_image():
        """Return a /Stamp annotation's embedded image as a data URL, so the
        frontend can lift it into an editable image draft."""
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        pdf_bytes, _ = _pdf_bytes_from_session(session, data.get('page_id', ''))
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        try:
            idx    = int(data.get('annot_idx', -1))
            reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
            annots = reader.pages[0].get('/Annots')
            if hasattr(annots, 'get_object'): annots = annots.get_object()
            ann = annots[idx].get_object()
            url = _stamp_image_data_url(ann)
            if not url:
                return jsonify({'error': 'No image found', 'error_key': 'err.no_image_found'}), 404
            return jsonify({'image': url})
        except Exception as exc:
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/delete_annotation', methods=['POST'])
    @_serialised_on_session
    def viewer_delete_annotation():
        """Delete the annotation at raw /Annots index *annot_idx* and re-render."""
        data       = request.json or {}
        session    = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        page_id    = data.get('page_id', '')
        try:    annot_idx = int(data.get('annot_idx', -1))
        except Exception: annot_idx = -1
        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        if not data.get('no_snapshot'):
            _annot_push_undo(session, page_id)
        try:
            reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
            writer = _pypdf.PdfWriter()
            writer.append(reader)
            page   = writer.pages[0]
            annots = page.get('/Annots')
            if hasattr(annots, 'get_object'):
                annots = annots.get_object()
            if not annots or annot_idx < 0 or annot_idx >= len(annots):
                return jsonify({'error': 'Annotation not found'}), 404
            # Its replies and status go too.  A lift re-commits them (they
            # travel on the draft); a real delete should not leave them behind.
            for p in sorted(_thread_positions(annots, annot_idx) + [annot_idx],
                            reverse=True):
                del annots[p]

            out = io.BytesIO()
            writer.write(out)
            page_rec['pdf_bytes'] = out.getvalue()
            thumb = _render_thumb_b64(page_rec['pdf_bytes'])
            if thumb:
                page_rec['thumbnail'] = thumb
            _recovery.mark_dirty(session, page_id)
            u, r = _annot_counts(session)
            return jsonify({
                'annotations': _get_annotations(page_rec['pdf_bytes']),
                'editable':    _get_editable_annotations(page_rec['pdf_bytes']),
                'thumbnail':   thumb,
                'undo_count':  u,
                'redo_count':  r,
            })
        except Exception as exc:
            import traceback; traceback.print_exc()
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/restyle_text_markup', methods=['POST'])
    @_serialised_on_session
    def viewer_restyle_text_markup():
        """Recolour a text-markup annotation and/or change its kind (Highlight /
        Underline / StrikeOut / Squiggly) IN PLACE — same object, same index,
        same thread — and redraw its appearance.  One undo step."""
        from pypdf.generic import NameObject, ArrayObject, FloatObject
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        page_id = data.get('page_id', '')
        try:    annot_idx = int(data.get('annot_idx', -1))
        except Exception: annot_idx = -1
        kind = data.get('kind')
        if kind is not None and kind not in _TEXT_MARKUP:
            return jsonify({'error': 'Unsupported markup kind'}), 400
        color = data.get('color')
        if color is not None:
            try:
                color = [max(0.0, min(1.0, float(c))) for c in color][:3]
                if len(color) != 3:
                    raise ValueError
            except Exception:
                return jsonify({'error': 'Bad colour'}), 400
        pdf_bytes, page_rec = _pdf_bytes_from_session(session, page_id)
        if not pdf_bytes:
            return jsonify({'error': 'Page not found'}), 404
        try:
            reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
            annots = reader.pages[0].get('/Annots')
            if hasattr(annots, 'get_object'):
                annots = annots.get_object()
            if not annots or annot_idx < 0 or annot_idx >= len(annots):
                return jsonify({'error': 'Annotation not found'}), 404
            if not _is_text_markup(annots[annot_idx].get_object()):
                return jsonify({'error': 'Not text markup'}), 400
        except Exception as exc:
            return jsonify({'error': str(exc)}), 500

        _annot_push_undo(session, page_id)
        try:
            writer = _pypdf.PdfWriter()
            writer.append(reader)
            annots = writer.pages[0].get('/Annots')
            if hasattr(annots, 'get_object'):
                annots = annots.get_object()
            ann = annots[annot_idx].get_object()
            cur_kind = str(ann.get('/Subtype', '')).lstrip('/')
            new_kind = kind or cur_kind
            # A kind change with no explicit colour takes that kind's default
            # (a yellow strikeout reads as a highlight).
            if color is None:
                color = (_read_color_arr(ann.get('/C')) if new_kind == cur_kind
                         else _TEXT_MARKUP_DEFAULT_RGB[new_kind])
            quads = _quads_from_annot(ann)
            ann[NameObject('/Subtype')] = NameObject('/' + new_kind)
            ann[NameObject('/C')] = ArrayObject([FloatObject(c) for c in color])
            ann[NameObject('/PWKind')] = NameObject('/TextMarkup')
            ann[NameObject('/M')] = _pypdf.generic.TextStringObject(_pdf_date_now())
            ann[NameObject('/Rect')] = ArrayObject([FloatObject(v) for v in
                _generate_text_markup_ap(ann, new_kind, quads, color, writer)])

            out = io.BytesIO()
            writer.write(out)
            page_rec['pdf_bytes'] = out.getvalue()
            thumb = _render_thumb_b64(page_rec['pdf_bytes'])
            if thumb:
                page_rec['thumbnail'] = thumb
            _recovery.mark_dirty(session, page_id)
            u, r = _annot_counts(session)
            return jsonify({
                'annotations': _get_annotations(page_rec['pdf_bytes']),
                'editable':    _get_editable_annotations(page_rec['pdf_bytes']),
                'thumbnail':   thumb,
                'undo_count':  u,
                'redo_count':  r,
            })
        except Exception as exc:
            import traceback; traceback.print_exc()
            return jsonify({'error': str(exc)}), 500

    @app.route('/api/viewer/undo', methods=['POST'])
    @_serialised_on_session
    def viewer_undo():
        session = sessions.get((request.json or {}).get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        return jsonify(_annot_history_payload(session, _annot_apply(session, redo=False)))

    @app.route('/api/viewer/redo', methods=['POST'])
    @_serialised_on_session
    def viewer_redo():
        session = sessions.get((request.json or {}).get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        return jsonify(_annot_history_payload(session, _annot_apply(session, redo=True)))
