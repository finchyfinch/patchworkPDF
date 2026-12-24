"""Copying and extracting pages, searchable scans, flattening, links, kept signatures."""
import base64
import io

import _bootstrap  # noqa: F401  (path setup)
import pikepdf
import pypdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw

import entry
from pdf import form_utils, link_dests, ocr_utils, save_pdf, searchable
from pdf.page_links import clean_url
from services import signatures

SID = 'doctools'


def _pdf(text='Hello page', rotate=0, crop=None):
    pdf = pikepdf.new()
    font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
                              BaseFont=pikepdf.Name.Helvetica)
    page = pdf.add_blank_page(page_size=(400, 600)).obj
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.Contents = pdf.make_stream(f'BT /F1 14 Tf 60 500 Td ({text}) Tj ET'.encode())
    if rotate:
        page.Rotate = rotate
    if crop:
        page.CropBox = crop
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _scan(rotate=0):
    """A page that is one picture, with a dark block where the 'word' is."""
    img = Image.new('L', (400, 600), 255)
    ImageDraw.Draw(img).rectangle((60, 90, 140, 104), fill=0)
    buf = io.BytesIO()
    img.save(buf, 'PDF', resolution=72)
    if not rotate:
        return buf.getvalue()
    with pikepdf.open(buf) as pdf:
        pdf.pages[0].obj.Rotate = rotate
        out = io.BytesIO()
        pdf.save(out)
        return out.getvalue()


def _open(*pages, **more):
    entry.sessions[SID] = {'comments': {}, **more, 'pages': [
        {'id': f'p{i}', 'filename': 'd.pdf', 'page_num': i, 'total_pages': len(pages),
         'thumbnail': '', 'pdf_bytes': p, 'form_fields': []} for i, p in enumerate(pages, 1)]}


def _pages():
    return entry.sessions[SID]['pages']


def _text(data):
    doc = pdfium.PdfDocument(data)
    try:
        return doc[0].get_textpage().get_text_range()
    finally:
        doc.close()


@pytest.fixture()
def call():
    entry.app.config['TESTING'] = True
    before = set(entry.sessions)
    with entry.app.test_client() as c:
        def _call(path, want=200, **body):
            r = c.post(path, json={'session_id': SID, 'page_id': 'p1', **body},
                       headers={'X-App-Token': entry.APP_TOKEN})
            assert r.status_code == want, r.get_data(as_text=True)
            return r.get_json()
        yield _call
    for sid in set(entry.sessions) - before:
        entry.sessions.pop(sid, None)


# ── copy and extract ─────────────────────────────────────────────────────────

def test_a_copied_page_has_its_own_fields(call):
    _open(_pdf('One'), _pdf('Two'))
    call('/api/viewer/add_form_field', field={'type': 'text', 'name': 'Town',
                                              'x1': 20, 'y1': 20, 'x2': 90, 'y2': 40})
    d = call('/api/duplicate_page')
    assert [p['id'] for p in _pages()] == ['p1', d['page']['id'], 'p2']
    a, b = _pages()[0]['form_fields'][0], _pages()[1]['form_fields'][0]
    assert (a['name'], b['name']) == ('Town', 'Town_2') and a['id'] != b['id']
    call('/api/viewer/fill_form', values={a['id']: 'Leeds', b['id']: 'York'})
    back = form_utils.extract_all_form_fields(save_pdf._assemble_pdf(entry.sessions[SID], _pages()))
    assert [back[i][0]['value'] for i in (0, 1)] == ['Leeds', 'York']


def test_extracting_copies_and_keeps_links_bookmarks_and_password(call):
    _open(_pdf('One'), _pdf('Two'), _pdf('Three'), password='secret',
          bookmarks=[{'id': 'b1', 'title': 'x', 'page_id': 'p2', 'level': 0},
                     {'id': 'b2', 'title': 'y', 'page_id': 'p3', 'level': 0}])
    call('/api/viewer/set_link', rect={'x': 10, 'y': 10, 'x2': 60, 'y2': 30}, dest='p2')
    d = call('/api/extract_pages', page_ids=['p2', 'p1'])
    new = entry.sessions[d['session_id']]
    assert [_text(p['pdf_bytes']) for p in new['pages']] == ['One', 'Two'], 'document order'
    assert new['password'] == 'secret' and [b['id'] for b in new['bookmarks']] == ['b1']
    assert len(_pages()) == 3, 'the original keeps its pages'
    out = pypdf.PdfReader(io.BytesIO(save_pdf._assemble_pdf(new, new['pages'])))
    link = out.pages[0]['/Annots'][0].get_object()
    assert link['/A']['/S'] == '/GoTo'
    call('/api/extract_pages', want=404, page_ids=['nope'])


# ── searchable scans ─────────────────────────────────────────────────────────

@pytest.mark.parametrize('rotate', [0, 90, 180, 270])
def test_scans_become_searchable_and_look_the_same(call, monkeypatch, rotate):
    word = {'text': 'Größe', 'x': 60, 'y': 496, 'w': 80, 'h': 14}
    if rotate in (90, 270):
        word.update(w=14, h=80)
    monkeypatch.setattr(ocr_utils, 'is_ocr_available', lambda: True)
    monkeypatch.setattr(ocr_utils, 'ocr_page_words', lambda b, *a, **k: [dict(word)])
    _open(_scan(rotate), _pdf('Real text here'))
    before = _pages()[0]['pdf_bytes']
    d = call('/api/viewer/make_searchable')
    assert [p['id'] for p in d['pages']] == ['p1'] and d['undo_count'] == 1
    after = _pages()[0]['pdf_bytes']
    assert _text(after).split() == ['Größe']

    def shot(data):
        doc = pdfium.PdfDocument(data)
        try:
            return doc[0].render(scale=1).to_pil().tobytes()
        finally:
            doc.close()
    assert shot(after) == shot(before)
    doc = pdfium.PdfDocument(after)
    boxes = [doc[0].get_textpage().get_charbox(i) for i in range(5)]
    doc.close()
    x1, y1 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x2, y2 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    assert x1 == pytest.approx(word['x'], abs=4) and x2 == pytest.approx(word['x'] + word['w'], abs=4)
    assert y1 == pytest.approx(word['y'], abs=5) and y2 == pytest.approx(word['y'] + word['h'], abs=5)

    assert call('/api/viewer/make_searchable')['pages'] == [], 'only once'
    assert _text(searchable.without_layer(after)).strip() == ''
    call('/api/viewer/undo')
    assert _pages()[0]['pdf_bytes'] == before


def test_a_searchable_scan_is_still_edited_as_a_scan(call, monkeypatch):
    from routes import editor
    words = [{'text': 'Total', 'x': 60, 'y': 496, 'w': 80, 'h': 14}]
    monkeypatch.setattr(ocr_utils, 'is_ocr_available', lambda: True)
    monkeypatch.setattr(ocr_utils, 'ocr_page_words', lambda b, *a, **k: [dict(w) for w in words])
    _open(_scan())
    call('/api/viewer/make_searchable')
    seen = []
    real = editor.extract_page_elements
    monkeypatch.setattr(editor, 'extract_page_elements',
                        lambda b, **k: seen.append(searchable.has_layer(b)) or real(b, **k))
    call('/api/viewer/page_elements')
    assert seen and not any(seen)


# ── flatten ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('rotate,crop', [(0, None), (90, None), (0, [40, 50, 380, 560])])
def test_flattening_draws_everything_in_and_keeps_notes_and_links(call, rotate, crop):
    _open(_pdf(rotate=rotate, crop=crop), _pdf('Two'))
    call('/api/viewer/add_annotation', subtype='Square', rect=[50, 60, 150, 120],
         border_color=[1, 0, 0], border_width=4)
    call('/api/viewer/add_annotation', subtype='Text', rect=[200, 200, 218, 218], text='a note')
    call('/api/viewer/comment_thread', action='reply', annot_idx=1, text='noted', author='A')
    call('/api/viewer/comment_thread', action='reply', annot_idx=0, text='gone', author='A')
    call('/api/viewer/set_link', rect={'x': 10, 'y': 10, 'x2': 60, 'y2': 30}, dest='p2')
    f = call('/api/viewer/add_form_field', field={'type': 'text', 'name': 'Town',
             'x1': 60, 'y1': 300, 'x2': 200, 'y2': 322})['field']
    call('/api/viewer/fill_form', values={f['id']: 'Sheffield'})
    before = _pages()[0]['pdf_bytes']
    d = call('/api/viewer/flatten')
    assert [p['id'] for p in d['pages']] == ['p1'], 'a page with nothing to flatten is left alone'
    rec = _pages()[0]
    assert rec['form_fields'] == [] and 'Sheffield' in _text(rec['pdf_bytes'])
    doc = pdfium.PdfDocument(rec['pdf_bytes'])
    img = doc[0].render(scale=1).to_pil().convert('RGB')
    h = img.height
    doc.close()
    assert img.getpixel((50, h - 90))[1] < 90, 'the box is where it was drawn'
    left = call('/api/viewer/all_annotations')['annotations_by_page']['p1']
    assert [a['text'] for a in left] == ['a note'] and [r['text'] for r in left[0]['replies']] == ['noted']
    assert call('/api/viewer/links')['all_links']['p1'][0]['dest'] == 'p2'
    assert b'PWKeepDest' not in rec['pdf_bytes']
    call('/api/viewer/undo')
    assert _pages()[0]['pdf_bytes'] == before
    assert _pages()[0]['form_fields'][0]['value'] == 'Sheffield'


# ── links ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('typed,want', [
    ('example.com', 'https://example.com'), (' www.a.org/x ', 'https://www.a.org/x'),
    ('me@a.org', 'mailto:me@a.org'), ('http://a.org', 'http://a.org'),
    ('javascript:alert(1)', None), ('file:///c:/x', None), ('two words', None), ('', None)])
def test_typed_addresses(typed, want):
    assert clean_url(typed) == want


@pytest.mark.parametrize('rotate,crop', [(0, None), (90, None), (270, [40, 50, 380, 560])])
def test_a_link_can_be_added_changed_and_removed(call, rotate, crop):
    _open(_pdf(rotate=rotate, crop=crop), _pdf('Two'))
    box = {'x': 30, 'y': 40, 'x2': 130, 'y2': 60}
    k, = call('/api/viewer/set_link', rect=box, url='example.com')['links']
    assert [k['x'], k['y'], k['w'], k['h']] == pytest.approx([30, 40, 100, 20], abs=.01)
    assert call('/api/viewer/links')['links_by_page']['p1'][0]['url'] == 'https://example.com'
    k, = call('/api/viewer/set_link', annot_idx=k['annot_idx'], expect=k['url'], dest='p2')['links']
    assert k['dest'] == 'p2' and 'url' not in k
    call('/api/viewer/set_link', want=409, annot_idx=k['annot_idx'], expect='other', remove=True)
    assert call('/api/viewer/set_link', annot_idx=k['annot_idx'], expect='p2',
                remove=True)['links'] == []
    d = call('/api/viewer/set_link', want=400, rect=box, url='javascript:alert(1)')
    assert d['error_key'] == 'err.link_address'
    out = save_pdf._assemble_pdf(entry.sessions[SID], _pages())
    assert link_dests.KEY.encode() not in out


# ── kept signatures and the comments table ───────────────────────────────────

def test_kept_signatures(call, monkeypatch, tmp_path):
    monkeypatch.setattr(signatures, '_path', lambda: str(tmp_path / 's.json'))

    def png(shade):
        buf = io.BytesIO()
        Image.new('L', (4, 4), shade).save(buf, 'PNG')
        return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode()
    for i in range(7):
        rows = call('/api/signatures', image=png(i * 20))['signatures']
    assert len(rows) == signatures.MAX_KEPT and rows[0]['image'] == png(120)
    assert len(call('/api/signatures', forget=rows[0]['id'])['signatures']) == 4
    call('/api/signatures', want=400, image='data:image/svg+xml;base64,AAAA')
    call('/api/signatures', want=400, image='data:image/png;base64,AAAA')


def test_words_starting_with_equals_are_not_formulas(call, monkeypatch, tmp_path):
    import openpyxl
    from platform_io import platform_paths
    got = []
    monkeypatch.setattr(platform_paths, 'open_path_in_default_app', lambda p: got.append(p) or True)
    call('/api/viewer/open_table', rows=[['=1+1', 'ok']])
    cell = openpyxl.load_workbook(got[0]).active['A1']
    assert cell.data_type == 's' and cell.value == '=1+1'
    import os
    os.remove(got[0])


if __name__ == '__main__':
    import sys
    sys.exit(pytest.main([__file__, '-q']))
