"""The list of editable words: turning it to face the reader, and dropping words
that an edit or the native text already covers."""
import io
import logging
import pypdf as _pypdf

logger = logging.getLogger(__name__)


GHOST_OVERLAP_THRESH = 0.4


def _rot_pt_raw_to_display(x, y, rotate, raw_W, raw_H):
    """Map a point (y-up) from raw content space to the displayed (post-/Rotate)
    frame pdfium renders.  Exact inverse of apply_edits' display_to_raw()."""
    if rotate == 90:
        return y, raw_W - x
    if rotate == 180:
        return raw_W - x, raw_H - y
    if rotate == 270:
        return raw_H - y, x
    return x, y


def _orient_text_items_for_display(items, rotate, raw_W, raw_H):
    """Map each text item's coords from raw content space into the upright
    display frame.  Box corners are transformed and re-normalised; original_x/y
    track the new bottom-left.  Identity for /Rotate 0; non-text items pass
    through untouched."""
    if not rotate:
        return items
    out = []
    for it in items:
        if it.get('type') != 'text':
            out.append(it)
            continue
        n = dict(it)
        ax, ay = _rot_pt_raw_to_display(float(it['x']),  float(it['y']),  rotate, raw_W, raw_H)
        bx, by = _rot_pt_raw_to_display(float(it['x2']), float(it['y2']), rotate, raw_W, raw_H)
        n['x'],  n['y']  = min(ax, bx), min(ay, by)
        n['x2'], n['y2'] = max(ax, bx), max(ay, by)
        if 'original_x' in n: n['original_x'] = n['x']
        if 'original_y' in n: n['original_y'] = n['y']
        if 'baseline_y' in n:
            # box bottom ≈ baseline, less any descent OCR measured (upright frame)
            n['baseline_y'] = n['y'] + float(it.get('descent') or 0.0)
        # `size` is the ink height, measured along raw y.  A quarter turn swaps
        # the axes, so for text that reads upright on screen raw y is the run's
        # LENGTH: a "5" came through as 9.4pt (its width) and the panel showed
        # no usable size.  Re-measure it in the frame the user sees.
        if rotate in (90, 270) and 'size' in n:
            n['size'] = round(n['y2'] - n['y'], 3)
        out.append(n)
    return out


def _editor_display_orientation(pdf_bytes, page_h, text_items, page_top, page_left):
    """Orient extracted items + canvas origin for the editor on a rotated page.

    Returns (text_items, page_top, page_left).  On a rotated, uncropped page the
    items are mapped raw→display and the canvas origin is moved to the display
    frame (pageTop = display height, pageLeft = 0).  Unchanged for /Rotate 0 and
    for cropped pages (CropBox != MediaBox), which keep the existing behaviour."""
    try:
        pg = _pypdf.PdfReader(io.BytesIO(pdf_bytes)).pages[0]
        rotate = int(pg.get('/Rotate', 0)) % 360
        if not rotate:
            return text_items, page_top, page_left
        mb, cb = pg.mediabox, pg.cropbox
        cropped = (abs(float(cb.left)   - float(mb.left))   > 0.5 or
                   abs(float(cb.bottom) - float(mb.bottom)) > 0.5 or
                   abs(float(cb.width)  - float(mb.width))  > 0.5 or
                   abs(float(cb.height) - float(mb.height)) > 0.5)
        if cropped:
            logger.warning('[editor_rotate] cropped+rotated page; leaving coords '
                           'in raw space (unsupported combination)')
            return text_items, page_top, page_left
        ti = _orient_text_items_for_display(
            text_items, rotate, float(mb.width), float(mb.height))
        return ti, float(page_h), 0.0
    except Exception:
        logger.exception('[editor_rotate] orientation failed; using raw coords')
        return text_items, page_top, page_left


def _drop_ocr_under_native(ocr_items, native_items, frac=0.5):
    """OCR words whose box is mostly covered by a native run.

    On a mixed page the raster the OCR reads already shows the native text
    (the edits are drawn into it), so without this every edited word would be
    offered twice — once as the native run, once as OCR of its own pixels.
    """
    boxes = [(float(n['x']), float(n['y']), float(n['x2']), float(n['y2']))
             for n in native_items
             if n.get('x') is not None and n.get('x2') is not None]
    if not boxes:
        return ocr_items
    kept = []
    for it in ocr_items:
        if it.get('x') is None or it.get('x2') is None:
            kept.append(it)            # sentinels (__ocr_notice__) pass through
            continue
        x1, y1 = float(it['x']), float(it['y'])
        x2, y2 = float(it['x2']), float(it['y2'])
        a = max((x2 - x1) * (y2 - y1), 1e-6)
        under = any(max(0.0, min(x2, bx2) - max(x1, bx1)) *
                    max(0.0, min(y2, by2) - max(y1, by1)) / a >= frac
                    for bx1, by1, bx2, by2 in boxes)
        if not under:
            kept.append(it)
    return kept


def _filter_covered_text_items(text_items, covered_bboxes, merge_regions=None):
    """Remove text items whose bbox overlaps a covered (whited-out) position.
    Kept items are either outside all covered bboxes, or match the new_text
    of a text-content edit at that bbox.

    merge_regions: list of (x1,y1,x2,y2) footprints of row-merges. Re-extracting
    the scan can re-segment words differently than the ids we deleted, so we drop
    any OCR text whose centre falls inside a merge footprint (the originals are
    gone) while keeping the native merged run injected on top (ocr=false)."""
    merge_regions = merge_regions or []
    if not covered_bboxes and not merge_regions:
        return text_items

    THRESH = GHOST_OVERLAP_THRESH
    kept, removed = [], []
    # (covered entry, text) -> kept items that passed as "the injection".
    _inj_groups = {}

    def _centre_in_merge_region(cx, cy):
        for rx1, ry1, rx2, ry2 in merge_regions:
            if min(rx1, rx2) <= cx <= max(rx1, rx2) and \
               min(ry1, ry2) <= cy <= max(ry1, ry2):
                return True
        return False

    for item in text_items:
        ix1 = float(item.get('x',  0))
        iy1 = float(item.get('y',  0))
        ix2 = float(item.get('x2', ix1))
        iy2 = float(item.get('y2', iy1))
        item_text = item.get('text', '')
        item_is_ocr = bool(item.get('ocr'))

        # Row-merge footprint takes priority: drop the old OCR words inside it
        # (whatever the current segmentation), keep the native merged run.
        if merge_regions and _centre_in_merge_region((ix1 + ix2) / 2, (iy1 + iy2) / 2):
            if item_is_ocr:
                removed.append(item_text)
                logger.debug(f"[FILTER] DROP '{item_text}' (in merge region)")
                continue
            kept.append(item)
            logger.debug(f"[FILTER] KEEP merged run '{item_text}' (in merge region)")
            continue

        matching = []
        for b in covered_bboxes:
            pad = 2.0
            bx1 = float(b.get('x',  0)) - pad
            by1 = float(b.get('y',  0)) - pad
            bx2 = float(b.get('x2', b.get('x', 0))) + pad
            by2 = float(b.get('y2', b.get('y', 0))) + pad
            bw  = max(bx2 - bx1, 1.0)
            bh  = max(by2 - by1, 1.0)
            olap_x = max(0.0, min(ix2, bx2) - max(ix1, bx1))
            olap_y = max(0.0, min(iy2, by2) - max(iy1, by1))
            frac   = (olap_x * olap_y) / (bw * bh)
            if frac >= THRESH:
                matching.append((b, frac))

        if not matching:
            kept.append(item)
            continue

        is_injection = False
        _inj_b = None
        for b, _f in matching:
            nt = b.get('new_text', '')
            if nt and (item_text == nt or item_text in nt.split()):
                is_injection = True
                _inj_b = b
                break

        if is_injection:
            kept.append(item)
            _inj_groups.setdefault((id(_inj_b), item_text), []).append(item)
            logger.debug(f"[FILTER] KEEP injection '{item_text}' "
                         f"fracs={[round(f,3) for _,f in matching]}")
        else:
            has_edit = any(b.get('new_text') for b, _ in matching)
            tag = (f"ghost of pre-edit text "
                   f"(current={matching[0][0].get('new_text')!r})"
                   if has_edit else 'covered (moved/deleted)')
            removed.append(item_text)
            logger.debug(f"[FILTER] DROP '{item_text}' at "
                         f"({item.get('x',0):.1f},{item.get('y',0):.1f}) "
                         f"fracs={[round(f,3) for _,f in matching]} reason={tag}")

    # A RESTYLE keeps the words, so the painted-over original passes the
    # "matches new_text" test too, and both runs were offered at the same spot:
    # clicking there could pick the hidden original, whose (old) style the
    # panel then showed — "I changed the weight and nothing happened" (v3.4).
    # The replacement is always appended at the END of the content stream, so
    # it is the later of the two in extraction order: keep only that one.
    _drop = set()
    for _grp in _inj_groups.values():
        if len(_grp) > 1:
            _drop.update(id(i) for i in _grp[:-1])
    if _drop:
        removed += [i.get('text', '') for i in kept if id(i) in _drop]
        kept = [i for i in kept if id(i) not in _drop]

    logger.debug(f"[FILTER] done: {len(text_items)} → {len(kept)} "
                 f"(removed {len(removed)}: {removed})")
    return kept
