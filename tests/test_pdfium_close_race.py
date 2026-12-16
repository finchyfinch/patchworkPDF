"""pypdfium2's close() must survive the garbage collector freeing a page.

close() walks the document's set of child weakrefs; a page freed by the
collector during that walk shrinks the set and raised "Set changed size during
iteration" - seen on the macOS arm64 CI runner in the field-drawing extraction
(test_centred_origin) in v3.6.  pdf/pdfium_safety.py guards every close.

The scenario below reproduces it every time without the guard: pages kept
alive only by a reference cycle (so the collector, not a refcount, frees them)
and a collector threshold of 1 so the walk's own allocations trigger it.
"""
import gc
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'backend'))

import pypdfium2 as pdfium                         # noqa: E402
from pypdfium2.internal import bases               # noqa: E402

from pdf import pdfium_safety                      # noqa: E402

_PDF = open(os.path.join(HERE, 'fixtures', 'text_page.pdf'), 'rb').read()


def _close_with_cyclic_pages(close):
    gc.collect()                    # start clean
    doc = pdfium.PdfDocument(_PDF)
    for _ in range(40):
        page = doc[0]
        page._cycle = page          # only the cycle keeps it alive
    del page                        # now garbage, but not yet collected
    old = gc.get_threshold()
    gc.set_threshold(1, 1, 1)
    try:
        close(doc)
    finally:
        gc.set_threshold(*old)


def test_scenario_reproduces_the_race_without_the_guard():
    original = getattr(bases.AutoCloseable.close, '__wrapped__',
                       bases.AutoCloseable.close)
    failures = 0
    for _ in range(10):
        try:
            _close_with_cyclic_pages(original)
        except RuntimeError as exc:
            assert 'changed size during iteration' in str(exc)
            failures += 1
    # If a pypdfium2 release fixes close() upstream this stops reproducing;
    # the guard is then redundant but harmless.
    if failures == 0:
        import pytest
        pytest.skip('pypdfium2 close() no longer races (fixed upstream?)')


def test_guarded_close_survives_the_collector():
    assert pdfium_safety.install()
    for _ in range(25):
        _close_with_cyclic_pages(lambda d: d.close())


def test_guard_is_idempotent_and_keeps_close_working():
    assert pdfium_safety.install() and pdfium_safety.install()
    close = bases.AutoCloseable.close
    assert getattr(close, '_pw_safe_close', False)
    assert not getattr(close.__wrapped__, '_pw_safe_close', False)  # not double-wrapped
    doc = pdfium.PdfDocument(_PDF)
    assert doc[0].get_width() > 0
    assert doc.close() is True
    assert doc.close() is False     # second close is still a no-op


def test_guard_does_not_leave_the_collector_disabled():
    assert pdfium_safety.install()
    assert gc.isenabled()
    pdfium.PdfDocument(_PDF).close()
    assert gc.isenabled()


def test_heavy_loader_installs_the_guard():
    from routes import editor
    editor._heavy_init()
    assert getattr(bases.AutoCloseable.close, '_pw_safe_close', False)
