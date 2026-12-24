# ── Internal links across split and save (v3.7) ──────────────────────────────
# A document is held as one single-page PDF per page, so a link to ANOTHER page
# has nothing to point at while the document is open: a named destination lives
# in the document catalog, which a split page does not have, and a direct one
# points at a page object that is not in the file.  Saving used to write those
# links back dead (a 180-page manual lost 345 of its 432 cross-references).
#
# So, before the split, each internal link is resolved and rewritten to carry
# its target as data on the annotation itself:
#
#     /PWDest [ (target page_id) /XYZ left top zoom ]
#
# It lives in the page bytes, so edits, undo, compression and crash recovery all
# carry it for free, and page ids survive reordering.  When pages are assembled
# into a file, restore_links() turns it back into a real /GoTo action.
#
# The private key must never reach a saved file, and the original /Dest or /A
# must not stay behind on a split page: a direct reference would drag the whole
# target page into this page's bytes.
import logging

from pypdf.generic import (ArrayObject, DictionaryObject, FloatObject,
                           NameObject, NullObject, TextStringObject)

logger = logging.getLogger(__name__)

KEY = '/PWDest'


def _obj(v):
    return v.get_object() if hasattr(v, 'get_object') else v


def _annots(page):
    annots = _obj(page.get('/Annots'))
    return annots if isinstance(annots, ArrayObject) else []


def _named(reader, name):
    """Look a destination up by name; names appear with and without a slash."""
    if isinstance(name, bytes):
        name = name.decode('latin-1')
    name  = str(name)
    dests = reader.named_destinations
    for key in (name, name.lstrip('/'), '/' + name):
        if key in dests:
            return dests[key].dest_array
    return None


def _page_index(reader, target):
    """0-based index of a destination's page, or None."""
    if hasattr(target, 'idnum'):
        idx = reader._get_page_number_by_indirect(target)
    elif isinstance(target, int):       # out of spec here, but found in the wild
        idx = int(target)
    else:
        return None
    return idx if idx is not None and 0 <= idx < len(reader.pages) else None


def _resolve(reader, dest):
    """(page index, [fit name, args...]) for any form of destination, or None."""
    dest = _obj(dest)
    if isinstance(dest, DictionaryObject):          # << /D [...] >>
        dest = _obj(dest.get('/D'))
    if isinstance(dest, (str, bytes)):              # includes NameObject
        dest = _named(reader, dest)
    if not isinstance(dest, ArrayObject) or not dest:
        return None
    idx = _page_index(reader, list.__getitem__(dest, 0))   # raw: keep the reference
    if idx is None:
        return None
    fit = []
    for v in list(dest)[1:]:
        v = _obj(v)
        if isinstance(v, NameObject):
            fit.append(NameObject(str(v)))
        elif isinstance(v, (int, float)):
            fit.append(FloatObject(v))
        else:
            fit.append(NullObject())
    return idx, fit or [NameObject('/Fit')]


def mark_links(reader, page_ids):
    """Rewrite every internal link in *reader* to name its target page id.

    Call after the page ids are chosen and BEFORE the pages are split.  A link
    that cannot be resolved is left exactly as it was."""
    for page in reader.pages:
        for ref in _annots(page):
            try:
                annot = _obj(ref)
                if not isinstance(annot, DictionaryObject) or KEY in annot:
                    continue
                action = _obj(annot.get('/A'))
                if isinstance(action, DictionaryObject):
                    # A chained action has more to it than the jump.
                    if action.get('/S') != '/GoTo' or '/Next' in action:
                        continue
                    dest = action.get('/D')
                else:
                    dest = annot.get('/Dest')
                if dest is None:
                    continue
                found = _resolve(reader, dest)
                if found is None:
                    continue
                idx, fit = found
                annot[NameObject(KEY)] = ArrayObject(
                    [TextStringObject(page_ids[idx])] + fit)
                annot.pop('/A', None)
                annot.pop('/Dest', None)
            except Exception as exc:
                logger.info(f'[links] link left as it was: {exc}')


def restore_links(writer, page_ids):
    """Turn the markers back into /GoTo actions; page_ids is in writer order.

    A link whose target page is not in this file (deleted, or outside a saved
    selection) is removed: it could only be a dead click."""
    refs = {pid: writer.pages[i].indirect_reference
            for i, pid in enumerate(page_ids)}
    for page in writer.pages:
        annots = _annots(page)
        dead = []
        for i, ref in enumerate(annots):
            annot = _obj(ref)
            if not isinstance(annot, DictionaryObject) or KEY not in annot:
                continue
            mark = _obj(annot.pop(KEY))
            target = refs.get(str(mark[0]))
            if target is not None:
                annot[NameObject('/A')] = DictionaryObject({
                    NameObject('/S'): NameObject('/GoTo'),
                    NameObject('/D'): ArrayObject([target] + list(mark)[1:]),
                })
            elif annot.get('/Subtype') == '/Link':
                dead.append(i)
        for i in reversed(dead):
            del annots[i]
