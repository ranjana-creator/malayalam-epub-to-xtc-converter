"""
Core EPUB -> XTC conversion engine for CrossPoint/XTeink readers.

Extracted and refactored from the original epub_to_xtc.py CLI script so the
same rendering pipeline can be driven by:
  - the Studio web UI (app.py) for interactive preview + conversion, and
  - a plain CLI (cli.py), for scripting/automation.

Unlike the original script, all layout state lives in a `LayoutConfig` object
that is passed explicitly through every function instead of living in module
globals -- this makes it safe to run multiple conversions/previews
concurrently (each request gets its own config), which the original
single-shot CLI script never needed to worry about.

Rendering approach: each XHTML chapter is rendered with a real browser
(Chromium via Playwright) so that text shaping (conjuncts, vowel-sign
reordering, etc. -- essential for Indic scripts and generally more correct
than a manual shaper for any complex script) is done correctly, then the
rendered CSS multi-column flow is sliced into native-resolution 1-bit page
bitmaps and packed into the .xtc binary format CrossPoint's on-device
XtcParser expects.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import struct
import tempfile
import zipfile
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from bs4 import BeautifulSoup
from PIL import Image

# ---- XTC format constants (from lib/Xtc/Xtc/XtcTypes.h in crosspoint-reader) ----
XTC_MAGIC = 0x00435458       # "XTC\0" - 1-bit fast mode container
XTG_MAGIC = 0x00475458       # "XTG\0" - 1-bit page data
HEADER_SIZE = 56             # sizeof(XtcHeader)
PAGE_TABLE_ENTRY_SIZE = 16   # sizeof(PageTableEntry)
PAGE_HEADER_SIZE = 22        # sizeof(XtgPageHeader)
CHAPTER_RECORD_SIZE = 96     # 80-byte name + start/end page (u16 each) + padding

# Metadata (title/author) -- XtcParser::readTitle/readAuthor in the firmware
# use *hardcoded* absolute file offsets (not the header's metadataOffset
# field, which is otherwise unused by the reader), so these must line up
# exactly and the page table must be pushed back to make room for them.
TITLE_OFFSET = 0x38   # 56 -- immediately after the 56-byte header
TITLE_SIZE = 128      # incl. required trailing NUL
AUTHOR_OFFSET = 0xB8  # 184 -- immediately after the title block
AUTHOR_SIZE = 64      # incl. required trailing NUL
METADATA_BLOCK_SIZE = (AUTHOR_OFFSET + AUTHOR_SIZE) - TITLE_OFFSET  # 192

DEVICE_PRESETS = {
    "x4": (480, 800),
    "x3": (528, 792),
}

# ---- Built-in fallback fonts (assets/fonts/) ----
# Used only when an EPUB has no embedded font and the user hasn't uploaded
# one -- picked by the EPUB's declared dc:language. Noto Sans Malayalam is
# Google's free/OFL-licensed font (confirmed via the embedded copy in an
# earlier Malayalam conversion), safe to bundle and redistribute.
_ASSETS_FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "fonts")
LANGUAGE_FALLBACK_FONTS = {
    "ml": "NotoSansMalayalam-Regular.ttf",  # Malayalam
}


def find_fallback_font(language: Optional[str]) -> Optional[str]:
    """Built-in font to use when an EPUB has no embedded/custom font,
    keyed off the EPUB's dc:language (e.g. "ml", "ml-IN")."""
    lang = (language or "").strip().lower()[:2]
    fname = LANGUAGE_FALLBACK_FONTS.get(lang)
    if not fname:
        return None
    path = os.path.join(_ASSETS_FONTS_DIR, fname)
    return path if os.path.exists(path) else None

# Chromium appears to have a ~16384px (GPU texture size) limit on element
# screenshot width: beyond it, `element.screenshot()` silently *repeats*
# already-captured content instead of erroring or clipping (confirmed
# empirically). Stay safely clear of that per-batch.
_CHROMIUM_SAFE_PX_BUDGET = 16000


@dataclass
class LayoutConfig:
    """All tunable knobs for one conversion, mirroring the option groups in
    XTeink's own converter UI (Typography, Page/Margins, Content)."""

    # Page / device
    width: int = 480
    height: int = 800

    # Typography
    font_size: int = 22
    font_weight: str = "normal"      # "normal" | "bold"
    line_height: float = 1.3
    para_margin_em: float = 0.5
    text_align: str = "left"         # "left" | "justify"
    hyphenation: bool = False

    # Margins (percentage-based by default, scales across device sizes;
    # explicit pixel overrides win if set)
    margin_pct: float = 5.0
    margin_px: Optional[int] = None
    gap_px: Optional[int] = None

    # Content
    include_cover: bool = True
    limit_chapters: Optional[int] = None

    # ---- Derived layout, computed by recompute() ----
    content_w: int = field(init=False, default=0)
    content_h: int = field(init=False, default=0)
    gap: int = field(init=False, default=0)
    top_margin: int = field(init=False, default=0)
    left_margin: int = field(init=False, default=0)
    slot_w: int = field(init=False, default=0)
    safe_max_cols: int = field(init=False, default=24)

    def __post_init__(self):
        self.recompute()

    def recompute(self):
        if self.margin_px is not None:
            left_margin = top_margin = self.margin_px
        else:
            left_margin = round(self.width * self.margin_pct / 100)
            top_margin = round(self.height * self.margin_pct / 100)
        self.left_margin = left_margin
        self.top_margin = top_margin
        self.gap = self.gap_px if self.gap_px is not None else 2 * left_margin
        self.content_w = self.width - self.gap
        self.content_h = self.height - 2 * top_margin
        self.slot_w = self.content_w + self.gap
        self.safe_max_cols = min(24, _CHROMIUM_SAFE_PX_BUDGET // max(1, self.slot_w))

    @classmethod
    def from_dict(cls, d: dict) -> "LayoutConfig":
        """Build from a JSON-decoded dict of form values (Studio UI / CLI)."""
        device = d.get("device")
        width, height = DEVICE_PRESETS.get(device, (480, 800))
        width = int(d.get("width") or width)
        height = int(d.get("height") or height)
        return cls(
            width=width,
            height=height,
            font_size=int(d.get("font_size", 22)),
            font_weight=d.get("font_weight", "normal"),
            line_height=float(d.get("line_height", 1.3)),
            para_margin_em=float(d.get("para_spacing", 0.5)),
            text_align=d.get("text_align", "left"),
            hyphenation=bool(d.get("hyphenation", False)),
            margin_pct=float(d.get("margin_pct", 5.0)),
            margin_px=int(d["margin_px"]) if d.get("margin_px") not in (None, "") else None,
            gap_px=int(d["gap_px"]) if d.get("gap_px") not in (None, "") else None,
            include_cover=bool(d.get("include_cover", True)),
            limit_chapters=int(d["limit_chapters"]) if d.get("limit_chapters") not in (None, "", 0, "0") else None,
        )


# --------------------------------------------------------------------------
# EPUB extraction / parsing
# --------------------------------------------------------------------------

def extract_epub(epub_path: str, dest_dir: str) -> str:
    """Unzip an .epub into dest_dir; returns the directory containing the .opf."""
    with zipfile.ZipFile(epub_path) as z:
        z.extractall(dest_dir)
    for root, _dirs, files in os.walk(dest_dir):
        for f in files:
            if f.lower().endswith(".opf"):
                return root
    raise ValueError("No .opf found inside EPUB")


def find_font(epub_content_dir: str) -> Optional[str]:
    for f in os.listdir(epub_content_dir):
        if f.lower().endswith((".ttf", ".otf")):
            return os.path.join(epub_content_dir, f)
    return None


def parse_opf(opf_path: str) -> List[str]:
    """Return list of chapter xhtml paths (relative to content dir) in spine order."""
    data = open(opf_path, encoding="utf-8").read()
    manifest = {}
    for m in re.finditer(r"<item\b[^>]*>", data):
        tag = m.group(0)
        href = re.search(r'href="([^"]+)"', tag)
        idm = re.search(r'\bid="([^"]+)"', tag)
        if href and idm:
            manifest[idm.group(1)] = href.group(1)
    spine_ids = re.findall(r'<itemref\s+idref="([^"]+)"', data)
    chapters = []
    for sid in spine_ids:
        href = manifest.get(sid)
        if href and href.lower().endswith(("html", "xhtml", "htm")):
            chapters.append(href)
    return chapters


def parse_metadata(opf_path: str) -> dict:
    data = open(opf_path, encoding="utf-8").read()
    def _tag(name):
        m = re.search(rf"<dc:{name}[^>]*>([^<]*)</dc:{name}>", data, re.I)
        return m.group(1).strip() if m else ""
    return {
        "title": _tag("title") or "Untitled",
        "author": _tag("creator") or "",
        "language": _tag("language") or "",
    }


def extract_body(xhtml_path: str) -> str:
    data = open(xhtml_path, encoding="utf-8").read()
    m = re.search(r"<body[^>]*>(.*)</body>", data, re.S | re.I)
    return m.group(1) if m else ""


def extract_chapter_title(xhtml_path: str) -> str:
    """Best-effort chapter title for the in-reader chapter list.

    Tries semantic headings first. Deliberately does NOT fall back to
    <title> -- many Kindle/KFX-converted EPUBs (no real <hN> tags, headings
    styled via generic CSS classes instead) leave <title> as an internal
    filename slug (e.g. "part0006"), which is useless as a chapter label.
    Instead, falls back to the first short line of body text (typical
    heading position for such books).
    """
    try:
        data = open(xhtml_path, encoding="utf-8").read()
    except OSError:
        return ""
    soup = BeautifulSoup(data, "html.parser")
    for tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
        el = soup.find(tag)
        if el:
            text = el.get_text(" ", strip=True)
            if text:
                return text

    body = soup.find("body")
    if body:
        for child in body.find_all(["div", "p"], recursive=True):
            text = child.get_text(" ", strip=True)
            if not text:
                continue
            if len(text) <= 60 and "\n" not in text:
                return text
            break  # first non-empty block is a real paragraph, not a heading
    return ""


def find_cover_image_path(epub_dir: str, opf_path: str) -> Optional[str]:
    """Locate the EPUB's designated cover image file, if any.

    Tries, in order:
      1. EPUB2-style: <meta name="cover" content="ID"/> + manifest item#ID
      2. EPUB3-style: manifest item with properties="cover-image"
      3. Fallback: any manifest image item whose id/href contains "cover"
    """
    data = open(opf_path, encoding="utf-8").read()
    manifest_items = re.findall(r"<item\b([^>]*)/?>", data)

    def parse_attrs(tag):
        return dict(re.findall(r'(\w[\w:-]*)="([^"]*)"', tag))

    items = [parse_attrs(t) for t in manifest_items]
    by_id = {it.get("id"): it for it in items if it.get("id")}

    cover_id = None
    m = re.search(r'<meta\s+name="cover"\s+content="([^"]+)"', data, re.I)
    if m:
        cover_id = m.group(1)

    href = None
    if cover_id and cover_id in by_id:
        href = by_id[cover_id].get("href")
    if not href:
        for it in items:
            if "cover-image" in it.get("properties", ""):
                href = it.get("href")
                break
    if not href:
        for it in items:
            media = it.get("media-type", "")
            ident = (it.get("id", "") + it.get("href", "")).lower()
            if media.startswith("image/") and "cover" in ident:
                href = it.get("href")
                break

    if not href:
        return None
    path = os.path.join(epub_dir, href)
    return path if os.path.exists(path) else None


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def render_cover_page(cfg: LayoutConfig, image_path: str) -> Image.Image:
    """Render a cover image as one full-bleed 1-bit device page."""
    img = Image.open(image_path).convert("L")
    scale = min(cfg.width / img.width, cfg.height / img.height)
    new_w, new_h = max(1, round(img.width * scale)), max(1, round(img.height * scale))
    resized = img.resize((new_w, new_h), Image.LANCZOS)
    canvas = Image.new("L", (cfg.width, cfg.height), 255)
    canvas.paste(resized, ((cfg.width - new_w) // 2, (cfg.height - new_h) // 2))
    return canvas.convert("1")  # default Floyd-Steinberg dithering


def split_top_level_blocks(body_html: str) -> List[str]:
    soup = BeautifulSoup(body_html, "html.parser")
    blocks = []
    for child in soup.contents:
        s = str(child)
        if not s.strip():
            continue
        blocks.append(s)
    return blocks




def build_chapter_html(cfg: LayoutConfig, font_path: str, body_html: str, width_px: int) -> str:
    font_uri = "file://" + os.path.abspath(font_path)
    hyphens_css = "hyphens: auto; -webkit-hyphens: auto;" if cfg.hyphenation else ""
    return f"""<!DOCTYPE html>
<html lang="und"><head><meta charset="utf-8"/><style>
@font-face {{
  font-family: 'BookFont';
  src: url('{font_uri}');
}}
html, body {{ margin: 0; padding: 0; }}
.book {{
  font-family: 'BookFont', sans-serif;
  font-size: {cfg.font_size}px;
  font-weight: {cfg.font_weight};
  line-height: {cfg.line_height};
  columns: {cfg.content_w}px;
  column-gap: {cfg.gap}px;
  column-fill: auto;
  height: {cfg.content_h}px;
  width: {width_px}px;
  text-align: {cfg.text_align};
  {hyphens_css}
}}
.book img {{ display: none; }}
.book div, .book p {{ margin: 0 0 {cfg.para_margin_em}em 0; }}
</style></head>
<body><div class="book" id="book">
{body_html}
</div></body></html>"""


def _is_blank(im: Image.Image) -> bool:
    lo, _hi = im.getextrema()
    return lo >= 250


def _container_width_px(cfg: LayoutConfig, n_cols: int) -> int:
    # Exactly n_cols * content_w + (n_cols - 1) * gap -- no trailing gap after
    # the last column, otherwise Chromium's `columns:` layout redistributes a
    # remainder across every column, drifting fixed-offset crops out of
    # alignment as more columns are rendered (confirmed empirically).
    return n_cols * cfg.content_w + (n_cols - 1) * cfg.gap


def _render_and_slice(cfg: LayoutConfig, page, font_path, body_html, tmp_html_path, n_cols, debug_png=None):
    width_px = _container_width_px(cfg, n_cols)
    html = build_chapter_html(cfg, font_path, body_html, width_px)
    with open(tmp_html_path, "w", encoding="utf-8") as f:
        f.write(html)
    page.goto("file://" + os.path.abspath(tmp_html_path))
    el = page.query_selector("#book")
    if el is None:
        return []
    png_bytes = el.screenshot()
    if debug_png:
        with open(debug_png, "wb") as f:
            f.write(png_bytes)
    strip = Image.open(io.BytesIO(png_bytes)).convert("L")
    strip_w, strip_h = strip.size

    crops = []
    for i in range(n_cols):
        x0 = i * cfg.slot_w
        x1 = min(x0 + cfg.content_w, strip_w)
        if x1 <= x0:
            break
        crop = strip.crop((x0, 0, x1, min(cfg.content_h, strip_h)))
        crops.append(crop)
    return crops


def render_chapter_to_pages(cfg: LayoutConfig, page, font_path, body_html, tmp_html_path,
                            debug_png=None, max_pages: Optional[int] = None,
                            ) -> Tuple[List[Image.Image], bool]:
    """Render one HTML fragment as a single continuous CSS multi-column flow,
    slice into a list of device-resolution '1'-mode images.

    Grows the render width column-by-column-doubling until the last column
    comes back blank (proving the true end of content was captured, since a
    too-narrow fixed width silently clips instead of erroring). If
    `max_pages` is set (preview mode), stops as soon as enough columns are
    available -- callers just want a quick look, not the full chapter.

    Returns `(pages, overflowed)`. `overflowed` is True when the content did
    not fit even at `cfg.safe_max_cols` columns (the Chromium screenshot
    width ceiling) -- the caller should split the input in two and render
    each half separately in that case, since this function silently clips
    rather than erroring on a too-narrow fixed width.
    """
    n_cols_guess = 4
    crops: List[Image.Image] = []
    overflowed = False
    while True:
        crops = _render_and_slice(cfg, page, font_path, body_html, tmp_html_path, n_cols_guess, debug_png)
        if not crops or _is_blank(crops[-1]):
            break
        if max_pages is not None and len(crops) >= max_pages:
            break
        if n_cols_guess >= cfg.safe_max_cols:
            overflowed = True
            break
        n_cols_guess = min(n_cols_guess * 2, cfg.safe_max_cols)

    while crops and _is_blank(crops[-1]):
        crops.pop()

    if max_pages is not None:
        crops = crops[:max_pages]

    pages = []
    for crop in crops:
        canvas = Image.new("L", (cfg.width, cfg.height), 255)
        canvas.paste(crop, (cfg.left_margin, cfg.top_margin))
        bw = canvas.convert("1", dither=Image.NONE)
        pages.append(bw)
    return pages, overflowed


def render_blocks_to_pages(cfg: LayoutConfig, page, font_path, blocks: List[str],
                           tmp_html_path: str) -> List[Image.Image]:
    """Render a chapter's top-level HTML blocks into device pages.

    Tries to render the *entire* chapter as one continuous multi-column
    flow (so page breaks only ever land where the text actually runs out of
    room on a page -- never at an arbitrary cut point). The only reason to
    ever split a chapter into multiple independent render passes is
    Chromium's screenshot width ceiling (`cfg.safe_max_cols` columns per
    pass, ~24 pages for typical layouts) -- so we only split when a pass
    actually overflows that ceiling, and even then we split on a block
    boundary and recurse, halving each time, so the number of "forced"
    hard page breaks is minimal (roughly one per `safe_max_cols` pages of
    content, not one every batch).
    """
    if not blocks:
        return []
    if len(blocks) == 1:
        pages, _overflowed = render_chapter_to_pages(cfg, page, font_path, blocks[0], tmp_html_path)
        return pages

    body_html = "\n".join(blocks)
    pages, overflowed = render_chapter_to_pages(cfg, page, font_path, body_html, tmp_html_path)
    if not overflowed:
        return pages

    mid = len(blocks) // 2
    return (
        render_blocks_to_pages(cfg, page, font_path, blocks[:mid], tmp_html_path)
        + render_blocks_to_pages(cfg, page, font_path, blocks[mid:], tmp_html_path)
    )


# --------------------------------------------------------------------------
# XTC packing
# --------------------------------------------------------------------------

def pack_chapter_record(name: str, start_idx: int, end_idx: int) -> bytes:
    """Pack one chapter entry (matches XtcParser::readChapters in the
    CrossPoint firmware). Page numbers are stored 1-based (firmware
    subtracts 1 on read)."""
    name_bytes = name.encode("utf-8")[:79]
    name_field = name_bytes + b"\x00" * (80 - len(name_bytes))
    record = name_field + struct.pack("<HH", start_idx + 1, end_idx + 1)
    record += b"\x00" * (CHAPTER_RECORD_SIZE - len(record))
    return record


def _pack_fixed_string(s: Optional[str], size: int) -> bytes:
    """Null-terminated UTF-8 string in a fixed-size buffer (matches the
    firmware's fixed char[] buffers for title/author). Truncates on a UTF-8
    character boundary rather than mid-byte-sequence."""
    b = (s or "").encode("utf-8")
    limit = size - 1  # always leave room for the trailing NUL
    if len(b) > limit:
        b = b[:limit]
        while b and (b[-1] & 0xC0) == 0x80:  # mid-multibyte-sequence continuation byte
            b = b[:-1]
    return b + b"\x00" * (size - len(b))


def pack_xtc(cfg: LayoutConfig, pages: List[Image.Image], out_path: str,
            chapters: Optional[List[Tuple[str, int, int]]] = None,
            title: Optional[str] = None, author: Optional[str] = None) -> int:
    """Pack rendered pages (+ optional chapter table, + optional title/author
    metadata) into a .xtc file. Returns the file size in bytes."""
    n = len(pages)
    has_metadata = bool((title or "").strip() or (author or "").strip())
    page_table_offset = HEADER_SIZE + (METADATA_BLOCK_SIZE if has_metadata else 0)
    data_offset = page_table_offset + n * PAGE_TABLE_ENTRY_SIZE

    blobs = []
    offset = data_offset
    entries = []
    for img in pages:
        assert img.size == (cfg.width, cfg.height)
        bitmap = img.tobytes()
        expected_size = ((cfg.width + 7) // 8) * cfg.height
        assert len(bitmap) == expected_size, f"bitmap size {len(bitmap)} != {expected_size}"
        page_header = struct.pack(
            "<IHHBBIQ", XTG_MAGIC, cfg.width, cfg.height, 0, 0, len(bitmap), 0,
        )
        blob = page_header + bitmap
        entries.append((offset, len(blob), cfg.width, cfg.height))
        blobs.append(blob)
        offset += len(blob)

    chapter_offset = 0
    chapter_records = b""
    if chapters:
        chapter_offset = offset
        chapter_records = b"".join(pack_chapter_record(name, s, e) for (name, s, e) in chapters)

    header = struct.pack(
        "<IBBHBBBBIQQQQII",
        XTC_MAGIC,
        1, 0,
        n,
        0,
        1 if has_metadata else 0, 0, 1 if chapters else 0,
        1,
        TITLE_OFFSET if has_metadata else 0,
        page_table_offset,
        data_offset,
        0,
        chapter_offset,
        0,
    )
    assert len(header) == HEADER_SIZE, len(header)

    metadata_block = b""
    if has_metadata:
        metadata_block = _pack_fixed_string(title, TITLE_SIZE) + _pack_fixed_string(author, AUTHOR_SIZE)
        assert len(metadata_block) == METADATA_BLOCK_SIZE, len(metadata_block)

    page_table = b"".join(struct.pack("<QIHH", off, size, w, h) for (off, size, w, h) in entries)

    with open(out_path, "wb") as f:
        f.write(header)
        if metadata_block:
            f.write(metadata_block)
        f.write(page_table)
        for blob in blobs:
            f.write(blob)
        if chapter_records:
            f.write(chapter_records)

    return os.path.getsize(out_path)


# --------------------------------------------------------------------------
# High-level conversion / preview
# --------------------------------------------------------------------------

ProgressCallback = Callable[[int, int, str], None]


def convert(epub_content_dir: str, out_path: str, cfg: LayoutConfig, font_path: str,
           progress_cb: Optional[ProgressCallback] = None) -> dict:
    """Run the full conversion. Returns a summary dict."""
    from playwright.sync_api import sync_playwright

    opf_candidates = [f for f in os.listdir(epub_content_dir) if f.lower().endswith(".opf")]
    if not opf_candidates:
        raise ValueError("No .opf found")
    opf_path = os.path.join(epub_content_dir, opf_candidates[0])
    book_meta = parse_metadata(opf_path)

    chapters = parse_opf(opf_path)
    if cfg.limit_chapters:
        chapters = chapters[: cfg.limit_chapters]

    all_pages: List[Image.Image] = []
    chapter_ranges: List[Tuple[str, int, int]] = []
    tmp_dir = tempfile.mkdtemp(prefix="epub2xtc_")
    tmp_html = os.path.join(tmp_dir, "_chapter_render.html")

    total = len(chapters) + 1
    step = 0

    def report(msg):
        if progress_cb:
            progress_cb(step, total, msg)

    try:
        if cfg.include_cover:
            cover_path = find_cover_image_path(epub_content_dir, opf_path)
            if cover_path:
                all_pages.append(render_cover_page(cfg, cover_path))
        step += 1
        report("Cover rendered" if cfg.include_cover else "Skipping cover")

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            try:
                for idx, chap_href in enumerate(chapters):
                    chap_path = os.path.join(epub_content_dir, chap_href)
                    step += 1
                    if not os.path.exists(chap_path):
                        report(f"[{idx + 1}/{len(chapters)}] missing, skipped")
                        continue
                    body_html = extract_body(chap_path)
                    if not body_html.strip():
                        report(f"[{idx + 1}/{len(chapters)}] empty, skipped")
                        continue
                    blocks = split_top_level_blocks(body_html)
                    chapter_pages = render_blocks_to_pages(cfg, page, font_path, blocks, tmp_html)
                    if chapter_pages:
                        start_idx = len(all_pages)
                        all_pages.extend(chapter_pages)
                        chapter_title = extract_chapter_title(chap_path) or f"Chapter {idx + 1}"
                        chapter_ranges.append((chapter_title, start_idx, len(all_pages) - 1))
                    report(f"[{idx + 1}/{len(chapters)}] {chap_href}: {len(chapter_pages)} pages")
            finally:
                browser.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not all_pages:
        raise ValueError("No pages rendered")

    size_bytes = pack_xtc(
        cfg, all_pages, out_path, chapters=chapter_ranges,
        title=book_meta.get("title"), author=book_meta.get("author"),
    )
    return {
        "pages": len(all_pages),
        "chapters": len(chapter_ranges),
        "size_bytes": size_bytes,
        "out_path": out_path,
    }


def preview(epub_content_dir: str, cfg: LayoutConfig, font_path: str,
           max_pages: int = 3) -> List[bytes]:
    """Render up to `max_pages` PNGs (cover + first chapter's opening pages)
    for a fast in-browser preview -- does not pack an .xtc file."""
    from playwright.sync_api import sync_playwright

    opf_candidates = [f for f in os.listdir(epub_content_dir) if f.lower().endswith(".opf")]
    if not opf_candidates:
        raise ValueError("No .opf found")
    opf_path = os.path.join(epub_content_dir, opf_candidates[0])
    chapters = parse_opf(opf_path)

    pages: List[Image.Image] = []
    if cfg.include_cover:
        cover_path = find_cover_image_path(epub_content_dir, opf_path)
        if cover_path:
            pages.append(render_cover_page(cfg, cover_path))

    tmp_dir = tempfile.mkdtemp(prefix="epub2xtc_preview_")
    tmp_html = os.path.join(tmp_dir, "_preview.html")
    try:
        if len(pages) < max_pages:
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="chrome", headless=True)
                page = browser.new_page()
                try:
                    for chap_href in chapters:
                        if len(pages) >= max_pages:
                            break
                        chap_path = os.path.join(epub_content_dir, chap_href)
                        if not os.path.exists(chap_path):
                            continue
                        body_html = extract_body(chap_path)
                        if not body_html.strip():
                            continue
                        blocks = split_top_level_blocks(body_html)
                        body_batch = "\n".join(blocks)
                        needed = max_pages - len(pages)
                        rendered, _overflowed = render_chapter_to_pages(
                            cfg, page, font_path, body_batch, tmp_html, max_pages=needed
                        )
                        pages.extend(rendered)
                finally:
                    browser.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    png_bytes_list = []
    for img in pages[:max_pages]:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes_list.append(buf.getvalue())
    return png_bytes_list
