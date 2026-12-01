"""Render the add-on icon (512x512 PNG) with Pillow.

Usage: python3 make_icon.py OUT.png [FONT.ttf]
Drawn at 4x and downsampled for smooth edges.
"""
import sys

from PIL import Image, ImageDraw, ImageFont

OUT = sys.argv[1]
FONT = sys.argv[2] if len(sys.argv) > 2 else "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
SIZE, SS = 512, 4
S = SIZE * SS


def p(v):
    """Scale a 512-space coordinate to the supersampled canvas."""
    return int(v * SS)


# Background: vertical gradient, deep navy to teal, in a rounded square.
grad = Image.new("RGB", (S, S))
top, bottom = (16, 24, 48), (18, 92, 110)
gd = ImageDraw.Draw(grad)
for y in range(S):
    t = y / (S - 1)
    gd.line([(0, y), (S, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(top, bottom)))
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=p(96), fill=255)
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
img.paste(grad, (0, 0), mask)

d = ImageDraw.Draw(img)
WHITE = (240, 244, 248, 255)
DARK = (16, 24, 48, 255)

# Camcorder body (side view, lens pointing right).
d.rounded_rectangle([p(96), p(178), p(338), p(322)], radius=p(26), fill=WHITE)
# Top handle.
d.rounded_rectangle([p(130), p(140), p(300), p(160)], radius=p(10), fill=WHITE)
d.rectangle([p(140), p(150), p(158), p(184)], fill=WHITE)
d.rectangle([p(272), p(150), p(290), p(184)], fill=WHITE)
# Viewfinder at the rear.
d.rounded_rectangle([p(62), p(186), p(110), p(232)], radius=p(10), fill=WHITE)
# Lens barrel and hood.
d.rectangle([p(332), p(208), p(380), p(292)], fill=WHITE)
d.polygon([(p(376), p(200)), (p(430), p(176)), (p(430), p(324)), (p(376), p(300))], fill=WHITE)
d.ellipse([p(408), p(196), p(446), p(304)], fill=(200, 214, 226, 255))
# Side panel detail and "live" tally light.
d.rounded_rectangle([p(122), p(206), p(250), p(294)], radius=p(14), fill=DARK)
d.ellipse([p(276), p(200), p(306), p(230)], fill=(235, 64, 52, 255))

# Label.
font = ImageFont.truetype(FONT, p(68))
text = "HDV LIVE"
w = d.textlength(text, font=font)
d.text(((S - w) / 2, p(360)), text, font=font, fill=WHITE)

img.resize((SIZE, SIZE), Image.LANCZOS).save(OUT, optimize=True)
print(OUT)
