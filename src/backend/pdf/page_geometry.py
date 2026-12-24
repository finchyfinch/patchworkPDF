"""Moving coordinates between a page's own frame and what the viewer shows
(rotation, crop box)."""
import io
import pypdf as _pypdf
from pdf.ocr_utils import _NATIVE_LOCK


def _page_dims(pdf_bytes):
    """Return (width, height) of page 0 in PDF points (rounded), or None."""
    import pypdfium2 as pdfium
    try:
        with _NATIVE_LOCK:
            doc = pdfium.PdfDocument(pdf_bytes)
            try:
                page = doc[0]
                return (round(page.get_width(), 1), round(page.get_height(), 1))
            finally:
                doc.close()
    except Exception:
        return None


def _page_rotation_and_raw_dims(pdf_bytes):
    """Return (rotate, raw_W, raw_H) for page 0.

    rotate is the page /Rotate in {0,90,180,270}.  raw_W/raw_H are the
    *unrotated* content-space dimensions — the frame in which pdfium's
    get_charbox() and ocr_utils' word boxes live.  pdfium reports get_width/
    get_height() in the *display* (post-rotation) frame, so for 90/270 the raw
    dims are the display dims swapped.  Returns (0, None, None) on failure.
    """
    import pypdfium2 as pdfium
    try:
        with _NATIVE_LOCK:
            doc = pdfium.PdfDocument(pdf_bytes)
            try:
                return _rotation_and_raw_dims_of(doc[0])
            finally:
                doc.close()
    except Exception:
        return 0, None, None


def _rotation_and_raw_dims_of(page):
    """The same for an open pdfium page.  The caller holds _NATIVE_LOCK."""
    rot    = int(page.get_rotation()) % 360
    dw, dh = page.get_width(), page.get_height()   # display dims
    return (rot, dh, dw) if rot in (90, 270) else (rot, dw, dh)


def _page_crop_origin(pdf_bytes):
    """Return (off_x, off_y) — the page's CropBox lower-left corner in PDF user
    space, i.e. how far the VISIBLE page is displaced from the coordinate origin.

    Everything the viewer draws is measured from the top-left of the rendered
    raster, and pdfium renders the CropBox — but every coordinate the PDF itself
    carries (an annotation /Rect, a pdfium charbox, an OCR word box) is in
    absolute user space.  On the overwhelming majority of pages CropBox ==
    MediaBox and this is (0, 0), which is why the two frames were conflated for
    so long.  On a cropped page the difference is exactly this offset, and
    leaving it out displaces everything the viewer reads or writes — see
    tests/test_crop_coords.py.

    Returns (0.0, 0.0) on failure, which is the historical behaviour.
    """
    try:
        cb = _pypdf.PdfReader(io.BytesIO(pdf_bytes)).pages[0].cropbox
        return float(cb.left), float(cb.bottom)
    except Exception:
        return 0.0, 0.0


def _page_display_frame(pdf_bytes):
    """Return (rotate, raw_W, raw_H, off_x, off_y) — everything needed to move a
    coordinate between absolute PDF user space and the viewer's display frame.

    This is _page_rotation_and_raw_dims plus the CropBox origin; prefer it at any
    site that converts geometry, so the offset cannot be forgotten again.
    """
    rotate, raw_W, raw_H = _page_rotation_and_raw_dims(pdf_bytes)
    off_x, off_y = _page_crop_origin(pdf_bytes)
    return rotate, raw_W, raw_H, off_x, off_y


def _raw_rect_to_display(rect, rotate, raw_W, raw_H, off_x=0.0, off_y=0.0):
    """Map a rect dict (keys x,y,w,h; bottom-left, y-up) from raw content space
    to the displayed (post-/Rotate) frame that pdfium renders and the viewer
    measures the page in.  Other keys (e.g. 'c') are preserved.

    The viewer's pdfToDisplay applies only a y-flip + scale (no rotation), so
    char/word/search boxes — which pdfium and OCR produce in the raw frame —
    must be rotated here or they land in the wrong place on rotated pages.

    Two steps, in this order:
      1. translate absolute user space → CropBox-relative (off_x/off_y from
         _page_crop_origin).  This is what makes the rotation step below legal:
         it works within an extent of raw_W x raw_H anchored at (0, 0), which is
         only the page's real frame once the CropBox origin has been removed.
      2. rotate.

    Identity for an unrotated page whose CropBox starts at the origin — i.e.
    almost every page, which is why omitting step 1 went unnoticed.
    """
    if off_x or off_y:
        rect = dict(rect)
        rect['x'] = rect['x'] - off_x
        rect['y'] = rect['y'] - off_y
    if not rotate or raw_W is None:
        return rect
    x, y, w, h = rect['x'], rect['y'], rect['w'], rect['h']
    if rotate == 90:
        nx, ny, nw, nh = y, raw_W - (x + w), h, w
    elif rotate == 180:
        nx, ny, nw, nh = raw_W - (x + w), raw_H - (y + h), w, h
    elif rotate == 270:
        nx, ny, nw, nh = raw_H - (y + h), x, h, w
    else:
        return rect
    out = dict(rect)
    out['x'], out['y'], out['w'], out['h'] = nx, ny, nw, nh
    return out


def _display_rect_to_raw(rect, rotate, raw_W, raw_H, off_x=0.0, off_y=0.0):
    """Inverse of _raw_rect_to_display: map a rect dict (x,y,w,h; bottom-left,
    y-up) from the displayed (post-/Rotate) frame the viewer draws in back to raw
    content space.  Used when writing user-drawn annotations: the frontend works
    purely in the display frame, but a /Rect is interpreted in raw user space and
    re-rotated by /Rotate at render time, so it must be un-rotated here.

    The two steps of _raw_rect_to_display, inverted and in the opposite order:
      1. un-rotate, via the forward transform with the inverse rotation, run in
         the display frame (whose dims are the raw dims swapped for 90/270).
         No offset is passed to that call — it must not translate twice.
      2. translate CropBox-relative → absolute user space.

    Identity for an unrotated page whose CropBox starts at the origin.
    """
    if rotate and raw_W is not None:
        inv = (360 - rotate) % 360
        if rotate in (90, 270):
            rect = _raw_rect_to_display(rect, inv, raw_H, raw_W)
        else:
            rect = _raw_rect_to_display(rect, inv, raw_W, raw_H)
    if off_x or off_y:
        rect = dict(rect)
        rect['x'] = rect['x'] + off_x
        rect['y'] = rect['y'] + off_y
    return rect


def _xform_pdf_rect(rv, fn, rotate, raw_W, raw_H, off_x=0.0, off_y=0.0):
    """Apply a rect-dict transform (fn = _raw_rect_to_display or
    _display_rect_to_raw) to a PDF /Rect-style array [x0,y0,x1,y1] (y-up),
    returning a new [x0,y0,x1,y1].  Identity for an unrotated page with no
    CropBox offset, or for short arrays."""
    if (not rotate and not off_x and not off_y) or rv is None or len(rv) < 4:
        return rv
    if raw_W is None and rotate:
        return rv
    x0, y0, x1, y1 = float(rv[0]), float(rv[1]), float(rv[2]), float(rv[3])
    d = fn({'x': min(x0, x1), 'y': min(y0, y1),
            'w': abs(x1 - x0), 'h': abs(y1 - y0)}, rotate, raw_W, raw_H,
           off_x, off_y)
    return [d['x'], d['y'], d['x'] + d['w'], d['y'] + d['h']]


def _xform_pdf_points(pts, fn, rotate, raw_W, raw_H, off_x=0.0, off_y=0.0):
    """Apply a rect-dict transform to a flat list of points [x1,y1,x2,y2,...]
    (y-up), transforming each (x,y) independently so endpoint order/orientation
    is preserved (e.g. line direction, arrowhead end).  Identity for an unrotated
    page with no CropBox offset."""
    if (not rotate and not off_x and not off_y) or not pts:
        return pts
    if raw_W is None and rotate:
        return pts
    out = []
    for i in range(0, len(pts) - 1, 2):
        d = fn({'x': float(pts[i]), 'y': float(pts[i + 1]), 'w': 0.0, 'h': 0.0},
               rotate, raw_W, raw_H, off_x, off_y)
        out += [d['x'], d['y']]
    return out


def _display_page_size(rotate, raw_W, raw_H):
    """Display (post-/Rotate) page size from the raw dims.  Mirrors pdfium's
    rotation-aware get_width()/get_height()."""
    if raw_W is None or raw_H is None:
        return None, None
    if rotate in (90, 270):
        return raw_H, raw_W
    return raw_W, raw_H


def _field_rect_to_display(field, rotate, raw_W, raw_H, off_x, off_y):
    """Return a COPY of a form-field dict with its x1/y1/x2/y2 moved from
    absolute PDF user space into the viewer's display frame, and `page_h` set to
    the DISPLAY page height.

    form_utils stores widget geometry straight off the `/Rect` — absolute user
    space — alongside `page_h` taken from the MEDIABOX.  The viewer renders the
    CropBox and maps with `x1 * s` / `(page_h - y2) * s`, so on a cropped page a
    field was displaced by (CropBox.left, MediaBox.height - CropBox.top) and on a
    rotated page `page_h` was the wrong axis entirely.  On the 400x400 page
    cropped to (50,80)-(350,300) in tests/test_form_field_coords.py that put the
    widget at y=250 on a 220pt-tall page — off the page and unreachable.

    The stored dict is deliberately NOT mutated: it stays in absolute user
    space, which is what form_utils reads and writes (and what Save bakes).
    """
    out = dict(field)
    rv = _xform_pdf_rect(
        [field.get('x1', 0.0), field.get('y1', 0.0),
         field.get('x2', 0.0), field.get('y2', 0.0)],
        _raw_rect_to_display, rotate, raw_W, raw_H, off_x, off_y)
    out['x1'], out['y1'], out['x2'], out['y2'] = (
        min(rv[0], rv[2]), min(rv[1], rv[3]),
        max(rv[0], rv[2]), max(rv[1], rv[3]))
    _dw, dh = _display_page_size(rotate, raw_W, raw_H)
    if dh:
        out['page_h'] = dh
    return out


def _field_rect_to_raw(field, rotate, raw_W, raw_H, off_x, off_y):
    """Inverse of _field_rect_to_display: a COPY with x1/y1/x2/y2 moved from the
    viewer's display frame back into absolute PDF user space, which is what
    form_utils.add_field_to_page_pdf writes into the widget `/Rect`."""
    out = dict(field)
    rv = _xform_pdf_rect(
        [field.get('x1', 0.0), field.get('y1', 0.0),
         field.get('x2', 0.0), field.get('y2', 0.0)],
        _display_rect_to_raw, rotate, raw_W, raw_H, off_x, off_y)
    out['x1'], out['y1'], out['x2'], out['y2'] = (
        min(rv[0], rv[2]), min(rv[1], rv[3]),
        max(rv[0], rv[2]), max(rv[1], rv[3]))
    out.pop('page_h', None)      # display-frame value; never store it
    return out
