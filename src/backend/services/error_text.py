"""What a failed request tells the user, as a translation key.

Every JSON error on /api/ leaves with an `error_key` (an 'err.*' locale key) and
`error_args`; `error` keeps the English text for the log and the tests.  A route
only has to answer {'error': '...'}: `install` adds the key on the way out, so a
new route cannot forget it.  shared.js `errText` does the wording.
"""
import errno
import json

from flask import request


class UserError(RuntimeError):
    """A failure with its own translated explanation."""

    def __init__(self, key, text, **args):
        super().__init__(text)
        self.key, self.args_ = key, args


# Fixed answers given in many places.
_BY_TEXT = {
    'Session not found':            'err.session_gone',
    'Page not found':               'err.page_gone',
    'No pages':                     'err.no_pages_in_session',
    'Annotation not found':         'err.item_gone',
    'Not text markup':              'err.item_gone',
    'Snapshot not found':           'err.snapshot_gone',
    'Reference expired or invalid': 'err.open_again',
    'No encrypted file pending for this session': 'err.open_again',
    'Invalid file path':            'err.file_gone',
    'Link not allowed':             'err.link_not_allowed',
    'Redaction area too small':     'err.redact_too_small',
    'Stamp too small':              'err.bad_placement',
    'Bad rect':                     'err.bad_placement',
    'Bad box':                      'err.bad_placement',
    'Bad move':                     'err.bad_placement',
    'Bad callout point':            'err.bad_placement',
    'Bad text placement':           'err.bad_placement',
    'closing':                      'err.closing',
}
_DISK_FULL = {errno.ENOSPC, getattr(errno, 'EDQUOT', errno.ENOSPC)}
_NO_ACCESS = {errno.EACCES, errno.EPERM, errno.EROFS}
_GONE      = {errno.ENOENT, errno.ENOTDIR, errno.ENODEV, errno.ENXIO}
_WIN_FULL, _WIN_GONE = {39, 112}, {53, 55, 64, 67, 1231}      # incl. a dropped network drive


def describe(exc):
    """An exception as {'error', 'error_key', 'error_args'}."""
    out = {'error': str(exc) or type(exc).__name__, 'error_args': {}}
    win = getattr(exc, 'winerror', None)
    if isinstance(exc, UserError):
        out['error_key'], out['error_args'] = exc.key, exc.args_
    elif isinstance(exc, OSError) and (exc.errno in _DISK_FULL or win in _WIN_FULL):
        out['error_key'] = 'err.disk_full'
    elif isinstance(exc, OSError) and (exc.errno in _GONE or win in _WIN_GONE):
        out['error_key'] = 'err.file_gone'
    elif isinstance(exc, OSError) and exc.errno in _NO_ACCESS:
        out['error_key'] = 'err.no_access'
    elif isinstance(exc, MemoryError):
        out['error_key'] = 'err.out_of_memory'
    else:
        out['error_key'], out['error_args'] = 'err.unexpected', {'detail': out['error']}
    return out


def key_for(text, status, generic=False):
    """(key, args) for an answer that named none.  *generic*: Flask's own wording
    for a status, which says nothing worth repeating."""
    if text in _BY_TEXT:
        return _BY_TEXT[text], {}
    if status == 429:
        return 'err.busy', {}
    if status == 403:
        return 'err.refused', {}
    if generic or not text:
        return 'err.unexpected_plain', {}
    return 'err.unexpected', {'detail': str(text)[:200]}


def install(app):
    @app.after_request
    def _name_the_error(resp):
        if resp.status_code < 400 or not resp.is_json or not request.path.startswith('/api/'):
            return resp
        body = resp.get_json(silent=True)
        if not isinstance(body, dict) or 'error' not in body or body.get('error_key'):
            return resp
        # 'status' is only in the answers made from a Flask HTTP error
        body['error_key'], body['error_args'] = key_for(
            body['error'], resp.status_code, generic='status' in body)
        resp.set_data(json.dumps(body))
        return resp
