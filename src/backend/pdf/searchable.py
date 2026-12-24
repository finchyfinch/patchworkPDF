"""An invisible text layer over a scan, so other programs can search and copy it.

The words Tesseract reads are written in text rendering mode 3 (drawn, but not
shown) at the place and width they have in the picture.  Editing treats such a
page as the scan it is: without_layer() gives the extraction the page as it was.
"""
import io
import logging
import re

import pikepdf
import pypdf

from pdf.annot_appearance import _text_width, _winansi_literal
from pdf.ocr_utils import _NATIVE_LOCK

logger = logging.getLogger(__name__)

_FONT = '/PWocr'
_BLOCK = re.compile(rb'% pw_ocr\b.*?% pw_ocr_end', re.S)


def _has_layer(page):
    res = page.get('/Resources')
    fonts = res.get_object().get('/Font') if res is not None else None
    return fonts is not None and _FONT in fonts.get_object()


def has_layer(pdf_bytes):
    try:
        return _has_layer(pypdf.PdfReader(io.BytesIO(pdf_bytes)).pages[0])
    except Exception:
        return False


def without_layer(pdf_bytes):
    """The page without the words we laid over it; the same bytes if there are none."""
    if not has_layer(pdf_bytes):
        return pdf_bytes
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        page = pdf.pages[0]
        page.contents_coalesce()
        page.obj.Contents = pdf.make_stream(_BLOCK.sub(b'', page.obj.Contents.read_bytes()))
        del page.obj.Resources.Font[_FONT]
        out = io.BytesIO()
        pdf.save(out)
        return out.getvalue()


def _word_ops(word, rotate):
    """One word, along the reading direction of the page as displayed."""
    text = word['text'].strip()
    x, y, w, h = (float(word[k]) for k in 'xywh')
    if not text or w <= 0 or h <= 0:
        return None
    along, up = (h, w) if rotate in (90, 270) else (w, h)
    size = max(1.0, up)
    natural = _text_width(text + ' ', size)
    # The trailing space keeps neighbouring words apart when they are copied.
    space = _text_width(' ', size)
    stretch = 100 * along / max(natural - space, .1)
    drop = up * .2                                   # box bottom → baseline
    a, b, ox, oy = {0:   (1, 0, x, y + drop),
                    90:  (0, 1, x + w - drop, y),
                    180: (-1, 0, x + w, y + h - drop),
                    270: (0, -1, x + drop, y + h)}[rotate]
    return (f'/PWocr {size:.2f} Tf {stretch:.2f} Tz '
            f'{a} {b} {-b} {a} {ox:.2f} {oy:.2f} Tm {_winansi_literal(text + " ")} Tj')


def add_layer(pdf_bytes, words):
    """pdf_bytes with *words* (absolute user space, from OCR) laid over it."""
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        page = pdf.pages[0]
        rotate = int(page.obj.get('/Rotate', 0)) % 360
        ops = [o for o in (_word_ops(w, rotate) for w in words) if o]
        if not ops:
            return pdf_bytes
        page.contents_add(b'q', prepend=True)
        page.contents_add('\n'.join(
            ['Q', '% pw_ocr', 'q BT 3 Tr', *ops, 'ET Q', '% pw_ocr_end']).encode('latin-1'))
        res = page.obj.get('/Resources')
        # A shared dictionary must not gain our font on every page that uses it.
        res = pikepdf.Dictionary(res) if res is not None else pikepdf.Dictionary()
        fonts = pikepdf.Dictionary(res.get('/Font')) if '/Font' in res else pikepdf.Dictionary()
        fonts[_FONT] = pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding))
        res.Font = fonts
        page.obj.Resources = res
        out = io.BytesIO()
        pdf.save(out)
        return out.getvalue()
