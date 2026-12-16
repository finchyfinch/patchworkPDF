"""Make pypdfium2's explicit close() safe against the garbage collector.

``AutoCloseable.close()`` first walks ``self._kids`` (a set of weakrefs to the
pages / text pages opened from it) to collect the ones still open, and only
then closes them.  A child that is already unreachable - the usual
``doc[0].get_width()`` temporary - has its weakref removed from that set by a
callback when Python frees it.  If the garbage collector runs during the walk
(any allocation can trigger it) the set changes size under the loop:

    RuntimeError: Set changed size during iteration

It happened in the field-drawing extraction on the macOS arm64 CI runner
(v3.6) and can happen at any of the many ``doc[N].something`` sites.

The walk only COLLECTS children; nothing is closed until it has finished, so
a close that fails there has changed nothing and is safe to repeat.  The patch
pauses the collector for the call (a close takes microseconds) and, should the
set still change - a child freed by reference count on another thread -
repeats it.  Installed once, from the heavy-dependency loader.
"""

import gc
import logging

logger = logging.getLogger(__name__)

_RETRIES = 3
_installed = False


def _is_kids_race(exc):
    return 'changed size during iteration' in str(exc)


def install():
    """Wrap ``AutoCloseable.close`` (idempotent).  Returns True if installed."""
    global _installed
    if _installed:
        return True
    try:
        from pypdfium2.internal import bases
        cls = bases.AutoCloseable
        original = cls.close
    except Exception as exc:                       # layout changed upstream
        logger.warning('[pdfium] close guard not installed: %s', exc)
        return False
    if getattr(original, '_pw_safe_close', False):
        _installed = True
        return True

    def close(self, *args, **kwargs):
        for attempt in range(_RETRIES):
            was_enabled = gc.isenabled()
            gc.disable()
            try:
                return original(self, *args, **kwargs)
            except RuntimeError as exc:
                if not _is_kids_race(exc) or attempt == _RETRIES - 1:
                    raise
                logger.info('[pdfium] close raced a freed page; retrying')
            finally:
                if was_enabled:
                    gc.enable()

    close._pw_safe_close = True
    close.__doc__ = original.__doc__
    close.__wrapped__ = original
    cls.close = close
    _installed = True
    return True
