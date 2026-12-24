"""Finding text on a page, in its annotations and in OCR words."""
import io
import threading
from array import array
from contextlib import contextmanager
import logging
import pypdf as _pypdf
from pdf.ocr_utils import _NATIVE_LOCK
from pdf.page_geometry import (_page_crop_origin, _raw_rect_to_display,
                               _rotation_and_raw_dims_of)
from pdf.page_text import (_SCANNED_CHAR_THRESHOLD, _get_ocr_words_cached,
                           _ocr_source_words_for_mixed)

logger = logging.getLogger(__name__)


def _search_ocr_words(words, query):
    """Search *query* in a list of OCR word dicts (text, x, y, w, h).

    Words are sorted into reading order and concatenated with spaces so that
    multi-word queries (including cross-line phrases) match correctly.

    Returns a list of {x, y, w, h} bounding boxes in PDF user-space.
    """
    if not words or not query:
        return []

    # Sort reading order: top of page first (largest y+h), then left-to-right.
    # Group approximate lines with a 5-point bucket so slight baseline
    # variations don't scramble left-right ordering within a line.
    sorted_words = sorted(words, key=lambda w: (-round((w['y'] + w['h']) / 5), w['x']))

    # Build concatenated text and record each word's char span
    spans = []   # (start, end, word_dict)
    text  = ''
    for w in sorted_words:
        if text:
            text += ' '
        start = len(text)
        text += w['text']
        spans.append((start, len(text), w))

    q_lower    = query.lower()
    text_lower = text.lower()
    matches    = []
    pos        = 0

    while True:
        idx = text_lower.find(q_lower, pos)
        if idx == -1:
            break
        end_idx = idx + len(query)

        hit_words = [w for (ws, we, w) in spans if we > idx and ws < end_idx]
        if hit_words:
            x0 = min(w['x']           for w in hit_words)
            y0 = min(w['y']           for w in hit_words)
            x1 = max(w['x'] + w['w'] for w in hit_words)
            y1 = max(w['y'] + w['h'] for w in hit_words)
            matches.append({'x': x0, 'y': y0, 'w': x1 - x0, 'h': y1 - y0})

        pos = idx + 1

    return matches


class PageIndex:
    """What searching one page needs, read once and kept while its bytes are the
    same: its text, whether it is a scan, and the text of its notes.  Character
    boxes and the crop origin are read for a page that has a match, or for all
    of them when there is time (`ahead`).

    Before v3.7 every search opened every page up to five times, so each pause
    in typing cost seconds on a long document."""

    def __init__(self, pdf_bytes, query=None, ahead=False):
        self.pdf_bytes = pdf_bytes
        self._boxes = self._frame = self._notes = None
        with _NATIVE_LOCK, _textpage(pdf_bytes) as (page, textpage):
            self.n_chars = textpage.count_chars()
            self.text = textpage.get_text_range()
            self._has_notes = _has_notes(page)
            self._rotation = _rotation_and_raw_dims_of(page)
            if ahead or (query and query.lower() in self.text.lower()):
                self._boxes = _read_boxes(textpage, self.n_chars)
        if ahead:
            self.frame

    @property
    def is_scan(self):
        return (self.n_chars < _SCANNED_CHAR_THRESHOLD
                or sum(1 for c in self.text if not c.isspace()) < _SCANNED_CHAR_THRESHOLD)

    @property
    def frame(self):
        if self._frame is None:
            self._frame = self._rotation + _page_crop_origin(self.pdf_bytes)
        return self._frame

    def find(self, query):
        """A {x, y, w, h} for every occurrence, in PDF user space (y=0 at the
        bottom)."""
        q_lower, text_lower = query.lower(), self.text.lower()
        idx, matches = text_lower.find(q_lower), []
        if idx == -1:
            return matches
        if self._boxes is None:
            with _NATIVE_LOCK, _textpage(self.pdf_bytes) as (_page, textpage):
                self._boxes = _read_boxes(textpage, self.n_chars)
        while idx != -1 and idx + len(query) <= self.n_chars:
            valid = []
            for ci in range(idx, idx + len(query)):
                x1, y1, x2, y2 = self._boxes[ci * 4:ci * 4 + 4]
                # Zero-area and origin-anchored boxes are whitespace artefacts.
                if x2 > x1 and y2 > y1 and not (x1 == 0 and y1 == 0):
                    valid.append((x1, y1, x2, y2))
            if valid:
                x0 = min(b[0] for b in valid)
                y0 = min(b[1] for b in valid)
                matches.append({'x': x0, 'y': y0,
                                'w': max(b[2] for b in valid) - x0,
                                'h': max(b[3] for b in valid) - y0})
            idx = text_lower.find(q_lower, idx + 1)
        return matches

    def find_in_notes(self, query):
        if not self._has_notes:
            return []
        if self._notes is None:
            self._notes = _note_texts(self.pdf_bytes)
        q_norm = ' '.join(query.split()).lower()
        if not any(q_norm in note for note in self._notes):
            return []
        return _annot_text_match_rects(self.pdf_bytes, query)


@contextmanager
def _textpage(pdf_bytes):
    """(page, textpage) of a one-page PDF.  The caller holds _NATIVE_LOCK."""
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        page = doc[0]
        yield page, page.get_textpage()
    finally:
        doc.close()


def _read_boxes(textpage, n_chars):
    """Every character's box, four numbers each; all zero when it has none."""
    boxes = array('d')
    for ci in range(n_chars):
        try:
            boxes.extend(textpage.get_charbox(ci))
        except Exception:
            boxes.extend((0.0, 0.0, 0.0, 0.0))
    return boxes


def _has_notes(page):
    """Whether the page has a sticky note or a text box, which is rare enough
    that parsing every page with pypdf to find out was most of a search."""
    import pypdfium2.raw as pdfium_c
    try:
        for i in range(pdfium_c.FPDFPage_GetAnnotCount(page.raw)):
            annot = pdfium_c.FPDFPage_GetAnnot(page.raw, i)
            if not annot:
                continue
            kind = pdfium_c.FPDFAnnot_GetSubtype(annot)
            pdfium_c.FPDFPage_CloseAnnot(annot)
            if kind in (pdfium_c.FPDF_ANNOT_TEXT, pdfium_c.FPDF_ANNOT_FREETEXT):
                return True
        return False
    except Exception as exc:
        logger.info(f'[search] could not list annotations: {exc}')
        return True          # look the slow way rather than miss one


def _note_texts(pdf_bytes):
    """The /Contents of every note and text box, spaces collapsed, lower case."""
    out = []
    try:
        for ref in _pypdf.PdfReader(io.BytesIO(pdf_bytes)).pages[0].get('/Annots') or []:
            annot = ref.get_object()
            if annot.get('/Subtype') in ('/Text', '/FreeText'):
                out.append(' '.join(str(annot.get('/Contents') or '').split()).lower())
    except Exception as exc:
        logger.info(f'[search] could not read note text: {exc}')
    return out


class SearchIndex:
    """A document's PageIndexes, and which search is the newest: a slower, older
    one stops instead of making the newest wait."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pages = {}
        self.newest = None

    def page(self, page_rec, query=None, ahead=False):
        found = self.pages.get(page_rec['id'])
        if found is None or found.pdf_bytes is not page_rec['pdf_bytes']:
            found = self.pages[page_rec['id']] = PageIndex(page_rec['pdf_bytes'], query, ahead)
        return found

    def size(self):
        return sum(len(p.text) + 8 * len(p._boxes or ()) for p in list(self.pages.values()))


def prepare(session):
    """Read the pages ahead of the first search, which is nearly all of its cost.
    Gives way to a search at the next page."""
    index = session.setdefault('_search_cache', SearchIndex())
    newest = index.newest
    with index.lock:
        for page_rec in list(session['pages']):
            if index.newest is not newest:
                return
            index.page(page_rec, ahead=True)


def search_document(session, query):
    """[{page_idx, page_id, rects}] for every page with a match, in the frame the
    viewer draws in; None when a newer search has taken over."""
    index = session.setdefault('_search_cache', SearchIndex())
    me = index.newest = object()
    results = []
    with index.lock:
        pages = list(session['pages'])
        ids = {p['id'] for p in pages}
        index.pages = {k: v for k, v in index.pages.items() if k in ids}
        for idx, page_rec in enumerate(pages):
            if index.newest is not me:
                return None
            page = index.page(page_rec, query)
            # An edited scan: search the native edits AND the untouched scanned
            # words, read from the original scan.  Checked first so a small edit
            # can't send the page to OCR of the current picture, which still
            # shows the replaced text under its covers.
            src_words = _ocr_source_words_for_mixed(session, page_rec)
            if src_words:
                rects = page.find(query) + _search_ocr_words(src_words, query)
            elif page.is_scan:
                rects = _search_ocr_words(
                    _get_ocr_words_cached(session, page_rec['id'], page.pdf_bytes), query)
            else:
                rects = page.find(query)
            rects = rects + page.find_in_notes(query)
            if not rects:
                continue
            rotate, raw_W, raw_H, off_x, off_y = page.frame
            if rotate or off_x or off_y:
                rects = [_raw_rect_to_display(r, rotate, raw_W, raw_H, off_x, off_y)
                         for r in rects]
            results.append({'page_idx': idx, 'page_id': page_rec['id'], 'rects': rects})
    return results


def _search_ap_text(pdf_bytes, query):
    """Char-box search like PageIndex.find, but whitespace-tolerant: any run of
    whitespace in the extracted text (including the line breaks pdfium emits
    at a FreeText appearance's soft wraps) matches a single space in the
    query, so a phrase broken across wrapped lines is still found.

    Returns one {x, y, w, h} union rect per occurrence, in PDF user-space."""
    import pypdfium2 as pdfium
    q_norm = ' '.join(query.split()).lower()
    if not q_norm:
        return []
    with _NATIVE_LOCK:
        doc = pdfium.PdfDocument(pdf_bytes)
        try:
            page      = doc[0]
            textpage  = page.get_textpage()
            n_chars   = textpage.count_chars()
            full_text = textpage.get_text_range()
            char_boxes = []
            for ci in range(n_chars):
                try:
                    char_boxes.append(textpage.get_charbox(ci))
                except Exception:
                    char_boxes.append(None)
        finally:
            doc.close()

    # Whitespace-collapsed text plus a map back to original char indices.
    norm    = []     # (lower_char, orig_idx or None for collapsed whitespace)
    prev_ws = True   # drops leading whitespace too
    for ci in range(min(len(full_text), len(char_boxes))):
        ch = full_text[ci]
        if ch.isspace():
            if not prev_ws:
                norm.append((' ', None))
            prev_ws = True
        else:
            norm.append((ch.lower(), ci))
            prev_ws = False
    norm_text = ''.join(c for c, _ in norm)

    matches, start = [], 0
    while True:
        idx = norm_text.find(q_norm, start)
        if idx == -1:
            break
        idxs  = [oi for (_, oi) in norm[idx:idx + len(q_norm)] if oi is not None]
        boxes = [char_boxes[i] for i in idxs if char_boxes[i] is not None]
        valid = [b for b in boxes if b[2] > b[0] and b[3] > b[1]
                 and not (b[0] == 0 and b[1] == 0)]
        if valid:
            x0 = min(b[0] for b in valid)
            y0 = min(b[1] for b in valid)
            x1 = max(b[2] for b in valid)
            y1 = max(b[3] for b in valid)
            matches.append({'x': x0, 'y': y0, 'w': x1 - x0, 'h': y1 - y0})
        start = idx + 1
    return matches


def _annot_text_match_rects(pdf_bytes, query):
    """Search annotation text, returning the tightest highlight rects available.

    FreeText annotation text is drawn by the annotation's /AP /N appearance
    stream — pdfium bakes it into the rendered page image, but the regular
    page textpage never sees it, so PageIndex cannot position matches
    inside the box.  To get real char positions we build a synthetic copy of
    the page whose CONTENT is just the matching annotations' /AP /N form
    XObjects, each mapped onto its annotation /Rect with the standard
    appearance→rect transform (PDF 32000-1 §12.5.5).  A pdfium textpage over
    that synthetic page then yields char boxes directly in page user-space.

    • /FreeText — one char-accurate rect per occurrence; falls back to the
      whole annotation /Rect when the appearance cannot be searched (missing
      /AP, foreign-producer quirks, match present in /Contents only).
    • /FreeText marked /PWKind /Markup (the Text tool's page markup) is
      included: its text is visible on the page but lives only in the
      annotation, so this is the only way search can reach it.
    • /Text (sticky note) — the note text is not drawn on the page, so the
      icon's /Rect is returned, as before.

    Returns a list of {x, y, w, h, annotation: True} rects in PDF user-space.
    """
    from pypdf.generic import (ArrayObject, DecodedStreamObject,
                               DictionaryObject, FloatObject, NameObject)

    def _norm(s):
        return ' '.join(str(s or '').split()).lower()

    q_norm = _norm(query)
    if not q_norm:
        return []

    rects = []
    try:
        reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
        if not reader.pages:
            return rects
        page   = reader.pages[0]
        annots = page.get('/Annots')
        if annots is None:
            return rects
        if hasattr(annots, 'get_object'):
            annots = annots.get_object()
    except Exception:
        return rects

    # Pass 1 — annotations whose /Contents contains the query.
    free_hits = []   # [(ann_obj, whole-box rect)] for /FreeText
    for ref in annots:
        try:
            ann = ref.get_object() if hasattr(ref, 'get_object') else ref
            subtype = str(ann.get('/Subtype', ''))
            if subtype not in ('/Text', '/FreeText'):
                continue
            if q_norm not in _norm(ann.get('/Contents', '')):
                continue
            rect = ann.get('/Rect')
            if hasattr(rect, 'get_object'):
                rect = rect.get_object()
            rv = [float(v) for v in rect]
            if len(rv) < 4:
                continue
            x0, x1 = sorted((rv[0], rv[2]))
            y0, y1 = sorted((rv[1], rv[3]))
            box = {'x': x0, 'y': y0, 'w': x1 - x0, 'h': y1 - y0,
                   'annotation': True}
            if subtype == '/Text':
                rects.append(box)   # note text is not on the page — icon box
            else:
                free_hits.append((ann, box))
        except Exception:
            continue
    if not free_hits:
        return rects

    # Pass 2 — synthetic page drawing only the matching /AP /N appearances.
    # Pure-pypdf work; the pdfium pass inside _search_ap_text takes the lock.
    word_rects = []
    try:
        writer = _pypdf.PdfWriter()
        mb     = [float(v) for v in page.mediabox]
        wpage  = writer.add_blank_page(width=mb[2] - mb[0],
                                       height=mb[3] - mb[1])
        wpage[NameObject('/MediaBox')] = ArrayObject(
            [FloatObject(v) for v in mb])

        xobjs, ops = DictionaryObject(), []
        for k, (ann, box) in enumerate(free_hits):
            try:
                ap = ann.get('/AP')
                if hasattr(ap, 'get_object'):
                    ap = ap.get_object()
                n_obj = (ap or {}).get('/N')
                if hasattr(n_obj, 'get_object'):
                    n_obj = n_obj.get_object()
                bbox = n_obj.get('/BBox') if n_obj is not None else None
                if hasattr(bbox, 'get_object'):
                    bbox = bbox.get_object()
                if not bbox or len(bbox) < 4:
                    continue
                bx  = [float(v) for v in bbox]
                mtx = n_obj.get('/Matrix')
                if hasattr(mtx, 'get_object'):
                    mtx = mtx.get_object()
                m = [float(v) for v in mtx] if mtx else [1, 0, 0, 1, 0, 0]

                # §12.5.5: BBox corners through /Matrix → bounds → fit /Rect
                corners = [(bx[0], bx[1]), (bx[2], bx[1]),
                           (bx[2], bx[3]), (bx[0], bx[3])]
                txs = [m[0]*x + m[2]*y + m[4] for x, y in corners]
                tys = [m[1]*x + m[3]*y + m[5] for x, y in corners]
                tw, th = max(txs) - min(txs), max(tys) - min(tys)
                sx = box['w'] / tw if tw > 1e-6 else 1.0
                sy = box['h'] / th if th > 1e-6 else 1.0
                ex = box['x'] - min(txs) * sx
                ey = box['y'] - min(tys) * sy

                cloned = n_obj.clone(writer)
                xobjs[NameObject(f'/PWAP{k}')] = cloned.indirect_reference
                ops.append(f'q {sx:.6f} 0 0 {sy:.6f} {ex:.4f} {ey:.4f} cm '
                           f'/PWAP{k} Do Q')
            except Exception:
                continue

        if ops:
            content = DecodedStreamObject()
            content.set_data('\n'.join(ops).encode('latin-1'))
            wpage[NameObject('/Contents')]  = writer._add_object(content)
            wpage[NameObject('/Resources')] = DictionaryObject(
                {NameObject('/XObject'): xobjs})
            buf = io.BytesIO()
            writer.write(buf)
            word_rects = _search_ap_text(buf.getvalue(), query)
    except Exception:
        logger.exception('[ANNOT-SEARCH] appearance-stream search failed; '
                         'falling back to whole-box highlights')
        word_rects = []

    # Assign each char-accurate rect to the annotation containing its centre;
    # annotations that got none keep the whole-box fallback.
    matched = [[] for _ in free_hits]
    for r in word_rects:
        cx, cy = r['x'] + r['w'] / 2, r['y'] + r['h'] / 2
        for i, (_, box) in enumerate(free_hits):
            if (box['x'] <= cx <= box['x'] + box['w'] and
                    box['y'] <= cy <= box['y'] + box['h']):
                matched[i].append({**r, 'annotation': True})
                break
    for i, (_, box) in enumerate(free_hits):
        rects.extend(matched[i] or [box])
    return rects
