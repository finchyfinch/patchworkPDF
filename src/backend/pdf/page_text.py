"""The words on a page, native or read by OCR, and which of them still count
after edits."""
import logging
from pdf import ocr_utils as _ocr_utils
from pdf import pdf_core as _pdf_core
from pdf.ocr_utils import _NATIVE_LOCK
from pdf.page_geometry import _page_dims

logger = logging.getLogger(__name__)


# Pages with fewer than this many non-whitespace native characters are treated
# as scanned (image-only) and will be processed with OCR for search/selection.
_SCANNED_CHAR_THRESHOLD = 5


def _get_page_chars(pdf_bytes):
    """Return per-character text with bounding boxes for text selection.
    Coordinates are in PDF user-space (y=0 at bottom)."""
    logger.debug('chars: entry')
    import pypdfium2 as pdfium
    with _NATIVE_LOCK:
        logger.debug('chars: creating PdfDocument')
        doc = pdfium.PdfDocument(pdf_bytes)
        logger.debug('chars: PdfDocument created')
        try:
            logger.debug('chars: getting page 0')
            page      = doc[0]
            logger.debug('chars: getting textpage')
            textpage  = page.get_textpage()
            n_chars   = textpage.count_chars()
            logger.debug(f'chars: {n_chars} chars found')
            full_text = textpage.get_text_range() if n_chars > 0 else ''
            # Tight per-glyph boxes with pdfium's giant-em-square / zero-size
            # bboxes repaired from the pen origin.  Without this, fonts like the
            # Type3 font in docs/edit_problem.pdf report every glyph as a huge box
            # blanketing the page, so an area-select marquee would "hit" nearly
            # every character (see pdf_core.corrected_char_boxes).
            cboxes = _pdf_core.corrected_char_boxes(textpage)
            chars = []
            for ci in range(n_chars):
                try:
                    x1, y1, x2, y2, _eff = cboxes[ci]
                    if x2 > x1 and y2 > y1 and not (x1 == 0 and y1 == 0):
                        c = full_text[ci] if ci < len(full_text) else ''
                        chars.append({'c': c, 'x': x1, 'y': y1, 'w': x2 - x1, 'h': y2 - y1})
                except Exception:
                    continue
            logger.debug(f'chars: done, returning {len(chars)} chars')
            return chars
        finally:
            logger.debug('chars: closing doc')
            doc.close()
            logger.debug('chars: doc closed')


def _page_text_lines(pdf_bytes):
    """Group a page's native characters into text lines.

    Returns a list of {text, x, y_top, height} in PDF user space (y=0 at the
    bottom), in reading order.  `height` is the median glyph height on the line —
    a good proxy for font size.  Returns [] for image-only (scanned) pages.
    """
    import pypdfium2 as pdfium
    with _NATIVE_LOCK:
        doc = pdfium.PdfDocument(pdf_bytes)
        try:
            page = doc[0]
            tp   = page.get_textpage()
            n    = tp.count_chars()
            if n == 0:
                return []
            full = tp.get_text_range()
            # Group chars into lines by vertical box OVERLAP (robust to the mixed
            # glyph heights — caps, dot leaders, sub-baseline hyphen runs — that a
            # plain baseline test wrongly splits).  Chars are processed in reading
            # order so text (and its spaces) is preserved without re-sorting.
            lines, cur, lo, hi = [], None, None, None
            for i in range(n):
                c = full[i] if i < len(full) else ''
                if c in ('\r', '\n'):
                    if cur:
                        lines.append(cur); cur = None
                    continue
                try:
                    x1, y1, x2, y2 = tp.get_charbox(i)
                except Exception:
                    x1 = y1 = x2 = y2 = 0.0
                rec = {'c': c, 'x1': x1, 'x2': x2, 'y1': y1, 'y2': y2,
                       'h': (y2 - y1) if y2 > y1 else 0.0}
                if cur is None:
                    cur, lo, hi = [rec], y1, y2
                    continue
                overlap = min(hi, y2) - max(lo, y1)
                small   = min(hi - lo, y2 - y1) or 1.0
                if y2 > y1 and overlap > 0.3 * small:
                    cur.append(rec); lo, hi = min(lo, y1), max(hi, y2)
                elif y2 <= y1:           # degenerate box (e.g. space) — keep on line
                    cur.append(rec)
                else:
                    lines.append(cur); cur, lo, hi = [rec], y1, y2
            if cur:
                lines.append(cur)

            out = []
            for ln in lines:
                text = ''.join(r['c'] for r in ln).strip()
                if not text:
                    continue
                glyphs = [r for r in ln if r['h'] > 0 and not r['c'].isspace()]
                if not glyphs:
                    continue
                xs    = [r['x1'] for r in glyphs]
                tops  = [r['y2'] for r in glyphs]
                hs    = sorted(r['h'] for r in glyphs)
                med_h = hs[len(hs) // 2]
                out.append({'text': text, 'x': min(xs),
                            'y_top': max(tops), 'height': med_h})
            return out
        finally:
            doc.close()


def _is_scanned_page(pdf_bytes):
    """Return True if the page has too few native characters to be searchable."""
    logger.debug('is_scanned: entry')
    import pypdfium2 as pdfium
    with _NATIVE_LOCK:
        logger.debug('is_scanned: creating PdfDocument')
        doc = pdfium.PdfDocument(pdf_bytes)
        logger.debug('is_scanned: PdfDocument created')
        try:
            page     = doc[0]
            textpage = page.get_textpage()
            n_chars  = textpage.count_chars()
            logger.debug(f'is_scanned: {n_chars} chars')
            if n_chars < _SCANNED_CHAR_THRESHOLD:
                return True
            text   = textpage.get_text_range()
            non_ws = sum(1 for c in text if not c.isspace())
            result = non_ws < _SCANNED_CHAR_THRESHOLD
            logger.debug(f'is_scanned: done, result={result}')
            return result
        finally:
            logger.debug('is_scanned: closing doc')
            doc.close()
            logger.debug('is_scanned: doc closed')


def _get_ocr_words_cached(session, page_id, pdf_bytes, progress_cb=None):
    """Return OCR word boxes for *page_id*, running OCR and caching on first call.
    *progress_cb* drives the loading overlay only on the (slow) first call; a
    cache hit returns instantly and reports nothing."""
    cache = session.setdefault('_ocr_cache', {})
    if page_id not in cache:
        cache[page_id] = _ocr_utils.ocr_page_words(pdf_bytes, progress_cb=progress_cb)
    return cache[page_id]


def _drop_covered_words(words, covered_bboxes):
    """Drop OCR words that sit under an edited/redacted (covered) region, so a
    replaced original doesn't stay selectable/searchable.  Mirrors the editor's
    _filter_covered_text_items overlap test: fraction of the COVER box overlapped
    by the word, thresholded at 0.4 (editor GHOST_OVERLAP_THRESH)."""
    if not words or not covered_bboxes:
        return words
    THRESH = 0.4
    kept = []
    for w in words:
        wx1, wy1 = w['x'], w['y']
        wx2, wy2 = w['x'] + w['w'], w['y'] + w['h']
        covered = False
        for b in covered_bboxes:
            pad = 2.0
            bx1 = float(b.get('x', 0)) - pad
            by1 = float(b.get('y', 0)) - pad
            bx2 = float(b.get('x2', b.get('x', 0))) + pad
            by2 = float(b.get('y2', b.get('y', 0))) + pad
            bw  = max(bx2 - bx1, 1.0)
            bh  = max(by2 - by1, 1.0)
            ox  = max(0.0, min(wx2, bx2) - max(wx1, bx1))
            oy  = max(0.0, min(wy2, by2) - max(wy1, by1))
            if (ox * oy) / (bw * bh) >= THRESH:
                covered = True
                break
        if not covered:
            kept.append(w)
    return kept


def _drop_words_in_regions(words, regions):
    """Drop OCR words whose centre lies inside a row/area-edit footprint
    (page_rec['merge_regions']): the scanned words there were replaced by one
    native block, and must not stay selectable underneath it."""
    if not words or not regions:
        return words
    kept = []
    for w in words:
        cx, cy = w['x'] + w['w'] / 2.0, w['y'] + w['h'] / 2.0
        if not any(min(r[0], r[2]) <= cx <= max(r[0], r[2]) and
                   min(r[1], r[3]) <= cy <= max(r[1], r[3]) for r in regions):
            kept.append(w)
    return kept


def _drop_words_under_chars(words, chars, frac=0.5):
    """Drop OCR words that are mostly covered by native character boxes.

    On a MIXED page (a scan with native edits drawn into it) the raster shows
    the edits too, so OCR reads each edited word a second time and a selection
    would copy it twice.  The native chars are the better copy — exact text,
    exact boxes — so the OCR duplicate goes."""
    if not words or not chars:
        return words
    kept = []
    for w in words:
        wx1, wy1 = w['x'], w['y']
        wx2, wy2 = w['x'] + w['w'], w['y'] + w['h']
        area = max(w['w'] * w['h'], 1e-6)
        covered = 0.0
        for c in chars:
            ox = min(wx2, c['x'] + c['w']) - max(wx1, c['x'])
            if ox <= 0:
                continue
            oy = min(wy2, c['y'] + c['h']) - max(wy1, c['y'])
            if oy > 0:
                covered += ox * oy
        if covered / area < frac:
            kept.append(w)
    return kept


def _block_row_pitch(items, band):
    """Median distance between successive rows' tops among *items* (text runs
    in PDF y-up), or None for a single row.  Rows are clustered by top edge:
    a jump larger than *band* starts a new one."""
    tops = sorted((float(t['y2']) for t in items), reverse=True)
    rows = [[tops[0]]] if tops else []
    for y in tops[1:]:
        if rows[-1][-1] - y > band:
            rows.append([y])
        else:
            rows[-1].append(y)
    if len(rows) < 2:
        return None
    means = [sum(r) / len(r) for r in rows]
    gaps = sorted(means[i] - means[i + 1] for i in range(len(means) - 1))
    return gaps[len(gaps) // 2]


def _block_rows(items, band):
    """*items* grouped into rows by top edge (top of the page first)."""
    rows = []
    for t in sorted(items, key=lambda t: -float(t['y2'])):
        for r in rows:
            if abs(float(r[0]['y2']) - float(t['y2'])) <= band:
                r.append(t)
                break
        else:
            rows.append([t])
    return rows


def _block_alignment(items, band, em):
    """('left' | 'right' | 'center', anchor_x or None) for a row/area edit.

    Read from the rows the user replaced: whichever of their left edges, right
    edges or centres line up.  A table header like "Line Amount / Excl. VAT"
    shares its right edge; "Unit Price / Excl. VAT" its centre.  OCR boxes
    jitter by a point or two, so the tightest edge wins if it is within the
    tolerance — with a small bias to left, so a justified paragraph (both
    edges aligned) or ragged text stays left.  One row gives nothing to
    compare, so it stays left, anchored where its first word was.
    """
    rows = _block_rows(items, band)
    if len(rows) < 2:
        return 'left', None
    lefts   = [min(float(t['x'])  for t in r) for r in rows]
    rights  = [max(float(t['x2']) for t in r) for r in rows]
    centres = [(l + r) / 2.0 for l, r in zip(lefts, rights)]
    tol = max(2.0, em * 0.3)
    spread = lambda v: max(v) - min(v)
    cands = [(spread(lefts), 0.0, 'left', None),
             (spread(rights), 0.5, 'right', max(rights)),
             (spread(centres), 0.5, 'center', sum(centres) / len(centres))]
    raw, _bias, align, anchor = min(cands, key=lambda c: c[0] + c[1])
    if raw > tol:
        return 'left', None
    return align, anchor


_MIXED_CACHE = {}          # sha1(page bytes) -> bool
_MIXED_CACHE_MAX = 256


def _is_mixed_scan(pdf_bytes):
    """Cached editor.is_mixed_scan_page — the Pointer and text selection ask on
    every page they load, and the answer only changes when the bytes do."""
    import hashlib
    key = hashlib.sha1(pdf_bytes).digest()
    hit = _MIXED_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        from routes.editor import is_mixed_scan_page
        res = bool(is_mixed_scan_page(pdf_bytes))
    except Exception:
        res = False
    if len(_MIXED_CACHE) >= _MIXED_CACHE_MAX:
        _MIXED_CACHE.clear()
    _MIXED_CACHE[key] = res
    return res


def _ocr_source_words_for_mixed(session, page_rec, progress_cb=None):
    """For a scanned page that has been edited into a mixed scan+native page,
    return OCR word boxes from the PRISTINE scan (page_rec['ocr_source_bytes']),
    with words under edited/redacted regions removed.

    Returns [] when the page isn't an edited scan, or when a geometry change
    (e.g. a crop) means the source coordinates would no longer line up with the
    current page.  Mirrors the editor's _extract_text_and_graphics merge so the
    viewer can still select/search untouched scanned text on a page it now sees
    as 'native' because some native text was injected."""
    src = page_rec.get('ocr_source_bytes')
    cur = page_rec.get('pdf_bytes')
    if not src or src == cur:
        return []
    # Crop/geometry guard: source-OCR coordinates only align if the page box is
    # unchanged.  Skip the merge otherwise rather than place boxes wrongly.
    if _page_dims(src) != _page_dims(cur):
        logger.info("[OCR_MIX] skipping source-OCR merge for %s: page geometry changed",
                    page_rec.get('id'))
        return []
    words = _get_ocr_words_cached(session, page_rec['id'] + '::ocrsrc', src,
                                  progress_cb=progress_cb)
    words = _drop_covered_words(words, page_rec.get('covered_text_bboxes'))
    return _drop_words_in_regions(words, page_rec.get('merge_regions'))
