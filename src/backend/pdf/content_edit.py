"""Working inside a page's content stream: where injected text lands, and
removing text and picture areas for good."""
from pypdf.generic import ArrayObject
from pypdf.generic import DictionaryObject
from pypdf.generic import NameObject
import logging
import re

logger = logging.getLogger(__name__)


def _get_injection_ctm(pypdf_page):
    """
    Detect the effective CTM at the END of the content stream.
    This is what newly appended content will see as its starting CTM.

    Only cm operators at q/Q nesting depth 0 persist to end of stream.
    Operators inside q/Q pairs are undone by Q and do NOT affect appended content.
    Returns (a,b,c,d,e,f) or None if identity.

    Uses raw content stream tokenisation rather than extract_text() visitor,
    because extract_text() fires no callbacks on image-only (scanned) pages.
    """

    def _is_nontrivial(a, b, c, d, e, f):
        # Only the identity matrix is trivial; any scaling/rotation/translation
        # must be detected so its inverse is pre-applied before injected markup.
        # Previously this returned False for any positive-scaling matrix, which
        # caused markup on scanner-generated PDFs (depth-0 scaling CTM such as
        # "0.24 0 0 0.24 0 0 cm") to be rendered at the wrong size/position.
        return not (abs(a - 1.0) < 0.001 and abs(d - 1.0) < 0.001 and
                    abs(b) < 0.001 and abs(c) < 0.001 and
                    abs(e) < 0.001 and abs(f) < 0.001)

    # Read raw content stream bytes
    try:
        contents = pypdf_page.get('/Contents')
        if contents is None:
            return None

        obj = contents.get_object() if hasattr(contents, 'get_object') else contents
        if isinstance(obj, ArrayObject):
            raw = b'\n'.join(
                o.get_object().get_data() for o in obj
                if hasattr(o.get_object(), 'get_data')
            )
        elif hasattr(obj, 'get_data'):
            raw = obj.get_data()
        else:
            return None
    except Exception:
        return None

    # Tokenise: split on whitespace, collect runs of 6 numbers followed by 'cm'
    tokens = raw.split()
    depth = 0
    top_level_ctms = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == b'q':
            depth += 1
        elif tok == b'Q':
            depth = max(0, depth - 1)
        elif tok == b'cm' and i >= 6 and depth == 0:
            try:
                nums = [float(tokens[i-6+j]) for j in range(6)]
                a,b,c,d,e,f = nums
                if _is_nontrivial(a,b,c,d,e,f):
                    top_level_ctms.append((round(a,6),round(b,6),round(c,6),
                                           round(d,6),round(e,6),round(f,6)))
            except Exception:
                pass
        i += 1

    if top_level_ctms:
        # Return the LAST top-level cm (cumulative effect at end of stream)
        return top_level_ctms[-1]
    return None


def _invert_matrix(a,b,c,d,e,f):
    """Compute inverse of 2D affine matrix."""
    det = a*d - b*c
    if abs(det) < 1e-10:
        return None
    return d/det, -b/det, -c/det, a/det, (c*f-d*e)/det, (b*e-a*f)/det


def _ensure_extgstate(writer, page, alpha):
    """Ensure an ExtGState with the given non-stroke and stroke alpha is in the
    page /Resources. Returns the resource name (e.g. '/GS1')."""
    resources = page.get('/Resources')
    if hasattr(resources, 'get_object'):
        resources = resources.get_object()
    if resources is None:
        resources = DictionaryObject()
        page[NameObject('/Resources')] = resources

    ext_gs = resources.get('/ExtGState')
    if hasattr(ext_gs, 'get_object'):
        ext_gs = ext_gs.get_object()
    if ext_gs is None:
        ext_gs = DictionaryObject()
        resources[NameObject('/ExtGState')] = ext_gs

    # Reuse an existing entry with matching alpha if present
    for k, v in ext_gs.items():
        try:
            gs_obj = v.get_object() if hasattr(v, 'get_object') else v
            ca = gs_obj.get('/ca')
            CA = gs_obj.get('/CA')
            if ca is not None and abs(float(ca) - alpha) < 1e-4 and \
               CA is not None and abs(float(CA) - alpha) < 1e-4:
                return str(k)
        except Exception:
            pass

    # Pick next /GSn name
    nums = []
    for k in ext_gs.keys():
        try:
            nums.append(int(str(k).lstrip('/GS').lstrip('GS')))
        except Exception:
            pass
    next_num = max(nums, default=0) + 1
    new_name = '/GS' + str(next_num)

    from pypdf.generic import FloatObject
    gs_dict = DictionaryObject({
        NameObject('/Type'): NameObject('/ExtGState'),
        NameObject('/ca'):   FloatObject(alpha),
        NameObject('/CA'):   FloatObject(alpha),
    })
    ext_gs[NameObject(new_name)] = writer._add_object(gs_dict)
    return new_name


def _scrub_injections_at_positions(stream_bytes, target_xys, tolerance=3.0):
    """Remove emit_text BT..ET blocks (tagged '% pw_inj') whose Tm x,y position
    matches any of the given target coordinates within tolerance.

    Works cross-session: every block written by emit_text carries a '% pw_inj'
    marker in the stream itself, so we can find and remove old injections even
    when covered_text_bboxes is empty (new server session).

    target_xys  : list of (x, y) floats — the emission positions of words
                  that are about to be re-injected this pass.
    tolerance   : max distance in PDF points for a position to be considered
                  a match (default 3.0 — word bboxes are typically 5+ pt apart).
    """
    if not target_xys or not stream_bytes:
        return stream_bytes

    marker_pat = re.compile(rb'% pw_inj [0-9a-f]{8}')
    # Matches our '%.6f %.6f %.6f %.6f %.3f %.3f Tm' format
    tm_pat = re.compile(
        rb'[-+]?\d+\.\d+\s+[-+]?\d+\.\d+\s+[-+]?\d+\.\d+\s+[-+]?\d+\.\d+\s+'
        rb'([-+]?\d+\.?\d*)\s+([-+]?\d+\.?\d*)\s+Tm'
    )

    matches = list(marker_pat.finditer(stream_bytes))
    removed = 0
    # Process in reverse so removals don't shift earlier offsets
    for m in reversed(matches):
        marker_start = m.start()
        et_pos = stream_bytes.find(b'ET', marker_start)
        if et_pos == -1:
            continue
        block = stream_bytes[marker_start:et_pos + 2]
        tm_m = tm_pat.search(block)
        if not tm_m:
            continue
        try:
            inj_x = float(tm_m.group(1))
            inj_y = float(tm_m.group(2))
        except (ValueError, IndexError):
            continue
        for tx, ty in target_xys:
            if abs(inj_x - tx) <= tolerance and abs(inj_y - ty) <= tolerance:
                et_end = et_pos + 2
                while et_end < len(stream_bytes) and stream_bytes[et_end:et_end+1] in (b'\n', b'\r', b' '):
                    et_end += 1
                logger.debug(f"[SCRUB-POS] removed old injection ({inj_x:.3f},{inj_y:.3f}) "
                             f"→ target ({tx:.3f},{ty:.3f})")
                stream_bytes = stream_bytes[:marker_start] + stream_bytes[et_end:]
                removed += 1
                break
    if removed:
        logger.debug(f"[SCRUB-POS] total old injections removed: {removed}")
    return stream_bytes
