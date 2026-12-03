"""Render the overlay graphics with Pillow.

Usage: python3 make_media.py OUT_DIR
  white.png  plain white tile (tinted black by Kodi for the waiting screen)
  rec.png    red recording dot
  ring.png   hollow red ring: recording armed, waiting for footage
  pill.png   translucent dark rounded box behind the dot and counter
"""
import os
import sys

from PIL import Image, ImageDraw

out = sys.argv[1]
os.makedirs(out, exist_ok=True)
SS = 4

Image.new("RGBA", (8, 8), (255, 255, 255, 255)).save(os.path.join(out, "white.png"))


def smooth(size, draw_fn):
    big = Image.new("RGBA", (size[0] * SS, size[1] * SS), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(big), big.size)
    return big.resize(size, Image.LANCZOS)


smooth((96, 96), lambda d, s: d.ellipse([0, 0, s[0] - 1, s[1] - 1], fill=(230, 40, 35, 255))) \
    .save(os.path.join(out, "rec.png"))
smooth((96, 96), lambda d, s: d.ellipse([6, 6, s[0] - 7, s[1] - 7], outline=(230, 40, 35, 255),
                                         width=s[0] // 7)) \
    .save(os.path.join(out, "ring.png"))
smooth((320, 88), lambda d, s: d.rounded_rectangle([0, 0, s[0] - 1, s[1] - 1], radius=s[1] // 2,
                                                   fill=(0, 0, 0, 150))) \
    .save(os.path.join(out, "pill.png"))
print(out)
