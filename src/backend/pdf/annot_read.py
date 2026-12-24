"""Reading annotations, their comment threads and links out of a page."""
import io
import pypdf as _pypdf
import uuid
from pdf import measure as _measure
from pdf.annot_appearance import (_SHAPE_MAX_POINTS, _read_color_arr, _TEXT_MARKUP_DEFAULT_RGB,
                                  _callout_geometry_raw, _clean_points, _is_review_stamp,
                                  _is_text_markup, _line_end_names, _listed_stamp,
                                  _quads_from_annot, _raw_quads_to_display)
from pdf.page_geometry import (_page_display_frame, _raw_rect_to_display, _xform_pdf_points,
                               _xform_pdf_rect)


# Review markups other than comments.  They are listed in the Comments panel so
# a reviewer's highlight or cloud is not invisible there, but they are NOT
# comments: they carry no `idx` and the overlay gives them no popup — the viewer
# edits them by lift-to-draft (_get_editable_annotations) instead.  Stamps are
# left out on purpose: the viewer writes one for every inserted image and
# signature, which are content, not review.
_LISTED_MARKUP = ('/Square', '/Circle', '/Polygon', '/PolyLine', '/Line',
                  '/Highlight', '/Underline', '/StrikeOut', '/Squiggly',
                  '/Ink', '/Caret')


def _is_callout(ann):
    """A FreeText callout: a text box with a leader line (/IT /FreeTextCallout)."""
    return (str(ann.get('/Subtype', '')) == '/FreeText'
            and str(ann.get('/IT', '')) == '/FreeTextCallout')


def _freetext_is_markup(ann):
    """FreeText that is page markup (listed, no popup, NO comment index)
    rather than a comment: the Text tool's (/PWKind /Markup) and every callout
    -- ours or another producer's.  A callout taking the comment path would have
    its appearance regenerated as a plain box and lose its leader line.  All
    three index-basis sites use this, so they cannot disagree."""
    return (str(ann.get('/PWKind', '')) == '/Markup') or _is_callout(ann)


def _line_kind(ann):
    """'line' | 'arrow' | 'darrow' for a /Line annotation, from its /LE."""
    le = ann.get('/LE')
    if hasattr(le, 'get_object'):
        le = le.get_object()
    le = list(le or [])
    heads = sum(1 for e in le[:2] if 'Arrow' in str(e))
    return 'darrow' if heads == 2 else 'arrow' if heads == 1 else 'line'


# ── Review threads: author, dates, replies and status ─────────────────────────
# A reply is the standard PDF shape — a /Text annotation whose /IRT ("in reply
# to") points at the annotation it answers — so a thread written here reads as
# a thread in Acrobat, and one written there reads as a thread here.  A review
# STATUS is the same thing plus /StateModel /Review and /State.  Both carry an
# empty appearance so pdfium never draws them as note icons on the page.
_REVIEW_STATES = ('Accepted', 'Rejected', 'Cancelled', 'Completed', 'None')


def _TS_mod(value):
    from pypdf.generic import TextStringObject
    return TextStringObject(value)


def _pdf_date_now():
    """Now, as a PDF date string: D:YYYYMMDDHHmmSS+HH'mm'."""
    import datetime as _dt
    now = _dt.datetime.now().astimezone()
    off = now.utcoffset() or _dt.timedelta(0)
    mins = int(off.total_seconds() // 60)
    sign = '+' if mins >= 0 else '-'
    mins = abs(mins)
    return now.strftime('D:%Y%m%d%H%M%S') + f"{sign}{mins // 60:02d}'{mins % 60:02d}'"


def _iso_from_pdf_date(value):
    """A PDF date string → ISO 8601 (with offset when the PDF gives one), or
    None.  Only the year is mandatory in a PDF date; everything else defaults."""
    import re
    import datetime as _dt
    m = re.match(r"^(?:D:)?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?"
                 r"(?:([Zz+\-])(\d{2})?'?(\d{2})?'?)?", str(value or '').strip())
    if not m:
        return None
    try:
        y = int(m.group(1))
        mo, d = int(m.group(2) or 1), int(m.group(3) or 1)
        hh, mi, ss = int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0)
        tz = None
        if m.group(7):
            if m.group(7) in 'Zz':
                tz = _dt.timezone.utc
            else:
                delta = _dt.timedelta(hours=int(m.group(8) or 0),
                                      minutes=int(m.group(9) or 0))
                tz = _dt.timezone(delta if m.group(7) == '+' else -delta)
        return _dt.datetime(y, mo, d, hh, mi, ss, tzinfo=tz).isoformat()
    except (ValueError, OverflowError):
        return None


def _pdf_date_from_iso(value):
    """ISO 8601 → PDF date string, or None if it does not parse."""
    import datetime as _dt
    try:
        t = _dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        return t.strftime('D:%Y%m%d%H%M%S')
    mins = int(t.utcoffset().total_seconds() // 60)
    sign = '+' if mins >= 0 else '-'
    mins = abs(mins)
    return t.strftime('D:%Y%m%d%H%M%S') + f"{sign}{mins // 60:02d}'{mins % 60:02d}'"


def _ann_dates(ann):
    """(created_iso, modified_iso) for an annotation dictionary."""
    return (_iso_from_pdf_date(ann.get('/CreationDate')),
            _iso_from_pdf_date(ann.get('/M')))


def _irt_idnum(ann):
    """The object number an annotation replies to, or None."""
    irt = ann.get('/IRT')
    return getattr(irt, 'idnum', None)


def _is_review_state(ann):
    return str(ann.get('/StateModel', '')) == '/Review' and ann.get('/State') is not None


def _thread_positions(annots, root_pos):
    """/Annots positions of every reply (and status) under the annotation at
    root_pos — replies to replies included.  Empty for a direct object, which
    nothing can reply to."""
    root = annots[root_pos]
    want = {getattr(root, 'idnum', None)} - {None}
    found = []
    changed = True
    while changed and want:
        changed = False
        for pos, ref in enumerate(annots):
            if pos in found or pos == root_pos:
                continue
            ann = ref.get_object() if hasattr(ref, 'get_object') else ref
            if _irt_idnum(ann) in want:
                found.append(pos)
                idn = getattr(ref, 'idnum', None)
                if idn is not None:
                    want.add(idn)
                changed = True
    return sorted(found)


def _thread_of(annots, root_pos):
    """(replies, status) for the annotation at root_pos.  replies is oldest
    first; status is the most recent Review state, or None."""
    replies, status = [], None
    for pos in _thread_positions(annots, root_pos):
        ref = annots[pos]
        ann = ref.get_object() if hasattr(ref, 'get_object') else ref
        created, modified = _ann_dates(ann)
        item = {'annot_idx': pos,
                'author':   str(ann.get('/T', '') or '').strip(),
                'created':  created, 'modified': modified}
        if _is_review_state(ann):
            item['state'] = str(ann.get('/State')).lstrip('/')
            if status is None or (item['modified'] or item['created'] or '') >= \
                    (status['modified'] or status['created'] or ''):
                status = item
        elif str(ann.get('/StateModel', '')):
            continue                       # e.g. Acrobat's Marked/Unmarked ticks
        else:
            item['text'] = str(ann.get('/Contents', '') or '').strip()
            replies.append(item)
    replies.sort(key=lambda r: r['created'] or r['modified'] or '')
    return replies, status


def _make_thread_annot(writer, parent_ref, rect, author, text='', state=None,
                       created=None, modified=None):
    """A reply (or, with *state*, a Review status) to *parent_ref*."""
    from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                               FloatObject, NumberObject, BooleanObject,
                               TextStringObject, DecodedStreamObject)
    rv = [float(v) for v in rect]
    annot = DictionaryObject({
        NameObject('/Type'):     NameObject('/Annot'),
        NameObject('/Subtype'):  NameObject('/Text'),
        NameObject('/Rect'):     ArrayObject([FloatObject(v) for v in rv]),
        NameObject('/Contents'): TextStringObject(text),
        NameObject('/T'):        TextStringObject(author),
        NameObject('/IRT'):      parent_ref,
        NameObject('/RT'):       NameObject('/R'),
        NameObject('/Open'):     BooleanObject(False),
        NameObject('/F'):        NumberObject(4),
        NameObject('/NM'):       TextStringObject(uuid.uuid4().hex),
        NameObject('/CreationDate'): TextStringObject(
            _pdf_date_from_iso(created) or _pdf_date_now()),
        NameObject('/M'):        TextStringObject(
            _pdf_date_from_iso(modified) or _pdf_date_now()),
    })
    if state:
        annot[NameObject('/StateModel')] = NameObject('/Review')
        annot[NameObject('/State')] = NameObject('/' + state)
    # Empty appearance: pdfium generates an icon for a /Text with no /AP, and a
    # reply must not show up on the page as a second note.
    xo = DecodedStreamObject()
    xo.set_data(b'')
    xo[NameObject('/Type')] = NameObject('/XObject')
    xo[NameObject('/Subtype')] = NameObject('/Form')
    xo[NameObject('/BBox')] = ArrayObject([FloatObject(0), FloatObject(0),
                                           FloatObject(max(1.0, rv[2] - rv[0])),
                                           FloatObject(max(1.0, rv[3] - rv[1]))])
    annot[NameObject('/AP')] = writer._add_object(
        DictionaryObject({NameObject('/N'): writer._add_object(xo)}))
    return writer._add_object(annot)


def _get_annotations(pdf_bytes):
    """Everything the Comments panel lists for a single-page PDF.

    Comments — /Text (sticky note) and /FreeText — carry `idx`, their position
    among the page's comments, which is the index basis update_annotation uses.
    FreeText drawn with the Text tool (/PWKind /Markup) and the other review
    markups in _LISTED_MARKUP are returned with `markup: True` and `idx: None`.
    Replies and review statuses (anything with /IRT) are never top-level: they
    ride on the item they answer, as `replies` and `status`.  Every entry also
    carries `annot_idx` (its raw /Annots position, what the thread routes take),
    `created` and `modified` (ISO 8601, or None).
    Coordinates are in the viewer display frame (y=0 at bottom)."""
    result = []
    try:
        reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
        if not reader.pages:
            return result
        page = reader.pages[0]
        annots = page.get('/Annots')
        if not annots:
            return result
        if hasattr(annots, 'get_object'):
            annots = annots.get_object()
        # Annotation /Rects live in raw content space; the viewer overlay draws
        # in the displayed (post-/Rotate) frame, so map raw→display here.
        rotate, raw_W, raw_H, off_x, off_y = _page_display_frame(pdf_bytes)
        editable_idx = 0
        for pos, ref in enumerate(annots):
            try:
                ann = ref.get_object() if hasattr(ref, 'get_object') else ref
                subtype = str(ann.get('/Subtype', ''))
                if ann.get('/IRT') is not None:
                    continue                # a reply/status: rides on its parent
                if ann.get('/PWFill') is not None:
                    continue                # a tick or date typed onto a form
                if subtype in ('/Text', '/FreeText'):
                    # FreeText drawn with the "Text" tool is page markup, not a
                    # comment: it is listed, but has no popup and no comment
                    # index.  Comments (sticky notes, the Add-comment box, and
                    # FreeText from other producers) have no marker.
                    markup = (subtype == '/FreeText' and _freetext_is_markup(ann))
                elif subtype in _LISTED_MARKUP or _listed_stamp(ann):
                    markup = True
                else:
                    continue
                rect = ann.get('/Rect')
                if rect is None:
                    continue
                if hasattr(rect, 'get_object'):
                    rect = rect.get_object()
                rv = [float(v) for v in rect]
                if len(rv) < 4:
                    continue
                # FreeText: prefer /IC (interior/fill color), fall back to /C
                # (border), then to the text colour in /DA.
                if subtype == '/FreeText':
                    color = (_read_color_arr(ann.get('/IC')) or
                             _read_color_arr(ann.get('/C')) or
                             _parse_da_style(str(ann.get('/DA', '') or ''))[1])
                else:
                    color = _read_color_arr(ann.get('/C')) or [1.0, 0.92, 0.0]
                xywh = _raw_rect_to_display(
                    {'x': min(rv[0], rv[2]), 'y': min(rv[1], rv[3]),
                     'w': abs(rv[2] - rv[0]), 'h': abs(rv[3] - rv[1])},
                    rotate, raw_W, raw_H, off_x, off_y)
                created, modified = _ann_dates(ann)
                replies, status = _thread_of(annots, pos)
                entry = {
                    'idx':     None if markup else editable_idx,
                    'annot_idx': pos,
                    'created': created,
                    'modified': modified,
                    'replies': replies,
                    'status':  status,
                    'x':       xywh['x'],
                    'y':       xywh['y'],
                    'w':       xywh['w'],
                    'h':       xywh['h'],
                    'text':    str(ann.get('/Contents', '') or '').strip(),
                    'author':  str(ann.get('/T', '') or '').strip(),
                    'color':   color,
                    'subtype': subtype.lstrip('/'),
                    'markup':  markup,
                }
                if subtype == '/Line':
                    entry['kind'] = _line_kind(ann)
                if _is_callout(ann):
                    entry['kind'] = 'callout'
                if subtype == '/Polygon':
                    entry['kind'] = ('cloud' if str(ann.get('/IT', '')) == '/PolygonCloud'
                                     else 'polygon')
                if subtype == '/Ink' and str(ann.get('/PWKind', '')) == '/Highlighter':
                    entry['kind'] = 'highlighter'
                if subtype == '/Stamp':
                    entry['kind'] = 'stamp'
                    if not entry['text']:
                        nm = str(ann.get('/Name', '') or '').lstrip('/')
                        entry['text'] = nm
                if _measure.read(ann):
                    entry['kind'] = 'measure'
                result.append(entry)
                if not markup:
                    editable_idx += 1
            except Exception:
                continue
    except Exception:
        pass
    return result


# ── Link annotations (clickable URLs) ────────────────────────────────────────
# Schemes we are willing to hand to the OS.  A /URI action can name anything the
# producer likes — `file:`, `javascript:`, `ms-search:` — and the shell handlers
# these end up in will happily resolve it, so this is an allow-list rather than
# a list of things to strip.  Everything not on it simply gets no hit area,
# which is also the honest answer: the viewer cannot follow it.
_LINK_SCHEMES = ('http://', 'https://', 'mailto:')

# Long enough for any real link; short enough that a pathological /URI cannot be
# used to push megabytes through the page payload.
_LINK_URI_MAX = 2048


def _normalize_link_uri(raw):
    """A raw /URI value → a URL we will open, or None if we won't touch it."""
    try:
        uri = str(raw or '').strip()
    except Exception:
        return None
    if not uri or len(uri) > _LINK_URI_MAX:
        return None
    # Control characters are either producer sloppiness or an attempt to hide a
    # second line from the scheme check.  Either way, not a link we follow.
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in uri):
        return None
    # Word and older Acrobat write typed links as bare hostnames, with no
    # scheme at all.  Every viewer treats those as https.
    if uri.lower().startswith('www.'):
        uri = 'https://' + uri
    if not uri.lower().startswith(_LINK_SCHEMES):
        return None
    return uri


def _link_uri_of(ann):
    """The URL a /Link annotation points at, or None for one we don't follow.

    Only /URI actions qualify.  A /GoTo (or a bare /Dest) is a jump inside this
    document: real, but not a browser link, and giving it a hit area that opens
    nothing would be worse than leaving it alone."""
    action = ann.get('/A')
    if action is None:
        return None
    if hasattr(action, 'get_object'):
        action = action.get_object()
    try:
        if str(action.get('/S', '')) != '/URI':
            return None
        uri = action.get('/URI')
    except AttributeError:
        return None
    if hasattr(uri, 'get_object'):
        uri = uri.get_object()
    return _normalize_link_uri(uri)


def _get_links(pdf_bytes):
    """Extract followable /Link annotations from a single-page PDF.

    Returns dicts in the same frame as _get_annotations — display (post-/Rotate)
    coordinates, PDF user space with y=0 at the bottom — so the viewer's existing
    pdfToDisplay math places them without a second convention to get wrong.

    `idx` is the position in THIS list, not in /Annots.  /api/viewer/open_link
    re-derives the list from the same function and indexes it the same way, so
    the page never names a URL: it names a link, and the document says where
    that link goes.
    """
    result = []
    try:
        reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
        if not reader.pages:
            return result
        annots = reader.pages[0].get('/Annots')
        if not annots:
            return result
        if hasattr(annots, 'get_object'):
            annots = annots.get_object()
        # Resolve the display frame lazily — it costs a pdfium open under
        # _NATIVE_LOCK, and the overwhelming majority of pages have no link at all.
        rotate = raw_W = raw_H = None
        off_x = off_y = 0.0
        for ref in annots:
            try:
                ann = ref.get_object() if hasattr(ref, 'get_object') else ref
                if str(ann.get('/Subtype', '')) != '/Link':
                    continue
                url = _link_uri_of(ann)
                if not url:
                    continue
                rect = ann.get('/Rect')
                if rect is None:
                    continue
                if hasattr(rect, 'get_object'):
                    rect = rect.get_object()
                rv = [float(v) for v in rect]
                if len(rv) < 4:
                    continue
                # /Rect corners are not required to be ordered.
                x1, x2 = sorted((rv[0], rv[2]))
                y1, y2 = sorted((rv[1], rv[3]))
                if x2 - x1 <= 0 or y2 - y1 <= 0:
                    continue
                if rotate is None:
                    rotate, raw_W, raw_H, off_x, off_y = _page_display_frame(pdf_bytes)
                xywh = _raw_rect_to_display(
                    {'x': x1, 'y': y1, 'w': x2 - x1, 'h': y2 - y1},
                    rotate, raw_W, raw_H, off_x, off_y)
                result.append({
                    'idx': len(result),
                    'x':   xywh['x'],
                    'y':   xywh['y'],
                    'w':   xywh['w'],
                    'h':   xywh['h'],
                    'url': url,
                })
            except Exception:
                continue
    except Exception:
        pass
    return result


def _parse_da_style(da):
    """Parse a FreeText /DA string → (font_size, text_color[r,g,b])."""
    import re
    size, color = 11.0, [0.0, 0.0, 0.0]
    m = re.search(r'([\d.]+)\s+Tf', da or '')
    if m:
        try: size = float(m.group(1))
        except ValueError: pass
    m = re.search(r'([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+rg', da or '')
    if m:
        color = [float(m.group(1)), float(m.group(2)), float(m.group(3))]
    else:
        m = re.search(r'(?:^|\s)([\d.]+)\s+g\b', da or '')
        if m:
            g = float(m.group(1)); color = [g, g, g]
    return size, color


def _annot_edit_info(ann, idx):
    """_drawn_edit_info, with the tool that made the item where that was one of
    the measuring or form-filling ones."""
    info = _drawn_edit_info(ann, idx)
    if info:
        mark = str(ann.get('/PWFill', '')).lstrip('/').lower()
        scale = _measure.read(ann)
        if mark in ('tick', 'cross', 'date'):
            info['tool'] = mark
        elif scale and info['tool'] in ('line', 'polygon'):
            info.update({'tool': 'measure', 'measure': scale})
    return info


def _drawn_edit_info(ann, idx):
    """Parse a single annotation into a draft-rebuildable dict, or None if the
    viewer doesn't support editing it.  annot_idx is the raw /Annots position."""
    subtype = str(ann.get('/Subtype', ''))
    rect = ann.get('/Rect')
    if hasattr(rect, 'get_object'):
        rect = rect.get_object()
    try:
        rv = [float(v) for v in rect] if rect else None
    except Exception:
        rv = None

    # Border width from /BS /W (default 1 when a colour is present, else 0)
    bs = ann.get('/BS')
    if hasattr(bs, 'get_object'):
        bs = bs.get_object()
    border_w = None
    if bs is not None:
        try: border_w = float(bs.get('/W', 1.0))
        except Exception: border_w = None

    # Dash style from /BS /S + /D. We only ever write two patterns
    # (dashed = [3w,3w], dotted = [w,2w]); classify foreign dashes by whether
    # the on-length is short relative to the stroke width.
    border_style = 'solid'
    if bs is not None:
        try:
            if str(bs.get('/S', '')) == '/D':
                darr = bs.get('/D')
                if hasattr(darr, 'get_object'): darr = darr.get_object()
                on = float(darr[0]) if darr else 3.0
                w  = border_w if border_w and border_w > 0 else 1.0
                border_style = 'dotted' if on <= w * 1.5 else 'dashed'
        except Exception:
            pass

    border_color = _read_color_arr(ann.get('/C'))
    fill_color   = _read_color_arr(ann.get('/IC'))

    def _pwrect():
        v = ann.get('/PWRect')
        if hasattr(v, 'get_object'): v = v.get_object()
        try:
            f = [float(x) for x in v]
            return f if len(f) >= 4 else None
        except Exception:
            return None

    base = {'annot_idx': idx, 'subtype': subtype.lstrip('/'),
            'border_color': border_color,
            'border_width': border_w if border_w is not None else (1.0 if border_color else 0.0),
            'border_style': border_style,
            'fill_color': fill_color,
            'text': str(ann.get('/Contents', '') or ''),
            'author': str(ann.get('/T', '') or '')}

    if subtype == '/FreeText':
        import re as _re
        da = str(ann.get('/DA', '') or '')
        size, tcolor = _parse_da_style(da)
        fm = _re.search(r'/(\S+)\s+[\d.]+\s+Tf', da)
        font = fm.group(1) if fm else 'Helvetica'
        if _is_callout(ann):
            box, tip = _callout_geometry_raw(ann)
            if box is not None and tip is not None:
                base.update({'tool': 'callout', 'rect': box, 'tip': list(tip),
                             'text_color': tcolor, 'font_size': size,
                             'font': font, 'is_comment': False})
                return base
        base.update({'tool': 'text', 'rect': rv, 'text_color': tcolor,
                     'font_size': size, 'font': font,
                     'is_comment': not _freetext_is_markup(ann)})
        return base
    if subtype in ('/Square', '/Circle'):
        base.update({'tool': 'rect' if subtype == '/Square' else 'ellipse',
                     'rect': _pwrect() or rv})
        return base
    if subtype in ('/Polygon', '/PolyLine'):
        cloudy = (str(ann.get('/IT', '')) == '/PolygonCloud')
        if subtype == '/Polygon' and (_pwrect() is not None or ann.get('/Vertices') is None):
            # The rectangle cloud: a Rectangle in Cloud style.
            base.update({'tool': 'rect', 'rect': _pwrect() or rv,
                         'border_style': 'cloud', 'fill_color': None})
            return base
        verts = ann.get('/Vertices')
        if hasattr(verts, 'get_object'): verts = verts.get_object()
        flat = _clean_points(verts, _SHAPE_MAX_POINTS)
        if len(flat) < 4:
            return None
        base.update({'tool': 'polygon', 'closed': subtype == '/Polygon',
                     'vertices': flat, 'rect': rv,
                     'line_ends': _line_end_names(ann.get('/LE')),
                     'border_style': 'cloud' if cloudy else base['border_style']})
        return base
    if subtype == '/Ink':
        il = ann.get('/InkList')
        if hasattr(il, 'get_object'): il = il.get_object()
        strokes = []
        for st in (il or []):
            if hasattr(st, 'get_object'): st = st.get_object()
            f = _clean_points(st, _SHAPE_MAX_POINTS)
            if f:
                strokes.append(f)
        if not strokes:
            return None
        ca = ann.get('/CA')
        try:    ca = float(ca) if ca is not None else 1.0
        except Exception: ca = 1.0
        base.update({'tool': 'pen', 'strokes': strokes, 'rect': rv,
                     'highlighter': str(ann.get('/PWKind', '')) == '/Highlighter' or ca < 0.9})
        return base
    if subtype == '/Line':
        # v3.5: ONE Line tool with a style per end.  Before, a start-only arrow
        # had its endpoints FLIPPED to lift as the end-headed Arrow tool; with
        # per-end styles that is unnecessary and would scramble the ends.
        L = ann.get('/L')
        if hasattr(L, 'get_object'): L = L.get_object()
        try: line = [float(v) for v in L][:4]
        except Exception: line = None
        ends = _line_end_names(ann.get('/LE'))
        base.update({'tool': 'line', 'line': line, 'line_ends': ends,
                     'arrow': ends[1] != 'none', 'arrow_start': ends[0] != 'none'})
        return base
    if _is_text_markup(ann):
        kind = subtype.lstrip('/')
        base.update({'tool': 'textmarkup', 'markup_kind': kind, 'rect': rv,
                     'quads': _quads_from_annot(ann),
                     'border_color': border_color
                                     or _TEXT_MARKUP_DEFAULT_RGB.get(kind)})
        return base
    if subtype == '/Highlight':
        base.update({'tool': 'highlight', 'rect': rv,
                     'border_color': border_color or _read_color_arr(ann.get('/C'))})
        return base
    if subtype == '/Text':
        base.update({'tool': 'sticky', 'rect': rv})
        return base
    if _is_review_stamp(ann):
        base.update({'tool': 'stamp', 'rect': rv, 'stamp': {
            'key':   str(ann.get('/PWStampKey', '') or 'custom'),
            'label': str(ann.get('/PWStampLabel', '') or ''),
            'sub':   str(ann.get('/PWStampSub', '') or ''),
            'color': border_color or [0.12, 0.55, 0.23]}})
        return base
    if subtype == '/Stamp':
        # Geometry only — the image bytes are fetched on demand at lift time
        # (via /api/viewer/stamp_image) to keep editable payloads light.
        base.update({'tool': 'image', 'rect': rv})
        return base
    return None


def _get_editable_annotations(pdf_bytes):
    """Enumerate every viewer-editable annotation with geometry + style so the
    frontend can draw selection hit-areas and rebuild a draft (lift-to-edit)."""
    out = []
    try:
        reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
        if not reader.pages:
            return out
        annots = reader.pages[0].get('/Annots')
        if not annots:
            return out
        if hasattr(annots, 'get_object'):
            annots = annots.get_object()
        # Geometry from _annot_edit_info is in raw content space; the frontend
        # draws hit-areas and lifted drafts in the displayed (post-/Rotate)
        # frame, so map raw→display (identity for /Rotate 0).
        rotate, raw_W, raw_H, off_x, off_y = _page_display_frame(pdf_bytes)
        for i, ref in enumerate(annots):
            try:
                ann = ref.get_object() if hasattr(ref, 'get_object') else ref
                if ann.get('/IRT') is not None:
                    continue                # replies are not objects on the page
                info = _annot_edit_info(ann, i)
                if info and (info.get('rect') is not None or info.get('line') is not None):
                    # Lifting deletes the annotation (and, with it, its thread)
                    # and re-commits a new one, so the thread has to travel with
                    # the draft or moving a shape would silently drop its replies.
                    info['created'] = _ann_dates(ann)[0]
                    replies, status = _thread_of(annots, i)
                    info['replies'] = [
                        {k: r.get(k) for k in ('text', 'author', 'created', 'modified')}
                        for r in replies]
                    if status:
                        info['replies'].append(
                            {k: status.get(k) for k in ('state', 'author', 'created', 'modified')})
                    # NB: not `if rotate` — a cropped page needs the translation
                    # even when it is not rotated.  The transforms are a no-op
                    # when there is nothing to do.
                    if rotate or off_x or off_y:
                        if info.get('vertices') is not None:
                            info['vertices'] = _xform_pdf_points(
                                info['vertices'], _raw_rect_to_display,
                                rotate, raw_W, raw_H, off_x, off_y)
                        if info.get('strokes') is not None:
                            info['strokes'] = [_xform_pdf_points(
                                st, _raw_rect_to_display, rotate, raw_W, raw_H,
                                off_x, off_y) for st in info['strokes']]
                    if info.get('tip') is not None and (rotate or off_x or off_y):
                        info['tip'] = _xform_pdf_points(
                            info['tip'], _raw_rect_to_display,
                            rotate, raw_W, raw_H, off_x, off_y)
                    if info.get('quads') is not None:
                        info['quads'] = _raw_quads_to_display(
                            info['quads'], rotate, raw_W, raw_H, off_x, off_y)
                    if rotate or off_x or off_y:
                        if info.get('rect') is not None:
                            info['rect'] = _xform_pdf_rect(
                                info['rect'], _raw_rect_to_display,
                                rotate, raw_W, raw_H, off_x, off_y)
                        if info.get('line') is not None:
                            info['line'] = _xform_pdf_points(
                                info['line'], _raw_rect_to_display,
                                rotate, raw_W, raw_H, off_x, off_y)
                    out.append(info)
            except Exception:
                continue
    except Exception:
        pass
    return out
