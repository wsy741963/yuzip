#!/usr/bin/env python3
"""Generate yuzip app icons (64/256) for an FPK stage directory.

Usage: python3 gen_icon.py <stage-dir>
Requires Pillow (the bundled DSH Python has it).
"""
import os
import sys

from PIL import Image, ImageDraw, ImageFilter

S = 1024


def lerp(a, b, t):
    return tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))


def rounded(draw, box, radius, fill):
    draw.rounded_rectangle(box, radius=radius, fill=fill)


def build_icon():
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # Tile mask
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((24, 24, S - 24, S - 24), radius=232, fill=255)

    # Diagonal gradient: indigo -> teal
    grad = Image.new("RGBA", (S, S))
    px = grad.load()
    c0, c1 = (32, 38, 104), (10, 132, 138)
    for y in range(S):
        row = y / (2 * S)
        for x in range(S):
            px[x, y] = (*lerp(c0, c1, (x / S + row)), 255)
    img.paste(grad, (0, 0), mask)

    # Soft top-left highlight
    gloss = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(gloss).ellipse((-200, -460, S + 120, 420), fill=(255, 255, 255, 30))
    gloss = gloss.filter(ImageFilter.GaussianBlur(70))
    img.paste(gloss, (0, 0), gloss)

    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # A stack of three "layers": the top one is a document with a folded corner,
    # the two below are shorter — the visual shorthand for "packed tighter".
    cx = S // 2
    sheet_w, sheet_h = 470, 560
    top_y = 210
    # bottom layers (drawn first so the top overlaps them)
    for i, (inset, alpha) in enumerate(((78, 120), (39, 175))):
        y0 = top_y + sheet_h - 40 + (i + 1) * 0
        rounded(d, (cx - sheet_w // 2 + inset, y0, cx + sheet_w // 2 - inset, y0 + 96),
                34, (255, 255, 255, alpha))
    # top sheet
    left, right = cx - sheet_w // 2, cx + sheet_w // 2
    bottom = top_y + sheet_h
    rounded(d, (left, top_y, right, bottom), 52, (255, 255, 255, 255))

    # Cut away the folded corner
    fold = 130
    d.polygon([(right - fold, top_y - 2), (right + 2, top_y - 2), (right + 2, top_y + fold)],
              fill=(0, 0, 0, 0))
    d.polygon([(right - fold, top_y), (right, top_y + fold), (right - fold, top_y + fold)],
              fill=(214, 224, 236, 255))

    # Inner "compress" bars on the sheet
    bar_x0, bar_x1 = left + 92, right - 92
    for i, w in enumerate((0.0, 0.12, 0.30)):
        y = top_y + 200 + i * 92
        x1 = bar_x1 - int((bar_x1 - bar_x0) * w)
        d.rounded_rectangle((bar_x0, y, x1, y + 44), radius=22,
                            fill=(38 + i * 18, 44 + i * 22, 104 + i * 12, 255))

    # Amber down-chevron: "extract / unpack"
    ay = top_y + 470
    d.polygon([(cx - 96, ay - 40), (cx, ay + 46), (cx + 96, ay - 40),
               (cx + 96, ay + 12), (cx, ay + 98), (cx - 96, ay + 12)],
              fill=(255, 199, 87, 255))

    # Drop shadow under the whole stack
    shadow = layer.filter(ImageFilter.GaussianBlur(26))
    shadow.putalpha(shadow.getchannel("A").point(lambda v: int(v * 0.35)))
    img.alpha_composite(shadow, (26, 34))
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
