"""The undo and redo history: snapshots of page bytes, kept per document."""
import io
import logging
import pypdf as _pypdf
from bootstrap import recovery as _recovery
from pdf import pdf_core as _pdf_core
from pdf.annot_read import _get_annotations
from pdf.annot_read import _get_editable_annotations
from pdf.page_render import _render_thumb_b64

logger = logging.getLogger(__name__)


def _pdf_bytes_from_session(session, page_id):
    for p in session.get('pages', []):
        if p['id'] == page_id:
            return p['pdf_bytes'], p
    return None, None


# ── Annotation undo / redo history ───────────────────────────────────────────
# Annotations are baked into each page's PDF bytes server-side as they are drawn,
# so undo/redo works by snapshotting a page's bytes *before* each mutation onto a
# per-session stack and restoring them on undo.  The stack is global across the
# document (one entry = one page's pre-action bytes) so Ctrl+Z reverses the last
# annotation action regardless of which page it was on.  Stored on the session as
# 'annot_undo' / 'annot_redo'.  Bytes are immutable, and page_rec['pdf_bytes'] is
# *reassigned* (not mutated) on each change, so storing the reference is a true
# snapshot — no copy needed.
_ANNOT_HISTORY_CAP = 30

# Also bound the history by TOTAL bytes: each undo entry holds a full snapshot of
# a page's PDF bytes, so 30 entries of large scanned pages could reach hundreds of
# MB per session.  Drop the oldest entries once the stack exceeds this budget
# (always keeping at least the most recent, so one undo is always possible).
_ANNOT_HISTORY_BYTES = 64 * 1024 * 1024

# Page-record fields that DESCRIBE a particular set of page bytes rather than
# the page in general.  They have to travel with a snapshot: restoring the bytes
# without them leaves the record describing the page that was just replaced.
#
# `covered_text_bboxes` is the one that bites.  Editing the page's own text
# COVERS the original glyphs rather than deleting them, and this list is what
# stops them being offered for editing again.  Undo puts the uncovered original
# back — so if the list did not come back with it, the restored text would stay
# invisible to the Pointer and could never be edited a second time.
_PAGE_EDIT_META = ('covered_text_bboxes', 'merge_regions', 'excluded_xobj_names')

# These two are put back when the snapshot has them and otherwise left alone:
# the untouched scan (a redaction rewrites it) and the form fields (placing,
# changing, deleting and redacting them are undoable).
_PAGE_KEPT_META = ('ocr_source_bytes', 'form_fields')


def _snapshot_meta(rec):
    import copy as _copy
    meta = {k: _copy.deepcopy(rec[k]) for k in _PAGE_EDIT_META + _PAGE_KEPT_META if k in rec}
    meta.setdefault('form_fields', [])      # so undoing the first field takes it away
    return meta


def _restore_meta(rec, meta):
    for k in _PAGE_EDIT_META:
        if meta and k in meta:
            rec[k] = meta[k]
        else:
            rec.pop(k, None)
    if meta and 'ocr_source_bytes' in meta:
        rec['ocr_source_bytes'] = meta['ocr_source_bytes']
    if meta and 'form_fields' in meta:
        # What was typed since is not part of the step being undone.
        typed = {f['id']: f.get('value') for f in rec.get('form_fields') or []}
        rec['form_fields'] = [{**f, 'value': typed.get(f['id'], f.get('value'))}
                              for f in meta['form_fields']]


def _undo_entry_pages(entry):
    """Every (page_id, bytes, meta) an undo entry restores, first page first.

    One entry is one user action.  Almost all touch a single page; a document-wide
    one (Layout's header/footer) carries its other pages as a fourth element, so
    it is reversed whole and trimming can never leave half of it behind."""
    first = (entry[0], entry[1], entry[2] if len(entry) > 2 else None)
    return [first] + list(entry[3] if len(entry) > 3 else [])


def _undo_entry(pages):
    """The inverse of _undo_entry_pages."""
    first, rest = pages[0], pages[1:]
    return tuple(first) + ((rest,) if rest else ())


def _undo_entry_size(entry):
    return sum(len(p[1]) for p in _undo_entry_pages(entry))


def _undo_without_pages(stack, gone):
    """The stack with every page in *gone* dropped from it."""
    out = []
    for entry in stack:
        kept = [p for p in _undo_entry_pages(entry) if p[0] not in gone]
        if kept:
            out.append(_undo_entry(kept))
    return out


def _annot_trim_undo(stack):
    """Trim an undo/redo stack to the count cap and the byte budget, dropping the
    OLDEST entries first.  Always leaves at least the newest entry intact."""
    if len(stack) > _ANNOT_HISTORY_CAP:
        del stack[0:len(stack) - _ANNOT_HISTORY_CAP]
    # Entries are (page_id, bytes) or (page_id, bytes, meta) — index rather than
    # unpack, so an entry pushed by either shape is handled.
    total = sum(_undo_entry_size(e) for e in stack)
    while len(stack) > 1 and total > _ANNOT_HISTORY_BYTES:
        total -= _undo_entry_size(stack.pop(0))


def _annot_push_undo(session, page_id):
    """Snapshot a page's current bytes before a mutating op; clears redo.

    Held under the per-session lock so concurrent annotation mutations can't
    interleave and corrupt the shared undo/redo stacks.  Bounded by both a count
    cap and a byte budget (see _annot_trim_undo) so a document of large scanned
    pages can't grow the history to hundreds of MB."""
    with _pdf_core.get_session_lock(session):
        cur, _rec = _pdf_bytes_from_session(session, page_id)
        if cur is None:
            return
        stack = session.setdefault('annot_undo', [])
        stack.append((page_id, cur, _snapshot_meta(_rec or {})))
        _annot_trim_undo(stack)
        session['annot_redo'] = []   # a new action invalidates the redo history


def _annot_push_undo_group(session, page_recs):
    """Snapshot several pages as ONE undo step (a document-wide change)."""
    with _pdf_core.get_session_lock(session):
        pages = [(r['id'], r['pdf_bytes'], _snapshot_meta(r)) for r in page_recs]
        if not pages:
            return
        stack = session.setdefault('annot_undo', [])
        stack.append(_undo_entry(pages))
        _annot_trim_undo(stack)
        session['annot_redo'] = []


def _annot_counts(session):
    return len(session.get('annot_undo', [])), len(session.get('annot_redo', []))


def _annot_apply(session, redo):
    """Pop a snapshot from the undo (or redo) stack, push the page's current bytes
    onto the opposite stack, and restore the snapshot.  Skips no-op snapshots that
    equal the current bytes (e.g. from a lift-edit that was cancelled unchanged).
    Returns the ids of the restored pages, [] if there was nothing to apply."""
    with _pdf_core.get_session_lock(session):
        src = 'annot_redo' if redo else 'annot_undo'
        dst = 'annot_undo' if redo else 'annot_redo'
        stack = session.get(src, [])
        while stack:
            todo = []
            for page_id, snap, meta in _undo_entry_pages(stack.pop()):
                cur, rec = _pdf_bytes_from_session(session, page_id)
                if rec is None or snap == cur:
                    continue        # page no longer exists, or a no-op snapshot
                todo.append((rec, cur, snap, meta))
            if not todo:
                continue
            dst_stack = session.setdefault(dst, [])
            dst_stack.append(_undo_entry(
                [(rec['id'], cur, _snapshot_meta(rec)) for rec, cur, _s, _m in todo]))
            _annot_trim_undo(dst_stack)
            for rec, _cur, snap, meta in todo:
                rec['pdf_bytes'] = snap
                _restore_meta(rec, meta)
                thumb = _render_thumb_b64(snap)
                if thumb:
                    rec['thumbnail'] = thumb
                _recovery.mark_dirty(session, rec['id'])
            return [rec['id'] for rec, _c, _s, _m in todo]
        return []


def _refresh_page_size(page_rec, pdf_bytes):
    """Rewrite a page record's width_pts / height_pts from its current bytes.

    Every page-dict site has to carry the page's *displayed* size (CLAUDE.md,
    "Viewer request budget"), and the Crop tool changes it.  Anything that
    replaces a page's bytes has to re-derive this or the record keeps describing
    the page that used to be there — including UNDO, which restores a snapshot
    whose size may differ from the current one.

    Returns (width_pts, height_pts).
    """
    try:
        w, h = _pdf_core._page_dimensions(
            _pypdf.PdfReader(io.BytesIO(pdf_bytes)), 0)
        page_rec['width_pts'], page_rec['height_pts'] = w, h
        return w, h
    except Exception:
        logger.warning('[_refresh_page_size] could not measure page')
        return page_rec.get('width_pts'), page_rec.get('height_pts')


def _annot_history_payload(session, page_ids):
    """Build the JSON body returned by the undo/redo endpoints.  The first page
    is described in full; `also` lists the others a document-wide step restored."""
    u, r = _annot_counts(session)
    page_id = page_ids[0] if page_ids else None
    if page_id is None:
        return {'page_id': None, 'undo_count': u, 'redo_count': r}
    cur, rec = _pdf_bytes_from_session(session, page_id)
    # A restored snapshot can be a DIFFERENT SIZE — undoing a crop is exactly
    # that — so re-derive the recorded size here rather than leaving the record
    # describing the page the undo just replaced.
    w = h = None
    if rec is not None and cur:
        w, h = _refresh_page_size(rec, cur)
    also = []
    for pid in page_ids[1:]:
        o_cur, o_rec = _pdf_bytes_from_session(session, pid)
        if o_rec is None:
            continue
        ow, oh = _refresh_page_size(o_rec, o_cur)
        also.append({'page_id': pid, 'thumbnail': o_rec.get('thumbnail'),
                     'width_pts': ow, 'height_pts': oh,
                     'annotations': _get_annotations(o_cur),
                     'editable': _get_editable_annotations(o_cur)})
    return {
        'also':        also,
        'page_id':     page_id,
        'annotations': _get_annotations(cur),
        'editable':    _get_editable_annotations(cur),
        'thumbnail':   rec.get('thumbnail') if rec else None,
        'width_pts':   w,
        'height_pts':  h,
        'undo_count':  u,
        'redo_count':  r,
    }
