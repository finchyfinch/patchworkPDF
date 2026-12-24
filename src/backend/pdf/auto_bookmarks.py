"""Suggested bookmarks: from a contents page, else from headings."""
from pdf.page_text import _page_text_lines


# ── Auto-bookmark detection ───────────────────────────────────────────────────
# Two fallbacks for documents that ship without an embedded /Outlines tree (which
# is already imported on load by pdf_core._read_outline_bookmarks):
#   1. parse a printed "Contents / Index" page, then
#   2. failing that, detect headings by font size.
# Both return *proposed* bookmarks; nothing is committed until the user confirms.


def _toc_numbering_depth(title):
    """Depth from a leading numbering prefix like '1.2.3' → 2, else None."""
    import re
    m = re.match(r'^(\d+(?:\.\d+)+)', title)
    if m:
        return m.group(1).count('.')
    if re.match(r'^\d+[.\s]', title):
        return 0
    return None


def _looks_like_toc(lines):
    """Heuristic: does this page look like a printed table of contents?"""
    import re
    leader = re.compile(r'.+?[.…\s]{2,}\d{1,4}\s*$')
    head   = ' '.join(l['text'] for l in lines[:6]).lower()
    titled = ('table of contents' in head or 'contents' in head
              or head.strip().startswith('index'))
    leaders = sum(1 for l in lines if leader.match(l['text']))
    return (titled and leaders >= 2) or leaders >= 5


def _parse_toc_lines(lines):
    """Extract {title, printed, x, depth} entries from a contents page.

    Handles entries that wrapped onto two lines (a leading numbered fragment
    with no page number, followed by the remainder ending in the page number)
    by carrying the first fragment onto the next matched entry.
    """
    import re
    leader   = re.compile(r'^(.*?\S)[.…\s]{2,}(\d{1,4})\s*$')
    trailing = re.compile(r'^(.*\S)\s+(\d{1,4})\s*$')
    skip     = re.compile(r'^(?:table\s+of\s+)?contents$|^index$', re.I)
    numpref  = re.compile(r'^\d+(?:\.\d+)*[.\s]')
    entries  = []
    carry    = ''
    for l in lines:
        t = l['text'].strip()
        if not t:
            continue
        m = leader.match(t) or trailing.match(t)
        if not m:
            # A numbered line with no page number is likely the first visual
            # line of a wrapped entry — hold it to prepend to the next entry.
            carry = t if (numpref.match(t) and not carry) else ''
            continue
        title = m.group(1).strip(' .…\t')
        try:
            printed = int(m.group(2))
        except ValueError:
            carry = ''
            continue
        if carry and not numpref.match(title):
            title = (carry + ' ' + title).strip()
        carry = ''
        if len(title) < 2 or skip.match(title):
            continue
        entries.append({'title': title, 'printed': printed,
                        'x': l['x'], 'depth': _toc_numbering_depth(title)})
    return entries


def _assign_levels(entries):
    """Set 'level' on each entry from numbering depth, else x-indent buckets."""
    if any(e['depth'] is not None for e in entries):
        for e in entries:
            e['level'] = min(3, e['depth'] if e['depth'] is not None else 0)
        return
    xs = sorted({round(e['x'] / 6.0) * 6 for e in entries})   # ~6pt buckets
    rank = {x: min(3, i) for i, x in enumerate(xs)}
    for e in entries:
        e['level'] = rank[round(e['x'] / 6.0) * 6]


def _norm(s):
    import re
    return re.sub(r'[^a-z0-9]', '', s.lower())


def _strip_numbering(title):
    """Drop a leading '1.2.3' / '1. ' style numbering prefix from a title."""
    import re
    return re.sub(r'^\d+(?:\.\d+)*\.?\s*', '', title)


def _cached_lines(pages, idx, cache):
    """_page_text_lines(idx) with a per-detection cache (pages get re-read a lot
    during offset anchoring and per-entry refinement)."""
    lines = cache.get(idx)
    if lines is None:
        lines = cache[idx] = _page_text_lines(pages[idx]['pdf_bytes'])
    return lines


def _toc_page_offset(pages, toc_idx, entries, cache):
    """Estimate the printed-page → physical-index offset by anchoring on titles.

    Matches several early entry titles to the page that actually starts with
    them; the most common offset wins.  This is only a starting guess —
    _refine_entry_page snaps each bookmark to the exact page afterwards.  Falls
    back to assuming content starts right after the contents page.
    """
    from collections import Counter
    n = len(pages)
    window_end = min(n, toc_idx + 1 + 80)
    anchors = []
    for e in entries[:10]:
        target = _norm(_strip_numbering(e['title']))[:40]
        if len(target) < 4:
            continue
        for pidx in range(toc_idx + 1, window_end):
            lines = _cached_lines(pages, pidx, cache)
            if _looks_like_toc(lines):          # a 2nd contents page is a magnet
                continue
            if any(_norm(l['text']).startswith(target) for l in lines):
                anchors.append(pidx - e['printed'])
                break
    if anchors:
        return Counter(anchors).most_common(1)[0][0]
    printed_min = min((e['printed'] for e in entries), default=1)
    return (toc_idx + 1) - printed_min


def _refine_entry_page(pages, guess_idx, title, cache, toc_idx, radius=6):
    """Snap an entry to the nearby page that actually begins with its heading.

    Searches ±radius pages around the offset-based guess for a line that *starts
    with* the heading text (a contents page or body mention merely *containing*
    it doesn't count), skipping any contents page, and prefers the page where the
    heading is in its largest font — which beats a running header that repeats
    the title on every page of a section.  Returns (physical_idx, y_top) so the
    bookmark lands on the heading; falls back to the offset guess.
    """
    n = len(pages)
    target  = _norm(title)
    target2 = _norm(_strip_numbering(title))
    if len(target) < 3:
        return guess_idx, None
    lo = max(toc_idx + 1, guess_idx - radius)
    hi = min(n, guess_idx + radius + 1)
    cands = []   # (height, -distance_to_guess, pidx, y_top)
    for pidx in range(lo, hi):
        lines = _cached_lines(pages, pidx, cache)
        if _looks_like_toc(lines):
            continue
        for l in lines:
            ln = _norm(l['text'])
            if not ln:
                continue
            if ((len(target) >= 4 and ln.startswith(target)) or
                    (len(target2) >= 4 and ln.startswith(target2))):
                cands.append((l['height'], -abs(pidx - guess_idx), pidx, l['y_top']))
                break
    if not cands:
        return guess_idx, None
    cands.sort(reverse=True)               # biggest font, then closest to guess
    _, _, pidx, y_top = cands[0]
    return pidx, y_top


def _detect_toc_bookmarks(session):
    """Tier 2 — parse a printed contents page into proposed bookmarks."""
    pages = session['pages']
    n = len(pages)
    scan_to = min(n, max(3, n // 8 + 2))      # only early pages can be the TOC
    cache = {}
    for toc_idx in range(scan_to):
        lines = _cached_lines(pages, toc_idx, cache)
        if not lines or not _looks_like_toc(lines):
            continue
        entries = _parse_toc_lines(lines)
        if len(entries) < 3:
            continue
        _assign_levels(entries)
        offset = _toc_page_offset(pages, toc_idx, entries, cache)
        out = []
        for e in entries:
            guess = min(max(0, e['printed'] + offset), n - 1)
            phys, y = _refine_entry_page(pages, guess, e['title'], cache, toc_idx)
            if 0 <= phys < n:
                out.append({'title': e['title'][:160], 'page_id': pages[phys]['id'],
                            'page_idx': phys, 'y': y, 'level': e['level']})
        if out:
            return out
    return []


def _detect_heading_bookmarks(session, cap=150):
    """Tier 3 — detect headings by font size across the whole document."""
    pages = session['pages']
    per_page, all_h = [], []
    for rec in pages:
        lines = _page_text_lines(rec['pdf_bytes'])
        per_page.append(lines)
        all_h.extend(l['height'] for l in lines if l['height'] > 0)
    if not all_h:
        return []
    all_h.sort()
    body = all_h[len(all_h) // 2]            # median glyph height = body text
    cand = []
    for idx, (rec, lines) in enumerate(zip(pages, per_page)):
        for l in lines:
            t = l['text'].strip()
            if not t or l['height'] <= body * 1.35:
                continue
            # Title-shape filters: real headings aren't bulleted list items or
            # full sentences (which end in sentence punctuation / start lowercase).
            if t[0] in '•◦‣·*–—-':
                continue
            if t[-1] in '.,;:':
                continue
            first = next((ch for ch in t if ch.isalpha()), '')
            if first and first.islower():
                continue
            if len(t.split()) > 12 or t.replace('.', '').replace(' ', '').isdigit():
                continue
            cand.append({'title': t[:160], 'page_id': rec['id'], 'page_idx': idx,
                         'y': l['y_top'], 'h': round(l['height'], 1)})
    if not cand:
        return []
    tiers = sorted({c['h'] for c in cand}, reverse=True)[:3]
    def level_for(h):
        for i, s in enumerate(tiers):
            if h >= s - 0.2:
                return i
        return len(tiers) - 1
    for c in cand:
        c['level'] = level_for(c['h'])
        c.pop('h', None)
    return cand[:cap]


def _auto_detect_bookmarks(session):
    """Run the fallbacks in order. Returns (proposals, source)."""
    toc = _detect_toc_bookmarks(session)
    if toc:
        return toc, 'toc'
    headings = _detect_heading_bookmarks(session)
    if headings:
        return headings, 'headings'
    return [], 'none'
