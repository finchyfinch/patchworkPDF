"""A page whose coordinate origin is in the MIDDLE, not the lower-left corner.

Revit and AutoCAD write sheets with MediaBox [-W/2 -H/2 W/2 H/2], so pdfium
reports text there with large negative coordinates.  v3.5 assumed the page
started at (0, 0) in three places, and a field drawing (a client's, so it stays
out of the repo) showed all three at once:

  * extract_page_elements dropped every word outside 0..W x 0..H (+15%): the
    revision "0" in the title block, and 609 of the drawing's 916 words, could
    not be edited at all;
  * OCR mapped its pixels into a (0, 0)-based frame, so forcing OCR found ~600
    words that were all placed half a page up and to the right of their text;
  * apply_edits sampled the cover rectangle's colour from the render as if the
    page started at (0, 0), i.e. from somewhere else on the sheet.

Everything here is synthetic: Helvetica words in each quadrant, and a grey
block exactly where the old cover sampler looked for the middle word.
"""
import io

import _bootstrap  # noqa: F401  (path setup)

import pikepdf
import pypdfium2 as pdfium
import pytest

import entry
from routes import editor as _editor


# MediaBox centred on the origin, 840 x 600.
_L, _B, _R, _T = -420, -300, 420, 300

# (text, x, baseline) in ABSOLUTE user space — one per quadrant, plus one near
# the centre whose cover colour the old sampler read from the grey block.
_WORDS = [
    ('NORTHWEST', -400, 250),
    ('NORTHEAST', 200, 250),
    ('SOUTHWEST', -400, -270),
    ('SOUTHEAST', 200, -270),
    ('MIDDLE', 10, 10),
]
# Old sampler: pixel (x * s, (H - y) * s) — for MIDDLE that is user space
# (10 + _L, 10 + _B) = (-410, -290).  Cover it, and nothing else, in grey.
_GREY = (-420, -300, 120, 80)      # x, y, w, h


def _page():
    pdf = pikepdf.new()
    ops = [b'1 1 1 rg %d %d %d %d re f' % (_L, _B, _R - _L, _T - _B),
           b'0.5 0.5 0.5 rg %d %d %d %d re f' % _GREY,
           b'0 0 0 rg']
    for text, x, y in _WORDS:
        ops.append(b'BT /F1 24 Tf %d %d Td (%s) Tj ET' % (x, y, text.encode()))
    font = pikepdf.Dictionary(Type=pikepdf.Name.Font,
                              Subtype=pikepdf.Name.Type1,
                              BaseFont=pikepdf.Name.Helvetica,
                              Encoding=pikepdf.Name.WinAnsiEncoding)
    page = pikepdf.Dictionary(
        Type=pikepdf.Name.Page,
        MediaBox=pikepdf.Array([_L, _B, _R, _T]),
        Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font)),
        Contents=pdf.make_indirect(pikepdf.Stream(pdf, b'\n'.join(ops))))
    pdf.pages.append(pikepdf.Page(pdf.make_indirect(page)))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


@pytest.fixture(scope='module', autouse=True)
def _heavy():
    _editor._heavy_init()


@pytest.fixture()
def client():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        yield c


def _post(client, path, body):
    return client.post(path, json=body, headers={'X-App-Token': entry.APP_TOKEN})


def _session(sid='centred'):
    entry.sessions[sid] = {
        'pages': [{'id': 'pg1', 'filename': 'c.pdf', 'page_num': 1,
                   'total_pages': 1, 'thumbnail': '', 'pdf_bytes': _page()}],
        'comments': {},
    }
    return sid


def _elements(client, sid):
    r = _post(client, '/api/viewer/page_elements',
              {'session_id': sid, 'page_id': 'pg1'})
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def test_every_quadrant_is_editable(client):
    sid = _session()
    try:
        body = _elements(client, sid)
        words = {i['text'] for i in body['items']}
        for text, _, _ in _WORDS:
            assert text in words, f'{text} was dropped as out of bounds'
        # The overlay subtracts these to reach the display frame.
        assert body['page_left'] == _L and body['page_top'] == _T
    finally:
        entry.sessions.pop(sid, None)


def test_runs_are_where_pdfium_draws_them(client):
    """Absolute user space, same as every other position the viewer reads."""
    sid = _session()
    try:
        items = {i['text']: i for i in _elements(client, sid)['items']}
        for text, x, y in _WORDS:
            it = items[text]
            assert abs(it['x'] - x) < 3, (text, it['x'], x)
            assert it['y'] <= y + 1 and it['y2'] > y + 10, (text, it['y'], it['y2'], y)
    finally:
        entry.sessions.pop(sid, None)


def test_editing_covers_in_the_background_colour_under_the_word(client):
    """The cover is sampled from beside the word itself.  Read from (0, 0)
    instead, it came from the grey block in the opposite corner."""
    sid = _session()
    try:
        items = {i['text']: i for i in _elements(client, sid)['items']}
        tgt = items['MIDDLE']
        r = _post(client, '/api/viewer/edit_text',
                  {'session_id': sid, 'page_id': 'pg1', 'id': tgt['id'],
                   'op': 'delete', 'expect': 'MIDDLE'})
        assert r.status_code == 200, r.get_data(as_text=True)

        out = entry.sessions[sid]['pages'][0]['pdf_bytes']
        doc = pdfium.PdfDocument(out)
        try:
            img = doc[0].render(scale=2).to_pil().convert('RGB')
        finally:
            doc.close()
        # The word's box, in pixels of a render whose top-left is (_L, _T).
        box = (int((tgt['x'] - _L) * 2), int((_T - tgt['y2']) * 2),
               int((tgt['x2'] - _L) * 2), int((_T - tgt['y']) * 2))
        import numpy as np
        px = np.asarray(img.crop(box)).reshape(-1, 3)
        not_white = int((px.min(axis=1) < 240).sum())
        assert not_white / len(px) < 0.02, \
            f'{not_white}/{len(px)} px under the deleted word are not white'
        assert 'MIDDLE' not in {i['text'] for i in _elements(client, sid)['items']}
    finally:
        entry.sessions.pop(sid, None)


def test_ocr_words_share_the_native_frame():
    """With the origin in the middle, OCR boxes landed (W/2, H/2) away from
    the text they read — every one of them off the page."""
    if not _editor._OCR_AVAILABLE:
        pytest.skip('Tesseract not installed')
    from pdf import ocr_utils
    pdf = _page()
    expected = {t: (x, y) for t, x, y in _WORDS}
    for label, words in (
            ('ocr_extract_text_items',
             [(w['text'], w['x'], w['y']) for w in _editor.ocr_extract_text_items(pdf)]),
            ('ocr_page_words',
             [(w['text'], w['x'], w['y']) for w in ocr_utils.ocr_page_words(pdf)])):
        found = {t: (x, y) for t, x, y in words if t in expected}
        assert len(found) >= 3, f'{label}: OCR read too little: {words}'
        for t, (x, y) in found.items():
            ex, ey = expected[t]
            assert abs(x - ex) < 6 and abs(y - ey) < 8, \
                f'{label}: {t} at ({x:.0f}, {y:.0f}), text is at ({ex}, {ey})'


def test_rendered_box_is_the_cropbox_clipped_to_the_mediabox():
    import pypdf
    from pdf.ocr_utils import rendered_box
    pg = pypdf.PdfReader(io.BytesIO(_page())).pages[0]
    assert rendered_box(pg) == (_L, _B, _R - _L, _T - _B)
    pg.cropbox = pypdf.generic.RectangleObject([-500, -100, 100, 400])
    assert rendered_box(pg) == (_L, -100, 100 - _L, _T + 100)
