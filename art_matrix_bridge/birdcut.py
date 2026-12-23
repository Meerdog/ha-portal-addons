"""0.9.41: cut Gemini sprite sheets of birds into one picture per bird.

The Dec 23 bird round drew 122 more area birds four to a sheet (two on the last). The sheets live in
/share/art_matrix/sprites/<sheet id>/sprite_1.png; birdart/fills.json says which birds are on each
sheet, in reading order (top left, top right, bottom left, bottom right). Each bird is cut out as one
solid piece and saved as <code>-big.png, <code>-small.png (40 wide, for the six-bird tiles) and
<code>-map.png (16x14) in /share/art_matrix/sprites/birdcut/. birds.art() looks there after the
pictures that ship with the add-on. A sheet is cut again only when its file changes.
"""
import json
import logging
import os
from collections import Counter

from PIL import Image

LOG = logging.getLogger(__name__)
CUT = "birdcut"


def blobs(im):
    """Groups of solid pixels, joined across gaps of up to one pixel, biggest first."""
    w, h = im.size
    a = im.getchannel("A").load()
    solid = {(x, y) for y in range(h) for x in range(w) if a[x, y] >= 128}
    seen, groups = set(), []
    for p in solid:
        if p in seen:
            continue
        stack, g = [p], []
        seen.add(p)
        while stack:
            x, y = stack.pop()
            g.append((x, y))
            for dx in (-2, -1, 0, 1, 2):
                for dy in (-2, -1, 0, 1, 2):
                    q = (x + dx, y + dy)
                    if q in solid and q not in seen:
                        seen.add(q)
                        stack.append(q)
        groups.append(g)
    return sorted(groups, key=len, reverse=True)


def pieces(im, n):
    """{cell: picture} for the n biggest pieces, cell counted in reading order (2x2, or n in a row)."""
    w, h = im.size
    cols, rows = (2, 2) if n == 4 else (n, 1)
    out = {}
    for g in blobs(im)[:n]:
        if len(g) < 120:                          # a speck, not a bird
            continue
        cx = sum(x for x, _ in g) / len(g)
        cy = sum(y for _, y in g) / len(g)
        k = min(cols - 1, int(cx * cols / w)) + cols * min(rows - 1, int(cy * rows / h))
        if k in out:                              # two pieces in one cell: leave that cell out
            out[k] = None
            continue
        mask = Image.new("L", im.size, 0)
        mp = mask.load()
        for x, y in g:
            mp[x, y] = 255
        piece = Image.new("RGBA", im.size, (0, 0, 0, 0))
        piece.paste(im, (0, 0), mask)
        xs = [x for x, _ in g]
        ys = [y for _, y in g]
        out[k] = piece.crop((min(xs), min(ys), max(xs) + 1, max(ys) + 1))
    return {k: v for k, v in out.items() if v is not None}


def vote(im, w, h):
    """Shrinks by letting the most common colour of each block win (light marks count double)."""
    sx, sy = im.width / w, im.height / h
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    po, pi = out.load(), im.load()
    for y in range(h):
        for x in range(w):
            c = Counter()
            for yy in range(int(y * sy), max(int(y * sy) + 1, int((y + 1) * sy))):
                for xx in range(int(x * sx), max(int(x * sx) + 1, int((x + 1) * sx))):
                    p = pi[xx, yy]
                    light = p[3] and min(p[:3]) > 170
                    c[p if p[3] else (0, 0, 0, 0)] += 2 if light else 1
            po[x, y] = c.most_common(1)[0][0]
    return out


def despeckle(im, keep=2, rounds=2):
    """Drops pixels with fewer than `keep` solid neighbours (thin legs shrink to loose dots)."""
    for _ in range(rounds):
        a = im.load()
        w, h = im.size
        drop = []
        for y in range(h):
            for x in range(w):
                if a[x, y][3] < 128:
                    continue
                n = sum(1 for dx in (-1, 0, 1) for dy in (-1, 0, 1) if (dx or dy) and 0 <= x + dx < w
                        and 0 <= y + dy < h and a[x + dx, y + dy][3] >= 128)
                if n < keep:
                    drop.append((x, y))
        for p in drop:
            a[p] = (0, 0, 0, 0)
    return im


def small_of(big, w=40):
    if big.width <= w:
        return big
    return vote(big, w, max(1, round(big.height * w / big.width)))


def map_of(big):
    k = min(16 / big.width, 14 / big.height)
    w, h = max(1, round(big.width * k)), max(1, round(big.height * k))
    m = Image.new("RGBA", (16, 14), (0, 0, 0, 0))
    m.alpha_composite(despeckle(vote(big, w, h)), ((16 - w) // 2, 14 - h))
    bb = m.getchannel("A").getbbox()
    if bb and bb[3] < 14:                         # stand on the bottom edge again
        c = Image.new("RGBA", (16, 14), (0, 0, 0, 0))
        c.alpha_composite(m, (0, 14 - bb[3]))
        m = c
    return m


def read_fills(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def cut_all(sprites, fills_path):
    """Cuts every sheet named in fills.json that has changed since it was last cut. Returns how many
    birds were cut this time."""
    fills = read_fills(fills_path)
    out_dir = os.path.join(sprites, CUT)
    stamp_path = os.path.join(out_dir, "cut.json")
    try:
        with open(stamp_path) as f:
            stamps = json.load(f)
    except (OSError, ValueError):
        stamps = {}
    done = 0
    for sheet, birds in fills.get("sheets", {}).items():
        path = os.path.join(sprites, sheet, "sprite_1.png")
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if stamps.get(sheet) == mtime:
            continue
        try:
            im = Image.open(path).convert("RGBA")
        except Exception:   # noqa: BLE001
            LOG.warning("birds: sheet %s could not be read", sheet)
            continue
        got = pieces(im, len(birds))
        os.makedirs(out_dir, exist_ok=True)
        for k, (code, _name) in enumerate(birds):
            big = got.get(k)
            if big is None:
                LOG.warning("birds: no clear %s on sheet %s", code, sheet)
                continue
            big.save(os.path.join(out_dir, f"{code}-big.png"))
            small_of(big).save(os.path.join(out_dir, f"{code}-small.png"))
            map_of(big).save(os.path.join(out_dir, f"{code}-map.png"))
            done += 1
        stamps[sheet] = mtime
    if done:
        with open(stamp_path, "w") as f:
            json.dump(stamps, f)
        LOG.info("birds: cut %d bird pictures from the sprite sheets", done)
    return done


def fill_names(fills_path):
    """{code: common name} for the birds on the sheets."""
    return {code: name for birds in read_fills(fills_path).get("sheets", {}).values() for code, name in birds}
