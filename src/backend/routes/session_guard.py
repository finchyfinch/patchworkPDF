"""Running a request under its document's lock."""
import functools

from flask import request

from pdf import pdf_core as _pdf_core


def serialised_on_session(sessions):
    """The decorator the routes that change a document use."""
    def _serialised_on_session(fn):
        """Run a handler under the session lock, start to finish.

        Every annotation mutation is a read-modify-write of one page's PDF bytes
        PLUS a push onto the shared undo stack, and Flask serves concurrently.
        Taking the lock only for the snapshot push (which is all these handlers
        used to do) leaves the read and the write outside it, so two mutations of
        the same page overlap: both read the same bytes, the second write is
        built from a page that never saw the first, and one annotation silently
        disappears.  The undo stack is then holding two snapshots of the SAME
        state — and _annot_apply discards a snapshot equal to the current bytes,
        so one Ctrl+Z reaches past the action the user meant to reverse.  That is
        the "undo sometimes does nothing" / "removed lines out of order" pair.

        The viewer queues DRAWN annotations through one promise chain, but the
        lift delete, the sticky add, the popup edit and undo itself do not, so
        overlapping requests are ordinary traffic, not an edge case.  Correctness
        belongs here rather than in the client's queueing discipline.

        get_session_lock is reentrant, so _annot_push_undo's own acquisition
        nests harmlessly; the native render lock is always taken INSIDE this one,
        never the reverse.
        """
        @functools.wraps(fn)
        def _locked(*args, **kwargs):
            body    = request.get_json(silent=True) or {}
            session = sessions.get(body.get('session_id', ''))                 if isinstance(body, dict) else None
            if session is None:
                return fn(*args, **kwargs)    # the handler reports the 404 itself
            with _pdf_core.get_session_lock(session):
                return fn(*args, **kwargs)
        return _locked
    return _serialised_on_session
