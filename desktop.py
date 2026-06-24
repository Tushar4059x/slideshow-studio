#!/usr/bin/env python3
"""
Slideshow Studio — native desktop shell.

Runs the Flask dashboard (server.py) in a background thread on a private
localhost port, then displays it in a native window via pywebview (WKWebView on
macOS). Adds desktop-only niceties the browser version can't have:

  * native "choose folder" dialogs for the input/output directories
  * the chosen folders persist between launches
  * "reveal output in Finder"

Run from source:   python3 desktop.py
Packaged:          double-click  Slideshow Studio.app
"""
from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

# macOS only: disable the ObjC fork-safety abort. Must be set before any ObjC
# framework is imported. (webview is imported lazily so the server child never
# loads Cocoa.) No-op / irrelevant on Windows.
if sys.platform == "darwin":
    os.environ.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")

from werkzeug.serving import make_server

import render
import server

APP_NAME = "Slideshow Studio"
log = logging.getLogger("slideshow")


# --------------------------------------------------------------------------- #
# persisted settings (macOS Application Support)
# --------------------------------------------------------------------------- #

def support_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home())
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    d = base / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def setup_logging(filename: str = "slideshow-studio.log") -> Path:
    """Log to a file in Application Support. A windowed (.app) build sends
    stdout/stderr to /dev/null, so this is the only way to diagnose issues."""
    logfile = support_dir() / filename
    handlers = [logging.FileHandler(logfile, mode="w")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    return logfile


def load_state() -> dict:
    f = support_dir() / "config.json"
    if f.exists():
        try:
            return json.loads(f.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_state(**kw) -> None:
    f = support_dir() / "config.json"
    state = load_state()
    state.update(kw)
    f.write_text(json.dumps(state, indent=2))


def initial_dirs() -> tuple[Path, Path]:
    st = load_state()
    if st.get("input_dir"):
        ind = Path(st["input_dir"])
        outd = Path(st.get("output_dir") or ind.parent / "output")
        return ind, outd
    if getattr(sys, "frozen", False):
        # macOS guards ~/Documents, ~/Desktop, ~/Downloads behind a privacy
        # prompt (TCC); default somewhere unguarded so the app just works.
        if sys.platform == "darwin":
            base = Path.home() / APP_NAME
        else:
            base = Path.home() / "Documents" / APP_NAME
    else:
        base = Path(__file__).resolve().parent
    return base / "projects", base / "output"


# --------------------------------------------------------------------------- #
# embedded server
# --------------------------------------------------------------------------- #

def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_until_ready(port: int, timeout: float = 15.0) -> bool:
    import time
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/api/health"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)
    return False


# --------------------------------------------------------------------------- #
# server child process
# --------------------------------------------------------------------------- #
#
# The Flask server runs in a SEPARATE process, not a thread inside this one.
# Spawning ffmpeg (fork/posix_spawn) or even doing blocking I/O from a worker
# thread inside the Cocoa/WKWebView process deadlocks once WebKit is up. A
# plain child Python process has none of that, so all the real work happens
# there and this process only hosts the window.

def _server_argv(port: int) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]                     # re-run the .app binary
    return [sys.executable, os.path.abspath(__file__)]  # python3 desktop.py


def run_server_only(port: int) -> None:
    """Child entry point: serve the Flask app and nothing else."""
    setup_logging("slideshow-server.log")
    server.DEFAULTS.input_dir = Path(os.environ["SLIDESHOW_INPUT"])
    server.DEFAULTS.output_dir = Path(os.environ["SLIDESHOW_OUTPUT"])
    server.DEFAULTS.output_dir.mkdir(parents=True, exist_ok=True)
    server._on_config_change = lambda cfg: save_state(
        input_dir=str(cfg.input_dir), output_dir=str(cfg.output_dir))
    log.info("server child: serving on %d (ffmpeg=%s)", port, render.FFMPEG)
    make_server("127.0.0.1", port, server.app, threaded=True).serve_forever()


# --------------------------------------------------------------------------- #
# JS bridge — native folder pickers (runs in the GUI process)
# --------------------------------------------------------------------------- #

class Api:
    def __init__(self, port: int):
        self.window = None
        self.port = port

    def _pick(self):
        import webview
        folder = getattr(getattr(webview, "FileDialog", None), "FOLDER",
                         getattr(webview, "FOLDER_DIALOG", 20))
        res = self.window.create_file_dialog(folder)
        if not res:
            return None
        return res[0] if isinstance(res, (list, tuple)) else res

    def _push_config(self, **kw):
        # tell the server child which folders to use, and remember for next time
        save_state(**kw)
        try:
            data = json.dumps(kw).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/api/config", data=data,
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:
            log.warning("config push failed: %s", e)

    def choose_input(self):
        path = self._pick()
        if path:
            self._push_config(input_dir=path)
        return path

    def choose_output(self):
        path = self._pick()
        if path:
            Path(path).mkdir(parents=True, exist_ok=True)
            self._push_config(output_dir=path)
        return path

    def reveal_output(self):
        out = load_state().get("output_dir") or str(initial_dirs()[1])
        if sys.platform == "win32":
            os.startfile(out)  # noqa: B606 (Windows-only)
        elif sys.platform == "darwin":
            subprocess.run(["/usr/bin/open", out], check=False)
        else:
            subprocess.run(["xdg-open", out], check=False)
        return True


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main() -> None:
    # Child mode: just run the server (no GUI).
    serve = os.environ.get("SLIDESHOW_SERVE")
    if serve:
        run_server_only(int(serve))
        return

    logfile = setup_logging()
    log.info("%s starting (frozen=%s)", APP_NAME, getattr(sys, "frozen", False))
    log.info("log file: %s", logfile)

    ind, outd = initial_dirs()
    ind.mkdir(parents=True, exist_ok=True)
    outd.mkdir(parents=True, exist_ok=True)
    log.info("input=%s  output=%s  ffmpeg=%s", ind, outd, render.FFMPEG)

    # Touch the input folder from this (foreground GUI) process so macOS shows
    # the Files-and-Folders permission prompt here if needed; the grant is then
    # shared with the server child (same bundle id).
    try:
        list(ind.iterdir())
    except PermissionError:
        log.warning("no permission to read %s yet (grant Files & Folders access)", ind)
    except OSError:
        pass

    # Spawn the server in its own process and wait for it to come up.
    port = free_port()
    child_env = dict(os.environ, SLIDESHOW_SERVE=str(port),
                     SLIDESHOW_INPUT=str(ind), SLIDESHOW_OUTPUT=str(outd))
    child = subprocess.Popen(_server_argv(port), env=child_env)
    if not wait_until_ready(port):
        log.error("server child failed to start")
        child.terminate()
        sys.exit(1)
    log.info("server child pid %d serving at http://127.0.0.1:%d/",
             child.pid, port)

    import webview
    api = Api(port)
    window = webview.create_window(
        APP_NAME,
        f"http://127.0.0.1:{port}/",
        js_api=api,
        width=1240, height=900, min_size=(960, 660),
    )
    api.window = window
    try:
        webview.start()
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
        log.info("shut down")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        log.exception("fatal error during startup")
        raise
