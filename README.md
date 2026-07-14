# EPUB2XTC Studio

A tiny local web UI for converting EPUB books into the `.xtc` format used by
XTeink X4/X3 e-readers (and CrossPoint Reader's XTC support). It wraps the
same browser-based rendering pipeline as the original `epub_to_xtc.py`
script, but exposes every layout knob (font, font size/weight, line height,
paragraph spacing, margins, text align, hyphenation, device size, cover)
through a form, with a one-click preview of the first few rendered pages
before you commit to a full conversion.

The option groups (Typography / Page & Margins / Content) mirror what
XTeink's own converter apps expose, so it should feel familiar if you've used
one of those.

## Why this exists

CrossPoint's/XTeink's on-device EPUB renderer can't correctly shape complex
scripts (e.g. Malayalam, other Indic scripts — conjuncts, vowel-sign
reordering, etc.). This tool renders each chapter with a real Chromium
engine (via Playwright) so shaping is correct, then slices the result into
native-resolution 1-bit page bitmaps and packs them into the `.xtc` binary
format.

## Setup

```bash
pip3 install -r requirements.txt
python3 -m playwright install chromium   # if not already installed
```

(If you have Chrome installed system-wide, the scripts launch it via
Playwright's `channel="chrome"` — a separate Playwright-managed Chromium
isn't strictly required, but `playwright install chromium` is the safe
fallback.)

## Run the web UI

```bash
python3 app.py
```

Then open **http://127.0.0.1:5001**, upload an `.epub`, tweak the options,
hit **Preview first pages** to sanity-check the layout, then **Convert to
.xtc** and download the result.

## Command-line usage

The same engine (`converter.py`) is also available as a CLI, for scripting
or batch conversion:

```bash
python3 cli.py book.epub out.xtc --device x3 --font-size 24 --line-height 1.25 --para-spacing 0.4
```

Run `python3 cli.py --help` for the full option list — every option in the
web UI has a corresponding CLI flag.

## Fonts

The renderer needs a real `.ttf`/`.otf` to shape the book's text. Resolution
order (both the web UI and the CLI):

1. A font you explicitly upload/pass (`--font`, or the "Custom font" upload
   in the web UI) — always wins.
2. A font embedded inside the EPUB itself (auto-detected).
3. A **built-in fallback**, chosen by the EPUB's declared `dc:language`, from
   `assets/fonts/` — currently just Malayalam (`NotoSansMalayalam-Regular.ttf`,
   Google's Noto Sans Malayalam, OFL-licensed). Add more entries to
   `LANGUAGE_FALLBACK_FONTS` in `converter.py` (plus the matching font file
   under `assets/fonts/`) to cover other languages.

If none of the above apply, conversion fails with a clear error asking you to
supply a font — there's no silent fallback to a Latin-only system font that
would silently mangle non-Latin scripts.

## Project layout

- `converter.py` — core rendering/packing engine (`LayoutConfig`, `convert()`, `preview()`). No CLI or web framework code lives here, so it's reusable from either front-end.
- `app.py` — Flask web server (upload / preview / convert / download endpoints).
- `cli.py` — command-line front-end.
- `templates/index.html`, `static/style.css`, `static/app.js` — the web UI.
- `assets/fonts/` — built-in fallback fonts, keyed by language (see "Fonts" above).
- `uploads/`, `output/` — per-session scratch space and converted `.xtc` files (gitignored/safe to delete anytime the server isn't running).

## Notes / limitations

- Single-user local tool: sessions and conversion jobs live in memory, not built for concurrent multi-user hosting.
- Output is always 1-bit monochrome (XTG pages inside a 1-bit `.xtc` container) — 2-bit grayscale (XTCH) isn't implemented yet.
- Hyphenation is a best-effort CSS toggle (`hyphens: auto`) — actual hyphenation depends on the browser having a dictionary for the text's language; for scripts without one it's a no-op.
- Chapter table (used by the reader's "Select Chapter" menu) is always written using the EPUB's spine order and each chapter's first heading (or `<title>`) as the label, falling back to "Chapter N".
