#!/usr/bin/env python3
"""
Web dashboard for the slideshow batch renderer.

A thin Flask layer over render.py: it reuses the same Config / discovery /
validation / render functions, so the UI and the CLI stay in lock-step.

    python3 server.py            # http://127.0.0.1:5000
    python3 server.py --port 8080 --input-dir projects --output-dir output

Endpoints
    GET  /                       single-page dashboard
    GET  /api/projects           project list w/ validation + output status
    GET  /api/thumb/<project>    first-image thumbnail (jpeg)
    POST /api/render             start a render job -> {job_id}
    GET  /api/render/<id>/events SSE stream of progress events
    GET  /api/output/<name>      serve a rendered MP4 (range-enabled)
"""
from __future__ import annotations

import argparse
import dataclasses
import io
import json
import os
import queue
import re
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from flask import (Flask, Response, abort, jsonify, request,
                   send_file, send_from_directory)
from werkzeug.utils import secure_filename
from PIL import Image

import render


def resource_path(rel: str) -> str:
    """Locate a bundled resource both when run from source and when frozen by
    PyInstaller (which unpacks data files under sys._MEIPASS)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


app = Flask(__name__, static_folder=resource_path("static"),
            static_url_path="/static")

# Defaults; overridden by CLI args in main().
DEFAULTS = render.Config()

# job_id -> {"queue": Queue, "thread": Thread}
JOBS: dict[str, dict] = {}
_thumb_cache: dict[tuple, bytes] = {}


# --------------------------------------------------------------------------- #
# project introspection
# --------------------------------------------------------------------------- #

IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
_dur_cache: dict[tuple, float] = {}


def _audio_path(project: Path) -> Path | None:
    return render.find_audio(project)


def _cached_duration(audio: Path) -> float | None:
    st = audio.stat()
    key = (str(audio), st.st_mtime, st.st_size)
    if key not in _dur_cache:
        try:
            _dur_cache[key] = render.probe_audio_duration(audio)
        except render.JobError:
            return None
    return _dur_cache[key]


def project_info(project: Path, out_dir: Path) -> dict:
    """Validate a project and summarize it for the UI. Never raises."""
    name = project.name
    out_path = out_dir / f"{name}.mp4"
    info: dict = {
        "name": name,
        "status": "ready",      # ready | invalid | rendered
        "error": None,
        "warnings": [],
        "num_images": 0,
        "num_segments": 0,
        "timeline_end": None,
        "audio_duration": None,
        "has_audio": False,
        "output_exists": out_path.exists(),
        "output_size": out_path.stat().st_size if out_path.exists() else None,
        "thumb": None,
    }

    img_dir = project / "images"
    if img_dir.is_dir():
        imgs = sorted(p.name for p in img_dir.iterdir()
                      if p.suffix.lower() in IMG_EXTS)
        info["num_images"] = len(imgs)
        if imgs:
            info["thumb"] = f"/api/thumb/{name}"

    audio = _audio_path(project)
    info["has_audio"] = audio is not None
    if audio is not None:
        info["audio_duration"] = _cached_duration(audio)

    try:
        segs = render.load_timeline(project)
        info["num_segments"] = len(segs)
        info["timeline_end"] = segs[-1].end
        info["warnings"] = render.validate_timeline(project, segs)
        if not info["has_audio"]:
            raise render.JobError("no audio file")
    except render.JobError as e:
        info["status"] = "invalid"
        info["error"] = str(e)
        return info

    if info["output_exists"]:
        info["status"] = "rendered"
    return info


def _first_image(project: Path) -> Path | None:
    img_dir = project / "images"
    if not img_dir.is_dir():
        return None
    # prefer the first image referenced by the timeline, else first on disk
    try:
        segs = render.load_timeline(project)
        cand = img_dir / segs[0].image
        if cand.exists():
            return cand
    except render.JobError:
        pass
    imgs = sorted(p for p in img_dir.iterdir()
                  if p.suffix.lower() in IMG_EXTS)
    return imgs[0] if imgs else None


# --------------------------------------------------------------------------- #
# render jobs (background thread + SSE)
# --------------------------------------------------------------------------- #

def _config_from_request(body: dict) -> render.Config:
    cfg = dataclasses.replace(DEFAULTS)
    for key in ("width", "height", "fps", "kb_upscale", "jobs", "crf"):
        if body.get(key) is not None:
            setattr(cfg, key, int(body[key]))
    if body.get("kb_zoom") is not None:
        cfg.kb_zoom = float(body["kb_zoom"])
    if body.get("preset"):
        cfg.preset = str(body["preset"])
    if body.get("ken_burns") is not None:
        cfg.ken_burns = bool(body["ken_burns"])
    if body.get("force") is not None:
        cfg.force = bool(body["force"])
    cfg.jobs = max(1, cfg.jobs)
    return cfg


def _run_job(job_id: str, names: list[str], cfg: render.Config) -> None:
    q = JOBS[job_id]["queue"]

    def emit(event: str, **data):
        q.put({"event": event, **data})

    total = len(names)
    emit("start", total=total, config={
        "resolution": cfg.resolution, "fps": cfg.fps,
        "ken_burns": cfg.ken_burns, "jobs": cfg.jobs,
        "force": cfg.force, "crf": cfg.crf, "preset": cfg.preset,
    })

    done = {"n": 0}
    lock = threading.Lock()
    tally = {"ok": 0, "skipped": 0, "failed": 0}

    def work(name: str) -> None:
        project = cfg.input_dir / name
        emit("project_start", name=name)
        try:
            res = render.render_project(project, cfg)
        except render.JobError as e:
            res = render.JobResult(name, "failed", str(e))
        except Exception as e:  # never kill the batch
            res = render.JobResult(name, "failed", f"unexpected: {e!r}")
        with lock:
            done["n"] += 1
            idx = done["n"]
            tally[res.status] = tally.get(res.status, 0) + 1
        emit("project_done", index=idx, total=total, name=name,
             status=res.status, detail=res.detail.splitlines()[0] if res.detail else "",
             warnings=res.warnings, seconds=round(res.seconds, 1),
             output=f"/api/output/{name}.mp4" if res.status in ("ok", "skipped") else None)

    try:
        with ThreadPoolExecutor(max_workers=cfg.jobs) as ex:
            futs = [ex.submit(work, n) for n in names]
            for _ in as_completed(futs):
                pass
        emit("summary", **tally)
    except Exception as e:
        emit("error", message=repr(e))
    finally:
        q.put(None)  # sentinel -> closes the SSE stream


@app.post("/api/render")
def start_render():
    body = request.get_json(force=True, silent=True) or {}
    cfg = _config_from_request(body)
    names = body.get("projects")
    if not names:
        names = [p.name for p in render.discover_projects(cfg, None)]
    if not names:
        return jsonify(error="no projects to render"), 400

    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"queue": queue.Queue()}
    t = threading.Thread(target=_run_job, args=(job_id, names, cfg), daemon=True)
    JOBS[job_id]["thread"] = t
    t.start()
    return jsonify(job_id=job_id, count=len(names))


@app.get("/api/render/<job_id>/events")
def render_events(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        abort(404)
    q = job["queue"]

    def stream():
        yield "retry: 2000\n\n"
        while True:
            item = q.get()
            if item is None:
                yield "event: end\ndata: {}\n\n"
                break
            yield f"data: {json.dumps(item)}\n\n"
        JOBS.pop(job_id, None)

    return Response(stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------- #
# static + asset routes
# --------------------------------------------------------------------------- #

@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/health")
def api_health():
    return jsonify(ok=True, ffmpeg=render.FFMPEG)


@app.post("/api/config")
def api_config():
    """Point the app at different input/output folders at runtime (used by the
    desktop native folder pickers)."""
    body = request.get_json(force=True, silent=True) or {}
    if body.get("input_dir"):
        DEFAULTS.input_dir = Path(body["input_dir"]).expanduser()
    if body.get("output_dir"):
        DEFAULTS.output_dir = Path(body["output_dir"]).expanduser()
        DEFAULTS.output_dir.mkdir(parents=True, exist_ok=True)
    _on_config_change(DEFAULTS)
    return jsonify(input_dir=str(DEFAULTS.input_dir),
                   output_dir=str(DEFAULTS.output_dir))


# Optional hook so a host (desktop shell) can persist folder changes.
def _on_config_change(cfg: render.Config) -> None:
    pass


@app.get("/api/projects")
def api_projects():
    root = DEFAULTS.input_dir
    if root.is_dir():
        projects = sorted(p for p in root.iterdir() if p.is_dir())
    else:
        projects = []
    out = [project_info(p, DEFAULTS.output_dir) for p in projects]
    return jsonify(
        projects=out,
        input_exists=root.is_dir(),
        defaults={
            "width": DEFAULTS.width, "height": DEFAULTS.height,
            "fps": DEFAULTS.fps, "ken_burns": DEFAULTS.ken_burns,
            "kb_zoom": DEFAULTS.kb_zoom, "kb_upscale": DEFAULTS.kb_upscale,
            "jobs": DEFAULTS.jobs, "crf": DEFAULTS.crf, "preset": DEFAULTS.preset,
            "input_dir": str(DEFAULTS.input_dir),
            "output_dir": str(DEFAULTS.output_dir),
        },
    )


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-_.")


def _even_or_fixed(images: list[str], duration: float | None,
                   per_image: float | None) -> list[dict]:
    """With `per_image` set, each image gets a fixed length; otherwise the audio
    is split evenly across the images."""
    n = len(images)
    if per_image and per_image > 0:
        rows, t = [], 0.0
        for img in images:
            rows.append({"image": img, "start": round(t, 3),
                         "end": round(t + per_image, 3)})
            t += per_image
        return rows
    dur = duration or float(n)
    rows = []
    for i, img in enumerate(images):
        start = round(i * dur / n, 3)
        end = round((i + 1) * dur / n, 3) if i < n - 1 else round(dur, 3)
        rows.append({"image": img, "start": start, "end": end})
    return rows


@app.post("/api/projects/create")
def api_create():
    """Create projects/<name>/ from an uploaded audio file + images and a
    timeline — auto-generated (even / fixed) or built from a pasted start-time
    list. The list is validated BEFORE anything is written to disk, so a bad
    format never leaves a half-made project behind."""
    name = _slug(request.form.get("name", ""))
    if not name:
        return jsonify(error="please enter a project name"), 400

    audio = request.files.get("audio")
    if not audio or not audio.filename:
        return jsonify(error="please choose an audio file"), 400
    audio_ext = os.path.splitext(audio.filename)[1].lower()
    if audio_ext not in render.AUDIO_EXTS:
        return jsonify(error=f"unsupported audio type '{audio_ext}'"), 400

    images = [f for f in request.files.getlist("images")
              if f.filename and os.path.splitext(f.filename)[1].lower() in IMG_EXTS]
    if not images:
        return jsonify(error="please choose at least one image"), 400

    proj = DEFAULTS.input_dir / name
    overwrite = request.form.get("overwrite") == "1"
    if proj.exists() and not overwrite:
        return jsonify(error=f"project '{name}' already exists", exists=True), 409

    # Decide the final saved image names up front (natural order), so we can
    # validate the timestamp list against them before touching the disk.
    images.sort(key=lambda f: render.natural_key(f.filename))
    targets: list[tuple] = []          # (file, saved_name)
    seen: set[str] = set()
    for idx, f in enumerate(images, 1):
        base = secure_filename(os.path.basename(f.filename)) or f"{idx:03d}.png"
        if base in seen:
            stem, ext = os.path.splitext(base)
            base = f"{stem}-{idx:03d}{ext}"
        seen.add(base)
        targets.append((f, base))
    names = [b for _, b in targets]

    timestamps = (request.form.get("timestamps") or "").strip()
    entries = None
    warnings: list[str] = []
    if timestamps:
        try:                            # validate the list FIRST
            entries, warnings = render.parse_timestamps(timestamps, names)
        except render.JobError as e:
            return jsonify(error=str(e)), 400

    # --- commit: write files, then the timeline ---
    img_dir = proj / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    for f, base in targets:
        f.save(img_dir / base)
    audio_path = proj / f"audio{audio_ext}"
    audio.save(audio_path)

    try:
        duration = render.probe_audio_duration(audio_path)
    except render.JobError:
        duration = None

    if entries is not None:
        rows = render.rows_from_starts(entries, duration)
    else:
        per_image = request.form.get("seconds_per_image")
        per_image = float(per_image) if per_image else None
        rows = _even_or_fixed(names, duration, per_image)
    (proj / "timeline.json").write_text(json.dumps(rows, indent=2))

    return jsonify(name=name, images=len(names), duration=duration,
                   timeline=rows, warnings=warnings)


def _project_or_404(name: str) -> Path:
    if "/" in name or ".." in name:
        abort(404)
    proj = DEFAULTS.input_dir / name
    if not proj.is_dir():
        abort(404)
    return proj


@app.get("/api/projects/<name>/timeline")
def api_get_timeline(name: str):
    """Current timeline + images for an existing project (used to pre-fill the
    timing editor)."""
    proj = _project_or_404(name)
    images = render._folder_images(proj)
    try:
        segs = render.load_timeline(proj)
        rows = [{"image": s.image, "start": s.start, "end": s.end} for s in segs]
    except render.JobError:
        rows = []
    audio = render.find_audio(proj)
    duration = _cached_duration(audio) if audio else None
    return jsonify(name=name, images=images, rows=rows, duration=duration)


@app.post("/api/projects/<name>/retime")
def api_retime(name: str):
    """Rewrite an existing project's timeline.json from a pasted start-time list
    (or even/fixed), without re-uploading any assets. Validated before writing."""
    proj = _project_or_404(name)
    images = render._folder_images(proj)
    if not images:
        return jsonify(error="this project has no images"), 400

    audio = render.find_audio(proj)
    duration = None
    if audio:
        try:
            duration = render.probe_audio_duration(audio)
        except render.JobError:
            duration = None

    timestamps = (request.form.get("timestamps") or "").strip()
    if timestamps:
        try:
            entries, warnings = render.parse_timestamps(timestamps, images)
        except render.JobError as e:
            return jsonify(error=str(e)), 400
        rows = render.rows_from_starts(entries, duration)
    else:
        per_image = request.form.get("seconds_per_image")
        per_image = float(per_image) if per_image else None
        rows = _even_or_fixed(images, duration, per_image)
        warnings = []

    (proj / "timeline.json").write_text(json.dumps(rows, indent=2))
    return jsonify(name=name, timeline=rows, duration=duration, warnings=warnings)


@app.get("/api/thumb/<project>")
def api_thumb(project: str):
    proj = DEFAULTS.input_dir / project
    if ".." in project or not proj.is_dir():
        abort(404)
    img = _first_image(proj)
    if not img:
        abort(404)
    st = img.stat()
    key = (str(img), st.st_mtime)
    if key not in _thumb_cache:
        im = Image.open(img).convert("RGB")
        im.thumbnail((480, 480))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82)
        _thumb_cache[key] = buf.getvalue()
    return Response(_thumb_cache[key], mimetype="image/jpeg",
                    headers={"Cache-Control": "no-cache"})


@app.get("/api/output/<name>")
def api_output(name: str):
    if ".." in name or "/" in name:
        abort(404)
    path = (DEFAULTS.output_dir / name).resolve()
    if not path.exists():
        abort(404)
    download = request.args.get("download") == "1"
    return send_file(path, mimetype="video/mp4", conditional=True,
                     as_attachment=download, download_name=name)


# --------------------------------------------------------------------------- #
# entrypoint
# --------------------------------------------------------------------------- #

def main() -> None:
    p = argparse.ArgumentParser(description="Slideshow renderer web dashboard")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=5000)
    p.add_argument("--input-dir", type=Path, default=DEFAULTS.input_dir)
    p.add_argument("--output-dir", type=Path, default=DEFAULTS.output_dir)
    p.add_argument("--debug", action="store_true")
    args = p.parse_args()

    DEFAULTS.input_dir = args.input_dir
    DEFAULTS.output_dir = args.output_dir
    DEFAULTS.output_dir.mkdir(parents=True, exist_ok=True)

    print(f"  slideshow dashboard -> http://{args.host}:{args.port}")
    print(f"  input:  {DEFAULTS.input_dir}")
    print(f"  output: {DEFAULTS.output_dir}")
    # threaded=True so SSE streams don't block other requests
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)


if __name__ == "__main__":
    main()
