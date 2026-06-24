# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller spec.

    macOS  : pyinstaller --noconfirm SlideshowStudio.spec  -> dist/Slideshow Studio.app
    Windows: pyinstaller --noconfirm SlideshowStudio.spec  -> dist/SlideshowStudio.exe

If build_assets/bin/ffmpeg(.exe) exists it is bundled, so the shared app needs
nothing installed. On macOS we leave ffmpeg external by default (most dev
machines have it); the Windows build script downloads ffmpeg.exe into that
folder before building.
"""
import os
import sys
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

is_win = sys.platform.startswith("win")
is_mac = sys.platform == "darwin"

datas = [("static", "static")]
datas += collect_data_files("webview")

binaries = []
ff_name = "ffmpeg.exe" if is_win else "ffmpeg"
ff_path = os.path.join("build_assets", "bin", ff_name)
if os.path.exists(ff_path):
    binaries.append((ff_path, "."))          # lands next to the app / in _MEIPASS

hiddenimports = collect_submodules("webview")
if is_mac:
    hiddenimports += ["webview.platforms.cocoa", "WebKit", "Foundation", "AppKit"]
if is_win:
    hiddenimports += ["webview.platforms.edgechromium",
                      "webview.platforms.winforms", "clr_loader", "pythonnet"]

icon = "build_assets/icon.ico" if is_win else "build_assets/icon.icns"

a = Analysis(
    ["desktop.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

if is_win:
    # one self-contained .exe — easiest to share
    exe = EXE(
        pyz, a.scripts, a.binaries, a.datas, [],
        name="SlideshowStudio",
        debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
        runtime_tmpdir=None, console=False, icon=icon,
    )
else:
    exe = EXE(
        pyz, a.scripts, [], exclude_binaries=True,
        name="Slideshow Studio",
        debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
        console=False, argv_emulation=True, icon=icon,
    )
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False,
                   name="Slideshow Studio")
    app = BUNDLE(
        coll,
        name="Slideshow Studio.app",
        icon=icon,
        bundle_identifier="com.slideshowstudio.app",
        info_plist={
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "10.13",
            "CFBundleShortVersionString": "1.0.0",
            "CFBundleName": "Slideshow Studio",
            "NSRequiresAquaSystemAppearance": False,
            # so macOS can prompt (with text) if projects live in a guarded folder
            "NSDocumentsFolderUsageDescription":
                "Slideshow Studio reads your project images, audio and timelines.",
            "NSDesktopFolderUsageDescription":
                "Slideshow Studio reads project folders you keep on the Desktop.",
            "NSDownloadsFolderUsageDescription":
                "Slideshow Studio reads project folders you keep in Downloads.",
        },
    )
