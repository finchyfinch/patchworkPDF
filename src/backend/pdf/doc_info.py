"""What belongs to a document rather than a page: properties and bookmarks."""
import uuid


def _store_metadata(session, reader):
    """Read PDF document metadata from a PdfReader and cache it in the session.
    Only populates keys that are not already set (preserves user edits)."""
    if 'metadata' in session:
        return   # user may have already edited — don't overwrite
    try:
        m = reader.metadata or {}
        session['metadata'] = {
            'title':    str(m.get('/Title',    '') or ''),
            'author':   str(m.get('/Author',   '') or ''),
            'subject':  str(m.get('/Subject',  '') or ''),
            'keywords': str(m.get('/Keywords', '') or ''),
        }
    except Exception:
        session.setdefault('metadata', {'title':'','author':'','subject':'','keywords':''})


def _apply_metadata(writer, session):
    """Write session metadata dict into a PdfWriter before saving."""
    meta = session.get('metadata', {})
    if not any(meta.values()):
        return
    writer.add_metadata({
        '/Title':    meta.get('title',    ''),
        '/Author':   meta.get('author',   ''),
        '/Subject':  meta.get('subject',  ''),
        '/Keywords': meta.get('keywords', ''),
    })


def _read_outline_bookmarks(reader, idx_to_pid):
    """Flatten a PdfReader's /Outlines into session bookmark dicts.

    idx_to_pid maps a page index in *reader* → the page_id assigned to that page
    when the file was split into per-page records.  Returns a flat list of
    {id, title, page_id, y, level} preserving nesting depth as 'level'.
    """
    bookmarks = []

    def walk(items, level):
        for it in items:
            if isinstance(it, list):
                walk(it, level + 1)      # nested children of the previous item
                continue
            try:
                title = str(getattr(it, 'title', '') or '').strip() or 'Bookmark'
                pidx  = reader.get_destination_page_number(it)
                if pidx is None:
                    continue
                pid = idx_to_pid.get(pidx)
                if not pid:
                    continue
                y = None
                try:
                    t = getattr(it, 'top', None)
                    if t is not None:
                        y = float(t)
                except Exception:
                    y = None
                bookmarks.append({'id': str(uuid.uuid4()), 'title': title,
                                  'page_id': pid, 'y': y, 'level': level})
            except Exception:
                continue

    try:
        walk(reader.outline, 0)
    except Exception:
        pass
    return bookmarks


def _write_outlines(writer, session):
    """Write the session's bookmarks into the output PDF's /Outlines tree.

    Bookmarks reference page_ids (stable across reordering); we resolve each to
    its current index in session['pages'] (== writer page order) at save time.
    Nesting is reconstructed from each bookmark's 'level'.
    """
    bookmarks = session.get('bookmarks') or []
    if not bookmarks:
        return
    try:
        from pypdf.generic import Fit
    except Exception:
        Fit = None
    idx_by_pid = {p['id']: i for i, p in enumerate(session['pages'])}
    last_at_level = {}                      # level → outline-item ref (parent lookup)
    for bm in bookmarks:
        pi = idx_by_pid.get(bm.get('page_id'))
        if pi is None:
            continue
        lvl = int(bm.get('level', 0) or 0)
        parent = None
        for L in range(lvl - 1, -1, -1):
            if L in last_at_level:
                parent = last_at_level[L]; break
        title = bm.get('title') or 'Bookmark'
        y = bm.get('y')
        try:
            if Fit is not None and y is not None:
                ref = writer.add_outline_item(title=title, page_number=pi, parent=parent,
                                              fit=Fit.xyz(top=float(y)))
            else:
                ref = writer.add_outline_item(title=title, page_number=pi, parent=parent)
        except Exception:
            try:
                ref = writer.add_outline_item(title=title, page_number=pi, parent=parent)
            except Exception:
                continue
        last_at_level[lvl] = ref
        for L in [k for k in last_at_level if k > lvl]:
            last_at_level.pop(L, None)
