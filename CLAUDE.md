# PatchworkPDF — notes for Claude Code

A lightweight PDF editor (Flask backend + WebView2 frontend) published on
SourceForge as PatchworkPDF. This file travels with every versioned folder
copy — keep it updated when project-wide facts change.

## Versioning workflow (no git)

- The current version folder is a git repo pushed to
  `github.com/finchyfinch/patchworkPDF` (`main`). CI (`.github/workflows/build.yml`)
  builds on every push to `main`; only a `v*` tag makes a release, so commit
  unreleased work without tagging. Each release is still also a full folder copy:
  `C:\workspace\patchworkPDF\Source\patchworkPDF_source_v<X.YY>\`, with older
  versions moved to `Source\Old\`.
- Folders named `... - Copy` are throwaway backups taken before a change
  session. Never fix, reference, or seed anything from them.
- Consequence: any fix to config files (`.claude/launch.json`, this file, etc.)
  only persists if the *next* version folder is copied from the folder that
  received the fix.
- The running app's version comes from `version.json` in the project root.

## Every change set: changelog + What's New

- **Update `docs\changelog.docx`** with each user-facing change: a version
  heading paragraph (the bare number, `Normal`), one `List Paragraph` bullet per
  change, a blank paragraph; newest first. The update notifier downloads this
  file and parses it (`check_for_updates._notes_for_version`) — clone the
  previous release's paragraphs and check the parser reads the new entry.
- **Add the release's key changes to the What's New popup**
  (`#whats-new-modal` in `viewer.html`), every string in all five `locales\`
  files. **Show ONLY the latest release** (owner's call, v3.6): replace the
  previous release's items and remove their keys from every locale — do not
  stack older notes underneath. The full history lives in the changelog.
- The Flatpak metainfo needs a `<release>` for the new version too, or
  `build_flatpak.sh` refuses to build.

## Layout (since the v2.15 restructure)

- **Entry point: `src\backend\entry.py`** — it moved here from the project
  root in v2.15. If a launch config or doc says plain `entry.py`, it is stale;
  fix it rather than working around it.
- `src\backend\` — Flask app: `routes\`, `services\` (e.g.
  `check_for_updates.py`), `platform_io\` (paths per OS), `bootstrap\`, `i18n\`,
  `pdf\`.
- `src\frontend\` — `viewer.html` (the single SPA shell since v2.00; there is
  no `editor.html`), `css\`, `js\`. In `js\`: `layout.js` the page/word layout
  model, `shared.js` common helpers, and the viewer.
- **The viewer is one program in twelve files (`js\viewer-*.js`, v3.7).** They are
  classic scripts sharing one top-level scope, loaded in the order of
  `VIEWER_SCRIPTS` in entry.py: tabs, pages, files, comments, annotations,
  print, select, forms, page-tools, fill, document, boot. Function hoisting stops at the file,
  so code that runs WHILE loading may only call earlier files; start-up work
  belongs in `viewer-boot.js`. A new file goes in viewer.html and
  `VIEWER_SCRIPTS` (setup.py and the test harness pick it up);
  `tests/test_gui_v37.py` compares the lists.
- **`pdf\` does the work, `routes\` only answers requests (v3.7 split).**
  `pdf_core` sessions, locks, progress, thumbnails; `open_pdf` every way a file
  is opened; `save_pdf` assembling and encrypting; `convert` Office/images;
  `doc_info`; `page_geometry`; `page_render`; `page_text`; `page_search`;
  `annot_read`, `annot_appearance`; `auto_bookmarks`; `undo_history`; and for
  `apply_edits`: `edit_fonts`, `edit_items`, `content_edit`; `erase` and
  `page_rewrite` (taking content out), `searchable`, `page_links`, `flatten`,
  `measure`. Routes:
  `documents` (open, save, compress), `viewer` plus `viewer_annotations`,
  `viewer_bookmarks`, `viewer_page_tools`, `viewer_forms`, `viewer_document_tools`. Tests must patch a
  name in the module that USES it.
- `routes\editor.py` has no Editor behind it any more: it is the extraction /
  OCR / `apply_edits` library the viewer's page tools call, plus the lazy
  heavy-deps guard (`_NEEDS_HEAVY`) and Layout's `/api/header_footer`. Its
  `/api/editor/*` routes were removed with the Editor. **A new viewer route
  that calls into it must be added to `_NEEDS_HEAVY`**, or it fails in the
  moments after launch before the background load finishes.
- `locales\` — UI strings; keep `data-i18n` keys in sync when editing HTML.
  **`data-i18n` replaces the element's FIRST text node**, so put it on the
  span that holds only the translatable words — on the whole Layout title it
  turned "Patchwork PDF — Layout" into "Layout PDF — Layout" (fixed v3.6).
- `assets\tessdata\*.traineddata` — ~11 MB of OCR language data (eng/spa/fra/
  deu/ita). **Part of the shipped payload, not optional and not git-ignored** —
  a folder copy that loses them yields an installer that only OCRs in English.
  Restore/verify on any platform with `python tools\fetch_tessdata.py`
  (`--verify` to check only). Windows/macOS bundle them via `setup.py`; the
  Flatpak downloads its own pinned copies. See `assets\tessdata\README.md`.
- **Shipped files in a frozen build: `platform_paths.frozen_data_dir()`,
  never `dirname(sys.executable)`.** A macOS `.app` keeps them in
  `Contents/Resources`; `Contents/MacOS` has the executable plus symlinks to
  the sub-FOLDERS only, so loose files (LICENSE.txt, version.json) were
  "missing" on macOS 3.4. `tests/test_frozen_data_dir.py` fails on any new
  `dirname(sys.executable)` under `src/backend`.
- **First-run language on macOS comes from NSLocale** (`i18n_py.os_lang`,
  handed to the page as `PW_PREFS.os_lang`), not WKWebView's
  `navigator.language` — 3.4 opened in German on an English Mac. Logged as
  `[LANG] first run: ...`. Once chosen, it is saved in `lang.txt`.
- **The macOS build ad-hoc signs the whole bundle** (`make_dmg.sh`). cx_Freeze
  signs each binary but not the `.app`; downloaded, that reads as "damaged and
  can't be opened" with no override.
- User state (update prefs, license, recents) lives in
  `%LOCALAPPDATA%\PatchworkPDF\`, not in the project.

## Native-window traps (pywebview / WebView2)

- **pywebview serialises the whole DOM into every DOM event it sends to Python.**
  `webview/js/api.js` runs any `Node`-valued event property through
  `domJSON.toJSON` with its default `deep: true`, so a `drop` on `#layout-main`
  used to ship the entire page grid — every card's inline
  `data:image/png;base64,...` thumbnail included — across the bridge. At ~100
  pages that froze the UI thread for seconds. `entry.py`'s
  `_shallow_dom_serialization()` forces `deep: false` at page load; keep it, and
  never assume a Python-side DOM handler is cheap.
- **A native modal steals keyboard focus from the page and does not give it
  back.** After the OS Save/Open dialog (or the print preview iframe) closes,
  focus sits on the WinForms host, not the WebView2 child, so document-level
  shortcuts go dead while toolbar clicks keep working — the "Ctrl+P does nothing
  after a Layout save" report. Every path that opens a native modal must call
  `win_chrome.focus_web_content()` (Python) / `restoreWebFocus()` (JS) on the way
  out.
  - **One push is not enough, and `SetFocus` can silently no-op.** Windows moves
    focus again while the modal is destroyed, so a push made a moment too early
    is undone; and the first `Chrome_RenderWidgetHostHWND` under the window is
    not necessarily the page's (the print preview spins up its own, and a
    torn-down one outlives its frame). `focus_web_content` therefore tries every
    visible candidate and CHECKS `GetFocus()` rather than hoping, and callers
    re-assert across the teardown (`_reclaimNativeFocus` in JS).
  - **For printing, the JS signals are all unreliable, so the watcher is native.**
    `afterprint` is flaky in WebView2's PDF viewer; the window `focus` EVENT only
    fires if focus returns to the web content, which is precisely what fails; the
    `mousedown` fallback needs the click that would have fixed it anyway.
    `WindowApi.begin_print_focus_guard()` (armed before `print()`) watches
    `GetForegroundWindow` instead — the dialog is modal and ours, so our window
    regaining the foreground IS the dialog closing — then re-asserts focus until
    it verifiably sticks. Guarded by `tests/test_print_focus_guard.py`.
- **Ctrl+P (and any app shortcut) is caught by the WINDOW, not just the page**
  (`platform_io/win_shortcuts.py`, v3.4 — after years of partial fixes).
  - Root cause, measured with real keypresses: raw `SetFocus` on WebView2's
    `Chrome_RenderWidgetHostHWND` (what `focus_web_content` did) makes Windows
    REPORT focus on the page while WebView2's own focus state is stale, so the
    next key is dropped by everyone — after cancelling the Open dialog Ctrl+P
    reached neither the page nor anything else. pywebview also disables
    WebView2's browser accelerators in release builds, so there was no second
    path.
  - Focus is now handed back with the controller's `MoveFocus(Programmatic)`
    (`focus_page`, tried first by `win_chrome.focus_web_content`). The
    controller is the WinForms control's private `_coreWebView2Controller`
    field — re-check after a WebView2 SDK / pywebview bump.
  - Two native catchers: the controller's `AcceleratorKeyPressed` (page has
    focus; raised in our process before the page sees the key, marked
    Handled) and a hidden `MenuStrip` with `ShortcutKeys` (our window has
    focus). Both run `pwAppShortcut('print', ...)` via `ExecuteScriptAsync`;
    the page listener stays for other platforms, and `pwAppShortcut`
    de-duplicates. Each Ctrl+P logs `[SHORTCUT] ... caught by the <path>` and
    `[SHORTCUT] print via <path>: run|alreadyopen` (`/api/ui_event`).
  - Verify on a desktop with `python tools/verify_ctrl_p.py` (five focus
    situations incl. after Open and Print dialogs; 15/15 when written).
    Guarded by `tests/test_window_shortcuts.py`, `tests/js/print_shortcut.test.mjs`.
- **Foreground rights do not belong to the process that owns the window.**
  Windows lets only the foreground process (or one it has blessed) call
  `SetForegroundWindow`; everyone else is denied and the taskbar button flashes
  instead. Explorer grants those rights to the process it *launches* — the
  short-lived second instance — while the window belongs to the primary, so a
  double-clicked file opened its tab behind a minimised window. The second
  instance therefore calls `AllowSetForegroundWindow(primary_pid)`
  (`single_instance._grant_foreground`) before it POSTs, and
  `win_chrome.bring_to_front` drives the un-minimise from `GetWindowPlacement`
  (honouring `WPF_RESTORETOMAXIMIZED`) with an `AttachThreadInput` fallback, so
  it still works when no grant was made. Front the window BEFORE `_preload_file`
  — a big scan takes seconds, and the grant is only good while the forwarding
  process is still blocked on the POST. Guarded by
  `tests/test_file_handoff_window.py`.
- **On Linux, pywebview's own JS bridge needs eval, and the CSP forbids it.**
  WebKitGTK blocks `new Function` in pywebview's `js/api.js` (so
  `window.pywebview.api` never exists, `isNativeApp()` is false, and Save
  silently downloads instead) and the `eval()` wrapper `evaluate_js` puts round
  every js_api return value (so a native dialog's promise never resolves).
  `entry._csp_safe_js_bridge()` patches both at startup — don't grant
  `'unsafe-eval'` instead. The replies end on `void 0`: pywebview's gtk
  backend converts an OBJECT result with a JSC call the GNOME 50 runtime
  lacks, and logged a traceback per call. It is written against pywebview 5.4 and logs
  `[gtk-csp]` if a new release changes shape; re-run
  `tests/test_gtk_js_bridge_csp.py` after any pywebview bump. Up to v3.2 every
  Flatpak shipped with this broken.
- **Nothing touches pdfium/pikepdf off the main thread until the window is
  up.** v3.3 briefly pre-loaded the double-clicked document on a worker thread
  to overlap the WebView start-up; it ran while the main thread loaded .NET and
  WinForms, the CRT heap was corrupted, and pdfium aborted the app
  (`0x80000003`, faulting module `pdfium.dll`) on about half of all
  double-click launches. `_NATIVE_LOCK` cannot prevent that — the CLR start-up
  is not ours to lock. After start-up every pdfium/pikepdf call holds
  `_NATIVE_LOCK` (an RLock), `open_pdf`'s thumbnail/preload paths included.
  Guarded by `tests/test_launch_document_native_safety.py`.
- **pypdfium2's `close()` can race the garbage collector** ("Set changed size
  during iteration"): it walks the document's set of child weakrefs, and a
  throwaway page (`doc[0].get_width()`) freed by the collector mid-walk
  shrinks it. Rare; it failed the macOS arm64 CI once (v3.6).
  `pdf/pdfium_safety.install()` (called by the heavy-deps loader) wraps every
  close with the collector paused and a retry — the walk closes nothing, so a
  repeat is safe. Guarded by `tests/test_pdfium_close_race.py`, which
  reproduces the race without the guard.
- **A closing instance still holds the single-instance lock for seconds**
  (WebView2 tear-down + the clean-exit purge; far longer on a slow laptop). Once
  the last window closes the app is `_APP_CLOSING`: `/api/ping` reports it and
  `/api/open_in_new_tab` answers 503, and a launching process re-tries the lock
  while it waits (`single_instance._defer_to_running_instance`, up to
  `_HANDOFF_WAIT`) and starts fresh when it frees. Before this, opening a PDF
  within a few seconds of closing said "already running" (or handed the file to
  the dying process, which lost it). Guarded by
  `tests/test_relaunch_while_closing.py`.
- **Never keep a setting only in localStorage.** The page's origin includes the
  launch port (49371, then 49372–49375, then any free one) and WebView2's data
  sits under the roaming `%APPDATA%\pywebview`, so either changing makes
  localStorage come back empty — a work PC reverted to dark mode on every
  restart. Theme lives in `ui_prefs.json` and language in `lang.txt` (user data
  dir), handed to the page as `window.PW_PREFS` at the top of `<head>`, before
  `i18n.js` runs. Guarded by `tests/test_ui_prefs.py` and
  `tests/js/theme_persist.test.mjs`.
- **Splitting a document with pypdf must go through `_cache_named_destinations`.**
  `PdfWriter.add_page` resolves every named-destination link through
  `reader.named_destinations`, which re-walks the whole /Dests name tree each
  time: O(links x destinations). A 180-page manual (432 internal links, 8,797
  named destinations) took 41 s to open in 3.5 — 2.6 s with the cache. Any new
  loop that `add_page`s pages from a multi-page reader needs it (the four in
  `open_pdf` have it). Guarded by `tests/test_named_dest_cache.py`.
- **Office conversion is single-instance.** Word/Excel COM hands every thread the
  SAME `Application` object, so two concurrent conversions kill each other and
  report "no compatible office application". `convert._OFFICE_LOCK` serialises
  them — don't route around it.

## Unsaved changes ("is this tab stale?")

One rule, and it is symmetric — both halves have been broken in the field:

- **Every change flags the document**: `pwSetDocDirty(true)` (shared.js) on any
  path that alters the session — annotations, every page tool (Edit text,
  Row / area, Add text, Redact, Crop, Watermark), form fields, the viewer's
  page-rail rotate/delete/insert, form filling, bookmarks, document
  properties, the save password, and *every* Layout page operation. Layout had
  none of these until v2.22 and silently discarded reshuffled documents.
- **Every full-document Save unflags it**: `pwMarkSaved(sessionId)` (shared.js),
  which clears the flag and drops the crash-recovery snapshot. There are two
  Saves (viewer / layout) × three write paths (OS dialog, `showSaveFilePicker`,
  download) = **six endings, and all six must call it** (there were nine while
  the Editor had its own Save). When only the viewer's did, an editor Save left
  the document flagged
  forever — and because `_saveActiveTabMeta` parks the live flag against the tab
  you leave, that phantom followed the tab and the app warned about unsaved
  changes on every close, every launch. Saving a strict SUBSET of pages (Layout's
  checked-pages export) writes a *different* document and must NOT clear.
- **The native close guard is push-only.** `beforeunload` never fires in the
  host and the CSP forbids eval, so `entry.py` can only read what the page last
  pushed via `pwPublishUnsaved()`. A dirty-check whose answer can change without
  `pwSetDocDirty` running (a background tab's parked flag) must publish for
  itself — see `_renderTabBar`.
- **Server side, `recovery.mark_dirty(session, page_id)` is for a byte rewrite;
  `recovery.mark_meta_dirty(session)` for a change that touches no page bytes**
  (page order, deletion, filled values, bookmarks, metadata) — it rewrites the
  manifest and prunes orphans without re-writing unchanged pages. Marking is not
  optional bookkeeping: `has_pending()` is also what stops the session LRU
  evicting a tab the user is still editing.
- Guarded by `tests/js/doc_dirty.test.mjs`, `tests/test_unsaved_marking.py`,
  `tests/test_recovery_snapshot.py` and `tests/test_close_guard.py`.

## Viewer annotation mutations

- **Every annotation mutation is a read-modify-write of one page's PDF bytes
  PLUS a push onto the shared undo stack, and Flask serves concurrently.** The
  whole handler must run under `get_session_lock` — taking it only for the
  snapshot push (which `add`/`update`/`delete_annotation` used to do) leaves the
  read and the write outside it. Two overlapping mutations then both read the
  same bytes, the second write is built from a page that never saw the first,
  and an annotation silently disappears; the undo stack is left holding two
  snapshots of the SAME state, and `_annot_apply` discards a snapshot equal to
  the current bytes, so one Ctrl+Z reaches past the action the user meant. Six
  concurrent draws used to leave ONE annotation on the page. The
  `_serialised_on_session` decorator in `register_viewer_routes` is what enforces
  it; the lock is reentrant, and the native render lock is always taken inside
  it, never the reverse.
- **The client must queue them too, or the order is not the user's order.** The
  server records one undo step per mutation in ARRIVAL order, so anything fired
  without queueing overtakes a request still in flight. `commitDraft()` only
  QUEUES its POST, so "draw a shape, then Ctrl+Z" sent the undo FIRST and
  reversed the previous annotation while the new one landed on top — the
  "removed annotation lines out of order" report. Every mutation goes through
  `_queueAnnotOp` (viewer-*.js): draws, pastes, sticky notes, signatures,
  popup edits, lift deletes — and undo/redo themselves. Never call one of these
  endpoints with a bare `_vFetch`, and never nest `_queueAnnotOp` inside a queued
  op (`_doPasteBatch` deliberately uses `_vFetch` because it already runs inside
  one).
- Guarded by `tests/test_annot_undo_ordering.py` and
  `tests/js/viewer_annot_order.test.mjs`.

## Viewer page coordinates (the CropBox origin)

- **One wire convention: the client speaks the VIEWER DISPLAY FRAME, and the
  server translates. Never the reverse.** The frontend measures everything from
  the top-left of the rendered raster; every coordinate the PDF itself carries
  (an annotation `/Rect`, a pdfium charbox, an OCR word box) is in absolute user
  space. Those are the same frame only when the page's CropBox starts at the
  origin — which is almost every page, and is why the two were conflated for
  years.
- **`_page_display_frame(pdf_bytes)` returns everything a conversion needs**:
  `(rotate, raw_W, raw_H, off_x, off_y)`, the last two being the CropBox
  lower-left from `_page_crop_origin`. Use it at any site that moves geometry;
  `_page_rotation_and_raw_dims` alone is what let the offset be forgotten.
- **Order matters, and it is asymmetric.** `_raw_rect_to_display` translates
  (absolute → CropBox-relative) and THEN rotates: the rotation maths works in an
  extent of `raw_W x raw_H` anchored at (0,0), which is only the page's real
  frame once the CropBox origin is off. `_display_rect_to_raw` un-rotates and
  THEN translates back, and must not pass the offset into the inner
  `_raw_rect_to_display` call or it translates twice.
- **`if rotate:` is not a sufficient guard** — a cropped page needs the
  translation whether or not it is rotated. Three sites guarded on rotation
  alone (`add_annotation`, search highlights, `page_text` chars) and so skipped
  the work entirely on an unrotated cropped page. Guard on
  `rotate or off_x or off_y`.
- On a cropped page this displaced **everything the viewer read or wrote** by
  exactly (CropBox.left, CropBox.bottom) — annotations, links, search highlights
  and text selection alike. It needed no unusual file: cropping a page with the
  editor's own Crop tool and then annotating it in the viewer reproduced it.
- A site that only takes WIDTH/HEIGHT from a transform (the FreeText `/AP`
  layout boxes) does not need the offset — a translation does not change an
  extent. Passing it there is harmless but pointless.
- **Form fields were the third instance and the worst.** `form_utils` stores a
  widget's geometry off its `/Rect` (absolute user space) with `page_h` from the
  MEDIABOX, while the viewer renders the CropBox and maps `x1 * s` /
  `(page_h - y2) * s`. On a cropped page that put the overlay *off the page
  entirely* — invisible and unreachable, not merely displaced — and on a rotated
  page `page_h` was the wrong axis. `/api/viewer/form_fields` now translates on
  the way out via `_field_rect_to_display`, returning COPIES: the stored dict
  stays in user space, which is what form_utils and Save work in.
- **The viewer's `/api/viewer/*_form_field` routes speak the display frame and
  convert at the boundary.** The Editor had user-space twins (removed in v3.1);
  one route with two conventions is what caused all three instances of this
  bug. They are serialised — a field write can race an annotation on the same
  page bytes, and `tests/test_form_field_coords.py` fails without it.

## Viewer page tools (Redact, and the rest of Phase 1)

A *page tool* rewrites the page's content instead of adding an annotation
object. See `docs/EDITOR_VIEWER_MERGE_PLAN.md` for the whole programme.

- **They are undoable for free.** `_annot_push_undo` snapshots whole page BYTES,
  so pushing one before the rewrite gives a content edit full Undo/Redo through
  the existing toolbar buttons. Push it BEFORE the mutation and skip it on any
  path that refuses, or a no-op spends an undo slot the user then has to press
  through.
- **`_page_tool_offset` converts the viewer's display frame to what
  `apply_edits` wants**, which is *not* the same thing as user space: it is the
  CropBox origin on an unrotated page and nothing on a rotated one, because
  `_editor_display_orientation` moves the editor's own origin to the display
  frame there. Reproduce that decision; don't re-derive it.
- **A page that is cropped AND rotated is refused** (`_page_tool_refusal`) by the
  tools that go through `apply_edits` (Redact no longer does, and works there).
  `apply_edits` cannot place content on it — measured up to 100px out — and for
  redaction that is a *security* failure, not a cosmetic one: the box lands
  elsewhere, nothing is covered, and the operation reports success while the
  text stays readable. The viewer's own annotation path handles that geometry
  correctly, so this is specifically about what `apply_edits` can be trusted
  with. A refusal must leave the page byte-identical.
- **Redaction takes content out, it does not cover it** (`pdf/erase.py`, v3.7).
  It works on single LETTERS, follows form XObjects, erases image pixels, drops
  comments, links and fields under the box, then reads the result's text layer
  back; if any is left it tries again, then turns the page into a picture. Up to v3.6 whole text runs were judged by
  where they start, so words stayed readable under the box. `page_rewrite` also
  updates what the session keeps beside the page (OCR source, fields, shared
  pictures): anything new that keeps a copy of page content must be added there.
  Edit text, Delete and Crop's "Remove what is cut off" use the same module.
- Client side the DRAG tools share `_pageToolDrag*` (one drag, per-tool
  `commit`), never the draft/`commitDraft` machinery — there is no annotation
  object to commit — and still go through `_queueAnnotOp` like every other
  mutation.
- **Watermark is a page tool with NO geometry**, and therefore no drag, no
  `_page_tool_offset` and no refusal: `apply_edits` derives the page centre from
  the CropBox itself, so it is correct on all eight
  {plain,cropped}x{0,90,180,270} combinations including the one Redact has to
  refuse. That was measured before the route was written; don't copy Redact's
  shape onto it. It previews live over the page in view (an SVG overlay the
  viewer keeps a direct reference to in `_wmPreviewEl`) and a button stamps it.
  Its settings are clamped server-side because they reach a content stream.
- **All-pages watermarking is the "Every page…" button in the Watermark panel**
  (v3.7; a File-menu command before). N pages
  means N byte snapshots against a 30-entry / 64 MB history, so "undo" would
  half-revert a long document — worse than none. `/api/viewer/watermark_all` is
  therefore outside the undo stack, and **clears it**: leaving earlier entries
  would let one Ctrl+Z restore a single page to a pre-watermark snapshot,
  removing the mark from that page alone. It confirms first and says all three
  things (every page, not undoable, history cleared).
- **The server owns the per-page loop; the client sends ONE request.** The
  shipped editor path had the client loop over the pages calling
  `/api/watermark/apply_all` once per page — while that route loops over every
  page itself and reads `exclude_page_id`, which the client never sent. An
  N-page document got **N stacked watermarks on every page**, measurably darker
  each pass (3 pages: mean ink 187 vs 225 for one). The viewer route does not
  repeat it; pinned by `tests/test_viewer_watermark_all.py`. (The editor route
  and its looping caller were removed with the Editor.)
- **`routes/editor` loads `pdfium` lazily** in `_heavy_init()` — kicked off in
  the background at startup. Anything calling into that module in the first
  moments of a launch sees `pdfium is None`; the `_NEEDS_HEAVY` before_request
  guard is what forces the load for the viewer routes that need it.
- **Crop is the only tool that changes the page's SIZE**, and everything that
  records a size has to move together: `allPages[i].width_pts/height_pts` (what
  the opening zoom is fitted to), `_pageBlocks.get(id).pageW/pageH` (what every
  overlay's maths is calibrated against), and `pageW`/`pageH` for the page in
  view. `_applyPageSize` does all three; `_refresh_page_size` is the server
  half. **Undo needs it too** — a restored snapshot can be a different size, so
  `_annot_history_payload` re-derives and reports it.
  - The page BLOCK needs no help: it has no explicit height, so it reflows to
    the new canvas. Measured end to end — cropping 612×792 → 440×440 took the
    block's own rect from 306×396 to 220×220 with no stale gap. This was the
    plan's one open question (§3.4) and the answer is that it already works.
  - `_page_dimensions` measured the **MediaBox** while pdfium renders the
    CropBox, so a cropped page was listed at its uncropped size — a fifth
    instance of the same conflation, and a violation of the "as displayed"
    contract its own docstring states. Now reads the CropBox.
- **Add text is not the annotation Text tool, and the difference matters.**
  `at-tool-text` writes a FreeText annotation — an object on top of the page
  that can be selected and deleted. `at-tool-pagetext` ("Type on page"; the annotation is "Text box") writes into
  the page CONTENT via `apply_edits`'s `markup` key: afterwards the words are
  indistinguishable from the document's own and cannot be selected. Keep them
  named and grouped apart; two tools called "Text" in a 260px panel was flagged
  as a hazard before either existed.
  - v3.2 merged Page text and Text Box into this one tool: a press that moves
    less than `_PAGE_TOOL_MIN_PX` is a click and opens a one-line entry (the
    `click` hook on its `_PAGE_TOOL_DRAG` spec), a real drag opens a wrapped
    box. There is no `pagetextbox` tool any more.
  - The text box is wrapped BY THE CLIENT, because only the client can measure
    the font it is previewing. The viewer must not call the editor's
    `wrapTextLines`: that uses the editor's live canvas `ctx`, which does not
    exist until the editor panel has been opened. `_ptWrap` has its own
    measure-only canvas.
  - Clicking away commits, only Escape discards, and the style controls are
    excluded from "away" — changing the size mid-edit is part of the edit.

## The right panel: three tabs and the comments list (v3.2)

- **Three tabs, split by what a tool does to the document**: Comment (objects
  on top of the page — listed, removable), Edit (changes the document itself;
  Undo until you CLOSE it, saving keeps the history), Fill & Sign (Field, Sign,
  Tick, Cross, Date). The comments
  list sits under the Comment tools, and shows on that tab only.
  - **A tool's tab is recorded twice** — where its button sits
    (`#rp-group-<tab>` in viewer.html) and `_TOOL_TAB` in viewer-*.js —
    and `tests/test_panel_tabs.py` checks they agree. A new tool needs both.
  - `_armTool` brings the tool's tab forward; `_updateAnnotDeleteBtn` brings
    forward the tab of a lifted draft (an image lifted while Comment shows);
    `setRightMode` puts away a tool or draft that belongs to the tab being
    left, so nothing is ever armed with its settings out of sight.
  - `setRightMode` still accepts the pre-3.2 names: `'annots'` → `'comment'`,
    `'tools'` → leave the tab alone (the manual's scene scripts used both).
  - `_RESTRICTED_CONTROLS` locks `#annot-tools` (every tool on every tab) but
    NOT `#rp-comments`, so a read-only document still lists and jumps to its
    comments.
- **The Add comment box is gone.** The Text tool is the text comment; the
  Add-Note path (`addComment`, `_textIsComment`, `_textPrefill`) was removed.
  Comment FreeText written by older versions still opens its popup.
- **One word for the review objects: "Comments".** The list, its empty state
  and the toasts say it; before v3.2 the same thing was "Notes",
  "Annotations", "comments" and "Add Note" depending on where you looked. The
  collapsed tab says **Tools** because it opens all three tabs.
- **Tool labels may wrap to two lines** (`.at-tool-lbl`), and single words too
  long for a ~43px tile carry soft hyphens (U+00AD) in `locales/*.json` —
  German "Wasser­zeichen". There is no `overflow-wrap:anywhere`: it broke
  "Rectangle" mid-word. Measure every locale when adding or renaming a tool.
  The tab names are sentence case because uppercase German does not fit three
  abreast.
- **Review threads** (author, dates, replies, status) use the standard PDF
  shapes so they interoperate with Acrobat: a reply is a `/Text` with `/IRT`
  → its parent; a status is the same plus `/StateModel /Review` and `/State`.
  Both carry an EMPTY `/AP` — pdfium generates a note icon for a `/Text` with
  none, and a reply must not appear on the page.
  - **Anything with `/IRT` is never an item**: `_get_annotations` hangs it on
    its parent (`replies`, `status`), `_get_editable_annotations` skips it,
    and it takes NO comment index — `update_annotation` skips it too. Get
    either side wrong and the sticky popup edits a reply. Pinned by
    `tests/test_comment_threads.py`.
  - **The thread goes where its parent goes.** `delete_annotation` and the
    popup's delete cascade (`_thread_positions`). Lifting deletes the parent,
    so the editable info carries `replies` + `created`, the draft keeps them,
    and `_draftToAddBody` sends them back for `add_annotation` to re-attach —
    moving a shape must not drop its discussion. A COPY (`_copyLiveDraft`)
    strips both: a pasted shape is a new item.
  - Thread edits go through `/api/viewer/comment_thread` (reply / status /
    delete_reply, by raw `annot_idx`), queued via `_queueAnnotOp`, one undo
    step each. One status per item; `'None'` clears it.
  - Everything the viewer writes gets `/CreationDate`, `/M` and `/NM`. The
    author is the Comment tab's **Name** field, persisted by
    `/api/reviewer_name` in the user data dir (not localStorage: the page's
    origin includes a port that can change between launches).
- **Toasts go through the locale files.** Tool-arming hints are
  `toast.arm_<tool>`; commit toasts are `toast.updated` / `text_added` /
  `added_listed`. Don't add a `showToast('literal')`.
- **The list shows every review markup, not just comments.**
  `_get_annotations` returns sticky notes and comment FreeText (`markup:
  False`, with `idx`) AND shapes, lines, highlights, Text-tool FreeText and
  foreign text markup (`markup: True`, `idx: None`). Stamps are left out: the
  viewer writes one for every inserted image and signature.
  - **`idx` is the index basis `update_annotation` walks** — it counts comments
    only. Markup must never take a comment index, or the popup's Save/Delete
    lands on a different comment. Pinned by `tests/test_comments_list.py`.
  - **Markup gets no overlay hit area** (`drawPageAnnotations`) — lift-to-edit
    owns its clicks. It only gets the ring when its card is clicked.
- **The shared Text / Line / Fill rows follow the tool** (`_STYLE_ROWS` /
  `_refreshStyleRows`): the armed tool, or with nothing armed the draft being
  edited, else hidden. A new drawing tool must be added to `_STYLE_ROWS` or it
  shows no style controls. Called from `_armTool`, `_disarmTool` and
  `_updateAnnotDeleteBtn` (which every draft create/teardown already calls).
- The session-only notes store (`/api/viewer/comments`) was removed in v3.2 —
  nothing had written to it since Add Note became a FreeText comment. The
  `'comments': {}` key on sessions and in the recovery manifest is inert.
- Guarded by `tests/test_comments_list.py`, `tests/test_comment_threads.py`,
  `tests/test_panel_tabs.py`, `tests/test_locales.py` and
  `tests/js/viewer_comment_panel.test.mjs`.

## Text markup on selected text (v3.5)

- **Select text (Pointer marquee) → pop-up `#tm-popup` → Highlight /
  Underline / StrikeOut / Squiggly.** One annotation per action, ONE QUAD PER
  LINE (`/QuadPoints`, split at column gaps by `_tmQuadsFromLines`), written by
  `add_annotation` with `quads` (display frame, PDF y-up) and marked
  `/PWKind /TextMarkup`. The marked words go in `/Contents` so the Comments list
  says what was marked. `_groupCharsIntoLines` is shared with copy.
- **Corners are transformed as POINTS** (`_display_quads_to_raw`), so on a
  rotated page each quad keeps the text's orientation and the AP
  (`_generate_text_markup_ap`, drawn from each quad's own along/up vectors)
  puts an underline under the words as displayed. BBox == Rect in absolute
  page coords, no /Matrix.
- **Text markup is SELECTED, never lifted** (`_is_text_markup`: underline /
  strikeout / squiggly always; a highlight with our marker or >1 quad).
  `_annot_edit_info` returns `tool: 'textmarkup'` with display-frame `quads`;
  the client draws padded hit-areas (≥14px — a line at low zoom is a few px and
  real clicks missed) and a dashed ring. Colour/kind go to
  `/api/viewer/restyle_text_markup` — same object, same index, same thread, one
  undo step; refuses non-markup. Delete is `delete_annotation`. The box
  Highlight tool (no quads) still lifts as a box — scanned pages need it.
- **A press on markup only NOTES it** (`_tmPending`); `_onViewerMouseUp`
  selects it only if the press did not become a drag, so already-marked text
  can still be selected and copied.
- `_tmSel`/`_tmPending`/`_tmLastColor` are declared with the annotation state
  near the top of viewer-*.js: `_resetViewerState`, `applyZoom` and
  `clearAllSelectionOverlays` read them, and a `let` further down is a TDZ
  error if any of those runs during load. The pop-up is position:fixed and is
  put away on scroll, zoom, tab change and arming a tool.
- Guarded by `tests/test_text_markup.py` (incl. rendered pixels on plain,
  /Rotate 90 and cropped pages) and `tests/js/viewer_text_markup.test.mjs`.

## Callout tool (v3.5)

- **A callout is the standard FreeText callout**: `/IT /FreeTextCallout`,
  `/CL` tip -> knee -> end, `/LE /OpenArrow`, and `/RD` = where the text box
  sits inside the bigger `/Rect` (which covers box + leader + arrowhead).
  `_callout_geometry_raw` reads box (Rect inset by RD) and tip (first CL point),
  so another producer's callout lifts too.
- **The leader rule lives in TWO places and they must agree**: annot_appearance.py
  `_callout_leader` and viewer-*.js `_calloutLeader` (end = middle of the
  box side facing the tip; knee 12pt out). `tests/js/viewer_callout.test.mjs`
  pins the JS against the same cases `tests/test_callout.py` pins the server.
- **The appearance is authored upright in the DISPLAY frame** relative to the
  union box, with `_ap_upright_matrix` on rotated pages (the rotated-text-box
  mechanism); /Rect, /RD and /CL are the display geometry taken to raw. Box +
  text come from `_freetext_content`, shared with `_generate_freetext_ap`.
- **Every callout is markup, never a comment** (`_freetext_is_markup`, used by
  all three comment-index sites: `_get_annotations`, `update_annotation`,
  `_annot_edit_info`). A foreign callout has no `/PWKind`; on the comment path
  its appearance would be regenerated as a plain box and the leader lost.
- Client: `_isTextBoxTool` (text | callout) shares the inline editor; the
  draft carries `tx/ty` (tip, block px); handle `'tip'` moves only the tip,
  `'move'` moves only the box. A callout needs a DRAG (press = tip, release =
  box): with the tool armed a bare click is how a draft is accepted, and must
  not start another. Paste moves `callout_tip` with the box.
- Guarded by `tests/test_callout.py` and `tests/js/viewer_callout.test.mjs`.

## Review stamps (v3.5)

- **A review stamp is a VECTOR `/Stamp`** (`_generate_review_stamp_ap`:
  rounded frame, label in Helvetica-Bold fitted to the box with the AFM widths
  in `_HELVETICA_BOLD_W`, optional second line), `/PWKind /RubberStamp`, its
  text in `/PWStampLabel` / `/PWStampSub` / `/PWStampKey` (what lifting reads)
  and in `/Contents` (what Acrobat shows). `/Name` is the standard name where
  one exists (`_STAMP_STD_NAMES`), else `/PW<Key>`.
- **Image and signature stamps are also `/Stamp` and must stay UNLISTED**
  (page content, not review). `_listed_stamp` lists ours and any stamp with a
  `/Name` (Acrobat's). The image and signature tools write no `/Name` — keep
  it that way, or every inserted picture appears in the Comments list.
- Fonts carry `/Encoding /WinAnsiEncoding` and text goes through
  `_winansi_literal` (cp1252, octal escapes) — "APPROUVÉ", "GEPRÜFT" and a
  "·" in line 2 depend on it. Rotated pages: display dims + `_ap_upright_matrix`,
  as image stamps.
- Client: a click stamps a default size centred on the click and commits at
  once (like Signature); the tool STAYS armed for the next page. Label =
  `window.t('stamp.<key>')` upper-cased (the UI language), Custom = typed
  text. Line 2 = Name + `toLocaleDateString`, baked in at placement; a lifted
  stamp restyled via the presets KEEPS its line 2 (an old approval is not
  re-dated). Panel `#at-stamp-props` is shown through `_STYLE_ROWS`.
- Guarded by `tests/test_review_stamp.py` and `tests/js/viewer_stamp.test.mjs`.

## Line ends, Polygon and Pen (v3.5)

- **One Line tool, a style per end** (`_LINE_ENDS`: none/open/closed/circle/
  square/slash = the standard `/LE` names). Arrow and Dbl Arrow are no longer
  tools; `arrow`/`darrow` survive only as legacy draft tools and Comments
  kinds. Lifting reads `/LE` into `line_ends` and must NOT flip a start-only
  arrow's endpoints (the old Arrow tool did, to fit its one head).
  `_line_end_ops` (server) and `_drawLineEnd` (client) must agree.
- **Cloud is a border STYLE** (`border_style: 'cloud'`) for a rectangle (the
  server writes the old rectangle cloud, `/Polygon` + `/PWRect`) or a closed
  polygon (`/Vertices` + `/IT /PolygonCloud` + `/BE /S /C`). An old cloud lifts
  as `tool: 'rect'` with `border_style: 'cloud'`. Bumps face outward by the
  shoelace sign (`_cloud_polygon_ops` / `_cloudPolyD`), whichever way round
  the corners were clicked. A cloud is never filled.
- **Polygon is built by clicks**, so its in-progress draft must not be
  committed by the next click (`_annotMouseDown` routes polygon to
  `_polyClick` BEFORE the generic `if (_draft) commitDraft()`). Double-click
  (the `detail >= 2` click), Enter, or a click on the first corner finishes and
  commits at once; a capture-phase keydown owns Enter/Backspace/Esc while
  building. Close shape unticked = `/PolyLine`, which has ends and no fill.
- **Closing a polygon:** while building, the first corner is drawn as a
  `.poly-close-target` circle (r 9 and green once 3+ corners make it
  closable, else r 5) with its OWN mousedown that calls `_polyFinish`. It
  replaces the generic first-corner drag handle, which used to swallow the
  closing click. `_polyClick` also closes within 14px of the first corner
  (was 8px, too hard to hit). Keep the target on top of the preview path.
- **Cloud preview:** the in-progress draft of a closed polygon in Cloud style
  is drawn with `_cloudPolyD(pts, _cloudArcPx(...))` once it has 3+ corners,
  so it looks like the saved cloud while it is built, not a plain outline.
  Both are covered in `tests/js/viewer_shapes_v35.test.mjs` ("clicking the
  first-corner marker closes the shape", "a cloud polygon previews as a cloud
  while it is being built").
- **Pen** = `/Ink`; each stroke commits on mouseup (RDP-simplified,
  `_simplifyStroke`); the tool stays armed. Highlighter = `/CA 0.35` + Multiply
  + `/PWKind /Highlighter` (Comments kind `highlighter`).
- Vertex shapes and ink are written with an ABSOLUTE-coordinate appearance
  (BBox == Rect, `_attach_abs_ap`) and their points converted as points
  (`_xform_pdf_points`) — rotated/cropped pages need nothing else.
- New style fields (`lineStart`, `lineEnd`, `closed`, `highlighter`) live in
  `_toolStyle()`: the control handler REBUILDS `_draft.style` from it, so a
  field missing there is lost on the next control change.
- Guarded by `tests/test_shapes_v35.py` (incl. pixel checks of every line end
  and the outward cloud) and `tests/js/viewer_shapes_v35.test.mjs`. Verified
  in the real app via computer-use (see the panel-zoom note).

## Editing the page's own text from the viewer (the Pointer)

- **The gate is two conditions: the Tools panel OPEN and the tool ARMED**
  (`_etActive`). There is no separate editing mode by design, but a bare click
  on the page must never start rewriting the document — otherwise someone
  selecting text to copy it ends up editing. Collapsing the panel is how the
  toolset is put away, so `toggleRightPanel` ends editing too.
- **Elements load ONE PAGE at a time, on demand, and follow the scroll.**
  `/api/viewer/page_elements` runs the editor's extraction, which OCRs a
  scanned page — loading every page on screen would be ruinous on a long scan.
  It deliberately omits the editor's hi-res render (~250 KB) because the viewer
  already has the page.
  - With several pages on screen only one has hit-areas, so a click on text on
    ANOTHER page moves the Pointer there (`_etPageClick` → `_etLoadPage`) and
    selects the clicked word once it loads. `_etWant` is the page asked for;
    edits and invalidations reload that page, not the one in view.
  - The hit-areas are positioned in screen pixels: `redrawPageBlock` (every
    zoom) must re-render them, or after a zoom clicks miss the words.
  - Changing tab puts any armed tool away (`_putToolAway`, called before
    SESSION_ID moves so a half-drawn shape commits to its own document).
- **Each edit commits immediately: one request, one byte snapshot, one Ctrl+Z.**
  The editor stages edits and bakes them at Apply; the viewer does not, so there
  is one undo system rather than two. The cost is that a rewrite invalidates
  every element id, so a successful edit RELOADS the element model.
- **Editing text removes the old words** (v3.7, `pdf/erase.py`); `apply_edits`
  still paints the cover and injects the replacement. `covered_text_bboxes` on the
  page record keeps an OCR'd original from being offered again.
  - **So the undo snapshot has to carry that list.** Undo restores the
    *uncovered* original bytes, and without its metadata the restored text stays
    filtered out — visible on the page and impossible to edit ever again. Undo
    entries are therefore `(page_id, bytes, meta)`; `_PAGE_EDIT_META` says what
    travels. Anything reading those stacks must INDEX rather than unpack, since
    older entries may be 2-tuples.
- **Selecting a run must NOT rebuild the overlay.** Selection happens on
  MOUSEDOWN, and a browser only fires `dblclick` when both halves of the gesture
  land on the SAME element — so re-rendering the hit-areas from `_etSelect`
  destroys the node under the pointer between click one and click two and the
  double-click that opens the editor never arrives. That shipped: the run turned
  yellow and then refused to open, on every document. `_etSelect` therefore
  toggles the `sel` class on the existing children. No stub can model the
  browser's click bookkeeping, so the test pins the invariant it rests on —
  node identity survives a selection.
- **A PDF does not reflow, so a longer replacement has to be made to fit.**
  `apply_edits` injects text at the original run's x; nothing pushes the next
  word along, so "Invoice No: 106688" edited to "Statement" rendered as
  "StatementNo: 106688". `_fit_to_available` measures and condenses. The rules,
  each of which was arrived at by getting it wrong first:
  - **Only a MEASURED neighbour constrains it.** `_same_line_neighbour_x`
    returns None when the rest of the line is free, and None means *do not
    constrain* — inventing a page-edge limit would mean guessing at a
    coordinate frame to solve a problem that is not there.
  - **The original's own footprint is always available** (`min_x2`). Extraction
    routinely reports a neighbour starting *inside* the previous run's box, and
    taking that at face value condensed replacements SHORTER than what they
    replaced.
  - **Never eat the word space.** Stopping a hair short of the next word's ink
    is not an overlap but reads as one. As much of the original's trailing gap
    as a space in that font occupies is reserved — and only that much, or a run
    at the end of a sentence would be condensed with inches of room beside it.
  - **Sub-point overruns are left alone** (`_FIT_SLACK_PTS`). Adjacent runs on a
    justified line sit a point or two apart and their boxes are rounded.
  - **Condense (`Tz`) before shrinking.** Tz keeps the baseline and cap height,
    so a few percent is invisible; a smaller font size sits obviously wrong
    beside unchanged neighbours. **Tz is text STATE and every injected block
    lives inside the same outer `q`**, so a block that sets it must also put it
    back or it squashes everything emitted after it.
  - **Stop at the floors and SAY SO.** A word replaced by a sentence cannot both
    fit and stay readable, and 3pt text loses the content as surely as an
    overlap does. `too_long_for_space` comes back on the response and the viewer
    warns; `shrunk_to_fit` covers the milder case.
- **Measure widths from the font's own width table, never from Pillow.**
  `font_assets.string_width` reads the same `charWidths` that become the
  embedded font's `/Widths`, so it is not an approximation of the output, it is
  the output's arithmetic. `ImageFont.getlength` returns HINTED, pixel-quantised
  advances — 'Invoice' measured 39.0pt at 12pt and 75.0pt at 24pt, a 4% error
  against a renderer that does no hinting, which is enough to mis-fit at the
  boundary. It also must not kern, because a `Tj` string does not.
- **A scanned page stops looking scanned the moment you edit it.**
  `_extract_text_and_graphics` decides whether to OCR from a char count, and
  `apply_edits` injects real text operators, so after one edit the next
  extraction takes the native path, sees only the run just injected, and every
  other word becomes uneditable — 178 items became 1 on a scanned invoice.
  `_preserve_ocr_source` stashes the untouched scan on the page record as
  `ocr_source_bytes` BEFORE the first rewrite (the editor's own fix, same key),
  and `_page_elements` passes it so OCR runs on the pristine bytes while native
  runs come from the current ones. It is called from every viewer route that can
  inject text — redact, watermark, watermark-all, add_text, edit_text — and
  stores `None` for a native page as the "already checked" marker. Crop is
  deliberately excluded: it changes the page geometry, so pre-crop OCR boxes
  would not line up.
- **`className` is not a string on an SVG element.** A page block holds SVG
  overlays, so walking its children with `(c.className||'').indexOf(...)` throws
  `indexOf is not a function` in a browser — and passes in the DOM stub, which
  models every className as a string. Use `classList.contains`.
- Guarded by `tests/test_viewer_edit_text.py`, `tests/test_text_fit.py`,
  `tests/test_viewer_scanned_edit.py` and `tests/js/viewer_edit_text.test.mjs`.
- **The stash does not survive Save.** `ocr_source_bytes` lives on the session,
  so a scan that was edited, saved and reopened has native chars and nothing
  saying it was a scan: only the edited words were editable and selection
  stopped OCRing (v2.24 had a manual Force OCR button; v3.1 had nothing).
  `editor.is_mixed_scan_page` recognises such a page — every native char is
  inside our `% pw_inj` blocks (the sample invoice draws glyphs as vector
  OUTLINES with no image at all, so image coverage alone misses it), or one
  image covers ≥60% of the page with sparse native text. `_ocr_source_for`
  (viewer) then OCRs the current bytes; `_extract_text_and_graphics` force-OCRs
  a source that has native text, and `_drop_ocr_under_native` /
  `_drop_words_under_chars` stop an edit being offered or copied twice (the
  raster shows it too). `_ocr_source_for` also ignores a stash whose page SIZE
  differs from the current page (a later crop). Guarded by
  `tests/test_viewer_mixed_scan.py`.
- **A page's origin is not always its lower-left corner** (v3.6). Revit and
  AutoCAD write MediaBox `[-W/2 -H/2 W/2 H/2]`. Three places assumed
  `0..W x 0..H` and broke together on a field drawing: `extract_page_elements`'
  `in_bounds` dropped 609 of 916 words (the whole title block); both OCR
  converters (`ocr_extract_text_items`, `ocr_page_words`) mapped pixels into a
  (0,0)-based MediaBox-sized frame, putting every OCR word half a page off;
  `apply_edits` sampled the cover colour from the wrong pixels (a grey box).
  All three now go through `ocr_utils.rendered_box` — the box pdfium renders
  (CropBox clipped to MediaBox), in absolute user space. Any new
  pixel↔PDF conversion must use it too. Guarded by
  `tests/test_centred_origin.py`.
- **Runs are in ABSOLUTE user space, the overlay is the display frame.** On a
  cropped page they differ by the CropBox origin; `/api/viewer/page_elements`
  returns `page_left`/`page_top` and `_etBoxPx` / `_etOff` apply them. The
  single-run `move` op sends DISPLAY coords (server adds `_page_tool_offset`);
  `edit_block` sends its box in the ITEM frame, as the editor did.
- **Run ids are POSITIONAL (`txt_12`, `ocr_90`), so they go stale whenever the
  page bytes change** — not only after the Pointer's own edits but after
  Undo/Redo and page-rail reloads (rotate), where the same id can name a
  DIFFERENT run and an edit would rewrite the wrong words. Two guards, keep
  both: `_etInvalidate` drops the model on those paths (`_viewerHistoryNow`,
  `_resetViewerState`, `_pgCtxReload`), and the client sends `expect` (the
  text it means; a list for `edit_block`) which the server checks, answering
  409 `err.text_run_gone` and changing nothing on a mismatch.
- **Row / area editing** (v2.24's "Merge row"): right-click a run (or the panel
  button) → an 8-handle box seeded on the x-contiguous run of the word's line;
  drag to take words in/out across rows; Enter/double-click opens a textarea;
  Enter applies, Shift+Enter is a newline. `/api/viewer/edit_block` deletes the
  runs and injects ONE multiline markup item (`_coverRect`, `_capAnchor`, and
  `lineH` = the original rows' pitch — 1.35 em double-spaced a header cell).
  It records the footprint in `merge_regions`, NOT per-word covered boxes: a
  covered box would also hide the new block's own line where it runs past the
  words it replaced. Style comes from the runs (median em, modal font and
  colour), so white header text stays white.
  - **Alignment is read from the rows** (`_block_alignment`): whichever of
    their left edges, right edges or centres agree (tolerance max(2pt, 0.3 em),
    bias to left so justified/ragged text stays left; one row = left). The
    markup carries `align` + `_alignDX` (anchor as an offset from the box x),
    and apply_edits places each line with `font_assets.string_width` — the
    embedded font's own widths — so right-aligned lines end exactly on the
    original edge. The client's `_etAlign` mirrors the rule for the preview
    only; the server decides.
  - **The size is calibrated to the rows** it replaces: OCR's em estimate ran
    ~5% large on the sample header ("Line Amount" 56.0pt vs 53.3pt). Rows are
    re-set in our font and the size scaled to match, clamped 0.85–1.05; the
    client mirrors it (`_etCalibratedEm`) so its wrap agrees.
  - The client wraps at max(box width, widest ORIGINAL row set in our font):
    the box hugs scanned glyphs, and re-set at the estimated em a row can be a
    hair wider than its own footprint, turning 2 lines into 3.
- **The inline entry is painted in the run's colour on a contrasting
  background** (`_etEntryColours`). OCR samples real ink colour, so a white
  header run came in `#ffffff` and was typed white-on-white. It is sized from
  `font_size` (the em), not `size` (cap/ink height, ~70% of it), and its width
  is measured, not left to the `<input>` default.
- **Light-on-dark OCR gets a second read** (`ocr_utils.reread_light_on_dark`,
  both OCR paths). "VAT" against a band edge read "WAT" at 96% in BOTH passes,
  so neither confidence nor dedup can catch it. The crop re-read is only
  accepted for a same-length substitution or a one-letter insertion at much
  higher confidence (`_accept_reread`) — unrestricted, it turned "GROUP" into
  "GR". Guarded by `tests/test_viewer_mixed_scan.py` and
  `tests/js/viewer_edit_block.test.mjs`.

- Guarded by `tests/test_viewer_redact.py`, `tests/test_viewer_watermark.py`,
  `tests/test_viewer_watermark_all.py`, `tests/test_viewer_crop.py`,
  `tests/test_viewer_add_text.py`, `tests/test_viewer_edit_text.py` and the
  matching `tests/js/viewer_*.test.mjs`.
- **The editor's `apply_edits` pipeline is a different convention** (it works in
  MediaBox dims and does its own rotation via `display_to_raw`) and is still
  wrong for a page that is cropped AND rotated. The viewer's own path handles
  all eight {plain,cropped}x{0,90,180,270} cases; anything feeding `apply_edits`
  must refuse that combination rather than misfire — a redaction that lands
  elsewhere leaves the content readable while reporting success.
- Guarded by `tests/test_crop_coords.py`.

- **A replacement is set in the DOCUMENT'S OWN font when it can be**
  (`_NativeFont` in `pdf/edit_fonts.py`, v3.4): the run's pdfium font name is
  matched to a simple font in the page's (or a form XObject's) resources, and
  if its ToUnicode / WinAnsi map has every character with a real width, the
  new words go out as a `TJ` in that font (a space it lacks becomes a TJ gap).
  Otherwise the mapped bundled face is the fallback. Choosing a font or
  changing Bold/Italic in the panel sends `rl_font`, which opts out; a text
  edit or move sends none (`_keep_native`). Logged as `[NATIVE_FONT]`.
  - `_safe_rl_font`: weight counts as bold only at **700+** — pdfium ESTIMATES
    weight as StemV x 5 when there is no /FontWeight, and regular Century
    Gothic (StemV 120) read 600. Geometric/humanist sans names ("gothic",
    "futura", "gill", …) are checked BEFORE the serif list, which contains
    "century".
- **On a quarter-turned page, a run's raw box corner is not where its text
  starts.** apply_edits converts runs back to raw space and min/max-normalises
  them; on /Rotate 90 the min corner is the glyphs' TOP in display, and an edit
  landed a full line high. The display geometry is stashed (`_disp`) before
  that conversion: `_run_anchor` maps the display (x, baseline) as a POINT, and
  the same-line/fit logic runs on display-frame copies (`_fit_view`).
  `_orient_text_items_for_display` also re-measures `size` (ink height) for
  90/270 — it used to hold the run's width. Guarded by
  `tests/test_native_font_edit.py` (synthetic page; the field file is a
  client drawing and stays out of the repo).
- **"Read text in images" is Force OCR that cannot lose text** (v3.4). The old
  Editor's Force OCR (dropped in the 3.1 merge) REPLACED a page's native runs
  with OCR words. Now `page_elements` with `read_images: true` just gives a
  native page an OCR source (`ocr_source_bytes` = its current bytes) — the
  same mechanism as an edited scan — so `_extract_text_and_graphics` keeps the
  native runs and `_drop_ocr_under_native` adds only the words in pictures.
  Session-only; a crop retires it; refused with `err.ocr_unavailable` when
  Tesseract is not installed. The panel button shows only when
  `can_read_images` (OCR available, no OCR words yet). Guarded by
  `tests/test_read_text_in_images.py`.
- **An OCR word's face, weight, size and baseline are ESTIMATED from its
  pixels** (`pdf/font_guess.py`, v3.4; before, every OCR word was Calibri).
  Each bundled face draws the OCR'd letters and is scored on width (at the
  word's ink height), shape (IoU on the word's box) and stroke/height. Family
  is voted per line (letter-weighted) with the page's family as a prior — a
  line must beat it by `PAGE_PRIOR_MARGIN`/letter, or a short date or an
  underlined link flips to Times. Weight: a word decides only on strong
  evidence (|bold-regular| ≥ 0.25), else its line, else regular — small
  screenshot words are noise. Size = mean of the height- and width-derived em
  (`em_px`). `descent` (upright frame) lifts `baseline_y` for words with
  descenders; `_orient_text_items_for_display` re-applies it on rotated
  pages. Candidates are only faces apply_edits can embed, by design. Benchmark
  (15 Windows fonts, blurred 300 dpi): family 45→96%, class 59→100%, weight
  78→100%. Adds ~0.4s per OCR'd page (`post=` in `[OCR_TIMING]`); logs
  `[FONT_GUESS]`. Guarded by `tests/test_ocr_font_guess.py`.
- The Edit text panel shows the selected run's Font ("Document font (<name>)"),
  Bold/Italic, Size (the em, `font_size`) and Colour (`_etFillStyle`); before
  v3.4 only the words were filled in and Size always read "—".
  - **The controls apply ON CHANGE** (`editTextStyleChanged`; the Apply style
    button is gone) and send only what differs from the run
    (`_etStyleFromPanel`). With the word open, `_etOutside` ignores clicks in
    `#at-edittext-props`, the entry is restyled live, and Enter sends text +
    style as ONE `text` op. After the rewrite `_etServeReselect` selects the
    replacing run; a change made while one is in flight is replayed onto it
    (`_etStyleAgain`) — the old id is dead by then.
  - **A restyle keeps the words, so its ghost passed the covered-text filter**
    (it matches `new_text`) and two runs sat at one spot; clicking could pick
    the hidden original and show its old weight ("changing the weight does
    nothing"). `_filter_covered_text_items` keeps only the LAST of a
    (covered entry, text) group — our injection is appended at the end of the
    stream. An explicit `size` skips `_fit_to_available`. Guarded by
    `tests/test_native_font_edit.py` and `tests/js/viewer_edit_text.test.mjs`.

- **Slow first click on a scan = OCR, and the log says where the time went.**
  Arming Edit text loads the page in view at once, and `/api/viewer/page_elements`
  takes a `progress_id` so the loading overlay shows the OCR stages (a native
  page reports nothing; no overlay). Every load logs `[ET_LOAD]` (items, ocr,
  took); every real OCR (cache miss) logs `[OCR_TIMING]` per stage (render /
  prep / pass1 / pass2 / reread / post); a request that had to wait for the
  background heavy-deps load logs `[HEAVY_WAIT]`. Tesseract is a separate
  `tesseract.exe` per pass (and per light-on-dark re-read) talking through temp
  files, so endpoint security on a work PC shows up as slow pass/reread stages.
- **Launching Tesseract is the expensive part on a locked-down PC, so launch it
  less — without changing a result** (v3.4; a work laptop took 19.6s for one
  invoice, 7.6s of it re-reading header words one process each):
  - `run_two_passes` runs the psm 6 and psm 11 passes concurrently (timed
    together as `passes=` in `[OCR_TIMING]`).
  - `_reread_batch` re-reads every light-on-dark word in ONE process: a list
    file of PNGs saved exactly as pytesseract saves them, same args, read as one
    page per image. Exact because the bundled data is tessdata_fast
    (LSTM-only — no adaptation carries between pages); verified identical on
    186 words / 17 sample pages. Any failure falls back to one process per word.
    If the language data ever changes to one with a legacy engine, re-verify.
  - `warm_up_ocr` does a throwaway read after `_heavy_init` (`[OCR_WARMUP]`) so
    the cold start (exe, DLLs, traineddata — scanned by AV on first load) is
    paid before anyone clicks. No-op when Tesseract is not installed (optional).
  - `hidden_console` is now reference-counted: it swaps the global
    `subprocess.Popen`, and overlapping threads used to restore each other's
    patch. Guarded by `tests/test_ocr_speedups.py`.

## Viewer page navigation (far jumps)

- **A far jump must record its own scroll.** `goToPage` jumps instantly and
  pins the target (`_pendingPin`) until the pages above reach their real
  heights; `_onAreaScroll` drops the pin on any scroll it did not cause, judged
  by `_selfScrollAt`. `goToPage` sets `_selfScrollAt` right after its
  `scrollIntoView` — without it the jump's own scroll event killed the pin
  before anything rendered, and each page above shrinking from its placeholder
  estimate (~27px) pushed the view onto the page BEFORE the clicked thumbnail.
  The pin re-applies on ANY render above the target and only lets go once none
  is still queued/in flight. Guarded by `tests/js/viewer_thumb_jump.test.mjs`.
- **The zoom follows the canvas width** (`_refitForCanvasWidth`, v3.5): a
  FITTED zoom (`_zoomMode === 'fit'`) re-fits both ways when a side
  panel opens/closes or the window resizes; a user's zoom is shrunk only if
  the page fitted before and would not now (`_squeezedFrom` restores it when
  room returns); a page zoomed past the edge is left alone. Driven by a
  ResizeObserver on `#canvas-area` AND the panel's own `transitionend`
  (`_refitAfterPanelSlide`, 700ms fallback, one re-check 250ms later). While a
  panel slides (`_panelSliding`) re-fits are SKIPPED: a fit taken mid-slide
  measured a canvas still on its way, and on a heavy document (the manual) the
  page ended "resized a bit, but not enough". ResizeObserver needs rendered
  frames, so neither it nor a fixed delay can be trusted alone. Every
  fit records its width (`_noteFitAreaWidth`) as the baseline, or the first
  toggle after opening a document did nothing. Guarded by
  `tests/js/viewer_panel_refit.test.mjs`.
  - **Fit vs the user's zoom is an explicit flag, `_zoomMode`, saved per tab.**
    It was inferred from `zoomLevel === _autoFitZoom`, and `_resetViewerState`
    (tab switch, page-rail reload) clears `_autoFitZoom` while keeping the
    zoom — a fitted page silently became "the user's zoom", and being a hair
    over the fit, "past the edge on purpose": the panel overlapped it again.
    Fits set 'fit'; zoomIn/zoomOut/zoomReset and Ctrl+wheel set 'custom'. A
    new way of zooming must set it. "Past the edge on purpose" needs >3% over.
  - **Placeholders of unrendered pages must follow the zoom too**
    (`_resizePlaceholders`, called from `redrawAllRendered`): width = page
    width_pts x render scale x zoom. They used to keep the canvas width the
    column was BUILT at, so after a panel toggle they held the column wide
    and the fitted page was centred in it, pushed under the panel — measured
    in the real app as canvas 1272 / page 1214 / column 1510. Test fixtures
    that render every page (and checks that look at page 1 only) cannot see
    this: measure EVERY block, with pages left unrendered.
  - **Verify layout fixes in the real desktop app**, not only the Browser
    pane: run `python src/backend/entry.py`, drive the window with
    computer-use (open from the recent list, click TOOLS), and read the
    `[ZOOM_FIT] ... measured:` line — `scroll` must equal `canvas`.
  - Every decision is logged as `[ZOOM_FIT] <rule>: canvas a->b px, zoom x->y`
    (via `/api/ui_event` name `refit`) — read the log before guessing. (`[FIT]`
    is the text editor's fitting log, a different thing.) 600ms later a
    `[ZOOM_FIT] <rule> measured: canvas, scroll, block, canvas-el, dpr, model
    page` line records what the layout actually did.
- The viewer's thumbnail rail does not reorder pages (Layout does), so its
  items/images are `draggable="false"` — the native image ghost read as a
  broken reorder feature.
- The print dialog's range field is `readOnly`, never `disabled`, outside
  Custom: a disabled input gets no click/focus, so clicking it could not switch
  to Custom (`_printRangeActivate`).

## Layout page context menu (v3.4)

- **Open in viewer at this page** → `switchToViewerFromLayout(pageId)`: the
  page id is set as `currentPageId` after the viewer reset and before
  `loadPageList`, which is what picks the starting page.
- **Split document from here** → `/api/split_from`: the page and every later
  one are MOVED (records and all) into a new session with
  `first_file_path: None` and filename "<stem> (from page N).pdf", opened via
  `openNewTab` and flagged dirty. Bookmarks follow their page; undo entries
  for moved pages are dropped from the original. Splitting at page 1 is
  refused. Guarded by `tests/test_split_from.py`.

## Viewer request budget

- **Every API error on an `/api/` path answers in JSON** (`_json_http_errors` in
  `entry.py`). The front end parses replies with `res.json()`, so a Flask HTML
  error page surfaces as `Unexpected token '<', "<!doctype"...` and tells the
  user nothing. Don't add a route that returns an HTML error.
- **The rate limit is a burst guard, not access control** — that is the origin
  check plus the per-launch token. It has to clear what the viewer legitimately
  does, which is far more than a human clicking: at 120 req/10 s a fast scroll
  tripped it after ~40 pages.
- **A page's recorded size is its *displayed* size.** `width_pts`/`height_pts`
  in `/api/viewer/pages` come from `_page_dimensions`, which applies `/Rotate`
  (inherited `/Rotate` included) so they agree with pdfium's rotation-aware
  `page.get_width()`. The viewer fits its opening zoom to the widest page in the
  document from that metadata and then lays each page out at the size the
  renderer reports — list a landscape page as portrait and the document opens
  zoomed past the viewport, page 1 centred in an over-wide column with its right
  edge clipped (`Mixed_orientation.pdf`). Any new page-dict site must record
  them; `/api/rotate` swaps them on a quarter turn.
- **Base page renders go through a bounded queue** (`_renderQueue` /
  `RENDER_CONCURRENCY` in `viewer-*.js`), and a queued render is re-checked
  against the current viewport before it is sent. All pdfium work is serialised
  on one process-wide lock (`pdf_core._NATIVE_LOCK`), so firing a render per page
  crossed put the page the user stopped on behind everything they had scrolled
  past. Keep the staleness band at least as wide as `PRERENDER_MARGIN` pages, or
  pre-rendering ahead of the scroll is undone as fast as it is requested.

## Document links

- **A /Link annotation with a /URI action is clickable in the viewer** — a
  `.pdf-link-hit` div per link in a `page-link-overlay`, hover-only styling, and
  a click that hands the URL to the OS browser. Links inside the document
  (`all_links`, by `/PWDest` page id) jump to their page (v3.7).
- **The page sends a link INDEX, never a URL.** `/api/viewer/open_link` re-reads
  the destination from the open document (`_get_links`, the same function and
  the same ordering the page was given), so the only thing the route can be made
  to open is a link that is really in the PDF. The far end is
  `os.startfile`/`xdg-open`, which resolve `file:`, `javascript:` and every
  registered protocol handler on the machine, so `_LINK_SCHEMES` is an
  ALLOW-list — http/https/mailto — applied before the rect is ever emitted.
  entry.py's `/api/open_external` is the same concern from the other end and
  stays pinned to SourceForge; don't relax it into a general-purpose opener.
- **Ten call sites load a document into the viewer, and every one of them must
  call `loadAllLinks()`** alongside `loadAllAnnotations()`/`loadFormFields()`:
  seven in `viewer-*.js` (tab switch, tab open, boot, page-rail reload,
  two password paths, recovery) and three in `shared.js` (layout adoption and
  the two panel-return paths). Wiring only the tab path and missing boot is
  exactly how this shipped broken the first time — the file opened from the
  command line had no links at all. `_resetViewerState()` clears `_allLinks`,
  so a missed site is a document with silently no links, not a stale one.
- Guarded by `tests/test_viewer_links.py` and `tests/js/viewer_links.test.mjs`.

## Diagnostics window (About > Diagnostics, v3.6)

- **A modal, not a tab.** Every tab is a document — loading, unsaved flags,
  recovery and the session cap all assume it — and a second native window
  brings back the WebView2 focus traps. `#diag-modal` in viewer.html,
  `js/diagnostics.js` (its own route in entry.py and its own line in
  setup.py's asset list), backend `services/diagnostics.py`.
- **It polls only while open** (stats 2 s, log 1.5 s; stopped while the
  window is hidden) and its own `/api/diagnostics/*` calls are left out of the
  request timings it reports.
- **Memory per tab is not an OS figure**: all tabs share one Python process
  and one WebView renderer. Per document it reports the data the session holds
  (page bytes, thumbnails, OCR source, undo/redo, `*_cache` keys); process
  totals come from `psutil` (in requirements, setup.py `packages` and the
  Flatpak pip line — the window degrades without it).
- **`_NATIVE_LOCK` is a `pdf.timed_lock.TimedRLock`**: same semantics as an
  RLock (reentrant, `_is_owned()`), plus wait/hold timings for each outermost
  acquisition — "Waiting for the renderer". Keep it a drop-in.
- **The log tail returns whole lines** from a byte offset and restarts from
  the top when the file is shorter than the offset (the rotating handler rolled
  over). Its path is `log_config.LOG_PATH`.
- The support bundle is both newest log files + `environment.json` (+ the
  page's GPU/screen info) — never documents, but log lines carry file names,
  and the button's tooltip says so. Native: `WindowApi.pick_bundle_path` then
  POST the path (must end `.zip`); browser: GET as a download.
- The "Copy details" text is deliberately English (it is read by whoever fixes
  the bug). Technical names in the Environment rows (Python, pdfium, WebView)
  are not translated.
- Guarded by `tests/test_diagnostics.py`.

## What Save and Print must not lose (v3.7)

- **One assembler: `save_pdf._assemble_pdf`** (unencrypted). Save and the size
  estimates go through `_build_merged_pdf`, which adds the password; Print
  (`/api/viewer/pdf`) uses `_assemble_pdf(optimise=False)`. Never build output
  from raw page bytes: filled form values live on the session, and Print lost
  them that way.
- **Internal links travel as `/PWDest [page_id fit...]` on the annotation**
  (`pdf/link_dests.py`). A split page has no catalog for named destinations and
  no other pages to point at, so `mark_links` runs before every split (all
  ingestion paths, and `_get_decrypted_pdf_bytes`) and `restore_links` when
  pages are assembled. A new split or assemble site needs the matching call.
  The marker must never reach a saved file. Tagging (`/StructTreeRoot`) is
  still lost on save.
- **`_open_encrypted_reader` asks the file whether it opens without a
  password.** pypdf says OWNER when user and owner passwords are equal, which is
  every file this app protects; reading that as "no open password" saved them
  unprotected. `_encrypt_pdf_bytes` RAISES on failure: never fall back to
  plaintext or a weaker cipher.
- **Save writes through `_write_file_atomic`** (temporary file in the same
  folder, then replace; in place with restore only when replacing is refused),
  under the session lock until the recovery snapshot is cleared.
- **An undo entry can hold several pages** (`_undo_entry_pages`, fourth element):
  header/footer is one step for the whole document, so trimming cannot leave it
  half-undone. The undo reply lists the other pages in `also`.
- **Header/footer is placed in the DISPLAYED frame** (`_displayed_frame`: CropBox
  and /Rotate) with a WinAnsi font under its own resource name, and wraps the
  existing content streams by reference without decoding them.
- Client: `_flushFF()` resolves when every typed form value has reached the
  server; Save and Print await it.
- Guarded by `tests/test_save_integrity.py` and
  `tests/js/viewer_save_integrity.test.mjs`.

## Security and dependency rules (v3.7)

- **Dependencies are pinned twice**: `requirements.txt` (direct) and
  `constraints.txt` (what they pull in). `tools/check_deps.py` compares the
  environment and every build runs it; `build_installer.bat` builds from its own
  `.venv-build`, never the PC's Python. The Flatpak manifest and the Linux doc
  repeat the pins — `tests/test_dependency_pins.py` fails if they drift. Updating
  steps are at the top of `requirements.txt`. **Run the whole suite after a bump**:
  pypdf 7 renamed `compress_identical_objects`' options, the call failed inside a
  best-effort `try`, and saves silently grew several times larger.
- **Python is pinned in `.python-version`** (3.14): GitHub's Windows and macOS
  builds read it, `build_installer.bat` makes `.venv-build` with it, and
  `check_deps.py` stops a build on any other. The Flatpak uses its GNOME
  runtime's Python.
- **Every request's Host must be 127.0.0.1 or localhost** (`_check_host`), `/`
  included: it carries the token, and DNS rebinding would let a web page read it.
- **URLs and ids from the page are matched whole** (`_DOWNLOAD_URL`,
  `recovery._REC_ID`), never with `in` or `startswith`: recovery ids name a
  folder that gets deleted.
- **Office runs macros by default when automated.** `_office_to_pdf_via_com` sets
  `AutomationSecurity` before Open, and uses `DispatchEx`: `Dispatch` could return
  the copy the user is working in, and `Quit()` closed it.
- **Recovery: `_io_lock` before `_lock`, and a snapshot carries a generation** so
  the writer cannot put back what a Save just cleared.
- **`_write_pending` picks a session up and writes it as one step** under
  `_io_lock`. Two steps let the exit flush return before the last edit was
  written, or an older snapshot land on a newer one.
- **Uploaded copies are deleted as soon as they are loaded**; the folder goes on
  exit, and a crashed run's (`patchworkpdf-upload-<pid>-`) at the next launch.
- **`/api/retry_encrypted` uses `_ingest_document`** and gets a new session, never
  the open one. `_get_decrypted_pdf_bytes` must carry bookmarks and properties.
- **Typed form values belong to `_ffSid`**, the session they were typed in, not
  to whichever tab is showing when they are sent.
- Guarded by `tests/test_hardening_v37.py`.

## Toolbars, Save As, text and accessibility (v3.7)

- **A toolbar drops labels, never buttons.** `fitToolbars` (shared.js) raises
  `data-fit` 0-4 until the row fits; `data-shed="1|2|3"` on a button says at which
  step it becomes an icon. It MEASURES, so: labels must not wrap
  (`white-space:nowrap` on the row's children), `.btn` must not animate its size,
  and a new labelled toolbar button needs a `data-shed`, an icon and a title.
  Check 700-1920px in all five languages.
- **Save writes to `session['save_path']`** (`/api/save_target`, set by a
  full-document save only), else it asks. The file a document was OPENED from is
  never an answer. Save As and a Layout subset always ask.
- **Fonts are the system's** (`--font-ui`, `--font-mono`). The CSP blocks web
  fonts; a brand face must be bundled in `assets/fonts` and added to those two
  variables.
- **Shortcuts and palette entries are translated by a key made from their
  English text** (`_tr('cmd.', ...)`): a new entry needs a `cmd.<slug>` in every
  locale. Palette tools reuse the panel's labels (`_PANEL_TOOLS`).
- **Labels written by code are written again on `pw-lang-changed`**, or the
  `data-i18n` sweep leaves the default text.
- `_nameControls`, `_nameDialogs` and `_setupCtxMenus` (shared.js) give fields,
  dialogs and right-click menus their accessible names and keys: add a new
  dialog's id to `_DIALOGS`, a new menu's to `_CTX_MENUS`.
- `i18n.js` runs before the token script, so nothing in it may POST until
  DOMContentLoaded (the first run's language was refused with a 403).
- **Looks live in `viewer.css`, state in the markup.** The only inline style in
  `viewer.html` is the `display` that scripts flip. A new dialog is
  `.dlg-overlay` > `.dlg` with `.dlg-head` / `.dlg-title` / `.dlg-text` /
  `.dlg-stack` / `.dlg-actions`, fields are `.field-label` + `.field-input`,
  choices `.opt-*`; what one dialog does differently is an `#id .dlg` rule in
  the same section.
- **The server never sends a sentence as progress**: the label given to
  `set_progress` (and in `OCR_STAGE_*`) is a `progress.*` locale key, worded by
  `startProgressPoll` with `{n}` and `{total}`.
- **Every API error leaves with an `error_key`** (`services/error_text.py`, an
  after_request hook): fixed texts through `_BY_TEXT`, exceptions through
  `describe()` (disk full / no access / gone / `UserError(key, text)`), anything
  else as `err.unexpected` with the English detail. The page words it with
  `errText` / `apiErr` / `resErr` (shared.js): never show `data.error` itself. A
  new fixed text users can meet needs a `_BY_TEXT` line or its own `error_key`.
  `errors` in the open/upload replies is a list of `{file, error, error_key}`.
- Guarded by `tests/test_gui_v37.py`, `tests/test_error_text.py`,
  `tests/js/error_text.test.mjs` and `tests/js/save_and_save_as.test.mjs`.

## Speed on long documents, and encryption (v3.7)

- **Search reads each page once.** `page_search.SearchIndex` lives at
  `session['_search_cache']` and keys on the page's bytes, so an edit needs no
  invalidating, but page bytes must be REPLACED, never changed in place.
  Clicking into the search box calls `/api/viewer/prepare_search`. A newer
  search makes the older one return `superseded`, and `runSearch` drops late or
  other-tab replies. Do not re-open a page for facts the open one can give
  (`_rotation_and_raw_dims_of`): opening pages is most of the cost.
- **Thumbnails are drawn on a worker (`open_pdf._Thumbnails`) while pages are
  split, except on the main thread**, where the launch document must stay (no
  pdfium off the main thread until the window is up). The lock is held per
  page; the PNG is encoded outside it.
- **Protected files are written as AES-256 R6** (`algorithm='AES-256'`); R5
  files still open and are upgraded on the next save.
- Guarded by `tests/test_search_index.py`, `tests/js/viewer_search.test.mjs` and
  `tests/test_launch_document_native_safety.py`.

## Tools added in v3.7

- **A new tool needs**: a button in `#rp-group-<tab>`, `_TOOL_TAB`
  (viewer-pages.js), `_TOOL_IDS` (and `_PAGE_TOOL_IDS` for page tools),
  `_STYLE_ROWS` or `_TOOL_PANELS`, `_PANEL_TOOLS` (shared.js, with its shortcut
  key), and `toast.arm_*` in five languages.
- **Fill marks are ordinary annotations that are not comments**: `/PWKind`
  Tick / Cross (`/Ink`) and Date (FreeText), sent as `fill_mark`. They are not
  listed, and lifting one gives its own tool back (viewer-fill.js).
- **Signatures**: typed, drawn or a picture, always placed as a PNG stamp with no
  `/Name`. Kept ones live in the user data dir (`services/signatures.py`, five).
- **Measure** writes a `/Line` or `/Polygon` with `/PWMeasure [ratio unit]`. The
  number is worded in two places that must agree: `pdf/measure.py` and
  `_measureLabel`; `tests/test_measure.py` and `viewer_fill_tools.test.mjs` pin
  the same cases.
- **Find and redact** (`/api/viewer/redact_matches`): `count_only` first, then one
  undo step for the whole document.
- **Make searchable** adds an invisible text layer between `% pw_ocr` and
  `% pw_ocr_end`. Everything that extracts text for EDITING strips it first
  (`searchable.without_layer`), or a scan stops being treated as one.
- **Flatten** draws field values itself (Save leaves that to the reader), and
  leaves links and sticky notes alone.
- **Links**: `/api/viewer/set_link` names a link by `/Annots` position AND what it
  points at (`expect`), so a stale number changes nothing.
- **Duplicate page** renames the copy's form fields, inside the page bytes too.
- **A page's number is its place in the document** (`_pageNo`), never `page_num`,
  which is its number in the file it came from.
- Guarded by `tests/test_erase.py`, `tests/test_document_tools.py`,
  `tests/test_form_field_editing.py`, `tests/test_measure.py` and
  `tests/js/viewer_{tools_v37,fill_tools,document_tools}.test.mjs`.

## Compress and the Save size (v3.6 rework)

- **Engine: `pdf/compress.py`** (the old `_reencode_image_xobject` /
  `_compress_page_data` are gone). Routes in `routes/documents.py`:
  `/api/compress/estimate` (dry run of every preset → the SAVED file size),
  `/api/compress/preview` (before/after PNGs of one page, on a copy) and
  `/api/compress` (ONE request for all ticked pages; progress via
  `/api/progress`). Presets `compress.PRESETS`: email 100 dpi/q50, screen
  150/q65, print 225/q80; custom 50–400 dpi.
- **Sizes shown to the user are always `len(_build_merged_pdf(...))`**, never
  sums of per-page bytes: each split page carries its own copy of shared
  fonts/pictures, so a 9.8 MB manual "summed" to 73 MB.
- **A split page carries pictures it does not draw**: a shared resource
  dictionary lists every picture on every page, and a TOC `/GoTo` link drags
  its whole target page (and its pictures) into the one-page PDF. Compress
  therefore drops undrawn `/XObject` entries and writes the SAME replacement
  into every copy of a picture (`_image_key`), or Save stores old and new —
  the estimate said 1.2 MB and the file was 2.5 MB until this was found.
- **Adobe CMYK JPEGs are stored inverted**; pdfium inverts, Pillow/pikepdf do
  not. `_decode_jpeg` inverts (respecting `/Decode`); CMYK goes to sRGB via the
  image's ICC profile when it has one. The old code blacked these pictures out.
- **Resolution = pixels ÷ the size the picture is DRAWN** (content stream
  parsed for `q Q cm Do` only, with the CTM, through form XObjects). Flat
  graphics (screenshots, diagrams) stay lossless — Flate with the PNG Up
  predictor, or an exact palette; reduced to 256 colours only below
  q75. JPEGs are re-encoded only when downsampled or saved well above the
  preset's quality (estimated from the quantisation table). ASCII85/Hex
  wrappers are peeled off. Pages with < 24 KB of pictures are not parsed
  (CAD/wiring sheets have tens of MB of content stream).
- **Black & white (scans)**: only for a picture covering ≥60% of the page that
  looks like text (≥90% of pixels near ink or paper); CCITT G4 in one TIFF
  strip, `/BlackIs1` from the TIFF photometric — get it wrong and the page is a
  negative. A page B&W would spoil falls back to colour.
- **Every rewritten page is verified** (`_looks_intact`: 36-dpi grey renders,
  8 px blocks; any block moving > 110 levels, 170 for B&W, keeps the original
  bytes, logged `[compress] verify`). Keep it: it is what caught the inverted
  G4 during development.
- Pixel work runs in a thread pool outside `_NATIVE_LOCK` (Pillow releases the
  GIL; ~3x on 4+ cores); all pikepdf/pdfium work holds the lock.
- **Save dedupes until stable** (`_dedupe_until_stable`): a picture with a soft
  mask only becomes identical after its masks merge, so one pass left 3 MB of
  duplicates (+37% on save). Then `_pack_object_streams` repacks losslessly.
- Guarded by `tests/test_compress.py`. Sample-file benchmark (not in the
  repo): SAT procedure 6.4 → 1.2 MB (Email), Ricelake manual 9.8 → 5.8 MB,
  page_10 manual 8.9 → 4.4 MB, scanned SAT 6.1 → 1.4 MB with B&W.

## Running / testing

- `pytest` from the project root runs everything; each `tests\test_*.py` also
  runs standalone. `tests\js\*.test.mjs` holds front-end regression tests — they
  load the real `src\frontend\js\*.js` into a Node `vm` over a headless DOM stub
  (see `tests\README.md`). `tests\test_frontend.py` discovers and runs them all,
  so a new suite needs no wiring. Node is dev-only; without it on PATH they skip.
- **Tests must not read the shipped manual.** `docs/PatchworkPDF_Manual.pdf` is
  rewritten whenever the manual is updated; four suites used its page 2 as a
  "page with real text" fixture and would have silently changed what they
  test. They use the frozen `tests/fixtures/text_page.pdf` (see its README).
- **The user manual is generated.** `Documentation/Manual/manual_tools/` drives
  the real app headless (Playwright, throwaway settings folder) to capture
  every screenshot from the fictional documents in `sample_docs/`, then builds
  the .docx and exports the PDF through Word. Its README has the steps; update
  `build_manual.js` (all the manual's text) when a feature changes.
- Note when verifying in the Browser pane: if the pane isn't displayed the page
  stops compositing, so `scroll` events and `requestAnimationFrame` never fire.
  Scroll-tracking behaviour can't be checked that way — assert it in `tests\js\`.
- Dev servers are defined in `.claude/launch.json` (use the Browser pane's
  preview_start, e.g. `patchwork-verify` or `patchwork-verify-doc`). All
  configs must point at `src\backend\entry.py`.
- **The app does NOT serve on port 5000.** It picks its own port at runtime:
  `49371`, then `49372`–`49375`, then an OS-assigned ephemeral port if all five
  are busy (`bootstrap\single_instance.py`). The IANA dynamic range was chosen
  deliberately to stay clear of the crowded 5000/8000/8080 space, and the
  single-instance guarantee is an OS file lock, not the port — so a foreign
  process on a port no longer blocks startup or fakes "already running".
  - `PATCHWORK_PORT=<n>` overrides the list with a single port. Any
    `.claude/launch.json` entry that declares `"port": 5000` **must** also set
    `PATCHWORK_PORT=5000` in its `env`, or the app serves on 49371 while the
    Browser pane watches 5000 and sees nothing.
  - The live port is published in `instance.json` in the per-user state dir, and
    `/api/ping` identifies the server as `patchwork-pdf` (that is how a second
    launch finds the first rather than trusting the port alone).
- `PATCHWORK_NO_BROWSER=1` stops it opening a WebView window during headless
  testing.
- The right-hand annotation panel is a fixed 260px wide (`--right-w` in
  `css\viewer.css`) — check new controls fit at that width.
