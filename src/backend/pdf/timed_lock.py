"""timed_lock.py — a reentrant lock that measures how long callers wait for it.

Every pdfium call in the app runs under one process-wide lock (`_NATIVE_LOCK`
in ocr_utils — pdfium is not thread-safe).  When the viewer feels slow, the
first question is whether the time goes into rendering or into queueing behind
another render, an OCR pass or a save.  This lock answers it: it behaves exactly
like `threading.RLock` (reentrant, `with`-able, `_is_owned()`), and for each
OUTERMOST acquisition records how long the caller waited and how long it then
held the lock.  The Diagnostics window shows the numbers.

Cost when uncontended is one non-blocking acquire plus two `perf_counter`
calls — negligible next to any pdfium call.
"""

import collections
import threading
import time

_RECENT = 200            # acquisitions kept for the "recent" figures


class TimedRLock:
    """Drop-in `threading.RLock` replacement that keeps wait/hold statistics."""

    def __init__(self, name=''):
        self.name = name
        self._lock = threading.RLock()
        self._stats_lock = threading.Lock()
        self._local = threading.local()      # per-thread depth + timings
        self._count = 0                      # outermost acquisitions
        self._contended = 0                  # ... that had to wait
        self._wait_total = 0.0
        self._wait_max = 0.0
        self._hold_total = 0.0
        self._hold_max = 0.0
        self._recent = collections.deque(maxlen=_RECENT)   # (t, wait_s, hold_s)

    # ── threading.RLock interface ────────────────────────────────────────────
    def acquire(self, blocking=True, timeout=-1):
        depth = getattr(self._local, 'depth', 0)
        if depth:                                    # reentrant: no timing
            ok = self._lock.acquire(blocking, timeout)
            if ok:
                self._local.depth = depth + 1
            return ok
        t0 = time.perf_counter()
        ok = self._lock.acquire(False)
        waited = ok is False
        if not ok:
            if not blocking:
                return False
            ok = self._lock.acquire(True, timeout)
            if not ok:
                return False
        t1 = time.perf_counter()
        self._local.depth = 1
        self._local.t_acq = t1
        self._local.wait = (t1 - t0) if waited else 0.0
        self._local.waited = waited
        return True

    def release(self):
        depth = getattr(self._local, 'depth', 0)
        if depth > 1:
            self._local.depth = depth - 1
            self._lock.release()
            return
        hold = time.perf_counter() - getattr(self._local, 't_acq', time.perf_counter())
        wait = getattr(self._local, 'wait', 0.0)
        waited = getattr(self._local, 'waited', False)
        self._local.depth = 0
        self._lock.release()                 # raises if not owned, like RLock
        with self._stats_lock:
            self._count += 1
            if waited:
                self._contended += 1
            self._wait_total += wait
            self._hold_total += hold
            if wait > self._wait_max:
                self._wait_max = wait
            if hold > self._hold_max:
                self._hold_max = hold
            self._recent.append((time.time(), wait, hold))

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()

    def _is_owned(self):
        return self._lock._is_owned()

    # ── statistics ───────────────────────────────────────────────────────────
    def stats(self):
        """Snapshot of the counters, times in milliseconds."""
        with self._stats_lock:
            recent = list(self._recent)
            count, contended = self._count, self._contended
            wait_total, wait_max = self._wait_total, self._wait_max
            hold_total, hold_max = self._hold_total, self._hold_max
        rw = [w for _, w, _ in recent]
        rh = [h for _, _, h in recent]

        def ms(v):
            return round(v * 1000.0, 1)

        return {
            'name': self.name,
            'acquisitions': count,
            'contended': contended,
            'wait_avg_ms': ms(wait_total / count) if count else 0.0,
            'wait_max_ms': ms(wait_max),
            'hold_avg_ms': ms(hold_total / count) if count else 0.0,
            'hold_max_ms': ms(hold_max),
            'recent_n': len(recent),
            'recent_wait_avg_ms': ms(sum(rw) / len(rw)) if rw else 0.0,
            'recent_wait_max_ms': ms(max(rw)) if rw else 0.0,
            'recent_hold_avg_ms': ms(sum(rh) / len(rh)) if rh else 0.0,
            'recent_hold_max_ms': ms(max(rh)) if rh else 0.0,
            'held_now': self._held_by_anyone(),
        }

    def _held_by_anyone(self):
        if self._lock.acquire(False):
            self._lock.release()
            # Acquired ourselves — but if this thread already held it, the
            # acquire was reentrant and says nothing about other threads.
            return getattr(self._local, 'depth', 0) > 0
        return True
