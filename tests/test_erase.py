"""What Redact, Edit text, Delete and Crop take out of a page is really gone:
not readable, not selectable, not in the file (pdf/erase.py, pdf/page_rewrite.py).
"""
import io

import _bootstrap  # noqa: F401  (path setup)
import pikepdf
import pypdfium2 as pdfium
import pytest

import entry

SID = 'erase'
LINES = {700: 'Account 12345678 belongs to Marigold', 660: 'Second line stays put',
         620: 'Marigold signs here'}


def _page(rotate=0, crop=None, cut=True):
    """Text cut into single letters with kerning, the way real files have it."""
    pdf = pikepdf.new()
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica,
        Encoding=pikepdf.Name.WinAnsiEncoding))
    ops = []
    for y, text in LINES.items():
        show = '[' + ' '.join(f'({c}) -20' for c in text) + '] TJ' if cut else f'({text}) Tj'
        ops.append(f'BT /F1 14 Tf 72 {y} Td {show} ET')
    d = pikepdf.Dictionary(
        Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792],
        Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font)),
        Contents=pdf.make_indirect(pikepdf.Stream(pdf, '\n'.join(ops).encode())))
    if rotate:
        d.Rotate = rotate
    if crop:
        d.CropBox = crop
    pdf.pages.append(pikepdf.Page(pdf.make_indirect(d)))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _text(data):
    doc = pdfium.PdfDocument(data)
    try:
        return ''.join(doc[0].get_textpage().get_text_range().split())
    finally:
        doc.close()


@pytest.fixture()
def post():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        def _post(path, **body):
            r = c.post(path, json={'session_id': SID, 'page_id': 'p1', **body},
                       headers={'X-App-Token': entry.APP_TOKEN})
            return r.get_json(), r.status_code
        yield _post
    entry.sessions.pop(SID, None)


def _open(*pages):
    entry.sessions[SID] = {'comments': {}, 'pages': [
        {'id': f'p{i}', 'filename': 'e.pdf', 'page_num': i, 'total_pages': len(pages),
         'thumbnail': '', 'pdf_bytes': p} for i, p in enumerate(pages, 1)]}


def _now(i=0):
    return entry.sessions[SID]['pages'][i]['pdf_bytes']


def _word_box(post, word):
    chars = post('/api/viewer/page_text')[0]['chars']
    chars = [c for c in chars if c['c'].strip()]
    at = ''.join(c['c'] for c in chars).index(word)
    hit = chars[at:at + len(word)]
    return {'x': min(c['x'] for c in hit), 'y': min(c['y'] for c in hit),
            'x2': max(c['x'] + c['w'] for c in hit), 'y2': max(c['y'] + c['h'] for c in hit)}


@pytest.mark.parametrize('rotate,crop', [(0, None), (90, None), (0, [50, 500, 500, 780]),
                                         (270, [50, 500, 500, 780])])
def test_a_redacted_word_is_gone_and_its_neighbours_are_not(post, rotate, crop):
    _open(_page(rotate, crop))
    d, code = post('/api/viewer/redact', rect=_word_box(post, '12345678'))
    assert code == 200, d
    text = _text(_now())
    assert '12345678' not in text and not d['flattened']
    assert 'Account' in text and 'belongstoMarigold' in text
    post('/api/viewer/undo')
    assert '12345678' in _text(_now())


def test_half_a_box_over_a_word_leaves_no_covered_letter(post):
    _open(_page(cut=False))
    box = _word_box(post, '12345678')
    box['y'] += 4                       # over the upper half of the digits
    post('/api/viewer/redact', rect=box)
    assert '3456' not in _text(_now())


def test_redact_takes_comments_and_fields_with_it(post):
    _open(_page())
    post('/api/viewer/add_annotation', subtype='FreeText', rect=[80, 690, 200, 715],
         text='secret note', font_size=11)
    d, code = post('/api/viewer/add_form_field',
                   field={'type': 'text', 'x1': 80, 'y1': 690, 'x2': 200, 'y2': 715})
    assert code == 200, d
    d, _ = post('/api/viewer/redact', rect={'x': 70, 'y': 685, 'x2': 260, 'y2': 720})
    assert d['notes'] >= 2
    assert not entry.sessions[SID]['pages'][0].get('form_fields')
    assert b'secret note' not in _now()
    u, _ = post('/api/viewer/undo')
    assert u['annotations'] and entry.sessions[SID]['pages'][0]['form_fields']


def test_find_and_redact_is_one_step_over_the_whole_document(post):
    _open(_page(), _page(cut=False), _page(90))
    d, _ = post('/api/viewer/redact_matches', query='marigold', count_only=True)
    assert (d['count'], d['page_count']) == (6, 3)
    assert 'Marigold' in _text(_now()), 'counting must change nothing'
    d, _ = post('/api/viewer/redact_matches', query='marigold')
    assert [p['count'] for p in d['pages']] == [2, 2, 2] and d['undo_count'] == 1
    for i in range(3):
        assert 'Marigold' not in _text(_now(i)) and 'Secondlinestaysput' in _text(_now(i))
    post('/api/viewer/undo')
    assert all('Marigold' in _text(_now(i)) for i in range(3))


def test_find_and_redact_wants_two_letters(post):
    _open(_page())
    d, code = post('/api/viewer/redact_matches', query='m')
    assert code == 400 and d['error_key'] == 'err.redact_query_short'


KEEP = {'x': 60, 'y': 650, 'x2': 500, 'y2': 720}       # the first two lines


def test_crop_hides_by_default_and_removes_when_asked(post):
    _open(_page())
    post('/api/viewer/crop', rect=KEEP)
    with pikepdf.open(io.BytesIO(_now())) as pdf:
        assert b'(M)' in pdf.pages[0].Contents.read_bytes().split(b'620 Td')[1]
    post('/api/viewer/undo')

    d, code = post('/api/viewer/crop', rect=KEEP, remove=True)
    assert code == 200 and not d['left_outside'], d
    with pikepdf.open(io.BytesIO(_now())) as pdf:
        del pdf.pages[0].CropBox
        buf = io.BytesIO()
        pdf.save(buf)
    text = _text(buf.getvalue())
    assert 'signshere' not in text and 'Secondlinestaysput' in text


def test_deleting_and_retyping_words_leaves_nothing_behind(post):
    _open(_page(cut=False))
    items = post('/api/viewer/page_elements')[0]['items']
    first = next(t for t in items if 'Account' in t['text'])
    d, code = post('/api/viewer/edit_text', id=first['id'], op='text', text='Nothing',
                   expect=first['text'])
    assert code == 200 and not d.get('only_covered'), d
    text = _text(_now())
    assert 'Nothing' in text and 'Account' not in text and '12345678' in text

    items = post('/api/viewer/page_elements')[0]['items']
    second = next(t for t in items if 'Second' in t['text'])
    post('/api/viewer/edit_text', id=second['id'], op='delete', expect=second['text'])
    text = _text(_now())
    assert 'Second' not in text and 'linestaysput' in text
    assert 'Account' not in _text(_now())


if __name__ == '__main__':
    import sys
    sys.exit(pytest.main([__file__, '-q']))
