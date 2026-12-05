#!/usr/bin/env python3
"""为 FPK stage 目录生成「雨压缩」应用图标（动画 WebP，文件名为 .png）。

用法：python3 gen_icon.py <stage-dir> [预览PNG路径]
依赖：Pillow（无需 numpy；渐变用低分辨率逐像素计算后放大）。

原理：fnOS 打包工具只校验图标文件名（ICON.PNG / ICON_256.PNG / icon_64.png /
icon_256.png），不校验图像内容；桌面与应用中心用 <img> 渲染图标，
因此把动画 WebP 写进 .png 文件名即可播放动画（风扇控制应用即采用此方式）。

设计：一滴雨（水滴）里装了一条拉链 —— 「雨」+「压缩」。
  · 背景：靛蓝 → 宝蓝 → 青绿的对角渐变圆角方块，带柔光与暗角；
  · 主体：居中的玻璃质感水滴，内有深色拉链布带与金属齿；
  · 动画：滑块下滑时拉链被拉开（下方布带呈 V 形分开），再滑回闭合；
          背景雨丝斜向飘落，水滴轻微浮动，一道扫光掠过；
  · 整段循环首尾相接，可无限播放。
"""
import math
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter

# 渐变先按 G×G 逐像素算再放大到 W：都是平滑渐变，放大后肉眼无差别，但省掉 numpy 依赖。
G = 128

S = 1024            # 设计坐标系边长（所有坐标都按这个尺寸写）
SS = 2              # 超采样倍数：按 2× 绘制后再缩小，边缘更平滑
W = S * SS
FRAMES = 40         # 动画总帧数
FRAME_MS = 60       # 每帧时长（毫秒），整段循环 2.4 秒

# ---- 水滴几何（设计坐标）----
CX, CY = 512, 600   # 水滴圆肚的圆心
R = 224             # 圆肚半径（比旧版收窄，配合更高的尖顶，高宽比约 1.39）
APEX_Y = 200        # 水滴尖顶的 y
CONE_DEG = 55       # 圆肚与尖顶曲线的相接角（自正上方起算）
ZIP_Y0, ZIP_Y1 = 392, 792   # 拉链上下端
TAPE_W = 46         # 单侧布带宽度（定宽，开口时整条外移）
GAP_MAX = 44        # 开口半宽上限
SLIDER_TOP, SLIDER_BOT = 420, 664   # 滑块行程（最低位时拉环仍落在水滴内）
TAB = 30            # 滑块所在位置两侧不画齿的余量
TOOTH_W, TOOTH_H = 30, 20   # 单颗齿的宽高
TOOTH_PAD = 8       # 齿与布带内缘的间隙（留出深色布带包边）


def P(v):
    """设计坐标 → 画布坐标。"""
    return v * SS


def lerp(a, b, t):
    return tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))


def smooth(t):
    """缓入缓出（0..1）。"""
    return t * t * (3 - 2 * t)


# ------------------------------------------------------------------ 背景
def squircle_mask():
    """圆角方块蒙版（留 24px 透明边距）。"""
    m = Image.new("L", (W, W), 0)
    ImageDraw.Draw(m).rounded_rectangle(
        (P(24), P(24), P(S - 24), P(S - 24)), radius=P(232), fill=255)
    return m


def gradient_image(fn):
    """按 G×G 逐像素调用 fn(u, v) 得到 (r, g, b)，再放大到 W×W 的 RGBA 图。"""
    small = Image.new("RGB", (G, G))
    px = small.load()
    for y in range(G):
        for x in range(G):
            px[x, y] = fn((x + 0.5) / G, (y + 0.5) / G)
    return small.resize((W, W), Image.Resampling.BICUBIC).convert("RGBA")


def mix(a, b, t):
    """两色按 t 混合。"""
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def make_background():
    """靛蓝 → 宝蓝 → 青绿的对角渐变，叠加中心柔光、顶部亮边与底部暗角。"""
    c0, c1, c2 = (26, 22, 86), (43, 96, 255), (20, 206, 196)

    def px(u, v):
        t = min(1.0, max(0.0, u * 0.42 + v * 0.58))
        col = mix(c0, c1, t * 2) if t < 0.5 else mix(c1, c2, t * 2 - 1)
        # 水滴背后的柔光，让主体从背景里「浮」出来
        glow = min(1.0, max(0.0, 1 - math.hypot(u - 0.5, v - 0.50) / 0.52)) ** 2 * 0.26
        col = mix(col, (255, 255, 255), glow)
        # 四角轻微压暗
        vig = min(1.0, math.hypot(u - 0.5, v - 0.5) / 0.72) ** 2 * 0.22
        col = tuple(c * (1 - vig) for c in col)
        # 顶部亮边 + 底部暗边，模拟一点玻璃厚度
        top = min(1.0, max(0.0, 1 - v / 0.30)) ** 2 * 0.10
        bot = min(1.0, max(0.0, (v - 0.80) / 0.20)) ** 2 * 0.16
        col = mix(col, (255, 255, 255), top)
        return tuple(int(round(c * (1 - bot))) for c in col)

    img = gradient_image(px)
    img.putalpha(squircle_mask())
    return img


# ------------------------------------------------------------------ 水滴
def droplet_mask():
    """水滴轮廓：下方圆肚 + 向上收成尖顶的两条三次贝塞尔曲线。

    尖顶处曲线几乎竖直向下起步（两侧微微内凹），再向外弯开，
    到与圆肚相接处切线与圆完全一致 —— 没有折角，也不是直愣愣的切线。
    """
    m = Image.new("L", (W, W), 0)
    d = ImageDraw.Draw(m)
    th = math.radians(CONE_DEG)
    # 相接点（右侧）：自圆心正上方起算 CONE_DEG
    jx, jy = R * math.sin(th), CY - R * math.cos(th)
    # 相接点处圆的切线方向（指向右下）
    tdx, tdy = math.cos(th), math.sin(th)
    k = 0.67 * R
    # 右侧贝塞尔：尖顶 → 相接点
    p0 = (0.0, float(APEX_Y))
    p1 = (10.0, APEX_Y + 0.36 * (jy - APEX_Y))          # 几乎竖直起步 → 尖顶两侧内凹
    p2 = (jx - k * tdx, jy - k * tdy)                   # 沿圆的切线收回 → 与圆肚平滑相接
    p3 = (jx, jy)
    pts = []
    n = 90
    for i in range(n + 1):
        t = i / float(n)
        mt = 1 - t
        x = (mt ** 3 * p0[0] + 3 * mt * mt * t * p1[0]
             + 3 * mt * t * t * p2[0] + t ** 3 * p3[0])
        y = (mt ** 3 * p0[1] + 3 * mt * mt * t * p1[1]
             + 3 * mt * t * t * p2[1] + t ** 3 * p3[1])
        pts.append((x, y))
    # 圆肚：自右侧相接点顺时针绕到底部再到左侧相接点
    a0 = -90 + CONE_DEG
    a1 = 270 - CONE_DEG
    arc = []
    for i in range(n + 1):
        a = math.radians(a0 + (a1 - a0) * i / float(n))
        arc.append((R * math.cos(a), CY + R * math.sin(a)))
    right = [(CX + x, y) for x, y in pts]
    arc = [(CX + x, y) for x, y in arc]
    left = [(CX - x, y) for x, y in reversed(pts)]
    outline = right + arc[1:-1] + left
    d.polygon([(P(x), P(y)) for x, y in outline], fill=255)
    return m


def field_image(fn):
    """按 G×G 逐像素调用 fn(u, v) 得到 0..255 的灰度，再放大到 W×W。"""
    small = Image.new("L", (G, G))
    px = small.load()
    for y in range(G):
        for x in range(G):
            px[x, y] = int(round(255 * min(1.0, max(0.0, fn((x + 0.5) / G, (y + 0.5) / G)))))
    return small.resize((W, W), Image.Resampling.BICUBIC)


def ring_mask(mask, d0, d1):
    """轮廓内侧 d0..d1 深度处的一圈环带（d0=0 表示紧贴轮廓）。"""
    a = mask if d0 <= 0 else mask.filter(ImageFilter.MinFilter(P(d0) + 1))
    b = mask.filter(ImageFilter.MinFilter(P(d1) + 1))
    return ImageChops.subtract(a, b)


def make_droplet():
    """通透的水滴（不含拉链）。

    水与「气泡」的区别在于三件事，缺一件就变成塑料球：
      ① 边缘因折射而压暗 —— 轮廓靠暗边立住，而不是靠一圈白边；
      ② 光被水体聚到光源的对侧 —— 右下一道贴底的亮弧；
      ③ 高光是贴着暗边内侧的一道细亮弧，离轮廓还有一段距离。
    """
    mask = droplet_mask()
    blank = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    top_y, bot_y = APEX_Y, CY + R
    span = float(bot_y - top_y)

    # ---- 水体：自上而下由蓝过渡到浅蓝，光沉在底部 ----
    def px(u, v):
        lv = min(1.0, max(0.0, (v * S - top_y) / span))
        lu = min(1.0, max(-1.0, (u * S - CX) / R))
        t = min(1.0, max(0.0, 0.80 * lv + 0.20 * (lu * 0.5 + 0.5)))
        if t < 0.5:
            col = mix((92, 166, 255), (146, 204, 255), t * 2)
        else:
            col = mix((146, 204, 255), (188, 230, 255), t * 2 - 1)
        return tuple(int(round(c)) for c in col)

    body = gradient_image(px)

    # 光源在左上：左上权重高、右下权重低
    to_light = field_image(
        lambda u, v: min(1.0, max(0.0, ((0.52 - u) * 1.0 + (0.55 - v) * 0.9) * 2.6 + 0.5)))
    to_far = field_image(
        lambda u, v: min(1.0, max(0.0, ((u - 0.48) * 1.0 + (v - 0.52) * 1.2) * 2.6 + 0.5)))

    # ---- 右下聚光：贴底的一道亮弧，向内迅速衰减 ----
    caustic = ring_mask(mask, 0, 46).filter(ImageFilter.GaussianBlur(P(12)))
    caustic = ImageChops.multiply(caustic, to_far)
    glow = Image.new("RGBA", (W, W), (240, 252, 255, 255))
    glow.putalpha(caustic.point(lambda x: int(min(255, x * 1.5) * 0.80)))
    body.alpha_composite(Image.composite(glow, blank, mask))

    # ---- 折射暗边：紧贴轮廓的一圈深靛蓝，左上最重 ----
    edge = ring_mask(mask, 0, 30).filter(ImageFilter.GaussianBlur(P(8)))
    edge = ImageChops.multiply(edge, to_light.point(lambda x: 60 + int(x * 0.76)))
    dark = Image.new("RGBA", (W, W), (16, 48, 168, 255))
    dark.putalpha(edge.point(lambda x: int(min(255, x * 2.0) * 0.82)))
    body.alpha_composite(Image.composite(dark, blank, mask))

    # ---- 贴边高光：与轮廓隔着一圈暗边的一道细亮弧 + 一个小圆点 ----
    # 高光只落在左上腰线以上；尖顶太窄，两侧亮弧会在这里并成一片白，所以向上收掉
    band = ring_mask(mask, 34, 48).filter(ImageFilter.GaussianBlur(P(3.5)))
    band = ImageChops.multiply(band, to_light.point(lambda x: max(0, int((x - 120) * 2.2))))
    upper = field_image(lambda u, v: min(1.0, max(0.0, (v - 0.30) / 0.14)))
    band = ImageChops.multiply(band, upper)
    spec = Image.new("RGBA", (W, W), (255, 255, 255, 255))
    spec.putalpha(band.point(lambda x: int(min(255, x * 2.4) * 0.95)))
    dot = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    ImageDraw.Draw(dot).ellipse(
        (P(CX - 188), P(CY + 29), P(CX - 166), P(CY + 51)), fill=(255, 255, 255, 200))
    dot = dot.filter(ImageFilter.GaussianBlur(P(3.5)))
    body.alpha_composite(Image.composite(spec, blank, mask))
    body.alpha_composite(Image.composite(dot, blank, mask))

    # ---- 最外一圈极细的亮边：让轮廓从背景里跳出来 ----
    rim = ring_mask(mask, 0, 4).filter(ImageFilter.GaussianBlur(P(1.4)))
    rim_rgba = Image.new("RGBA", (W, W), (255, 255, 255, 255))
    rim_rgba.putalpha(rim.point(lambda x: int(x * 0.34)))
    body.alpha_composite(rim_rgba)

    body.putalpha(mask)
    return body, mask


def make_droplet_shadow(mask):
    """水滴投在背景上的柔和阴影。"""
    sh = Image.new("RGBA", (W, W), (8, 12, 58, 0))
    sh.putalpha(mask.filter(ImageFilter.GaussianBlur(P(30))).point(lambda x: int(x * 0.42)))
    out = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    out.alpha_composite(sh, (0, P(28)))
    return out


# ------------------------------------------------------------------ 拉链
def gap_at(y, sy):
    """滑块下方的开口半宽：滑块以上闭合（0），以下逐渐张开成 V 形。"""
    if y <= sy:
        return 0.0
    return min(GAP_MAX, (y - sy) * 0.30)


def zipper_layer(sy):
    """按滑块位置 sy 绘制拉链：两条定宽布带 + 交错金属齿 + 琥珀色滑块与拉环。"""
    layer = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # ---- 布带：左右两条定宽丝带，滑块以下整条向外让开，露出中间的空隙 ----
    ys = list(range(ZIP_Y0, ZIP_Y1 + 1, 4))
    tape = (24, 34, 92, 255)
    for side in (-1, 1):
        inner = [(CX + side * gap_at(y, sy), y) for y in ys]
        outer = [(CX + side * (gap_at(y, sy) + TAPE_W), y) for y in reversed(ys)]
        d.polygon([(P(x), P(y)) for x, y in inner + outer], fill=tape)
    # 两端收成圆头
    d.ellipse((P(CX - TAPE_W), P(ZIP_Y0 - TAPE_W / 2),
               P(CX + TAPE_W), P(ZIP_Y0 + TAPE_W / 2)), fill=tape)
    d.ellipse((P(CX - TAPE_W), P(ZIP_Y1 - TAPE_W / 2),
               P(CX + TAPE_W), P(ZIP_Y1 + TAPE_W / 2)), fill=tape)

    # ---- 齿：左右交错，闭合处相互咬合，张开处贴着自己的布带外移 ----
    i = 0
    y = ZIP_Y0 + 30
    while y < ZIP_Y1 - 18:
        if abs(y - sy) > TAB:
            side = -1 if i % 2 == 0 else 1
            gap = gap_at(y, sy)
            xc = CX + side * (gap + TOOTH_PAD + TOOTH_W / 2.0)
            fill = (242, 247, 255, 255) if side < 0 else (206, 222, 248, 255)
            d.rounded_rectangle(
                (P(xc - TOOTH_W / 2), P(y - TOOTH_H / 2),
                 P(xc + TOOTH_W / 2), P(y + TOOTH_H / 2)),
                radius=P(7), fill=fill)
        y += 34
        i += 1

    # ---- 滑块：琥珀金，带拉片与拉环 ----
    sl = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sl)
    # 拉环（在滑块下方，垂下来）
    sd.ellipse((P(CX - 30), P(sy + 70), P(CX + 30), P(sy + 130)),
               outline=(244, 158, 30, 255), width=P(14))
    # 拉片
    sd.rounded_rectangle((P(CX - 15), P(sy + 30), P(CX + 15), P(sy + 92)),
                         radius=P(10), fill=(226, 140, 24, 255))
    # 滑块主体：下层深色 + 上层亮面
    sd.rounded_rectangle((P(CX - 54), P(sy - 46), P(CX + 54), P(sy + 46)),
                         radius=P(22), fill=(238, 150, 26, 255))
    sd.rounded_rectangle((P(CX - 46), P(sy - 38), P(CX + 46), P(sy + 10)),
                         radius=P(17), fill=(255, 204, 84, 255))
    # 滑块顶部的一道高光
    sd.rounded_rectangle((P(CX - 34), P(sy - 30), P(CX + 34), P(sy - 20)),
                         radius=P(5), fill=(255, 236, 170, 255))
    # 滑块投影
    sh = sl.filter(ImageFilter.GaussianBlur(P(10)))
    sh.putalpha(sh.getchannel("A").point(lambda x: int(x * 0.40)))
    layer.alpha_composite(sh, (0, P(8)))
    layer.alpha_composite(sl)
    return layer


# ------------------------------------------------------------------ 雨丝
# (x, 起始 y, 长度, 每循环下落圈数, 不透明度)
RAIN = [
    (150, 40, 120, 1, 92), (262, 520, 84, 2, 70), (356, 240, 110, 1, 84),
    (452, 780, 76, 2, 64), (618, 130, 104, 1, 80), (716, 620, 120, 2, 72),
    (806, 330, 92, 1, 90), (890, 820, 100, 2, 66), (96, 700, 80, 2, 60),
]
RAIN_WRAP = S + 300      # 雨丝循环下落的总行程
RAIN_SLANT = 0.22        # 雨丝倾斜量


def rain_layer(t):
    """斜向下落的雨丝；每条在整段循环里恰好绕整数圈，首尾相接。"""
    layer = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for x, y0, length, loops, alpha in RAIN:
        y = (y0 + t * loops * RAIN_WRAP) % RAIN_WRAP - 150
        x1, y1 = x - length * RAIN_SLANT, y + length
        col = (255, 255, 255, alpha)
        d.line((P(x), P(y), P(x1), P(y1)), fill=col, width=P(9))
        r = 4.5
        d.ellipse((P(x - r), P(y - r), P(x + r), P(y + r)), fill=col)
        d.ellipse((P(x1 - r), P(y1 - r), P(x1 + r), P(y1 + r)), fill=col)
    return layer.filter(ImageFilter.GaussianBlur(P(2.2)))


# ------------------------------------------------------------------ 扫光
def sweep_layer(t):
    """一道半透明斜带从左掠到右，缓慢扫过整段循环的前 70%。"""
    span = 0.70
    if t <= 0.0 or t >= span:
        return None
    band = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    bx = -620 + (t / span) * 1900
    ImageDraw.Draw(band).polygon(
        [(P(bx), P(-200)), (P(bx + 170), P(-200)),
         (P(bx + 800), P(S + 200)), (P(bx + 630), P(S + 200))],
        fill=(255, 255, 255, 48))
    return band.filter(ImageFilter.GaussianBlur(P(26)))


# ------------------------------------------------------------------ 组帧
def build_frame(t, bg, drop, shadow, sq, dmask):
    """渲染单帧。t: 循环进度 0..1。"""
    # 滑块：先下滑拉开、再滑回闭合（三角波 + 缓动）
    slide = 1.0 - abs(2.0 * t - 1.0)
    sy = SLIDER_TOP + smooth(slide) * (SLIDER_BOT - SLIDER_TOP)
    # 水滴轻微上下浮动（整数周期，首尾相接）
    bob = int(round(7 * math.sin(2 * math.pi * t)))

    frame = bg.copy()
    frame.alpha_composite(rain_layer(t))
    frame.alpha_composite(shadow, (0, P(bob)))
    frame.alpha_composite(drop, (0, P(bob)))
    zip_ = zipper_layer(sy)
    # 拉链裁进（水滴随浮动偏移后的）轮廓内，任何位置都不会画到水滴外面
    clip = ImageChops.offset(dmask, 0, P(bob))
    zip_.putalpha(ImageChops.multiply(zip_.getchannel("A"), clip))
    frame.alpha_composite(zip_)
    sw = sweep_layer(t)
    if sw is not None:
        frame.alpha_composite(sw)
    frame.putalpha(ImageChops.multiply(frame.getchannel("A"), sq))
    return frame


def build_frames():
    bg = make_background()
    drop, dmask = make_droplet()
    shadow = make_droplet_shadow(dmask)
    sq = squircle_mask()
    frames = []
    for i in range(FRAMES):
        t = i / float(FRAMES)
        frames.append(build_frame(t, bg, drop, shadow, sq, dmask).resize(
            (S, S), Image.Resampling.LANCZOS))
    return frames


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: gen_icon.py <stage-dir> [preview.png]")
    stage = sys.argv[1]
    frames = build_frames()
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
        resized = [f.resize((size, size), Image.Resampling.LANCZOS) for f in frames]
        # 关键：显式指定 format='WEBP'，让动画 WebP 写进 .png 文件名
        resized[0].save(path, format="WEBP", save_all=True,
                        append_images=resized[1:], duration=FRAME_MS,
                        loop=0, quality=82, method=5)
        os.chmod(path, 0o644)
        print("wrote", path, "(%d frames, %dx%d)" % (FRAMES, size, size))

    if len(sys.argv) > 2:
        # 预览：把整段动画均匀抽 6 帧拼成一张图，方便一眼看出动效
        preview = sys.argv[2]
        os.makedirs(os.path.dirname(preview) or ".", exist_ok=True)
        picks = [frames[int(round(i * FRAMES / 6.0)) % FRAMES] for i in range(6)]
        cell = 320
        sheet = Image.new("RGBA", (cell * 3, cell * 2), (0, 0, 0, 0))
        for n, f in enumerate(picks):
            sheet.alpha_composite(f.resize((cell, cell), Image.Resampling.LANCZOS),
                                  ((n % 3) * cell, (n // 3) * cell))
        sheet.save(preview)
        print("wrote", preview)


if __name__ == "__main__":
    main()
