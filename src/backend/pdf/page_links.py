"""Adding, changing and removing links on a page (the Link tool).

A link inside the document names its target page the way every open document's do
(link_dests: /PWDest [page_id fit]); Save turns it into a real jump.  Links are
named by their position in /Annots, together with what they point at, so a stale
number cannot change the wrong one.
"""
import io

import pypdf
from pypdf.generic import (ArrayObject, DictionaryObject, FloatObject, NameObject, NumberObject,
                           TextStringObject)

from pdf.annot_read import _link_uri_of, _normalize_link_uri
from pdf.link_dests import KEY, _annots, _obj
from pdf.page_geometry import _page_display_frame, _raw_rect_to_display


def _target(annot):
    """{'url': …} or {'dest': page id}, or None for a link we cannot follow."""
    url = _link_uri_of(annot)
    if url:
        return {'url': url}
    mark = _obj(annot.get(KEY))
    return {'dest': str(mark[0])} if mark else None


def list_links(pdf_bytes):
    """[{annot_idx, x, y, w, h, url | dest}] in the display frame."""
    out, frame = [], None
    for i, ref in enumerate(_annots(pypdf.PdfReader(io.BytesIO(pdf_bytes)).pages[0])):
        try:
            annot = _obj(ref)
            if annot.get('/Subtype') != '/Link':
                continue
            where = _target(annot)
            x1, y1, x2, y2 = (float(v) for v in _obj(annot['/Rect']))
            if not where or x1 == x2 or y1 == y2:
                continue
            frame = frame or _page_display_frame(pdf_bytes)
            box = _raw_rect_to_display({'x': min(x1, x2), 'y': min(y1, y2),
                                        'w': abs(x2 - x1), 'h': abs(y2 - y1)}, *frame)
            out.append({'annot_idx': i, **{k: box[k] for k in 'xywh'}, **where})
        except Exception:
            continue
    return out


def clean_url(text):
    """What the user typed as an address we will open, or None."""
    text = str(text or '').strip()
    if text and '@' in text and '/' not in text and ':' not in text and ' ' not in text:
        text = 'mailto:' + text
    elif text and ':' not in text.split('/')[0] and '.' in text and ' ' not in text:
        text = 'https://' + text
    return _normalize_link_uri(text)


def write_link(pdf_bytes, target, rect=None, annot_idx=None):
    """Add a link over *rect* (raw user space), change link *annot_idx* when it
    is given, or remove it when *target* is None.  Returns the new bytes."""
    writer = pypdf.PdfWriter()
    writer.append(pypdf.PdfReader(io.BytesIO(pdf_bytes)))
    page = writer.pages[0]
    annots = _annots(page)
    if target is None:
        del annots[annot_idx]
    else:
        if annot_idx is None:
            annot = DictionaryObject({
                NameObject('/Type'): NameObject('/Annot'),
                NameObject('/Subtype'): NameObject('/Link'),
                NameObject('/Rect'): ArrayObject([FloatObject(v) for v in rect]),
                NameObject('/Border'): ArrayObject([NumberObject(0)] * 3),
                NameObject('/F'): NumberObject(4)})
            if not isinstance(_obj(page.get('/Annots')), ArrayObject):
                page[NameObject('/Annots')] = ArrayObject()
            _obj(page['/Annots']).append(writer._add_object(annot))
        else:
            annot = _obj(annots[annot_idx])
        for key in ('/A', '/Dest', KEY):
            annot.pop(key, None)
        if 'url' in target:
            annot[NameObject('/A')] = DictionaryObject({
                NameObject('/S'): NameObject('/URI'),
                NameObject('/URI'): TextStringObject(target['url'])})
        else:
            annot[NameObject(KEY)] = ArrayObject(
                [TextStringObject(target['dest']), NameObject('/Fit')])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
