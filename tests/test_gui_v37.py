"""The v3.7 interface work: Save's remembered file, the first launch, and the
rules that keep text translated and toolbars complete."""
import json
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src' / 'backend'))

import entry                                                   # noqa: E402

FRONT = ROOT / 'src' / 'frontend'
FIXTURE = ROOT / 'tests' / 'fixtures' / 'text_page.pdf'
EN = json.loads((ROOT / 'locales' / 'en.json').read_text(encoding='utf-8'))
JS = {p.name: p.read_text(encoding='utf-8-sig') for p in (FRONT / 'js').glob('*.js')}
HTML = (FRONT / 'viewer.html').read_text(encoding='utf-8-sig')
CSS = (FRONT / 'css' / 'viewer.css').read_text(encoding='utf-8-sig')


@pytest.fixture()
def post():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        yield lambda url, body=None: c.post(url, json=body or {}, headers={'X-App-Token': entry.APP_TOKEN}).get_json()


# ── Save's remembered file ───────────────────────────────────────────────────

def test_save_target_is_the_last_full_save(post, tmp_path):
    doc = post('/api/open_paths', {'paths': [str(FIXTURE)]})
    sid, ids = doc['session_id'], [p['id'] for p in doc['pages']]
    target = lambda: post('/api/save_target', {'session_id': sid})['path']
    assert target() is None                       # never the file it was opened from
    post('/api/save', {'session_id': sid, 'save_path': str(tmp_path / 'one.pdf'), 'page_ids': ids[:1]})
    assert target() is None                       # a selection is another document
    folder = tmp_path / 'out'
    post('/api/save', {'session_id': sid, 'save_path': str(folder / 'all.pdf'), 'page_ids': ids})
    assert target() == str(folder / 'all.pdf')
    (folder / 'all.pdf').unlink()
    folder.rmdir()
    assert target() is None                       # folder gone: ask again
    assert post('/api/save_target', {'session_id': 'nope'})['path'] is None


# ── First launch ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize('returning', [False, True])
def test_whats_new_is_for_returning_users_only(monkeypatch, tmp_path, returning):
    lic, seen = tmp_path / 'license.json', tmp_path / 'whats_new.json'
    monkeypatch.setattr(entry, '_license_state_file', lambda: str(lic))
    monkeypatch.setattr(entry, '_whats_new_state_file', lambda: str(seen))
    if returning:
        lic.write_text('{"accepted": true}')
    with entry.app.test_client() as c:
        h = {'X-App-Token': entry.APP_TOKEN}
        c.post('/api/accept_license', headers=h)
        assert c.get('/api/whats_new_status', headers=h).get_json()['show'] is returning


# ── Text ─────────────────────────────────────────────────────────────────────

def _slug(text):
    return re.sub(r'^_+|_+$', '', re.sub(r'[^a-z0-9]+', '_', text.lower()))


def test_every_shortcut_and_palette_command_has_a_translation():
    shared = JS['shared.js']
    shortcuts = shared[shared.index('const SHORTCUTS = ['):]
    shortcuts = shortcuts[:shortcuts.index('\n];')]
    commands = shared[shared.index('const COMMANDS = ['):]
    commands = commands[:commands.index('\n];')]
    texts = set(re.findall(r"(?:group|desc|scope): '([^']+)'", shortcuts))
    texts |= set(re.findall(r"(?:title|section): '([^']+)'", commands))
    assert len(texts) > 50
    assert not [t for t in sorted(texts) if 'cmd.' + _slug(t) not in EN]
    tools = shared[shared.index('const _PANEL_TOOLS = ['):]
    tools = re.findall(r"\['(\w+)',\s*'[^']+',\s*'([\w.]+)',\s*'[A-Z]?'\]", tools[:tools.index('\n];')])
    assert {t for t, _ in tools} == set(re.findall(r'id="at-tool-(\w+)"', HTML))
    assert all(k in EN for _, k in tools)


def test_every_tool_key_is_used_once():
    shared = JS['shared.js']
    tools = shared[shared.index('const _PANEL_TOOLS = ['):]
    keys = re.findall(r"'([A-Z])'\]", tools[:tools.index('\n];')]) + ['V', 'H']
    assert len(keys) > 15 and len(keys) == len(set(keys))


def test_every_key_used_in_scripts_exists():
    for name, src in JS.items():
        for key in re.findall(r"\bt\('((?:ui|cmd|key)\.\w+)'", src):
            assert key in EN or key + '_other' in EN, (name, key)


def test_no_english_literals_in_loading_messages():
    for name, src in JS.items():
        assert not re.findall(r"""showLoading\(\s*['"`][A-Za-z]""", src), name


def test_the_server_sends_progress_as_keys_the_page_can_word():
    back = ROOT / 'src' / 'backend'
    src = '\n'.join(f.read_text(encoding='utf-8-sig') for f in back.rglob('*.py'))
    calls = re.findall(r"set_progress\(((?:[^()]|\([^()]*\))*)\)", src)
    assert len(calls) >= 9
    for args in calls:
        assert not re.search(r'\bf"|\bf\'|…', args), args
    keys = set(re.findall(r"'(progress\.\w+)'", src))
    assert len(keys) >= 12
    for lang in ('en', 'de', 'fr', 'es', 'it'):
        d = json.loads((ROOT / 'locales' / f'{lang}.json').read_text(encoding='utf-8'))
        assert not keys - set(d), lang
        assert set(re.findall(r'\{(\w+)\}', ' '.join(d[k] for k in keys))) <= {'n', 'total'}
    from pdf import ocr_utils
    for name in ('RENDER', 'PREP', 'PASS1', 'PASS2', 'FINALISE'):
        assert getattr(ocr_utils, 'OCR_STAGE_' + name)[1] in keys
    assert "window.t(p.label, {n: p.current, total: p.total})" in JS['shared.js']


# ── Toolbars and styles ──────────────────────────────────────────────────────

def test_toolbar_buttons_that_lose_their_label_keep_an_icon_and_a_tooltip():
    buttons = re.findall(r'<button data-shed="\d"[^>]*>.*?</button>', HTML, re.S)
    assert len(buttons) >= 18
    for b in buttons:
        assert '<svg' in b and 'title="' in b, b[:120]


def test_the_markup_carries_state_not_styling():
    # Looks live in viewer.css; the only inline style is the display that
    # scripts flip.
    assert set(re.findall(r'\sstyle="([^"]*)"', HTML)) <= {'display:none', 'display:flex'}
    used = {c for v in re.findall(r'\sclass="([^"]*)"', HTML) for c in v.split()}
    ours = {c for c in used if re.match(r'(dlg|field|opt|hf|whats-new|about|pp|grid-empty)-|dlg$', c)}
    assert len(ours) > 30
    assert not [c for c in ours if not re.search(r'\.' + re.escape(c) + r'(?![\w-])', CSS)]


def test_styles_need_nothing_from_the_internet():
    assert '@import' not in CSS
    assert not re.findall(r"url\(['\"]?https?:", CSS)


def test_labels_do_not_wrap_and_sizes_are_not_animated():
    # fitToolbars measures the row: wrapped labels would "fit", and an animated
    # size would be measured half-way.
    assert re.search(r'#toolbar > \*,\.toolbar > \*[^{]*\{[^}]*white-space:nowrap', CSS)
    btn = re.search(r'\n\.btn\{.*?\}', CSS, re.S).group(0)
    assert 'transition:all' not in btn


def test_every_viewer_script_is_loaded_served_and_shipped():
    """The viewer is one program in several files, so a file left out of any of
    these lists is a blank window."""
    in_page = re.findall(r'<script src="/(viewer-[\w-]+)\.js">', HTML)
    assert in_page == list(entry.VIEWER_SCRIPTS)
    assert set(in_page) == {n[:-3] for n in JS if n.startswith('viewer-')}
    assert in_page[-1] == 'viewer-boot'
    with entry.app.test_client() as c:
        for name in in_page:
            r = c.get(f'/{name}.js')
            assert r.status_code == 200 and 'javascript' in r.content_type, name
        assert c.get('/viewer-nothing.js').status_code == 404


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
