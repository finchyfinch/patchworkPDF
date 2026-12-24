"""Opening a document with many named destinations must not be O(links x dests).

pypdf's PdfWriter.add_page resolves each named-destination link through
`reader.named_destinations`, which re-walks the whole /Dests name tree every
time. A 180-page manual (432 internal links, 8,797 named destinations) took
~40 s to open in v3.5 for that reason alone. `_cache_named_destinations` makes
the walk happen once per reader; these tests pin that, and that the split
pages are byte-for-byte what they were without it.
"""
import _bootstrap  # noqa: F401

import io
import uuid

import pypdf
from pypdf.generic import (ArrayObject, DictionaryObject, FloatObject,
                           NameObject, NumberObject, TextStringObject)

from pdf import open_pdf  # noqa: E402
from pdf.open_pdf import _cache_named_destinations, _preload_file
from pdf.pdf_core import sessions

N_PAGES = 6
N_DESTS = 60
LINKS_PER_PAGE = 5


def _linked_pdf():
    """N_PAGES pages, N_DESTS named destinations, LINKS_PER_PAGE named links per page."""
    w = pypdf.PdfWriter()
    for _ in range(N_PAGES):
        w.add_blank_page(200, 200)
    for d in range(N_DESTS):
        w.add_named_destination(f'dest{d}', d % N_PAGES)
    for p in range(N_PAGES):
        annots = ArrayObject()
        w.pages[p][NameObject('/Annots')] = annots
        for k in range(LINKS_PER_PAGE):
            annot = DictionaryObject({
                NameObject('/Type'): NameObject('/Annot'),
                NameObject('/Subtype'): NameObject('/Link'),
                NameObject('/Rect'): ArrayObject([FloatObject(10), FloatObject(10 + k * 20),
                                                  FloatObject(100), FloatObject(25 + k * 20)]),
                NameObject('/Border'): ArrayObject([NumberObject(0)] * 3),
                NameObject('/Dest'): TextStringObject(f'dest{(p * LINKS_PER_PAGE + k) % N_DESTS}'),
            })
            annots.append(w._add_object(annot))   # add_annotation rewrites /Dest
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _split(reader):
    out = []
    for i in range(len(reader.pages)):
        w = pypdf.PdfWriter()
        w.add_page(reader.pages[i])
        b = io.BytesIO()
        w.write(b)
        out.append(b.getvalue())
    return out


def _count_full_walks(reader):
    """Wrap the reader's name-tree walk so full-tree (no-argument) calls are counted."""
    calls = {'n': 0}
    orig = reader._get_named_destinations

    def counting(*args, **kwargs):
        if not args and not kwargs:
            calls['n'] += 1
        return orig(*args, **kwargs)

    reader._get_named_destinations = counting
    return calls


def test_fixture_exercises_the_slow_path():
    """Without the cache, the name tree really is walked once per link."""
    reader = pypdf.PdfReader(io.BytesIO(_linked_pdf()))
    assert len(reader.named_destinations) == N_DESTS
    calls = _count_full_walks(reader)
    _split(reader)
    assert calls['n'] >= N_PAGES * LINKS_PER_PAGE


def test_cache_walks_the_tree_once():
    reader = pypdf.PdfReader(io.BytesIO(_linked_pdf()))
    calls = _count_full_walks(reader)
    _cache_named_destinations(reader)
    _split(reader)
    assert calls['n'] == 1


def test_cached_split_is_byte_identical():
    data = _linked_pdf()
    plain = _split(pypdf.PdfReader(io.BytesIO(data)))
    cached = _split(_cache_named_destinations(pypdf.PdfReader(io.BytesIO(data))))
    assert plain == cached


def test_cache_is_idempotent_and_returns_the_same_mapping():
    reader = pypdf.PdfReader(io.BytesIO(_linked_pdf()))
    _cache_named_destinations(reader)
    first = reader._get_named_destinations
    _cache_named_destinations(reader)
    assert reader._get_named_destinations is first
    assert set(reader.named_destinations) == {f'dest{d}' for d in range(N_DESTS)}


def test_preload_uses_the_cache(tmp_path, monkeypatch):
    """The double-click / Open path is where the 40 s was spent."""
    path = tmp_path / 'linked.pdf'
    path.write_bytes(_linked_pdf())
    seen = []
    real = open_pdf._cache_named_destinations

    def spy(reader):
        seen.append(reader)
        return real(reader)

    monkeypatch.setattr(open_pdf, '_cache_named_destinations', spy)
    sid = str(uuid.uuid4())
    sessions[sid] = {'pages': [], 'first_file_path': str(path), 'comments': {}}
    try:
        _preload_file(str(path), sid)
        assert len(sessions[sid]['pages']) == N_PAGES
        assert seen, '_preload_file split the document without the named-destination cache'
    finally:
        sessions.pop(sid, None)
