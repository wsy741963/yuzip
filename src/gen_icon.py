#!/usr/bin/env python3
"""Generate 雨压缩 app icons (64/256) for an FPK stage directory.

Usage: python3 gen_icon.py <stage-dir>
Requires Pillow.

Design: a modern blue->teal tile holding a classic "compressed folder"
with a prominent zipper (the universal shorthand for an archive), so the
icon reads as a compression tool at a glance.
"""
import os
import sys

from PIL import Image, ImageDraw, ImageFilter

S = 1024


def lerp(a, b, t):
    return tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))


def build_icon():
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # ---- Rounded tile background ----
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((28, 28, S - 28, S - 28), radius=224, fill=255)

    grad = Image.new("RGBA", (S, S))
    px = grad.load()
    c0, c1 = (22, 52, 128), (16, 152, 190)
    for y in range(S):
        for x in range(S):
            t = (x / S) * 0.55 + (y / S) * 0.45
            px[x, y] = (*lerp(c0, c1, t), 255)
    img.paste(grad, (0, 0), mask)

    # soft top-left highlight
    gloss = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(gloss).ellipse((-220, -500, S + 140, 380), fill=(255, 255, 255, 30))
    gloss = gloss.filter(ImageFilter.GaussianBlur(80))
    img.paste(gloss, (0, 0), gloss)

    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # ---- Folder ----
    # back tab
    d.rounded_rectangle((196, 250, 556, 372), radius=42, fill=(226, 237, 250, 255))
    d.rounded_rectangle((196, 300, 556, 402), radius=32, fill=(200, 218, 240, 255))
    # main body, with a subtle outline
    d.rounded_rectangle((150, 352, 874, 792), radius=66, fill=(249, 252, 255, 255))
    d.rounded_rectangle((150, 352, 874, 792), radius=66,
                        outline=(192, 212, 236, 255), width=8)

    # ---- Zipper (down the centre of the folder) ----
    cx = 512
    ztop, zbot = 388, 772
    # two halves of the zipper tape
    d.rounded_rectangle((cx - 48, ztop, cx - 14, zbot), radius=16, fill=(146, 166, 196, 255))
    d.rounded_rectangle((cx + 14, ztop, cx + 48, zbot), radius=16, fill=(146, 166, 196, 255))
    # interlocking teeth
    y = ztop + 8
    while y < zbot - 30:
        d.rounded_rectangle((cx - 34, y, cx + 2, y + 26), radius=8, fill=(86, 106, 140, 255))
        d.rounded_rectangle((cx - 2, y + 27, cx + 34, y + 53), radius=8, fill=(86, 106, 140, 255))
        y += 54
    # slider
    d.rounded_rectangle((cx - 66, ztop - 4, cx + 66, ztop + 108), radius=26,
                        fill=(255, 188, 60, 255))
    d.rounded_rectangle((cx - 42, ztop + 20, cx + 42, ztop + 84), radius=18,
                        fill=(255, 214, 122, 255))
    # pull ring above the slider
    d.ellipse((cx - 34, ztop - 66, cx + 34, ztop + 2), outline=(255, 205, 96, 255), width=18)

    # ---- Drop shadow + composite ----
    shadow = layer.filter(ImageFilter.GaussianBlur(28))
    shadow.putalpha(shadow.getchannel("A").point(lambda v: int(v * 0.30)))
    img.alpha_composite(shadow, (22, 30))
    img.alpha_composite(layer)
    return img


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: gen_icon.py <stage-dir>")
    stage = sys.argv[1]
    icon = build_icon()
    targets = [
        ("ICON.PNG", 64),
        ("ICON_256.PNG", 256),
        ("app/ui/images/icon_64.png", 64),
        ("app/ui/images/icon_256.png", 256),
        ("app/www/images/icon_64.png", 64),
        ("app/www/images/icon_256.png", 256),
    ]
    for rel, size in targets:
        path = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        icon.resize((size, size), Image.Resampling.LANCZOS).save(path)
        os.chmod(path, 0o644)
        print("wrote", path)


if __name__ == "__main__":
    main()
