# Slideshow batch renderer

Batch-assembles narrated slideshow MP4s from pre-generated assets. Point it at a
`projects/` folder and it renders one finished video per subfolder.

## Input layout

```
projects/
  video-01/
    audio.mp3          voiceover (also accepts .wav/.m4a/.aac)
    images/            png / jpg / jpeg / webp / bmp
    timeline.json      which image shows when
  video-02/
    ...
```

`timeline.json` — a list giving each image an exact start/end in seconds:

```json
[
  { "image": "01.png", "start": 0.0, "end": 5.2 },
  { "image": "02.png", "start": 5.2, "end": 9.0 },
  { "image": "03.png", "start": 9.0, "end": 13.1 }
]
```

A CSV form is also accepted (`timeline.csv` with `image,start,end` columns).

### Timestamp list — the easy text format (`timeline.txt`)

If you'd rather just say *when each photo starts*, drop a `timeline.txt` in the
project (or paste it in the app — see below). You give **start times only**; each
photo stays until the next one starts, and the last runs to the end of the audio.

```
01.png  0:00
02.png  0:03
03.png  0:23
04.png  1:05
```

or, one time per image in filename order:

```
0:00
3
23
1:05
```

Rules (kept deliberately forgiving — see [`timeline.example.txt`](timeline.example.txt)):

- One photo per line; blank lines and `#` comments are ignored.
- Times: seconds (`5`, `5.2`), `m:ss` (`1:23`), or `h:mm:ss` (`1:02:03`).
- Separators between an image name and its time: space, comma, `=`, `@`, or `->`.
- Times must increase; the first photo always begins at `0:00`.
- Don't mix the two styles in one file.

Anything malformed is rejected with a **line number and a plain-English fix**
(e.g. *"line 3: start 5s is not after the previous (5s)…"*), so a bad list never
produces a broken render. The renderer reads `timeline.txt` only if there's no
`timeline.json`/`.csv`.

### Creating a project from raw assets (no timeline needed)

You don't have to build that folder or write `timeline.json` by hand. In the web
dashboard or desktop app, click **New project**, give it a name, pick your
**audio** file and your **images** (drag-and-drop works), and the app does the
rest: it copies everything into `projects/<name>/`, sorts the images by filename,
and builds the timeline. For timing you can choose **Spread evenly** (default),
**Fixed seconds** each, or **Timestamp list** — paste (or load a `.txt` of) the
start times described above. The audio can be any common format (mp3, wav, m4a,
aac, ogg, flac, …). After it's created it shows up as a card you can render.

Already made a project and just want to fix the timing? Click **Edit timing** on
its card, paste/adjust the timestamp list, and Save — no need to re-upload the
assets. (Re-render afterwards to apply it.)

## What each render does

- Normalizes every image to the target size (default **1920×1080**), letterboxed
  so nothing is stretched or cropped.
- Shows each image from its start to its end, synced to the audio.
- **Locks the total length to the audio duration** — the last image is extended
  or trimmed so video and audio end together (no drift).
- Applies a subtle, varied **Ken Burns** zoom/pan per image (toggleable).
- Outputs H.264 **`yuv420p`** video + **AAC** audio to `output/<project>.mp4`,
  with `+faststart` for web playback. PNG (limited-range) and JPG (full-range)
  sources are normalized to a single standard `yuv420p(tv)`.

## Requirements

- `ffmpeg` on `PATH` (`ffprobe` optional — duration is measured either way)
- Python 3.11+ with **Pillow** (`pip install pillow`)
- For the web dashboard: **Flask** (`pip install flask`)

## Web dashboard

A local browser UI over the same engine — browse projects with thumbnails and
validation status, tweak settings, render with live progress, and preview the
results inline.

```bash
python3 server.py                       # http://127.0.0.1:5000
python3 server.py --port 8080 --input-dir projects --output-dir output
```

It reuses `render.py` directly (no duplicated logic), so the CLI and UI behave
identically. Renders stream progress over Server-Sent Events; finished MP4s are
served with HTTP range support so the in-page player can seek. See
[`server.py`](server.py) and [`static/`](static/).

The desktop app runs the Flask server in a **separate child process** rather than
a background thread — spawning ffmpeg (or doing blocking I/O) from a worker
thread inside the Cocoa/WKWebView process deadlocks once WebKit is running, so
all real work happens in a clean child process while the GUI process only hosts
the window.

## Desktop app (macOS)

The same UI runs as a native `.app` via [`desktop.py`](desktop.py) (pywebview /
WKWebView). It embeds the Flask server on a private localhost port and adds
native folder pickers for the input/output directories (which persist between
launches), plus "reveal output in Finder".

Run from source:

```bash
pip install -r requirements.txt
python3 desktop.py
```

Build a double-clickable bundle into `dist/Slideshow Studio.app`:

```bash
./build_macos.sh          # generates the icon, then runs PyInstaller
```

Notes:
- On macOS, ffmpeg is resolved from the system (`PATH`, `~/.local/bin`, Homebrew).
- First launch defaults its folders to `~/Slideshow Studio/{projects,output}`
  (kept out of `~/Documents`, which macOS guards behind a privacy prompt). Use
  the **Input** button to point it elsewhere — if that's inside Documents/Desktop/
  Downloads, approve the macOS "Files & Folders" prompt.
- Settings + a runtime log live in
  `~/Library/Application Support/Slideshow Studio/`.

## Windows app (`.exe`) — for sharing

A self-contained `SlideshowStudio.exe` with **ffmpeg bundled in**, so whoever you
send it to needs nothing installed (just the WebView2 runtime, preinstalled on
Windows 10/11). Note: a Windows `.exe` can only be *built on Windows* — you can't
produce one from macOS/Linux. Two ways:

**A. GitHub Actions (no Windows PC needed).** With this repo on GitHub:

1. Open the **Actions** tab.
2. Pick **Build Windows EXE** in the left sidebar → **Run workflow** → **Run workflow**.
3. Wait ~3–5 min for the green check, open that run, and download the
   **`SlideshowStudio-windows`** artifact (a zip).
4. Unzip → `SlideshowStudio.exe`. That's the file to share.

See [`.github/workflows/build-windows.yml`](.github/workflows/build-windows.yml).

**B. On a Windows PC** with Python 3.11+ installed:

```bat
build_windows.bat
```

It installs deps, downloads ffmpeg, and produces `dist\SlideshowStudio.exe`. Send
that single file. On first run the recipient picks their projects folder (or drops
images + audio into a **New project**).

## Usage

```bash
# render everything under projects/ -> output/
python3 render.py

# Shorts/Reels (1080x1920), 3 at a time, re-render everything
python3 render.py --vertical --jobs 3 --force

# flat slideshow, custom size, higher quality
python3 render.py --no-ken-burns --resolution 1280x720 --crf 18

# just one project; validate without rendering
python3 render.py --only video-01
python3 render.py --dry-run
```

### Batch behavior

- Prints progress as it goes: `[2/15] rendering video-02 ...`
- Skips projects whose output MP4 already exists (override with `--force`).
- One bad job (missing file, bad timeline) is logged and the run continues; a
  summary of ok / skipped / failed prints at the end. Exit code is non-zero if
  anything failed.
- Validates each timeline against `images/`: a **referenced-but-missing** image
  fails that job; **present-but-unused** images and timing gaps/overlaps are
  warnings.

### Configuration

All options have CLI flags (`python3 render.py --help`) and can also live in a
TOML file — see [`config.example.toml`](config.example.toml):

```bash
python3 render.py --config config.toml --jobs 4
```

CLI flags override the config file. Key options: `--input-dir`, `--output-dir`,
`--resolution` / `--vertical`, `--fps`, `--no-ken-burns`, `--kb-zoom`,
`--kb-upscale`, `--jobs`, `--crf`, `--preset`, `--force`.

## Notes

- Assembly uses a single FFmpeg filter graph per video (letterbox → Ken Burns
  `zoompan` → concat → mux) for batch speed.
- `--jobs` runs whole videos in parallel; each FFmpeg is already multi-threaded,
  so start at 1–2 and raise it while watching CPU/RAM. Higher `--kb-upscale`
  smooths the pan at the cost of memory.

## Not yet implemented (optional extras)

- **Burned-in captions** — the timeline carries image names and timings but no
  narration *text*, so captions need a transcript/text source to render from.
- **Ducked background music** — a `--music` track sidechained under the
  narration. Straightforward to add on request.
