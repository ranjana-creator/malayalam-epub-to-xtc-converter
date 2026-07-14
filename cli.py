#!/usr/bin/env python3
"""
Command-line front-end for converter.py (kept for scripting/automation --
the Studio web UI in app.py is the interactive front-end for everyday use).

Usage:
    python3 cli.py book.epub out.xtc --device x3 --font-size 24 --line-height 1.25
"""
import argparse
import os
import shutil
import sys
import tempfile

from converter import (
    LayoutConfig,
    DEVICE_PRESETS,
    convert,
    extract_epub,
    find_fallback_font,
    find_font,
    parse_metadata,
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("epub", help="Path to a .epub file (or an already-extracted directory containing a .opf)")
    ap.add_argument("out_xtc", help="Output .xtc path")
    ap.add_argument("--font", help="Path to a font file (default: auto-detect .ttf/.otf inside the EPUB)")
    ap.add_argument("--device", choices=list(DEVICE_PRESETS), default="x4",
                     help="Target device preset: x4=480x800 (default), x3=528x792")
    ap.add_argument("--width", type=int, help="Override display width (px); overrides --device")
    ap.add_argument("--height", type=int, help="Override display height (px); overrides --device")
    ap.add_argument("--font-size", type=int, default=22, help="Font size in px (default 22)")
    ap.add_argument("--font-weight", choices=["normal", "bold"], default="normal")
    ap.add_argument("--line-height", type=float, default=1.3, help="CSS line-height multiplier (default 1.3)")
    ap.add_argument("--para-spacing", type=float, default=0.5, help="Paragraph bottom margin in em (default 0.5)")
    ap.add_argument("--text-align", choices=["left", "justify"], default="left")
    ap.add_argument("--hyphenation", action="store_true", help="Enable CSS hyphenation (best-effort)")
    ap.add_argument("--margin-pct", type=float, default=5, help="Margin as %% of width/height (default 5)")
    ap.add_argument("--margin", type=int, default=None, help="Fixed pixel margin, overrides --margin-pct")
    ap.add_argument("--no-cover", action="store_true", help="Skip rendering the EPUB's cover image as page 1")
    ap.add_argument("--limit-chapters", type=int, default=None, help="Only process first N chapters (debug)")
    args = ap.parse_args()

    width, height = DEVICE_PRESETS[args.device]
    cfg = LayoutConfig(
        width=args.width or width,
        height=args.height or height,
        font_size=args.font_size,
        font_weight=args.font_weight,
        line_height=args.line_height,
        para_margin_em=args.para_spacing,
        text_align=args.text_align,
        hyphenation=args.hyphenation,
        margin_pct=args.margin_pct,
        margin_px=args.margin,
        include_cover=not args.no_cover,
        limit_chapters=args.limit_chapters,
    )

    cleanup_dir = None
    if os.path.isdir(args.epub):
        content_dir = args.epub
    else:
        cleanup_dir = tempfile.mkdtemp(prefix="epub2xtc_cli_")
        content_dir = extract_epub(args.epub, cleanup_dir)

    try:
        font_path = args.font or find_font(content_dir)
        if not font_path:
            opf_candidates = [f for f in os.listdir(content_dir) if f.lower().endswith(".opf")]
            language = None
            if opf_candidates:
                language = parse_metadata(os.path.join(content_dir, opf_candidates[0])).get("language")
            font_path = find_fallback_font(language)
        if not font_path:
            sys.exit("No font found (EPUB has none embedded, and no built-in fallback for its language); pass --font explicitly")
        print(f"Using font: {font_path}")
        print(f"Layout: {cfg.width}x{cfg.height}, content {cfg.content_w}x{cfg.content_h}, "
              f"font {cfg.font_size}px, line-height {cfg.line_height}, para-spacing {cfg.para_margin_em}em")

        def progress(step, total, msg):
            print(f"  ({step}/{total}) {msg}")

        result = convert(content_dir, args.out_xtc, cfg, font_path, progress_cb=progress)
        print(f"Wrote {result['out_path']}: {result['pages']} pages, "
              f"{result['chapters']} chapters, {result['size_bytes']} bytes")
    finally:
        if cleanup_dir:
            shutil.rmtree(cleanup_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
