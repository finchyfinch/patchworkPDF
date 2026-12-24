"""Making comments, drawings, signatures and filled-in fields part of the page.

What has nothing to print stays as it is: links, and sticky notes with their
replies (flattening a note would only lose its text)."""
import io

import pikepdf

from pdf.annot_appearance import _ap_upright_matrix, _text_width, _winansi_literal
from pdf.form_utils import _is_at
from pdf.link_dests import KEY
from pdf.ocr_utils import _NATIVE_LOCK
from services.error_text import UserError

_ASIDE = '/PWKeepDest'      # Save's assembler drops a link whose page it cannot see


def _rename(pdf, old, new):
    for annot in pdf.pages[0].obj.get('/Annots') or []:
        if old in annot:
            annot[new] = annot[old]
            del annot[old]


def _bytes(pdf):
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def _show_value(pdf, widget, field, rotate):
    """Give a text or choice field an appearance: Save leaves that to the reader."""
    text = str(field.get('value') or '')
    try:
        text.encode('cp1252')
    except UnicodeEncodeError:
        raise UserError('err.flatten_letters',
                        'A field has letters the built-in font cannot draw') from None
    x1, y1, x2, y2 = (float(v) for v in widget.Rect)
    w, h = abs(x2 - x1), abs(y2 - y1)
    if rotate in (90, 270):
        w, h = h, w
    lines = field['type'] == 'multiline'
    size = float(field.get('font_size') or 0) or min(12.0, max(4.0, h * .65))
    size = min(size, 200.0) if lines else min(size, max(2.0, h * .8))
    rows = _rows(text, w - 4, size) if lines else [' '.join(text.split())]
    if not lines:                               # shrink rather than cut a value short
        size = min(size, size * (w - 4) / max(_text_width(rows[0], size), .1))
    top = h - size - 1 if lines else (h - size) / 2 + size * .22
    ops = f'q 0 0 {w:.2f} {h:.2f} re W n BT /Helv {size:.2f} Tf 0 g {size * 1.2:.2f} TL 2 {top:.2f} Td '
    ops += ' '.join(f'{_winansi_literal(r)} Tj T*' for r in rows) + ' ET Q'
    form = pdf.make_stream(ops.encode('latin-1'))
    form.Type, form.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
    form.BBox = pikepdf.Array([0, 0, w, h])
    turn = _ap_upright_matrix(rotate)
    if turn:
        form.Matrix = pikepdf.Array(turn)
    form.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(Helv=pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica,
        Encoding=pikepdf.Name.WinAnsiEncoding)))
    widget.AP = pikepdf.Dictionary(N=form)


def _rows(text, width, size):
    """Lines of *text* that fit the width; a word longer than a line is cut."""
    out = []
    for para in text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        row = ''
        for word in para.split(' '):
            while _text_width(word, size) > width and len(word) > 1:
                n = next((i for i in range(len(word), 1, -1)
                          if _text_width(word[:i], size) <= width), 1)
                out += [row] * bool(row) + [word[:n]]
                row, word = '', word[n:]
            if row and _text_width(row + ' ' + word, size) > width:
                out.append(row)
                row = word
            else:
                row = (row + ' ' + word).strip()
        out.append(row)
    return out


def _stays(annot):
    return annot.get('/Subtype') in ('/Link', '/Text')


def has_work(page_rec):
    """Whether the page has anything that flattening would change."""
    if page_rec.get('form_fields'):
        return True
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(page_rec['pdf_bytes'])) as pdf:
        return any(not _stays(a) for a in pdf.pages[0].obj.get('/Annots') or [])


def flatten_page(session, page_rec):
    """The page's bytes with everything on it drawn into the page."""
    from pdf.save_pdf import _assemble_pdf
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(page_rec['pdf_bytes'])) as pdf:
        _rename(pdf, KEY, _ASIDE)
        raw = _bytes(pdf)
    # Through the assembler: the values typed into fields live on the session.
    whole = _assemble_pdf({**session, 'bookmarks': []}, [{**page_rec, 'pdf_bytes': raw}],
                          include_outlines=False, optimise=False)
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(whole)) as pdf:
        page = pdf.pages[0].obj
        annots = list(page.get('/Annots') or [])
        kept, ids = [], set()
        for a in annots:                      # notes first, then the replies to them
            if _stays(a) and '/IRT' not in a:
                kept.append(a)
                ids.add(a.objgen)
        grew = True
        while grew:
            grew = False
            for a in annots:
                if '/IRT' in a and a.objgen not in ids and a.IRT.objgen in ids:
                    kept.append(a)
                    ids.add(a.objgen)
                    grew = True
        rotate = int(page.get('/Rotate', 0)) % 360
        for a in annots:
            field = a.get('/Subtype') == '/Widget' and next(
                (f for f in page_rec.get('form_fields') or [] if _is_at(a, f)), None)
            if field and field['type'] not in ('checkbox', 'radio'):
                _show_value(pdf, a, field, rotate)
        # With /NeedAppearances set, the appearances above would be ignored.
        if '/AcroForm' in pdf.Root and '/NeedAppearances' in pdf.Root.AcroForm:
            del pdf.Root.AcroForm.NeedAppearances
        page.Annots = pdf.make_indirect(pikepdf.Array(
            [a for a in annots if a.objgen not in ids and '/IRT' not in a
             and a.get('/Subtype') != '/Popup']))
        pdf.flatten_annotations('all')
        if '/AcroForm' in pdf.Root:
            del pdf.Root.AcroForm
        if kept:
            page.Annots = pikepdf.Array(kept)
        elif '/Annots' in page:
            del page.Annots
        _rename(pdf, _ASIDE, KEY)
        return _bytes(pdf)
