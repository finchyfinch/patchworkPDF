"""Redacting and trimming pages of an open document: the page's bytes together
with everything the session keeps beside them (the untouched scan used for text
recognition, its form fields, the same picture listed on another page)."""
import logging

from bootstrap import recovery as _recovery
from pdf import erase as _erase
from pdf.page_geometry import _display_rect_to_raw, _xform_pdf_rect
from pdf.page_render import _render_thumb_b64

logger = logging.getLogger(__name__)


def raw_rect(frame, rect):
    """(x1, y1, x2, y2) in absolute user space for {x, y, x2, y2} as drawn in the
    viewer.  Right on every page, cropped and rotated ones included."""
    rv = _xform_pdf_rect([float(rect['x']), float(rect['y']),
                          float(rect['x2']), float(rect['y2'])],
                         _display_rect_to_raw, *frame)
    return (min(rv[0], rv[2]), min(rv[1], rv[3]), max(rv[0], rv[2]), max(rv[1], rv[3]))


def _without_fields(page_rec, rects, share):
    """Drop the session's record of form fields that lie under the boxes.  Save
    writes the values from there, so a redacted one would come back."""
    fields = page_rec.get('form_fields') or []
    kept = [f for f in fields
            if not _erase._touches((f['x1'], f['y1'], f['x2'], f['y2']), rects, share)]
    if len(kept) != len(fields):
        page_rec['form_fields'] = kept


def _set_bytes(session, page_rec, new_pdf):
    page_rec['pdf_bytes'] = new_pdf
    thumb = _render_thumb_b64(new_pdf)
    if thumb:
        page_rec['thumbnail'] = thumb
    _recovery.mark_dirty(session, page_rec['id'])


def _forget_copies(session, originals, done):
    """Pages split from one file can list a picture they never draw.  Take the
    untouched original out of those too, or it is still in the saved file."""
    if not originals:
        return
    for rec in session.get('pages', []):
        data = rec.get('pdf_bytes') or b''
        if rec['id'] in done or not any(n in data for n in originals):
            continue
        new = _erase.drop_undrawn(data)
        if new is not data:
            rec['pdf_bytes'] = new
            _recovery.mark_dirty(session, rec['id'])


def redact_pages(session, todo):
    """todo: [(page_rec, raw rects)].  The caller has pushed the undo step.
    Returns {'notes': removed comments, links and fields, 'flattened': pages that
    had to become a picture}."""
    notes = flattened = 0
    originals = set()
    for page_rec, rects in todo:
        before = page_rec['pdf_bytes']
        r = _erase.redact(before, rects)
        source = page_rec.get('ocr_source_bytes')
        if source:
            page_rec['ocr_source_bytes'] = (r if source == before
                                            else _erase.redact(source, rects)).pdf
        _without_fields(page_rec, rects, 0)
        _set_bytes(session, page_rec, r.pdf)
        notes += r.notes
        flattened += r.flattened
        originals |= r.originals
    _forget_copies(session, originals, {rec['id'] for rec, _ in todo})
    return {'notes': notes, 'flattened': flattened}


def trim_page(session, page_rec, new_pdf):
    """Take out what lies outside the crop box of *new_pdf*.  Returns
    (bytes, True when no text is left out there)."""
    from pdf.ocr_utils import _NATIVE_LOCK
    import io
    import pikepdf
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(new_pdf)) as pdf:
        x1, y1, x2, y2 = (float(v) for v in pdf.pages[0].cropbox)
    far = 1e5
    outside = [(-far, -far, x1, far), (x2, -far, far, far),
               (x1, -far, x2, y1), (x1, y2, x2, far)]
    r = _erase.erase(new_pdf, outside, colour=(1.0, 1.0, 1.0), shapes=True, notes=True,
                     least=.6)
    source = page_rec.get('ocr_source_bytes')
    if source:
        page_rec['ocr_source_bytes'] = None     # the reader sees the trimmed page now
    _without_fields(page_rec, outside, .6)
    _forget_copies(session, r.originals, {page_rec['id']})
    return r.pdf, not r.left
