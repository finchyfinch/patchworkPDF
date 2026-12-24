"""Every failure the server reports can be worded in the user's language
(services/error_text.py names it, shared.js errText words it)."""
import errno
import io
import json
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src' / 'backend'))

import entry                                                   # noqa: E402
from routes import documents                                   # noqa: E402
from services import error_text                                # noqa: E402

FIXTURE = ROOT / 'tests' / 'fixtures' / 'text_page.pdf'
LOCALES = {l: json.loads((ROOT / 'locales' / f'{l}.json').read_text(encoding='utf-8'))
           for l in ('en', 'de', 'fr', 'es', 'it')}
BACKEND = {f: f.read_text(encoding='utf-8-sig') for f in (ROOT / 'src' / 'backend').rglob('*.py')}
JS = {f.name: f.read_text(encoding='utf-8-sig') for f in (ROOT / 'src' / 'frontend' / 'js').glob('*.js')}


@pytest.fixture()
def post():
    entry.app.config['TESTING'] = False       # an unexpected exception must answer, not raise
    with entry.app.test_client() as c:
        yield lambda url, body=None, **kw: c.post(
            url, headers={'X-App-Token': entry.APP_TOKEN}, **(kw or {'json': body or {}}))


def test_every_key_has_wording_with_the_same_blanks():
    used = set(re.findall(r"'(err\.\w+)'", '\n'.join([*BACKEND.values(), *JS.values()])))
    assert len(used) > 40
    for lang, d in LOCALES.items():
        assert not used - set(d), lang
        for k in used:
            assert set(re.findall(r'\{(\w+)\}', d[k])) == set(re.findall(r'\{(\w+)\}', LOCALES['en'][k])), (lang, k)


def test_known_answers_are_still_the_ones_the_routes_give():
    source = '\n'.join(t for f, t in BACKEND.items() if f.name != 'error_text.py')
    assert not [t for t in error_text._BY_TEXT if f"'{t}'" not in source]


@pytest.mark.parametrize('url,body,status,key', [
    ('/api/rotate', {'session_id': 'x', 'page_id': 'y'}, 404, 'err.session_gone'),
    ('/api/viewer/undo', {'session_id': 'x'}, 404, 'err.session_gone'),
    ('/api/retry_encrypted', {'ref': 'x', 'password': 'y'}, 400, 'err.open_again'),
    ('/api/no_such_route', {}, 404, 'err.unexpected_plain'),
])
def test_answers_carry_a_key(post, url, body, status, key):
    r = post(url, body)
    assert (r.status_code, r.get_json()['error_key']) == (status, key)
    assert r.get_json()['error']                      # the English stays, for the log


def test_a_refused_request_carries_a_key():
    with entry.app.test_client() as c:
        r = c.post('/api/rotate', json={})
    assert r.status_code == 403 and r.get_json()['error_key'] == 'err.refused'


def test_an_unknown_error_keeps_its_detail(post):
    r = post('/api/diagnostics/log_level', {'level': 'LOUD'})
    body = r.get_json()
    assert body['error_key'] == 'err.unexpected' and body['error_args']['detail'] == body['error']


@pytest.mark.parametrize('exc,key', [
    (OSError(errno.ENOSPC, 'No space left on device'), 'err.disk_full'),
    (PermissionError(errno.EACCES, 'Permission denied'), 'err.no_access'),
    (FileNotFoundError(errno.ENOENT, 'No such file'), 'err.file_gone'),
    (MemoryError(), 'err.out_of_memory'),
    (ValueError('odd'), 'err.unexpected'),
    (error_text.UserError('err.convert_manually', 'x'), 'err.convert_manually'),
])
def test_exceptions_in_plain_words(exc, key):
    assert error_text.describe(exc)['error_key'] == key


def test_files_that_cannot_be_opened_say_which_and_why(post, tmp_path):
    bad = tmp_path / 'kaputt.pdf'
    bad.write_bytes(b'')
    r = post('/api/open_paths', {'paths': [str(bad), str(tmp_path / 'gone.pdf')]})
    assert r.status_code == 200
    assert [(e['file'], e['error_key']) for e in r.get_json()['errors']] == [
        ('kaputt.pdf', 'err.unreadable_file'), ('gone.pdf', 'err.file_gone')]


def test_a_failed_save_says_why(post, tmp_path, monkeypatch):
    doc = post('/api/open_paths', {'paths': [str(FIXTURE)]}).get_json()
    body = {'session_id': doc['session_id'], 'save_path': str(tmp_path / 'größe.pdf')}

    def full(path, data):
        raise OSError(errno.ENOSPC, 'No space left on device', path)
    monkeypatch.setattr(documents, '_write_file_atomic', full)
    r = post('/api/save', body)
    assert r.headers['X-Save-Error-Key'] == 'err.disk_full'

    def broken(*a, **k):
        raise error_text.UserError('err.password_not_applied', 'could not apply the password')
    monkeypatch.setattr(documents, '_build_merged_pdf', broken)
    r = post('/api/save', body)
    assert r.status_code == 500 and r.get_json()['error_key'] == 'err.password_not_applied'


def test_the_page_never_shows_the_english_text_directly():
    for name, src in JS.items():
        assert not re.findall(r"throw new Error\(\s*(?:['\"`][A-Z]|\w+\.error|apiErr)", src), name
        assert not re.findall(r'showToast\([^;\n]*\b(?:data|res|err|d)\.error\b', src), name
        assert 'data.errors[0], ' not in src.replace('errText(data.errors[0]), ', ''), name


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
