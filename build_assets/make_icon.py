#!/usr/bin/env python3
"""Generate build_assets/icon_1024.png — gradient squircle + play triangle."""
from PIL import Image, ImageDraw
from pathlib import Path

S = 1024
HERE = Path(__file__).resolve().parent

img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
px = img.load()
c0, c1 = (124, 109, 255), (74, 140, 255)          # #7c6dff -> #4a8cff
for y in range(S):
    for x in range(S):
        t = (x + y) / (2 * S)
        px[x, y] = (int(c0[0] + (c1[0] - c0[0]) * t),
                    int(c0[1] + (c1[1] - c0[1]) * t),
                    int(c0[2] + (c1[2] - c0[2]) * t), 255)

mask = Image.new("L", (S, S), 0)
md = ImageDraw.Draw(mask)
pad, r = int(S * 0.10), int(S * 0.225)
md.rounded_rectangle([pad, pad, S - pad, S - pad], radius=r, fill=255)
img.putalpha(mask)

d = ImageDraw.Draw(img)
cx, cy, w = S * 0.52, S * 0.5, S * 0.26
d.polygon([(cx - w * 0.62, cy - w), (cx - w * 0.62, cy + w), (cx + w * 0.86, cy)],
          fill=(255, 255, 255, 255))

img.save(HERE / "icon_1024.png")
print("wrote", HERE / "icon_1024.png")

# Windows .ico (multi-resolution) — Pillow writes this on any platform.
img.save(HERE / "icon.ico",
         sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("wrote", HERE / "icon.ico")
