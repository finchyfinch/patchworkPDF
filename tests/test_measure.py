"""Distance and area (pdf/measure.py), and ticks, crosses and dates on a form."""
import io

import _bootstrap  # noqa: F401  (path setup)
import pikepdf
import pypdfium2 as pdfium
import pytest

import entry
from pdf import measure

SID = 'measure'


@pytest.mark.parametrize('points,closed,ratio,unit,want', [
    # the same cases as tests/js/viewer_fill_tools.test.mjs
    ([(0, 0), (72, 0)], False, 1, 'in', '1.00 in'),
    ([(0, 0), (72, 0)], False, 50, 'm', '1.27 m'),
    ([(0, 0), (30, 40)], False, 1, 'mm', '17.64 mm'),
    ([(0, 0), (72, 0), (72, 144), (0, 144)], True, 1, 'in', '2.00 in²'),
    ([(0, 0), (0, 144), (72, 144), (72, 0)], True, 12, 'ft', '2.00 ft²'),
])
def test_labels(points, closed, ratio, unit, want):
    assert measure.label(points, closed, ratio, unit) == want


@pytest.fixture()
def post():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        def _post(path, **body):
            r = c.post('/api/viewer/' + path, json={'session_id': SID, 'page_id': 'p1', **body},
                       headers={'X-App-Token': entry.APP_TOKEN})
            assert r.status_code == 200, r.get_data(as_text=True)
            return r.get_json()
        yield _post
    entry.sessions.pop(SID, None)


def _open(rotate=0, crop=None):
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 600)).obj
    if rotate:
        page.Rotate = rotate
    if crop:
        page.CropBox = crop
    buf = io.BytesIO()
    pdf.save(buf)
    entry.sessions[SID] = {'comments': {}, 'pages': [
        {'id': 'p1', 'filename': 'm.pdf', 'page_num': 1, 'total_pages': 1,
         'thumbnail': '', 'pdf_bytes': buf.getvalue()}]}


def _ink():
    """Where the page is not white: (left, top, right, bottom) in points from the top left."""
    doc = pdfium.PdfDocument(entry.sessions[SID]['pages'][0]['pdf_bytes'])
    try:
        img = doc[0].render(scale=2, may_draw_forms=True).to_pil().convert('L')
    finally:
        doc.close()
    box = img.point(lambda v: 255 if v < 200 else 0).getbbox()
    return tuple(v / 2 for v in box) if box else None


@pytest.mark.parametrize('rotate', [0, 90, 180, 270])
@pytest.mark.parametrize('crop', [None, [50, 60, 350, 500]])
def test_a_distance_is_drawn_labelled_listed_and_lifted(post, rotate, crop):
    _open(rotate, crop)
    line = [60, 100, 204, 100]                               # 2 inches, as displayed
    d = post('add_annotation', subtype='Line', line=line, border_color=[1, 0, 0],
             border_width=1, line_ends=['slash', 'slash'], measure={'ratio': 1, 'unit': 'in'})
    item, = d['annotations']
    assert (item['kind'], item['text'], item['markup']) == ('measure', '2.00 in', True)
    left, top, right, bottom = _ink()
    assert left < 62 and right > 202
    assert bottom - top < 24, 'the label lies along the line, upright as displayed'
    info, = post('editable_annotations')['annotations']
    assert info['tool'] == 'measure' and info['measure'] == {'ratio': 1, 'unit': 'in'}
    assert info['line'] == pytest.approx(line, abs=.01)


def test_an_area_is_measured_from_its_corners(post):
    _open()
    d = post('add_annotation', subtype='Polygon', vertices=[50, 50, 122, 50, 122, 122, 50, 122],
             border_color=[1, 0, 0], border_width=1, measure={'ratio': 10, 'unit': 'cm'})
    assert d['annotations'][0]['text'] == '645.16 cm²'
    info, = post('editable_annotations')['annotations']
    assert info['tool'] == 'measure' and info['closed'] and len(info['vertices']) == 8


def test_a_bad_scale_leaves_a_plain_line(post):
    _open()
    d = post('add_annotation', subtype='Line', line=[0, 0, 72, 0],
             measure={'ratio': 'nan', 'unit': 'in'})
    assert d['annotations'][0]['kind'] == 'line'


def test_ticks_and_dates_are_page_content_not_comments(post):
    _open()
    post('add_annotation', subtype='Ink', ink=[[100, 100, 104, 96, 112, 108]],
         border_color=[0, 0, 0], border_width=2, fill_mark='Tick')
    d = post('add_annotation', subtype='FreeText', rect=[150, 100, 230, 116], text='24/12/2026',
             is_comment=False, border_width=0, fill_mark='Date')
    assert d['annotations'] == []
    assert [i['tool'] for i in post('editable_annotations')['annotations']] == ['tick', 'date']


if __name__ == '__main__':
    import sys
    sys.exit(pytest.main([__file__, '-q']))
