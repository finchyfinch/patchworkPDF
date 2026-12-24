"""Signatures the user chose to keep, as pictures in their own data folder."""
import base64
import json
import os
import re
import uuid

MAX_KEPT = 5
_MAX_CHARS = 2_000_000
_PNG = re.compile(r'data:image/png;base64,([A-Za-z0-9+/=]+)')


def _path():
    from platform_io import platform_paths
    return os.path.join(platform_paths.user_data_dir(), 'signatures.json')


def kept():
    try:
        with open(_path(), encoding='utf-8') as f:
            rows = json.load(f)
        return [r for r in rows if isinstance(r, dict) and _valid(r.get('image'))][:MAX_KEPT]
    except (OSError, ValueError, TypeError):
        return []


def _valid(image):
    m = _PNG.fullmatch(image) if isinstance(image, str) and len(image) <= _MAX_CHARS else None
    if not m:
        return False
    try:
        return base64.b64decode(m[1], validate=True).startswith(b'\x89PNG')
    except ValueError:
        return False


def _write(rows):
    tmp = _path() + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(rows, f)
    os.replace(tmp, _path())


def keep(image):
    """Add one, newest first; the oldest makes room.  None if it is no picture."""
    if not _valid(image):
        return None
    rows = [r for r in kept() if r['image'] != image]
    rows = [{'id': uuid.uuid4().hex, 'image': image}] + rows
    _write(rows[:MAX_KEPT])
    return rows[:MAX_KEPT]


def forget(sig_id):
    rows = [r for r in kept() if r.get('id') != sig_id]
    _write(rows)
    return rows
