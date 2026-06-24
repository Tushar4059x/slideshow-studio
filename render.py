#!/usr/bin/env python3
"""
slideshow batch renderer
=========================

Batch-assembles narrated slideshow videos from pre-generated assets.

Each video is one subfolder under projects/:

    projects/video-01/
        audio.mp3        voiceover (drives the final length)
        images/          png/jpg stills
        timeline.json    [{ "image": "01.png", "start": 0.0, "end": 5.2 }, ...]
                         (a CSV with image,start,end columns is also accepted)

For every project it renders an H.264/AAC MP4 into output/<project>.mp4:
  - each image normalized to the target size (letterboxed, never stretched/cropped)
  - shown from its start to its end, synced to the audio
  - total length locked to the audio duration (no drift)
  - a subtle Ken Burns zoom/pan per image (toggleable)

Assembly is done with FFmpeg directly (one process per video) for batch speed.
Pillow is used for cheap image probing/validation; numpy/Pillow are not on the
render hot path. MoviePy is intentionally not used: a single FFmpeg filter graph
does letterbox + zoompan + concat + mux in one pass, so MoviePy wouldn't make any
step cleaner here.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

try:
    import tomllib  # py3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None


# --------------------------------------------------------------------------- #
# external tools (resolved to absolute paths)
# --------------------------------------------------------------------------- #

# Common spots GUI-launched apps miss (Finder gives a minimal PATH; Windows
# users may not have ffmpeg on PATH at all). Harmless entries are simply skipped.
_TOOL_DIRS = [
    str(Path.home() / ".local/bin"),
    "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin",
    "/opt/local/bin", "/snap/bin",
    r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin",
]


def _bundled_dirs() -> list[Path]:
    """Where a PyInstaller build keeps a bundled ffmpeg: onefile unpacks to
    sys._MEIPASS; onedir/.app sits next to the executable."""
    dirs = []
    base = getattr(sys, "_MEIPASS", None)
    if base:
        dirs.append(Path(base))
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).parent)
    return dirs


def resolve_tool(name: str) -> Optional[str]:
    """Absolute path to ffmpeg/ffprobe, preferring a copy bundled with the app
    so a shared build needs nothing installed. Works on macOS and Windows."""
    exe = name + (".exe" if os.name == "nt" else "")
    for d in _bundled_dirs():                 # 1) shipped inside the app
        cand = d / exe
        if cand.exists():
            return str(cand)
    found = shutil.which(name) or shutil.which(exe)   # 2) on PATH
    if found:
        return found
    for d in _TOOL_DIRS:                       # 3) common install locations
        cand = Path(d) / exe
        if cand.exists():
            return str(cand)
    return None


FFMPEG = resolve_tool("ffmpeg") or "ffmpeg"


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

@dataclasses.dataclass
class Config:
    input_dir: Path = Path("projects")
    output_dir: Path = Path("output")
    width: int = 1920
    height: int = 1080
    fps: int = 30
    ken_burns: bool = True
    kb_zoom: float = 0.12          # max extra zoom (0.12 = up to 112%)
    kb_upscale: int = 3            # source upscale factor -> smoother pan/zoom
    jobs: int = 1                  # parallel renders
    crf: int = 20                  # x264 quality (lower = better/larger)
    preset: str = "medium"         # x264 speed/quality preset
    force: bool = False            # re-render even if output exists
    pad_color: str = "black"

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}"


# --------------------------------------------------------------------------- #
# small utilities
# --------------------------------------------------------------------------- #

class JobError(Exception):
    """Raised for a recoverable, per-job failure (logged; batch continues)."""


_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def child_env() -> dict:
    """Environment for spawning the system ffmpeg.

    A PyInstaller-frozen app injects its own bundle into DYLD_LIBRARY_PATH /
    LD_LIBRARY_PATH; if that leaks into ffmpeg it loads the bundle's libz/
    libssl/… instead of its own and hangs or crashes. PyInstaller stashes the
    pre-launch value in <VAR>_ORIG — restore it (or drop the var) so the child
    sees a clean environment. A no-op when not frozen.
    """
    env = dict(os.environ)
    for var in ("DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH",
                "DYLD_INSERT_LIBRARIES", "LD_LIBRARY_PATH"):
        orig = env.pop(var + "_ORIG", None)
        if orig:
            env[var] = orig
        elif getattr(sys, "frozen", False):
            env.pop(var, None)
    return env


def run_tool(cmd: list[str], timeout: Optional[float] = None
             ) -> subprocess.CompletedProcess:
    """Run ffmpeg/ffprobe, capturing output via temp files instead of PIPEs.

    Why not capture_output=True? PIPEs force CPython down the fork()+exec path,
    and fork() from a worker thread inside a Cocoa/WKWebView app (the packaged
    desktop build) deadlocks before exec — ffmpeg never even starts. Redirecting
    to real file descriptors lets subprocess use posix_spawn, which is fork-safe.
    stdin=DEVNULL keeps ffmpeg non-interactive in a no-console app.
    """
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        cp = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=out,
                            stderr=err, timeout=timeout, env=child_env())
        out.seek(0)
        err.seek(0)
        cp.stdout = out.read().decode("utf-8", "replace")
        cp.stderr = err.read().decode("utf-8", "replace")
    return cp


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    return run_tool(cmd, timeout)


def probe_audio_duration(path: Path) -> float:
    """Return audio duration in seconds.

    Reads the container header (instant — no full decode, so it can't stall on
    long files); falls back to ffprobe or a decode only if the header lacks a
    duration. Accurate to ~0.01s, which is well within one video frame.
    """
    ffprobe = resolve_tool("ffprobe")
    if ffprobe:
        try:
            out = _run([ffprobe, "-v", "error", "-show_entries",
                        "format=duration", "-of",
                        "default=noprint_wrappers=1:nokey=1", str(path)], 20)
            val = out.stdout.strip()
            if out.returncode == 0 and val:
                return float(val)
        except (ValueError, subprocess.TimeoutExpired):
            pass

    # Header read: `ffmpeg -i FILE` prints "Duration:" then exits — no decode.
    try:
        out = _run([FFMPEG, "-hide_banner", "-i", str(path)], 20)
    except subprocess.TimeoutExpired:
        raise JobError(f"timed out reading audio duration for {path}")
    m = _DUR_RE.search(out.stderr)
    if m:
        h, mnt, sec = m.groups()
        return int(h) * 3600 + int(mnt) * 60 + float(sec)

    # Last resort: decode to null and read the final timestamp.
    try:
        out = _run([FFMPEG, "-hide_banner", "-i", str(path), "-f", "null", "-"],
                   120)
    except subprocess.TimeoutExpired:
        raise JobError(f"timed out measuring audio duration for {path}")
    last = None
    for m in _TIME_RE.finditer(out.stderr):
        last = m
    if not last:
        raise JobError(f"could not determine audio duration for {path}")
    h, mnt, sec = last.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(sec)


def fmt_secs(s: float) -> str:
    return f"{s:.2f}s"


AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus", ".wma")
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


def natural_key(s: str):
    """Sort key so 1,2,10 order naturally instead of 1,10,2."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


# --------------------------------------------------------------------------- #
# timestamp-list format
# --------------------------------------------------------------------------- #
#
# A forgiving plain-text way to say WHEN each photo starts. You only give start
# times; each photo runs until the next one starts, and the last runs to the end
# of the audio. Two styles (don't mix them in one file):
#
#   image + time            time only (mapped to images in filename order)
#   ----------------        ----------------------------------------------
#   01.png  0:00            0:00
#   02.png  0:05.2          5.2
#   03.png  1:09            1:09
#
# Rules:
#   * one entry per line; blank lines and lines starting with # are ignored
#   * separators between image and time: space, comma, =, @ or ->
#   * times: seconds (5, 5.2), m:ss (1:23), or h:mm:ss (1:02:03)
#   * times must increase; the first is treated as 0:00
#
# Validation raises JobError with a line number and a plain-English fix.

_TIME_TOK = re.compile(r"^\d+(?::\d{1,2}){0,2}(?:\.\d+)?$")


def _parse_clock(tok: str) -> float:
    parts = tok.split(":")
    if len(parts) == 1:
        return float(parts[0])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])


def parse_timestamps(text: str,
                     folder_images: Optional[list[str]] = None
                     ) -> tuple[list[tuple[str, float]], list[str]]:
    """Parse the timestamp-list text into ordered (image, start) pairs.

    Raises JobError (with a line number) on anything malformed. Returns the
    pairs sorted by start time, plus a list of non-fatal warnings.
    """
    parsed: list[tuple[int, Optional[str], float]] = []
    mode: Optional[str] = None
    for lineno, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        s = re.sub(r"\s*(?:->|=|@)\s*", " ", s)          # normalize separators
        toks = [t for t in re.split(r"[\s,]+", s) if t]
        if len(toks) == 1:
            if not _TIME_TOK.match(toks[0]):
                raise JobError(
                    f"line {lineno}: \"{line.strip()}\" has no start time — "
                    f"write a time like 5, 5.2 or 1:23 (optionally "
                    f"\"image.png 1:23\")")
            img, tok = None, toks[0]
        else:
            tok = toks[-1]
            if not _TIME_TOK.match(tok):
                raise JobError(
                    f"line {lineno}: \"{line.strip()}\" must end with a time "
                    f"like 5.2 or 1:23")
            img = " ".join(toks[:-1])
        line_mode = "paired" if img else "order"
        if mode is None:
            mode = line_mode
        elif mode != line_mode:
            raise JobError(
                f"line {lineno}: don't mix \"image time\" lines with "
                f"\"time\"-only lines — pick one style for the whole list")
        parsed.append((lineno, img, _parse_clock(tok)))

    if not parsed:
        raise JobError("the timestamp list is empty")

    # map entries -> image names
    if mode == "order":
        if folder_images is None:
            raise JobError("a time-only list needs the set of images to map to")
        if len(parsed) != len(folder_images):
            raise JobError(
                f"{len(parsed)} timestamps but {len(folder_images)} image(s) — "
                f"the counts must match (or switch to \"image time\" lines so "
                f"each photo is named)")
        mapped = [(folder_images[i], st) for i, (_, _, st) in enumerate(parsed)]
    else:
        avail = {im.lower(): im for im in (folder_images or [])}
        mapped = []
        for lineno, img, st in parsed:
            if folder_images is not None:
                hit = avail.get(img.lower()) or avail.get(os.path.basename(img).lower())
                if not hit:
                    have = ", ".join(folder_images) or "none"
                    raise JobError(
                        f"line {lineno}: image \"{img}\" isn't in this project "
                        f"(images: {have})")
                img = hit
            mapped.append((img, st))

    mapped.sort(key=lambda p: p[1])
    for i in range(1, len(mapped)):
        if mapped[i][1] <= mapped[i - 1][1]:
            raise JobError(
                f"start time {mapped[i][1]:g}s is not after the previous "
                f"({mapped[i - 1][1]:g}s) — every photo must start later than "
                f"the one before it")

    warnings: list[str] = []
    if mapped[0][1] > 0.05:
        warnings.append(
            f"first photo is listed at {mapped[0][1]:g}s but will be shown from "
            f"0:00 (there is nothing to display before it)")
    return mapped, warnings


def rows_from_starts(entries: list[tuple[str, float]],
                     audio_duration: Optional[float] = None) -> list[dict]:
    """Turn ordered (image, start) pairs into {image,start,end} rows. Each end
    is the next start; the last end is the audio duration (locked to the
    narration) or a sensible fallback when the duration is unknown."""
    n = len(entries)
    rows = []
    for i, (img, start) in enumerate(entries):
        s = 0.0 if i == 0 else round(start, 3)
        if i < n - 1:
            e = round(entries[i + 1][1], 3)
        elif audio_duration and audio_duration > start:
            e = round(audio_duration, 3)
        else:
            gaps = [entries[k + 1][1] - entries[k][1] for k in range(n - 1)]
            tail = (sum(gaps) / len(gaps)) if gaps else 4.0
            e = round(start + max(tail, 0.5), 3)
        rows.append({"image": img, "start": s, "end": e})
    return rows


def find_audio(project: Path) -> Optional[Path]:
    """First file named `audio.*` with an audio extension (any container ffmpeg
    can decode), preferring mp3."""
    cands = sorted(
        (p for p in project.glob("audio.*")
         if p.is_file() and p.suffix.lower() in AUDIO_EXTS),
        key=lambda p: (p.suffix.lower() != ".mp3", p.name),
    )
    return cands[0] if cands else None


# --------------------------------------------------------------------------- #
# timeline loading + validation
# --------------------------------------------------------------------------- #

@dataclasses.dataclass
class Segment:
    image: str
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start


def _folder_images(project: Path) -> list[str]:
    img_dir = project / "images"
    if not img_dir.is_dir():
        return []
    return sorted((p.name for p in img_dir.iterdir()
                   if p.suffix.lower() in IMG_EXTS), key=natural_key)


def load_timeline(project: Path) -> list[Segment]:
    """Load a timeline from timeline.json, timeline.csv, or timeline.txt
    (the start-time list) into Segments."""
    js = project / "timeline.json"
    cv = project / "timeline.csv"
    tx = project / "timeline.txt"

    if js.exists():
        try:
            raw = json.loads(js.read_text())
        except json.JSONDecodeError as e:
            raise JobError(f"timeline.json is not valid JSON: {e}")
        if not isinstance(raw, list):
            raise JobError("timeline.json must be a list of {image,start,end}")
        rows = raw
    elif cv.exists():
        with cv.open(newline="") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            raise JobError("timeline.csv has no rows")
    elif tx.exists():
        entries, _ = parse_timestamps(tx.read_text(), _folder_images(project))
        # end of last image is locked to the audio later; use a fallback here
        rows = rows_from_starts(entries, None)
    else:
        raise JobError("no timeline.json, timeline.csv or timeline.txt found")

    segs: list[Segment] = []
    for i, r in enumerate(rows):
        try:
            img = str(r["image"]).strip()
            start = float(r["start"])
            end = float(r["end"])
        except (KeyError, TypeError, ValueError) as e:
            raise JobError(f"timeline row {i} missing/invalid image/start/end: {e}")
        if not img:
            raise JobError(f"timeline row {i} has an empty image name")
        if end <= start:
            raise JobError(
                f"timeline row {i} ({img}) has end ({end}) <= start ({start})")
        segs.append(Segment(img, start, end))

    if not segs:
        raise JobError("timeline is empty")
    return segs


def validate_timeline(project: Path, segs: list[Segment]) -> list[str]:
    """Return human-readable warnings. Raises JobError on fatal problems
    (a referenced image that does not exist on disk)."""
    warnings: list[str] = []
    img_dir = project / "images"
    if not img_dir.is_dir():
        raise JobError("no images/ folder")

    on_disk = {
        p.name for p in img_dir.iterdir()
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp")
    }
    referenced = [s.image for s in segs]
    ref_set = set(referenced)

    missing = [name for name in referenced if name not in on_disk]
    if missing:
        # Cannot render without these -> fatal for this job.
        raise JobError("referenced image(s) not found in images/: "
                       + ", ".join(sorted(set(missing))))

    unused = sorted(on_disk - ref_set)
    if unused:
        warnings.append(f"{len(unused)} image(s) present but unused: "
                        + ", ".join(unused))

    # timing sanity: gaps / overlaps between consecutive segments
    for a, b in zip(segs, segs[1:]):
        delta = b.start - a.end
        if abs(delta) > 0.05:
            kind = "gap" if delta > 0 else "overlap"
            warnings.append(
                f"{kind} of {abs(delta):.2f}s between {a.image} and {b.image} "
                f"(segments are placed back-to-back regardless)")
    if segs[0].start > 0.05:
        warnings.append(f"timeline starts at {segs[0].start:.2f}s, not 0")

    return warnings


# --------------------------------------------------------------------------- #
# ffmpeg filter graph
# --------------------------------------------------------------------------- #

def frame_counts(segs: list[Segment], fps: int, audio_dur: float) -> list[int]:
    """Integer frame count per segment, tiled from the timeline, with the tail
    adjusted so the total equals round(audio_dur*fps) -> output length is
    locked to the audio with no drift."""
    counts = [round(s.end * fps) - round(s.start * fps) for s in segs]
    counts = [max(1, c) for c in counts]

    target = round(audio_dur * fps)
    diff = target - sum(counts)
    counts[-1] += diff
    # If the audio is much shorter than the timeline, drop tail segments.
    while len(counts) > 1 and counts[-1] < 1:
        popped = counts.pop()
        counts[-1] += popped
    if counts[-1] < 1:
        counts[-1] = 1
    return counts


def _kb_zoompan(idx: int, n: int, cfg: Config) -> str:
    """Build a per-image zoompan giving a subtle, varied Ken Burns move.

    Motion is driven by `on` (output frame index) for smooth linear travel.
    The source is pre-upscaled, so integer rounding inside zoompan stays
    sub-pixel and the pan does not jitter.
    """
    Z = cfg.kb_zoom
    maxon = max(n - 1, 1)
    s = f"{cfg.width}x{cfg.height}"
    # cycle a few tasteful presets so it doesn't look mechanical
    preset = idx % 5
    if preset == 0:          # zoom in, centered
        z = f"1+{Z}*on/{maxon}"
        x = "(iw-iw/zoom)/2"
        y = "(ih-ih/zoom)/2"
    elif preset == 1:        # zoom out, centered
        z = f"1+{Z}*(1-on/{maxon})"
        x = "(iw-iw/zoom)/2"
        y = "(ih-ih/zoom)/2"
    elif preset == 2:        # zoom in, pan left -> right
        z = f"1+{Z}*on/{maxon}"
        x = f"(iw-iw/zoom)*(0.5+0.6*(on/{maxon}-0.5))"
        y = "(ih-ih/zoom)/2"
    elif preset == 3:        # zoom in, pan top -> bottom
        z = f"1+{Z}*on/{maxon}"
        x = "(iw-iw/zoom)/2"
        y = f"(ih-ih/zoom)*(0.5+0.6*(on/{maxon}-0.5))"
    else:                    # zoom out, pan right -> left
        z = f"1+{Z}*(1-on/{maxon})"
        x = f"(iw-iw/zoom)*(0.5-0.6*(on/{maxon}-0.5))"
        y = "(ih-ih/zoom)/2"

    return (f"zoompan=z='{z}':x='{x}':y='{y}'"
            f":d={n}:s={s}:fps={cfg.fps}")


def build_filtergraph(segs: list[Segment], counts: list[int], cfg: Config) -> str:
    """Per-image: fit + letterbox-pad to target, then either a Ken Burns
    zoompan or a static hold; finally concat all segments into [vout]."""
    W, H = cfg.width, cfg.height
    parts = []
    labels = []
    for i, n in enumerate(counts):
        # out_range=tv + format=yuv420p normalizes mixed PNG (limited) and JPG
        # (full-range yuvj) sources to a single standard limited-range yuv420p,
        # so the muxed output is never tagged yuvj420p.
        fit = (f"scale={W}:{H}:force_original_aspect_ratio=decrease:out_range=tv,"
               f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color={cfg.pad_color},"
               f"setsar=1,format=yuv420p")
        if cfg.ken_burns:
            up_w, up_h = W * cfg.kb_upscale, H * cfg.kb_upscale
            chain = (f"[{i}:v]{fit},"
                     f"scale={up_w}:{up_h}:flags=bicubic,"
                     f"{_kb_zoompan(i, n, cfg)},"
                     f"trim=end_frame={n},setpts=PTS-STARTPTS[v{i}]")
        else:
            chain = (f"[{i}:v]{fit},fps={cfg.fps},"
                     f"trim=end_frame={n},setpts=PTS-STARTPTS[v{i}]")
        parts.append(chain)
        labels.append(f"[v{i}]")

    concat = f"{''.join(labels)}concat=n={len(labels)}:v=1:a=0[vout]"
    return ";".join(parts + [concat])


def build_ffmpeg_cmd(project: Path, out_path: Path, segs: list[Segment],
                     counts: list[int], audio: Path, cfg: Config) -> list[str]:
    img_dir = project / "images"
    total_frames = sum(counts)
    total_secs = total_frames / cfg.fps

    cmd = [FFMPEG, "-hide_banner", "-y", "-loglevel", "error", "-stats"]
    # one looped-still input per (possibly-trimmed) segment
    for seg, n in zip(segs, counts):
        dur = n / cfg.fps + 0.1  # a hair extra; trim=end_frame makes it exact
        cmd += ["-loop", "1", "-t", f"{dur:.4f}",
                "-i", str(img_dir / seg.image)]
    audio_idx = len(counts)
    cmd += ["-i", str(audio)]

    cmd += ["-filter_complex", build_filtergraph(segs, counts, cfg)]
    cmd += ["-map", "[vout]", "-map", f"{audio_idx}:a"]
    cmd += [
        "-c:v", "libx264", "-preset", cfg.preset, "-crf", str(cfg.crf),
        "-pix_fmt", "yuv420p", "-color_range", "tv", "-r", str(cfg.fps),
        "-c:a", "aac", "-b:a", "192k",
        "-t", f"{total_secs:.4f}",
        "-movflags", "+faststart",
        str(out_path),
    ]
    return cmd


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #

@dataclasses.dataclass
class JobResult:
    name: str
    status: str               # "ok" | "skipped" | "failed"
    detail: str = ""
    warnings: list[str] = dataclasses.field(default_factory=list)
    seconds: float = 0.0


def render_project(project: Path, cfg: Config, dry_run: bool = False) -> JobResult:
    name = project.name
    out_path = cfg.output_dir / f"{name}.mp4"

    if out_path.exists() and not cfg.force and not dry_run:
        return JobResult(name, "skipped", "output already exists")

    audio = find_audio(project)
    if audio is None:
        raise JobError("no audio file (audio.mp3/.wav/.m4a/.aac/…)")

    segs = load_timeline(project)
    warnings = validate_timeline(project, segs)
    audio_dur = probe_audio_duration(audio)
    counts = frame_counts(segs, cfg.fps, audio_dur)
    used = segs[:len(counts)]

    if dry_run:
        detail = (f"{len(used)} images, audio {fmt_secs(audio_dur)}, "
                  f"{sum(counts)} frames @ {cfg.fps}fps -> "
                  f"{fmt_secs(sum(counts)/cfg.fps)}")
        return JobResult(name, "ok", "[dry-run] " + detail, warnings)

    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    cmd = build_ffmpeg_cmd(project, out_path, used, counts, audio, cfg)

    t0 = time.time()
    proc = run_tool(cmd)
    dt = time.time() - t0
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-8:])
        # leave no half-written file behind
        out_path.unlink(missing_ok=True)
        raise JobError(f"ffmpeg failed (exit {proc.returncode}):\n{tail}")

    return JobResult(name, "ok",
                     f"{fmt_secs(audio_dur)} -> {out_path.name}",
                     warnings, dt)


# --------------------------------------------------------------------------- #
# batch driver
# --------------------------------------------------------------------------- #

def discover_projects(cfg: Config, only: Optional[str]) -> list[Path]:
    root = cfg.input_dir
    if not root.is_dir():
        raise SystemExit(f"input dir not found: {root}")
    projects = sorted(p for p in root.iterdir() if p.is_dir())
    if only:
        projects = [p for p in projects if p.name == only]
        if not projects:
            raise SystemExit(f"project not found: {only}")
    return projects


_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def run_batch(cfg: Config, only: Optional[str], dry_run: bool) -> int:
    projects = discover_projects(cfg, only)
    total = len(projects)
    if total == 0:
        log(f"no project subfolders under {cfg.input_dir}/")
        return 0

    log(f"found {total} project(s) under {cfg.input_dir}/  "
        f"(res {cfg.resolution}, {cfg.fps}fps, "
        f"ken-burns={'on' if cfg.ken_burns else 'off'}, jobs={cfg.jobs})")

    results: list[JobResult] = []
    counter = {"i": 0}

    def work(project: Path) -> JobResult:
        with _print_lock:
            counter["i"] += 1
            idx = counter["i"]
        log(f"[{idx}/{total}] rendering {project.name} ...")
        try:
            res = render_project(project, cfg, dry_run)
        except JobError as e:
            res = JobResult(project.name, "failed", str(e))
        except Exception as e:  # never let one job kill the run
            res = JobResult(project.name, "failed", f"unexpected: {e!r}")

        if res.status == "ok":
            extra = f" ({res.seconds:.1f}s)" if res.seconds else ""
            log(f"[{idx}/{total}] ✓ {project.name}: {res.detail}{extra}")
        elif res.status == "skipped":
            log(f"[{idx}/{total}] — {project.name}: {res.detail} "
                f"(use --force to re-render)")
        else:
            first = res.detail.splitlines()[0] if res.detail else ""
            log(f"[{idx}/{total}] ✗ {project.name}: {first}")
        for w in res.warnings:
            log(f"        ! {project.name}: {w}")
        return res

    if cfg.jobs > 1 and not dry_run:
        with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.jobs) as ex:
            results = list(ex.map(work, projects))
    else:
        results = [work(p) for p in projects]

    ok = [r for r in results if r.status == "ok"]
    skipped = [r for r in results if r.status == "skipped"]
    failed = [r for r in results if r.status == "failed"]

    log("\n" + "=" * 60)
    log(f"summary: {len(ok)} ok, {len(skipped)} skipped, {len(failed)} failed "
        f"(of {total})")
    if skipped:
        log("  skipped: " + ", ".join(r.name for r in skipped))
    if failed:
        log("  failed:")
        for r in failed:
            first = r.detail.splitlines()[0] if r.detail else ""
            log(f"    - {r.name}: {first}")
    return 1 if failed else 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def load_config_file(path: Path) -> dict:
    if tomllib is None:
        raise SystemExit("TOML config requires Python 3.11+")
    with path.open("rb") as f:
        data = tomllib.load(f)
    # accept either flat keys or a [render] table
    return data.get("render", data)


def parse_resolution(value: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d+)\s*[xX:]\s*(\d+)\s*", value)
    if not m:
        raise argparse.ArgumentTypeError(
            f"resolution must look like 1920x1080, got {value!r}")
    return int(m.group(1)), int(m.group(2))


def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="render.py",
        description="Batch-render narrated slideshow MP4s from projects/.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--config", type=Path,
                   help="optional TOML config file (CLI flags override it)")
    p.add_argument("--input-dir", type=Path, help="folder of project subfolders")
    p.add_argument("--output-dir", type=Path, help="where MP4s are written")
    p.add_argument("--resolution", type=parse_resolution,
                   help="output WxH, e.g. 1920x1080 or 1080x1920")
    p.add_argument("--vertical", action="store_true",
                   help="shortcut for 1080x1920 (Shorts/Reels)")
    p.add_argument("--fps", type=int, help="output frame rate")
    p.add_argument("--no-ken-burns", dest="ken_burns", action="store_false",
                   default=None, help="disable the zoom/pan effect")
    p.add_argument("--kb-zoom", type=float, help="max extra zoom, e.g. 0.12")
    p.add_argument("--kb-upscale", type=int,
                   help="source upscale factor for smooth zoompan")
    p.add_argument("--jobs", "-j", type=int, help="parallel renders")
    p.add_argument("--crf", type=int, help="x264 quality (lower=better)")
    p.add_argument("--preset", help="x264 preset (ultrafast..veryslow)")
    p.add_argument("--force", action="store_true", default=None,
                   help="re-render even if the MP4 already exists")
    p.add_argument("--only", help="render just one project by folder name")
    p.add_argument("--dry-run", action="store_true",
                   help="validate + plan, but don't render")
    return p


def build_config(args: argparse.Namespace) -> Config:
    cfg = Config()
    if args.config:
        for k, v in load_config_file(args.config).items():
            if hasattr(cfg, k):
                if k in ("input_dir", "output_dir"):
                    v = Path(v)
                setattr(cfg, k, v)

    # CLI overrides (only when explicitly provided)
    if args.input_dir is not None:
        cfg.input_dir = args.input_dir
    if args.output_dir is not None:
        cfg.output_dir = args.output_dir
    if args.resolution is not None:
        cfg.width, cfg.height = args.resolution
    if args.vertical:
        cfg.width, cfg.height = 1080, 1920
    if args.fps is not None:
        cfg.fps = args.fps
    if args.ken_burns is not None:
        cfg.ken_burns = args.ken_burns
    if args.kb_zoom is not None:
        cfg.kb_zoom = args.kb_zoom
    if args.kb_upscale is not None:
        cfg.kb_upscale = args.kb_upscale
    if args.jobs is not None:
        cfg.jobs = max(1, args.jobs)
    if args.crf is not None:
        cfg.crf = args.crf
    if args.preset is not None:
        cfg.preset = args.preset
    if args.force:
        cfg.force = True
    return cfg


def main(argv: Optional[list[str]] = None) -> int:
    args = build_argparser().parse_args(argv)
    if not resolve_tool("ffmpeg"):
        raise SystemExit("ffmpeg not found on PATH")
    cfg = build_config(args)
    return run_batch(cfg, args.only, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
