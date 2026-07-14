#!/usr/bin/env python3
"""
EPUB2XTC Studio -- a tiny local web UI around converter.py.

Lets you drop in an EPUB, tweak the same kind of options XTeink's own
converter apps expose (font, font size/weight, line height, paragraph
spacing, margins, text align, hyphenation, device preset, cover), preview
the first few rendered pages before committing to a full conversion, then
convert and download the resulting .xtc.

Run: python3 app.py   (then open http://127.0.0.1:5001)

This is a single-user local tool (not hardened for multi-user/public
deployment) -- sessions and jobs live in in-memory dicts, uploads/output
live under uploads/ and output/ next to this file.
"""
import base64
import os
import shutil
import threading
import time
import uuid

from flask import Flask, jsonify, render_template, request, send_file

from converter import (
    DEVICE_PRESETS,
    LayoutConfig,
    convert,
    extract_epub,
    find_fallback_font,
    find_font,
    parse_metadata,
    preview,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024  # 200MB, plenty for an epub + font

# session_id -> {content_dir, font_path, fonts: [paths], title, author, language, upload_dir}
SESSIONS = {}
# job_id -> {status: pending|running|done|error, step, total, message, out_path, error}
JOBS = {}


def _cfg_from_form(form: dict) -> LayoutConfig:
    return LayoutConfig.from_dict(form)


@app.route("/")
def index():
    return render_template("index.html", devices=DEVICE_PRESETS)


@app.route("/api/upload", methods=["POST"])
def api_upload():
    epub_file = request.files.get("epub")
    if not epub_file or not epub_file.filename:
        return jsonify(error="No EPUB file provided"), 400

    session_id = uuid.uuid4().hex
    session_dir = os.path.join(UPLOAD_DIR, session_id)
    os.makedirs(session_dir, exist_ok=True)

    epub_path = os.path.join(session_dir, "book.epub")
    epub_file.save(epub_path)

    try:
        content_dir = extract_epub(epub_path, os.path.join(session_dir, "extracted"))
    except Exception as e:
        shutil.rmtree(session_dir, ignore_errors=True)
        return jsonify(error=f"Failed to read EPUB: {e}"), 400

    opf_candidates = [f for f in os.listdir(content_dir) if f.lower().endswith(".opf")]
    meta = {"title": os.path.splitext(epub_file.filename)[0], "author": "", "language": ""}
    if opf_candidates:
        meta = parse_metadata(os.path.join(content_dir, opf_candidates[0]))

    # Fonts embedded in the EPUB, offered as auto-detected choices
    embedded_fonts = []
    for root, _dirs, files in os.walk(content_dir):
        for f in files:
            if f.lower().endswith((".ttf", ".otf")):
                embedded_fonts.append(os.path.relpath(os.path.join(root, f), content_dir))

    custom_font_file = request.files.get("font")
    custom_font_path = None
    if custom_font_file and custom_font_file.filename:
        custom_font_path = os.path.join(session_dir, "custom_font" + os.path.splitext(custom_font_file.filename)[1])
        custom_font_file.save(custom_font_path)

    default_font = custom_font_path or (
        os.path.join(content_dir, embedded_fonts[0]) if embedded_fonts else None
    )

    # No embedded font and no upload -- offer a built-in fallback keyed off
    # the EPUB's declared language (e.g. Noto Sans Malayalam for ml/ml-IN),
    # so the user isn't forced to hunt down/upload a font themselves.
    fallback_font_path = None
    fallback_font_label = None
    if not embedded_fonts and not custom_font_path:
        fallback_font_path = find_fallback_font(meta["language"])
        if fallback_font_path:
            fallback_font_label = os.path.splitext(os.path.basename(fallback_font_path))[0]
            default_font = default_font or fallback_font_path

    SESSIONS[session_id] = {
        "session_dir": session_dir,
        "content_dir": content_dir,
        "embedded_fonts": embedded_fonts,
        "custom_font_path": custom_font_path,
        "fallback_font_path": fallback_font_path,
        "title": meta["title"],
        "author": meta["author"],
        "language": meta["language"],
    }

    return jsonify(
        session_id=session_id,
        title=meta["title"],
        author=meta["author"],
        language=meta["language"],
        fonts=embedded_fonts,
        has_custom_font=custom_font_path is not None,
        has_fallback_font=fallback_font_path is not None,
        fallback_font_label=fallback_font_label,
        default_font=os.path.basename(default_font) if default_font else None,
    )


def _resolve_font(session, form):
    chosen = form.get("font")
    if chosen == "__custom__" and session["custom_font_path"]:
        return session["custom_font_path"]
    if chosen == "__fallback__" and session.get("fallback_font_path"):
        return session["fallback_font_path"]
    if chosen and chosen in session["embedded_fonts"]:
        return os.path.join(session["content_dir"], chosen)
    if session["custom_font_path"]:
        return session["custom_font_path"]
    if session.get("fallback_font_path"):
        return session["fallback_font_path"]
    return find_font(session["content_dir"])


@app.route("/api/preview", methods=["POST"])
def api_preview():
    data = request.get_json(force=True)
    session_id = data.get("session_id")
    session = SESSIONS.get(session_id)
    if not session:
        return jsonify(error="Unknown session; upload the EPUB again"), 400

    font_path = _resolve_font(session, data)
    if not font_path:
        return jsonify(error="No font available (EPUB has none embedded; upload one)"), 400

    cfg = _cfg_from_form(data)
    try:
        png_list = preview(session["content_dir"], cfg, font_path, max_pages=10)
    except Exception as e:
        return jsonify(error=f"Preview failed: {e}"), 500

    images_b64 = [base64.b64encode(p).decode("ascii") for p in png_list]
    return jsonify(images=images_b64, width=cfg.width, height=cfg.height)


def _run_conversion_job(job_id, content_dir, out_path, cfg, font_path):
    def progress(step, total, message):
        JOBS[job_id].update(status="running", step=step, total=total, message=message)

    try:
        JOBS[job_id].update(status="running", step=0, total=1, message="Starting...")
        result = convert(content_dir, out_path, cfg, font_path, progress_cb=progress)
        JOBS[job_id].update(status="done", result=result, message="Done")
    except Exception as e:
        JOBS[job_id].update(status="error", error=str(e))


@app.route("/api/convert", methods=["POST"])
def api_convert():
    data = request.get_json(force=True)
    session_id = data.get("session_id")
    session = SESSIONS.get(session_id)
    if not session:
        return jsonify(error="Unknown session; upload the EPUB again"), 400

    font_path = _resolve_font(session, data)
    if not font_path:
        return jsonify(error="No font available (EPUB has none embedded; upload one)"), 400

    cfg = _cfg_from_form(data)

    job_id = uuid.uuid4().hex
    safe_title = "".join(c for c in session["title"] if c.isalnum() or c in " _-").strip() or "book"
    out_path = os.path.join(OUTPUT_DIR, f"{safe_title}_{job_id[:8]}.xtc")

    JOBS[job_id] = {"status": "pending", "step": 0, "total": 1, "message": "Queued", "out_path": out_path}

    thread = threading.Thread(
        target=_run_conversion_job, args=(job_id, session["content_dir"], out_path, cfg, font_path), daemon=True
    )
    thread.start()

    return jsonify(job_id=job_id)


@app.route("/api/convert/<job_id>/status")
def api_convert_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="Unknown job"), 404
    resp = {k: v for k, v in job.items() if k != "out_path"}
    if job["status"] == "done":
        resp["download_url"] = f"/api/download/{job_id}"
    return jsonify(resp)


@app.route("/api/download/<job_id>")
def api_download(job_id):
    job = JOBS.get(job_id)
    if not job or job.get("status") != "done":
        return jsonify(error="Job not ready"), 400
    return send_file(job["out_path"], as_attachment=True, download_name=os.path.basename(job["out_path"]))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=False, threaded=True)
