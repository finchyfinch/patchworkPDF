"""Form fields: names, choices, radio groups, and Undo."""
import io

import _bootstrap  # noqa: F401  (path setup)
import pikepdf
import pytest

import entry
from pdf import form_utils, save_pdf

SID = 'fields'


@pytest.fixture()
def post():
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(400, 400))
    buf = io.BytesIO()
    pdf.save(buf)
    entry.sessions[SID] = {'comments': {}, 'pages': [
        {'id': 'p1', 'filename': 'f.pdf', 'page_num': 1, 'total_pages': 1,
         'thumbnail': '', 'pdf_bytes': buf.getvalue()}]}
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        def _post(path, **body):
            r = c.post('/api/viewer/' + path, json={'session_id': SID, 'page_id': 'p1', **body},
                       headers={'X-App-Token': entry.APP_TOKEN})
            assert r.status_code == 200, r.get_data(as_text=True)
            return r.get_json()
        yield _post
    entry.sessions.pop(SID, None)


def _add(post, y, **field):
    return post('add_form_field', field={'x1': 20, 'y1': y, 'x2': 120, 'y2': y + 20, **field})['field']


def _fields():
    return entry.sessions[SID]['pages'][0].get('form_fields') or []


def _saved():
    session = entry.sessions[SID]
    return save_pdf._assemble_pdf(session, session['pages'])


def test_every_change_is_one_undo_step(post):
    f = _add(post, 300, type='text', name='Town')
    post('update_form_field', field_id=f['id'], updates={'name': 'City', 'required': True})
    post('delete_form_field', field_id=f['id'])
    assert _fields() == []
    post('undo')
    assert [(x['name'], x['required']) for x in _fields()] == [('City', True)]
    post('undo')
    assert [x['name'] for x in _fields()] == ['Town']
    post('undo')
    assert _fields() == []
    post('redo')
    assert [x['name'] for x in _fields()] == ['Town']


def test_names_stay_apart_except_in_a_radio_group(post):
    assert _add(post, 300, type='text', name='Town')['name'] == 'Town'
    assert _add(post, 270, type='text', name='Town')['name'] != 'Town'
    a = _add(post, 240, type='radio', name='Colour')
    b = _add(post, 210, type='radio', name='Colour')
    assert a['name'] == b['name'] == 'Colour' and a['choice'] != b['choice']


def test_choices_and_groups_survive_a_save(post):
    _add(post, 300, type='dropdown', name='Size', options=['Small', ' Large ', ''])
    a = _add(post, 240, type='radio', name='Colour')
    b = _add(post, 210, type='radio', name='Colour')
    post('update_form_field', field_id=a['id'], updates={'choice': 'Red'})
    post('fill_form', values={a['id']: 'on'})
    post('fill_form', values={b['id']: 'on'})
    assert [f['value'] for f in _fields() if f['type'] == 'radio'] == ['off', 'on']
    back = form_utils.extract_all_form_fields(_saved())[0]
    size = next(f for f in back if f['type'] == 'dropdown')
    assert size['options'] == ['Small', 'Large']
    radios = [f for f in back if f['type'] == 'radio']
    assert [f['name'] for f in radios] == ['Colour', 'Colour']
    got = {f['y1']: f['value'] for f in radios}
    assert got == {240: 'off', 210: 'on'}
    with pikepdf.open(io.BytesIO(_saved())) as pdf:
        assert len(pdf.Root.AcroForm.Fields) == 2, 'the group is one field with two buttons'


if __name__ == '__main__':
    import sys
    sys.exit(pytest.main([__file__, '-q']))
