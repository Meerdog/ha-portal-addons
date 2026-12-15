"""Turn an image model's "pixel art" picture into a true sprite for the frame.

Image models draw pixel art as a big picture of pretend pixels: a few hundred
real pixels for each LED, soft edges, colours that drift, and a background that
is only roughly the colour asked for. This shrinks such a picture onto an exact
grid (one pixel = one LED), with:

- the background (asked for as flat magenta) keyed out to full transparency;
- the subject cropped and fitted inside the asked-for width x height;
- each LED taking the colour most of its patch shows (a vote, not an average,
  so edges stay hard and no in-between colours appear);
- a small palette: the picture's own N main colours, or a palette given;
- colours too dark to light an LED lifted to a dim visible level;
- lone stray pixels removed.

Only Pillow is used (the add-on has no numpy).
"""
import io

from PIL import Image, ImageChops, ImageFilter

KEY_TOLERANCE = 90        # sum of |dR|+|dG|+|dB| from the background colour still counted as background
CELL_INNER = 0.15         # ignore this share of each patch's edge when voting (pretend pixels bleed)


def _hex(c):
    return "#%02x%02x%02x" % tuple(c[:3])


def parse_colour(text):
    t = str(text).strip().lstrip("#")
    if len(t) == 3:
        t = "".join(ch * 2 for ch in t)
    if len(t) != 6:
        raise ValueError(f"not a colour: {text!r}")
    return tuple(int(t[i:i + 2], 16) for i in (0, 2, 4))


def background_colour(im):
    """The colour most of the picture's border has (the model's 'flat' background)."""
    w, h = im.size
    px = im.load()
    step = max(1, min(w, h) // 200)
    edge = []
    for x in range(0, w, step):
        edge += [px[x, 0], px[x, 1], px[x, h - 1], px[x, h - 2]]
    for y in range(0, h, step):
        edge += [px[0, y], px[1, y], px[w - 1, y], px[w - 2, y]]
    buckets = {}
    for c in edge:
        k = (c[0] >> 4, c[1] >> 4, c[2] >> 4)
        buckets.setdefault(k, []).append(c)
    best = max(buckets.values(), key=len)
    n = len(best)
    return tuple(sum(c[i] for c in best) // n for i in range(3)), n / len(edge)


def key_mask(im, bg, tolerance=KEY_TOLERANCE):
    """L image: 255 where the subject is, 0 where the background is."""
    diff = ImageChops.difference(im, Image.new("RGB", im.size, bg))
    r, g, b = diff.split()
    total = ImageChops.add(ImageChops.add(r.point(lambda v: v // 3), g.point(lambda v: v // 3)),
                           b.point(lambda v: v // 3))      # (dR+dG+dB)/3, 0..255
    mask = total.point(lambda v: 255 if v * 3 > tolerance else 0)
    # pinkish fringe: a blend of magenta and the subject, where red AND blue both stand well above
    # green. (Before 0.9.30 this used the average of red and blue, which also caught pure bright
    # red, so a cardinal's or tanager's red body was keyed out as background.)
    if bg[0] > 180 and bg[2] > 180 and bg[1] < 90:
        rr, gg, bb = im.split()
        fringe = ImageChops.subtract(ImageChops.darker(rr, bb), gg)   # min(R, B) - G
        fringe = fringe.point(lambda v: 255 if v > 80 else 0)
        mask = ImageChops.subtract(mask, fringe)
    # drop specks (JPEG noise, stray marks) before finding the subject's box
    return mask.filter(ImageFilter.MedianFilter(3))


def fit_box(bbox, width, height, align="center"):
    """Where the subject's box goes on the grid: (scale in LEDs per source pixel, x0, y0, w, h)."""
    x0, y0, x1, y1 = bbox
    bw, bh = x1 - x0, y1 - y0
    s = min(width / bw, height / bh)
    w = max(1, min(width, round(bw * s)))
    h = max(1, min(height, round(bh * s)))
    ox = (width - w) // 2
    if align == "bottom":
        oy = height - h
    elif align == "top":
        oy = 0
    else:
        oy = (height - h) // 2
    return s, ox, oy, w, h


def palette_image(colours):
    pal = []
    for c in colours:
        pal += list(c)
    pal += pal[-3:] * (256 - len(colours))
    p = Image.new("P", (1, 1))
    p.putpalette(pal)
    return p


def main_colours(cells, colours, merge=28):
    """Up to `colours` colours for these LED colours: near-identical ones merged first
    (most-used wins), then, if still too many, a median cut of what's left."""
    count = {}
    for c in cells:
        count[c] = count.get(c, 0) + 1
    kept = []          # [colour, uses]
    for c, n in sorted(count.items(), key=lambda kv: -kv[1]):
        for k in kept:
            q = k[0]
            if abs(q[0] - c[0]) + abs(q[1] - c[1]) + abs(q[2] - c[2]) <= merge:
                k[1] += n
                break
        else:
            kept.append([c, n])
    colours = max(1, min(256, int(colours)))
    if len(kept) <= colours:
        return [tuple(k[0]) for k in kept]
    strip = Image.new("RGB", (sum(k[1] for k in kept), 1))
    data = []
    for c, n in kept:
        data += [c] * n
    strip.putdata(data)
    q = strip.quantize(colors=colours, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    p = q.getpalette()[:3 * colours]
    return [tuple(p[i:i + 3]) for i in range(0, len(p), 3)]


def lift_dark(c, min_level):
    """An LED shows colours below about 20 as off; lift dark colours to a dim visible shade."""
    if not min_level:
        return tuple(c)
    m = max(c)
    if m >= min_level:
        return tuple(c)
    if m == 0:
        return (min_level, min_level, min_level)
    k = min_level / m
    return tuple(min(255, round(v * k)) for v in c)


def fit(raw, width, height, colours=16, palette=None, align="center", min_level=32,
        despeckle=True, threshold=0.5, tolerance=KEY_TOLERANCE):
    """raw: image bytes or a PIL image. Returns (RGBA sprite, report dict)."""
    im = raw if isinstance(raw, Image.Image) else Image.open(io.BytesIO(raw))
    im = im.convert("RGB")
    bg, bg_share = background_colour(im)
    mask = key_mask(im, bg, tolerance)
    bbox = mask.getbbox()
    report = {"source_size": list(im.size), "background": _hex(bg), "background_share": round(bg_share, 2)}
    if not bbox:
        report["problem"] = "nothing found on the background"
        return Image.new("RGBA", (width, height)), report
    sc, ox, oy, w, h = fit_box(bbox, width, height, align)
    x0, y0, x1, y1 = bbox
    report.update(subject_box=list(bbox), placed=[ox, oy, w, h])

    crop = im.crop(bbox)
    cmask = mask.crop(bbox)
    cw, ch = crop.size

    # coverage per LED: the share of each patch that is subject
    cover = cmask.resize((w, h), Image.BOX)
    cov = cover.load()

    # vote: in the middle of each patch, the commonest colour (in coarse bins, so JPEG noise
    # and soft edges don't split the vote); the LED takes the average of that bin
    cd, md = crop.getdata(), cmask.getdata()
    fx, fy = w / cw, h / ch                 # LEDs per source pixel
    votes = [dict() for _ in range(w * h)]
    lo, hi = CELL_INNER, 1 - CELL_INNER
    small = (1 / fx) < 3 or (1 / fy) < 3    # patches of under 3 px: vote with all of it
    for y in range(ch):
        gy = y * fy
        ty = int(gy)
        if ty >= h or (not small and not (lo <= gy - ty <= hi)):
            continue
        row = y * cw
        base = ty * w
        for x in range(cw):
            if not md[row + x]:
                continue
            gx = x * fx
            tx = int(gx)
            if tx >= w or (not small and not (lo <= gx - tx <= hi)):
                continue
            c = cd[row + x]
            k = (c[0] >> 4, c[1] >> 4, c[2] >> 4)
            v = votes[base + tx]
            s = v.get(k)
            if s is None:
                v[k] = [1, c[0], c[1], c[2]]
            else:
                s[0] += 1; s[1] += c[0]; s[2] += c[1]; s[3] += c[2]
    cells = {}
    pink_bg = bg[0] > 180 and bg[2] > 180 and bg[1] < 90
    for ty in range(h):
        for tx in range(w):
            if cov[tx, ty] < threshold * 255:
                continue
            v = votes[ty * w + tx]
            if not v:
                continue
            n, r, g, b = max(v.values(), key=lambda s: s[0])
            c = (round(r / n), round(g / n), round(b / n))
            if pink_bg and min(c[0], c[2]) - c[1] > 80:
                continue                    # an edge LED that is mostly magenta fringe
            cells[(ox + tx, oy + ty)] = c

    # palette: snap to the one given, or the picture's own main colours
    if palette:
        pal = [parse_colour(c) if not isinstance(c, (tuple, list)) else tuple(c[:3]) for c in palette][:256]
    else:
        pal = main_colours(list(cells.values()), colours)
    snap = {}
    out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    op = out.load()
    used = {}
    lifted = set()
    for xy, c in cells.items():
        p = snap.get(c)
        if p is None:
            near = min(pal, key=lambda q: (q[0] - c[0]) ** 2 + (q[1] - c[1]) ** 2 + (q[2] - c[2]) ** 2)
            p = lift_dark(near, min_level)
            if p != tuple(near):
                lifted.add(_hex(near) + "->" + _hex(p))
            snap[c] = p
        op[xy] = (*p, 255)
        used[p] = used.get(p, 0) + 1

    if despeckle:
        removed = 0
        a = [[op[x, y][3] for x in range(width)] for y in range(height)]
        for y in range(height):
            for x in range(width):
                if not a[y][x]:
                    continue
                n = 0
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        if (dx or dy) and 0 <= x + dx < width and 0 <= y + dy < height and a[y + dy][x + dx]:
                            n += 1
                if n == 0:
                    c = op[x, y][:3]
                    op[x, y] = (0, 0, 0, 0)
                    used[c] -= 1
                    removed += 1
        report["specks_removed"] = removed

    used = {c: n for c, n in used.items() if n > 0}
    report["colours"] = [_hex(c) for c, _ in sorted(used.items(), key=lambda kv: -kv[1])]
    report["leds_lit"] = sum(used.values())
    report["lifted"] = sorted(lifted)
    return out, report


def png(im):
    b = io.BytesIO()
    im.save(b, "PNG", optimize=True)
    return b.getvalue()


def enlarge(im, k=8, back=(12, 12, 12)):
    """A look at the sprite: k times bigger, hard edges, on a near-black ground like the frame."""
    big = im.resize((im.width * k, im.height * k), Image.NEAREST)
    ground = Image.new("RGBA", big.size, (*back, 255))
    ground.alpha_composite(big)
    return ground.convert("RGB")


def preview(raw, longest=64, colours=48):
    """A small look at the model's own picture, to judge it without the full file."""
    im = raw if isinstance(raw, Image.Image) else Image.open(io.BytesIO(raw))
    im = im.convert("RGB")
    k = longest / max(im.size)
    small = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.BOX)
    return small.quantize(colors=colours, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
