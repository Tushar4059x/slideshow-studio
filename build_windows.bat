@echo off
REM Build dist\SlideshowStudio.exe  (run on Windows; needs Python 3.11+ on PATH)
setlocal
cd /d "%~dp0"

echo === installing dependencies ===
python -m pip install -r requirements.txt || goto :err

echo === fetching ffmpeg (bundled into the exe so the app is self-contained) ===
if not exist build_assets\bin\ffmpeg.exe (
  if not exist build_assets\bin mkdir build_assets\bin
  powershell -NoProfile -Command "Invoke-WebRequest -Uri 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile ffmpeg.zip" || goto :err
  powershell -NoProfile -Command "Expand-Archive -Force ffmpeg.zip ffmpeg_tmp" || goto :err
  powershell -NoProfile -Command "Copy-Item (Get-ChildItem -Recurse ffmpeg_tmp\*\bin\ffmpeg.exe | Select-Object -First 1).FullName build_assets\bin\ffmpeg.exe" || goto :err
  rmdir /s /q ffmpeg_tmp
  del ffmpeg.zip
)

echo === generating icon ===
python build_assets\make_icon.py || goto :err

echo === building exe ===
pyinstaller --noconfirm --clean SlideshowStudio.spec || goto :err

echo.
echo Done -^> dist\SlideshowStudio.exe
goto :eof

:err
echo.
echo BUILD FAILED
exit /b 1
