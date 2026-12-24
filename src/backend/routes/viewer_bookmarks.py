"""Viewer routes for bookmarks."""
import logging
from flask import jsonify, request
from bootstrap import recovery as _recovery
from pdf.auto_bookmarks import _auto_detect_bookmarks

logger = logging.getLogger(__name__)


def register_viewer_bookmarks_routes(app, sessions):
    """Called from register_viewer_routes."""
    @app.route('/api/viewer/bookmarks', methods=['POST'])
    def viewer_bookmarks():
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        return jsonify({'bookmarks': session.get('bookmarks', [])})

    @app.route('/api/viewer/add_bookmark', methods=['POST'])
    def viewer_add_bookmark():
        import uuid as _uuid
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        page_id = data.get('page_id', '')
        if not any(p['id'] == page_id for p in session.get('pages', [])):
            return jsonify({'error': 'Page not found'}), 404
        title = str(data.get('title', '') or '').strip() or 'Bookmark'
        y = data.get('y')
        try:    y = float(y) if y is not None else None
        except Exception: y = None
        try:    level = max(0, int(data.get('level', 0) or 0))
        except Exception: level = 0
        bm = {'id': str(_uuid.uuid4()), 'title': title, 'page_id': page_id,
              'y': y, 'level': level}
        session.setdefault('bookmarks', []).append(bm)
        _recovery.mark_meta_dirty(session)
        return jsonify({'bookmarks': session['bookmarks'], 'added': bm})

    @app.route('/api/viewer/delete_bookmark', methods=['POST'])
    def viewer_delete_bookmark():
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        bid = data.get('bookmark_id', '')
        session['bookmarks'] = [b for b in session.get('bookmarks', [])
                                if b.get('id') != bid]
        _recovery.mark_meta_dirty(session)
        return jsonify({'bookmarks': session['bookmarks']})

    @app.route('/api/viewer/delete_bookmarks', methods=['POST'])
    def viewer_delete_bookmarks():
        """Bulk delete: every bookmark (``all``) or a chosen set (``bookmark_ids``).

        A merge of many documents can leave hundreds of outline entries, so the
        panel offers "Delete all" and "Delete selected" rather than making the
        operator click each one away.  ``all`` clears the list outright, which
        also covers the case where the client's id list has gone stale.
        """
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        bms    = session.get('bookmarks', [])
        before = len(bms)
        if data.get('all'):
            session['bookmarks'] = []
        else:
            ids = {str(i) for i in (data.get('bookmark_ids') or [])}
            session['bookmarks'] = [b for b in bms if b.get('id') not in ids]
        _recovery.mark_meta_dirty(session)
        return jsonify({'bookmarks': session['bookmarks'],
                        'deleted': before - len(session['bookmarks'])})

    @app.route('/api/viewer/rename_bookmark', methods=['POST'])
    def viewer_rename_bookmark():
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        bid   = data.get('bookmark_id', '')
        title = str(data.get('title', '') or '').strip()
        for b in session.get('bookmarks', []):
            if b.get('id') == bid and title:
                b['title'] = title
                break
        _recovery.mark_meta_dirty(session)
        return jsonify({'bookmarks': session.get('bookmarks', [])})

    @app.route('/api/viewer/move_bookmark', methods=['POST'])
    def viewer_move_bookmark():
        data      = request.json or {}
        session   = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        bid       = data.get('bookmark_id', '')
        direction = data.get('direction', '')
        bms       = session.get('bookmarks', [])
        idx       = next((i for i, b in enumerate(bms) if b.get('id') == bid), -1)
        if idx >= 0:
            if direction == 'up' and idx > 0:
                bms[idx - 1], bms[idx] = bms[idx], bms[idx - 1]
            elif direction == 'down' and idx < len(bms) - 1:
                bms[idx + 1], bms[idx] = bms[idx], bms[idx + 1]
        _recovery.mark_meta_dirty(session)
        return jsonify({'bookmarks': bms})

    @app.route('/api/viewer/auto_bookmarks', methods=['POST'])
    def viewer_auto_bookmarks():
        """Detect proposed bookmarks (printed contents page, else headings).

        Does NOT modify the session — the frontend previews the proposals and
        commits the chosen ones via /api/viewer/add_bookmarks.
        """
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        if not session.get('pages'):
            return jsonify({'proposed': [], 'source': 'none'})
        try:
            proposed, source = _auto_detect_bookmarks(session)
        except Exception as e:
            logger.exception('auto_bookmarks failed')
            return jsonify({'error': str(e)}), 500
        return jsonify({'proposed': proposed, 'source': source})

    @app.route('/api/viewer/add_bookmarks', methods=['POST'])
    def viewer_add_bookmarks():
        """Append a batch of bookmarks (used to commit auto-detected proposals)."""
        import uuid as _uuid
        data    = request.json or {}
        session = sessions.get(data.get('session_id', ''))
        if not session:
            return jsonify({'error': 'Session not found'}), 404
        valid_ids = {p['id'] for p in session.get('pages', [])}
        bms = session.setdefault('bookmarks', [])
        for item in (data.get('bookmarks') or []):
            page_id = item.get('page_id', '')
            if page_id not in valid_ids:
                continue
            title = str(item.get('title', '') or '').strip() or 'Bookmark'
            y = item.get('y')
            try:    y = float(y) if y is not None else None
            except Exception: y = None
            try:    level = max(0, int(item.get('level', 0) or 0))
            except Exception: level = 0
            bms.append({'id': str(_uuid.uuid4()), 'title': title[:200],
                        'page_id': page_id, 'y': y, 'level': level})
        _recovery.mark_meta_dirty(session)
        return jsonify({'bookmarks': bms})
