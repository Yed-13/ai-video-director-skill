#!/usr/bin/env python3
"""通用特效合成库：把"光"合进实拍或生成的底片里。依赖 numpy、Pillow，读写视频用 ffmpeg。
做法见 references/fx.md。核心思路：光是加上去的亮度（多层高斯），不是不透明的白线；光要照到人（light_on），
人前人后分层（粒子、光环被身体挡住），离画框太近不描。

用法（按帧合成，t 是秒）：

    import sys; sys.path.insert(0, '<skill>/scripts'); import fxlib as fx
    fx.configure(1080, 1920, fps=24)                 # 放大到 1440x2560 时改这里，所有像素尺寸自动乘 K
    P = fx.make_particles(80, seed=3)
    with fx.Writer('out.mp4', fps=24) as w:
        for i, frame in enumerate(fx.read_frames('plate.mp4')):   # uint8 RGB → 自动转 0–1 float
            t = i / 24; img = fx.f32(frame)
            m = person_mask_for(i)                    # 0–1 人物蒙版，自己提供（分割模型 / 抠像）
            img = fx.dof_clean(img, m, sigma=6 * fx.out_cubic(t / 0.5), dark=0.25)
            img = fx.light_on(img, fx.ellipse(540, 700, 220, 300), fx.SYSTEM, k=0.18 * fx.pulse(t, 0.3, 1.5))
            img = fx.rim_glow(img, m, fx.SYSTEM, a=0.6)
            img = fx.particles(img, P, t, fx.SYSTEM, mask=m)
            w.write(img)

函数一览：
  缓动   clamp lin out_cubic in_cubic out_expo out_back inout pulse smoothstep
  光     blur glow bloom add_glow light_on ellipse rim_glow eye_glints lights_off
  景深   dof_clean desat
  粒子   make_particles particles burst orbit filaments
  形变   remap ripple shake_at
  合成   comp_rgba（Blender 等渲染出来的透明 PNG 层，按加光叠）
  读写   read_frames read_png Writer
颜色语义（可改）：SYSTEM 系统 / 正面，DANGER 对手 / 危险，UPGRADE 升级 / 奖励。
"""
import math
import subprocess

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

W, H, FPS, K = 1080, 1920, 24, 1.0
YY = XX = None
SYSTEM = np.array([0.47, 0.90, 0.75], np.float32)
DANGER = np.array([1.0, 0.24, 0.20], np.float32)
UPGRADE = np.array([1.0, 0.85, 0.50], np.float32)
WHITE = np.array([1.0, 1.0, 1.0], np.float32)


def configure(w, h, fps=24, design_w=1080):
    """设定合成尺寸。所有半径、线宽、模糊都按 design_w 宽设计，换尺寸时乘 K=w/design_w。"""
    global W, H, FPS, K, YY, XX
    W, H, FPS, K = int(w), int(h), fps, w / design_w
    YY, XX = np.mgrid[0:H, 0:W].astype(np.float32)


configure(W, H)


# ---------------- 缓动 ----------------
def clamp(x, a=0.0, b=1.0): return max(a, min(b, x))
def lin(a, b, x): return clamp((x - a) / (b - a)) if b != a else float(x >= b)
def out_cubic(x): x = clamp(x); return 1 - (1 - x) ** 3
def in_cubic(x): x = clamp(x); return x ** 3
def out_expo(x): x = clamp(x); return 1.0 if x >= 1 else 1 - 2 ** (-10 * x)
def out_back(x, s=1.9): x = clamp(x) - 1; return 1 + (s + 1) * x ** 3 + s * x ** 2   # 冲过头再回弹
def inout(x): x = clamp(x); return x * x * (3 - 2 * x)
def pulse(t, t0, d): return math.sin(math.pi * clamp((t - t0) / d)) if t0 <= t <= t0 + d else 0.0
def smoothstep(a, b, x): x = np.clip((x - a) / (b - a), 0, 1); return x * x * (3 - 2 * x)
def f32(frame): return np.asarray(frame, np.float32) / 255.0


# ---------------- 模糊与光 ----------------
def _box(a, r, axis):
    a = np.moveaxis(a, axis, 0)
    p = np.concatenate([np.repeat(a[:1], r + 1, 0), a, np.repeat(a[-1:], r, 0)], 0)
    c = np.cumsum(p, 0, dtype=np.float64)
    return np.moveaxis(((c[2 * r + 1:] - c[:-2 * r - 1]) / (2 * r + 1)).astype(np.float32), 0, axis)


def blur(a, sigma):
    """高斯模糊近似（三次盒式模糊），sigma 是设计像素，内部乘 K。纯 numpy，耗时与半径无关。"""
    s = sigma * K
    if s < 0.3: return a
    r = max(1, int(round((math.sqrt(4 * s * s + 1) - 1) / 2)))
    out = np.asarray(a, np.float32)
    for _ in range(3):
        out = _box(_box(out, r, 0), r, 1)
    return out


def glow(mask, sigmas=((6, 0.9), (22, 0.6), (60, 0.4))):
    """多层高斯：近处锐、远处柔。单层高斯看起来像糊，三层叠才像光。"""
    return sum(blur(mask, s) * w for s, w in sigmas)


def add_glow(rgb, mask, col, a=1.0, body=0.0, sigmas=((4, 0.7), (14, 0.45), (40, 0.25))):
    """把一个 0–1 发光体蒙版按加光叠到画面上。body 是本体亮度（0 = 只有光晕，没有白芯）。"""
    m = mask * a
    out = rgb + glow(m, sigmas)[..., None] * col
    if body > 0: out = out + (m * body)[..., None] * (col * 0.6 + WHITE * 0.4)
    return out


def bloom(rgb, thr=0.75, amt=0.8):
    lum = rgb.mean(2); hi = np.clip((lum - thr) / (1 - thr + 1e-6), 0, 1)[..., None] * rgb
    return rgb + amt * glow(hi, ((8, 0.6), (30, 0.5), (80, 0.35)))


def ellipse(cx, cy, rx, ry):
    """柔和的椭圆光区（高斯衰减），坐标是当前像素。"""
    return np.exp(-(((XX - cx) / rx) ** 2 + ((YY - cy) / ry) ** 2)).astype(np.float32)


def light_on(rgb, field, col, k=0.2, floor=0.45):
    """光照到东西上：加的亮度跟被照物的亮度成正比（亮衣服亮得多，黑头发亮得少），floor 保证暗部也被染色。
    field 是 0–1 的光区（ellipse、蒙版、或特效本身 blur 后的样子）。这是"真光照到人"和"贴一层光"的区别。"""
    return rgb + (field * k)[..., None] * col * (floor + rgb)


def rim_glow(rgb, m, col, a=0.6, frame_margin=20):
    """人物轮廓外的柔光：离轮廓 1–2 px 最亮、往外渐淡，身体内为 0；没有白芯；离画框 frame_margin px 内不描。
    a 上限 0.7。m 是 0–1 人物蒙版。"""
    mb = m > 0.5
    d = _dist_outside(mb)
    rim = np.maximum(np.exp(-((d - 1.5 * K) / (1.6 * K)) ** 2),
                     0.55 * np.exp(-np.maximum(d - 1.5 * K, 0) / (6 * K)) + 0.30 * np.exp(-np.maximum(d - 1.5 * K, 0) / (22 * K)))
    rim = blur(rim * (~mb), 0.8) * (1 - m)
    fd = np.minimum(np.minimum(XX, W - 1 - XX), np.minimum(YY, H - 1 - YY))
    rim = rim * smoothstep(frame_margin * K, 2 * frame_margin * K, fd)
    al = np.clip(rim * min(a, 0.7), 0, 1)[..., None]
    return rgb * (1 - al) + al * col + glow(rim * a * 0.3, ((10, 0.5),))[..., None] * col


def _dist_outside(mb, maxd=80):
    """到蒙版的近似距离（迭代膨胀，上限 maxd 设计像素）。"""
    d = np.full(mb.shape, 1e4, np.float32); cur = mb.copy(); step = max(1, int(K))
    for i in range(0, int(maxd * K) + 1, step):
        d[cur & (d > 1e3)] = i
        nxt = cur.copy()
        nxt[1:] |= cur[:-1]; nxt[:-1] |= cur[1:]; nxt[:, 1:] |= cur[:, :-1]; nxt[:, :-1] |= cur[:, 1:]
        for _ in range(step - 1):
            c2 = nxt.copy(); c2[1:] |= nxt[:-1]; c2[:-1] |= nxt[1:]; c2[:, 1:] |= nxt[:, :-1]; c2[:, :-1] |= nxt[:, 1:]; nxt = c2
        cur = nxt
    d[mb] = 0
    return d


def eye_glints(rgb, eyes, level, col, size=(8, 5), offset=(-4, -3)):
    """眼睛里映出界面：每只眼一个小圆角亮块，偏向光源那侧。eyes 是逐帧跟踪到的 [(x, y), ...]。"""
    if level <= 0: return rgb
    L = Image.new('L', (W, H)); d = ImageDraw.Draw(L)
    for ex, ey in eyes:
        x0, y0 = ex + offset[0] * K, ey + offset[1] * K
        d.rounded_rectangle([x0, y0, x0 + size[0] * K, y0 + size[1] * K], radius=2 * K, fill=255)
    m = blur(np.asarray(L, np.float32) / 255, 0.9) * level
    return rgb + (m * 0.95)[..., None] * (WHITE * 0.6 + col * 0.4) + glow(m, ((2, 0.5), (6, 0.25)))[..., None] * col


def lights_off(rgb, pools, t, times, flicker=True):
    """一排排灯熄灭：pools = [(ellipse 光区, 熄后压暗量), ...]（从远到近），times = 每排熄灭时刻。
    熄灭前回闪一帧；压的是"这盏灯照亮的那一团"，没有硬边。"""
    lit = np.ones((H, W), np.float32)
    for (field, amt), t0 in zip(pools, times):
        v = t - t0
        if v < 0: continue
        a = amt * (0.3 if flicker and int(v * FPS) == 1 else 1.0)
        lit *= 1 - a * field
    return rgb * lit[..., None]


# ---------------- 景深 ----------------
def desat(rgb, k):
    g = rgb @ np.array([0.299, 0.587, 0.114], np.float32)
    return rgb * (1 - k) + g[..., None] * k


def dof_clean(rgb, m, sigma, dark=0.0, desat_k=0.0, grow=9):
    """背景虚化、压暗、去色，人物不动。先把人物挖掉再做归一化模糊，人物的浅色不会糊到背景上形成一圈亮边。"""
    if sigma * K <= 0.3 and dark <= 0.01 and desat_k <= 0.01: return rgb
    hole = np.asarray(Image.fromarray(((m > 0.5) * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(int(grow * K) | 1)), np.float32) / 255
    keep = 1 - hole
    bg = blur(rgb * keep[..., None], sigma) / np.maximum(blur(keep, sigma), 1e-3)[..., None]
    if desat_k > 0: bg = desat(bg, desat_k)
    bg = bg * (1 - dark); M = m[..., None]
    return rgb * M + bg * (1 - M)


# ---------------- 粒子 ----------------
def make_particles(n, seed, x=(0, 1), y=(0, 1), z=(0.15, 1.0)):
    """x、y 是画面比例；z 是深度（大 = 近）。"""
    rng = np.random.default_rng(seed)
    return [dict(x=rng.uniform(*x) * W, y=rng.uniform(*y) * H, z=rng.uniform(*z), ph=rng.uniform(0, 6.28),
                 f=rng.uniform(5, 11), r=rng.uniform(0.6, 1.4), d0=rng.uniform(0, 0.25)) for _ in range(n)]


def _canvas(): im = Image.new('L', (W, H)); return im, ImageDraw.Draw(im)
def _arr(im): return np.asarray(im, np.float32) / 255


def particles(rgb, P, t, col, a=1.0, speed=1.0, mask=None, behind=0.5):
    """上升的浮尘 / 光粒：近层大、清楚、快；远层小、虚、慢；各自闪烁、带短拖尾。
    给了 mask 时，远层（z<behind）被人物挡住。"""
    imn, dn = _canvas(); imf, df = _canvas()
    for p in P:
        sp = (60 + 260 * p['z']) * speed * K; yy = (p['y'] - sp * t) % (H * 1.1)
        tw = 0.45 + 0.55 * (0.5 + 0.5 * math.sin(p['ph'] + t * p['f']))
        d = df if p['z'] < behind else dn
        d.line([(p['x'], yy), (p['x'], yy + sp / FPS * 0.5)], fill=int(255 * tw * (0.4 + 0.6 * p['z'])), width=max(1, int((2 + 8 * p['z']) * K)))
    near, far = _arr(imn), blur(_arr(imf), 5) * 0.9
    if mask is not None: far = far * (1 - mask)
    near = blur(near, 1.2) + glow(near, ((6, 0.4),))
    return rgb + ((near + far) * a)[..., None] * col


def burst(rgb, P, t, cx, cy, col, a=1.0, speed=900, life=0.9, grav=500):
    """从一点炸开：减速、重力、拖尾、渐隐，近大远小。t 是炸开后的秒数。"""
    if t < 0 or t > life: return rgb
    im, d = _canvas(); k = 1 - t / life
    for p in P:
        v = speed * K * (0.35 + 0.65 * p['z']) * p['r']; tt = (1 - math.exp(-3 * t)) / 3; t2 = max(0, tt - 0.012)
        x, y = cx + math.cos(p['ph']) * v * tt, cy + math.sin(p['ph']) * v * tt + 0.5 * grav * K * t * t
        x2, y2 = cx + math.cos(p['ph']) * v * t2, cy + math.sin(p['ph']) * v * t2 + 0.5 * grav * K * max(0, t - 0.03) ** 2
        tw = 0.5 + 0.5 * math.sin(p['ph'] * 3 + t * p['f'] * 2)
        d.line([(x2, y2), (x, y)], fill=int(255 * (0.5 + 0.5 * tw) * k * (0.4 + 0.6 * p['z'])), width=max(1, int((1 + 5 * p['z']) * K)))
    L = _arr(im)
    return rgb + (blur(L, 1.0) + glow(L, ((5, 0.6), (16, 0.35))))[..., None] * col * a


def orbit(rgb, P, t, cx, cy, col, mask=None, life=1.1, rise=0.24, radius=300, a=1.0):
    """粒子绕人螺旋上升：身前半圈清楚，身后半圈虚并被人物挡住（mask）。rise 是上升高度占画高的比例。
    注意 cy 选在胸口以下，别让粒子横扫过脸。"""
    if t > life: return rgb
    imf, df = _canvas(); imb, db = _canvas()
    for p in P:
        s = clamp((t - p['d0']) / 0.8)
        if s <= 0: continue
        ang = p['ph'] + s * 2 * math.pi * 1.1; rad = (90 + (radius + 120 * p['r']) * out_cubic(min(1, s * 2.5))) * K
        up = lambda u: cy - u * H * rise * (0.7 + 0.3 * p['z'])
        x, y = cx + math.cos(ang) * rad, up(s) + math.sin(ang) * 40 * K
        x2, y2 = cx + math.cos(ang - 0.13) * rad, up(max(0, s - 0.02)) + math.sin(ang - 0.13) * 40 * K
        front = math.sin(ang) > 0; b = (1 - clamp((t - 0.7) / (life - 0.7))) * (0.5 + 0.5 * p['z'])
        (df if front else db).line([(x2, y2), (x, y)], fill=int(255 * b * (0.75 if front else 1.0)),
                                   width=max(1, int((1 + 4 * p['z'] * (1.3 if front else 0.7)) * K)))
    fr, bk = _arr(imf), blur(_arr(imb), 3)
    if mask is not None: bk = bk * (1 - mask * 0.9)
    return rgb + (fr * 0.6 * a)[..., None] * (col * 0.6 + WHITE * 0.4) + glow((fr + bk * 0.7) * a, ((3, 0.8), (12, 0.5), (34, 0.3)))[..., None] * col


def filaments(rgb, src, dsts, t, col, n=24, seed=5, spread=170, mask=None, a=1.0):
    """光丝：从 src 沿三次贝塞尔流向 dsts 里的点，亮头 + 渐隐拖尾。近层清楚、在身体表面；远层虚、只在身体里（像皮下流光）。
    t 是开始后的秒数；整段约 0.9 s。"""
    rng = np.random.default_rng(seed)
    imn, dn = _canvas(); imf, df = _canvas(); imh, dh = _canvas()
    for i in range(n):
        tx, ty = dsts[i % len(dsts)]; tx += rng.normal(0, 30 * K); ty += rng.normal(0, 30 * K)
        sx, sy = src[0] + rng.normal(0, 14 * K), src[1] + rng.normal(0, 10 * K)
        c1 = (sx + rng.normal(0, spread * K), sy + (ty - sy) * rng.uniform(0.2, 0.4))
        c2 = (tx + rng.normal(0, spread * 0.8 * K), sy + (ty - sy) * rng.uniform(0.6, 0.85))
        d0, dur, z, w, tail = rng.uniform(0, 0.38), rng.uniform(0.32, 0.5), rng.uniform(0.15, 1.0), rng.uniform(1.2, 3.2), rng.uniform(0.25, 0.5)
        u = (t - d0) / dur
        if u <= 0 or u > 1 + tail: continue
        e = in_cubic(min(u, 1)) * 0.5 + min(u, 1) * 0.5; fade = 1 - clamp((u - 1) / tail)
        s = np.linspace(max(0, e - tail), e, 18); b0, b1, b2, b3 = (1 - s) ** 3, 3 * (1 - s) ** 2 * s, 3 * (1 - s) * s * s, s ** 3
        xs = b0 * sx + b1 * c1[0] + b2 * c2[0] + b3 * tx; ys = b0 * sy + b1 * c1[1] + b2 * c2[1] + b3 * ty
        d = dn if z > 0.5 else df
        for k in range(17):
            d.line([(xs[k], ys[k]), (xs[k + 1], ys[k + 1])], fill=int(255 * (0.15 + 0.85 * k / 17) * fade * (0.5 + 0.5 * z)),
                   width=max(1, int(w * (0.6 + 0.6 * z) * K)))
        if u <= 1:
            r = (2 + 4 * z) * K; dh.ellipse([xs[-1] - r, ys[-1] - r, xs[-1] + r, ys[-1] + r], fill=int(255 * fade))
    near, far, heads = _arr(imn), blur(_arr(imf), 4.5), _arr(imh)
    if mask is not None: far = far * (0.25 + 0.75 * mask); near = near * (0.55 + 0.45 * mask)
    return rgb + (near * 0.7 * a)[..., None] * (col * 0.6 + WHITE * 0.4) \
        + glow((near + far * 0.8) * a, ((3, 0.7), (12, 0.5), (36, 0.3)))[..., None] * col \
        + glow(heads * a, ((3, 1.0), (10, 0.7), (28, 0.35)))[..., None] * (col * 0.4 + WHITE * 0.6)


# ---------------- 形变 ----------------
def remap(img, mx, my):
    """双线性取样：输出 (y, x) 取输入的 (my, mx)。"""
    mx = np.clip(mx, 0, img.shape[1] - 1.001); my = np.clip(my, 0, img.shape[0] - 1.001)
    x0, y0 = mx.astype(np.int32), my.astype(np.int32); fx, fy = (mx - x0)[..., None], (my - y0)[..., None]
    a, b, c, d = img[y0, x0], img[y0, x0 + 1], img[y0 + 1, x0], img[y0 + 1, x0 + 1]
    return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy


def ripple(rgb, cx, cy, r, col, width=60, amp=18, a=1.0, ring=0.4):
    """冲击波：一圈空气扭曲 + 很淡的光环。r 是当前半径（像素），用 out_cubic 推出去。"""
    w = width * K; d = np.hypot(XX - cx, YY - cy) + 1e-3; prof = np.exp(-((d - r) / w) ** 2)
    off = amp * K * a * prof * np.sin((d - r) / w * 3.0)
    out = remap(rgb, XX + (XX - cx) / d * off, YY + (YY - cy) / d * off)
    rg = np.exp(-((d - r) / (w * 0.18)) ** 2) * a * ring
    return out + glow(rg, ((8, 0.6), (26, 0.4)))[..., None] * col


SHAKE = [(14, -9), (-11, 7), (8, -4), (-4, 3)]
def shake_at(t, t0, amp=1.0):
    """只在最重的一下用：3–4 帧，衰减。返回 (dx, dy) 像素。"""
    k = int(math.floor((t - t0) * FPS + 1e-6))
    return (SHAKE[k][0] * amp * K, SHAKE[k][1] * amp * K) if 0 <= k < len(SHAKE) else (0, 0)


# ---------------- 合成渲染层 ----------------
def read_png(path):
    """读 PNG（含 16 位）→ float RGB 或 RGBA，0–1，缩放到当前尺寸。"""
    im = Image.open(path)
    if im.mode in ('I;16', 'I;16B', 'I'): im = im.point(lambda v: v / 256).convert('L')
    im = im.convert('RGBA') if 'A' in im.getbands() else im.convert('RGB')
    if im.size != (W, H): im = im.resize((W, H), Image.LANCZOS)
    return np.asarray(im, np.float32) / 255


def comp_rgba(img, layer, col, a=1.0, glass=0.35, soft=0.0):
    """合成透明底的发光层（Blender 全息面板、3D 字等）：glass 让半透明面板挡掉一点后面的光；
    本体按加光叠，再按自身亮度加辉光。soft 是离镜头近的层的轻微虚焦。"""
    rgb, al = layer[..., :3] * layer[..., 3:4], layer[..., 3]
    if soft: rgb, al = blur(rgb, soft), blur(al, soft)
    img = img * (1 - glass * a * al[..., None])
    return img + rgb * a + glow(rgb.max(2) * a, ((4, 0.6), (16, 0.4), (48, 0.25)))[..., None] * col


# ---------------- 读写 ----------------
def read_frames(path, w=None, h=None, vf=None):
    """逐帧读视频（uint8 RGB），默认缩放到当前合成尺寸。未标色彩空间的源先按 BT.601 → 709 转。"""
    w, h = w or W, h or H
    f = vf or f'scale={w}:{h}:flags=lanczos:in_color_matrix=bt601:out_color_matrix=bt709'
    p = subprocess.Popen(['ffmpeg', '-v', 'error', '-i', path, '-vf', f, '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], stdout=subprocess.PIPE)
    n = w * h * 3
    while True:
        b = p.stdout.read(n)
        if len(b) < n: break
        yield np.frombuffer(b, np.uint8).reshape(h, w, 3)
    p.wait()


class Writer:
    """一个 ffmpeg 编码进程，逐帧写 float 0–1 RGB。中间版用 crf 12–16；交付另做。"""
    def __init__(self, path, fps=None, crf=14, audio=None):
        cmd = ['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{W}x{H}', '-r', str(fps or FPS), '-i', '-']
        if audio: cmd += ['-i', audio, '-map', '0:v', '-map', '1:a', '-c:a', 'aac', '-b:a', '256k', '-shortest']
        cmd += ['-c:v', 'libx264', '-crf', str(crf), '-pix_fmt', 'yuv420p', '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', path]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    def write(self, img): self.p.stdin.write((np.clip(img, 0, 1) * 255 + 0.5).astype(np.uint8).tobytes())
    def __enter__(self): return self
    def __exit__(self, *e): self.p.stdin.close(); self.p.wait()
