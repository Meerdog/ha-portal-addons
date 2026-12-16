"""The Birds mode's map of Jamaica Plain (Bridge 0.9.29).

One 128x128 picture, north up, about 4 km across (31 m to an LED): Jamaica
Pond in the top left, the Arnold Arboretum and Peters Hill down the left,
Forest Hills Cemetery at the bottom, Franklin Park on the right, the Orange
Line from Stony Brook to Forest Hills between them.

The outlines come from OpenStreetMap (parks, cemetery, golf course, woods,
ponds, the Orange Line and the main streets), asked once from the Overpass
API and kept in /share/art_matrix/birds/map_osm.json. Until that works the
map is drawn from rough hand-made outlines (FALLBACK below), so the mode
always has something to show. Map data © OpenStreetMap contributors.
"""
import json
import logging
import math
import os
import time

from PIL import Image, ImageDraw

LOG = logging.getLogger("art_matrix_bridge")

N, S = 42.3245, 42.2885          # the box Nate drew round the pond, the Arboretum,
W, E = -71.1310, -71.0825        # Franklin Park and Forest Hills (Dec 15)
SIZE = 128
OVERPASS = "https://overpass-api.de/api/interpreter"

BG = (0, 0, 0)
PARK = (0, 70, 22)
PARK2 = (8, 88, 30)              # a few tree tops, just lighter
PARK3 = (0, 52, 18)              # shade between the trees
WATER = (8, 56, 140)
DEEP = (6, 44, 124)
SHORE = (50, 120, 200)
RIPPLE = (90, 160, 225)
STREET = (78, 70, 64)           # 0.9.30: quieter, still just lit
SIDE = (34, 30, 30)              # side streets
ORANGE = (255, 122, 12)
ORANGE_DK = (165, 60, 0)
STOP = (255, 236, 200)
CORRIDOR = (0, 92, 28)           # the Southwest Corridor's green strip
# the houses of JP: dim roofs, a few warm windows
ROOFS = ((70, 50, 44), (56, 58, 70), (70, 62, 46))   # 0.9.30: one quiet family of roofs
WINDOW = (215, 160, 60)
STONE = (132, 134, 138)             # headstones in Forest Hills Cemetery
FAIRWAY = (44, 150, 52)          # the golf course in Franklin Park


def px(lat, lng, n=SIZE):
    return ((lng - W) / (E - W) * n, (N - lat) / (N - S) * n)


# ---- rough outlines, used until OpenStreetMap answers ----------------------------------
# In map pixels (0..128), drawn by hand; close, not exact.
def _s(pts):
    return [((x - 140) * 128 / 552, y * 128 / 552) for x, y in pts]


FALLBACK = {
    "park": [
        _s([(222, 30), (265, 18), (295, 30), (312, 62), (312, 100), (292, 138), (258, 145), (232, 128),
            (210, 95), (208, 55)]),                                       # Jamaica Pond's banks
        _s([(250, 0), (300, 0), (290, 25), (262, 22)]),                    # Olmsted Park's tail
        _s([(235, 135), (258, 142), (268, 190), (245, 195)]),              # the Arborway's strip
        _s([(175, 175), (215, 160), (250, 190), (290, 250), (320, 320), (330, 355), (300, 390), (255, 400),
            (230, 420), (215, 470), (195, 520), (160, 520), (145, 470), (160, 400), (150, 330),
            (140, 260), (155, 210)]),                                      # Arnold Arboretum, Peters Hill
        _s([(340, 395), (400, 385), (455, 395), (480, 430), (470, 480), (430, 500), (380, 495),
            (345, 470), (335, 430)]),                                      # Forest Hills Cemetery
        _s([(480, 250), (520, 200), (560, 190), (600, 215), (650, 240), (700, 270), (700, 560),
            (560, 560), (520, 500), (490, 440), (470, 380), (460, 310)]),  # Franklin Park
    ],
    "water": [
        _s([(232, 40), (262, 28), (282, 38), (300, 62), (300, 95), (285, 125), (262, 132), (240, 118),
            (222, 92), (218, 62)]),                                        # Jamaica Pond
        _s([(398, 434), (414, 432), (416, 446), (400, 448)]),              # Lake Hibiscus
        _s([(548, 404), (570, 402), (572, 418), (552, 420)]),              # Scarboro Pond
    ],
    "street": [
        _s([(240, 140), (300, 300), (333, 366), (420, 400), (500, 420)]),  # the Arborway
        _s([(333, 366), (300, 430), (260, 560)]),                          # South St
        _s([(510, 0), (460, 120), (380, 300), (333, 366), (320, 560)]),    # Washington St
        _s([(400, 0), (380, 110), (340, 200), (300, 270), (230, 330), (170, 420), (140, 470)]),  # Centre St
    ],
    "street2": [[px(42.3171, -71.1043), px(42.3175, -71.0990), px(42.3140, -71.0920)],      # Columbus Ave
                [px(42.3005, -71.1125), px(42.2985, -71.1000), px(42.2950, -71.0880)],      # Morton St
                [px(42.3245, -71.1140), px(42.3215, -71.1160), px(42.3150, -71.1160),
                 px(42.3105, -71.1190), px(42.3080, -71.1185)]],                           # the Jamaicaway
    "cemetery": [_s([(340, 395), (400, 385), (455, 395), (480, 430), (470, 480), (430, 500), (380, 495),
                      (345, 470), (335, 430)])],
}

# ---- OpenStreetMap ---------------------------------------------------------------------
QUERY = """[out:json][timeout:60];
(
  way["leisure"~"^(park|nature_reserve|golf_course|garden)$"]({s},{w},{n},{e});
  relation["leisure"~"^(park|nature_reserve|golf_course)$"]({s},{w},{n},{e});
  way["landuse"~"^(cemetery|forest|grass|recreation_ground)$"]({s},{w},{n},{e});
  relation["landuse"~"^(cemetery|forest)$"]({s},{w},{n},{e});
  way["natural"~"^(water|wood)$"]({s},{w},{n},{e});
  relation["natural"="water"]({s},{w},{n},{e});
  way["railway"="subway"]({s},{w},{n},{e});
  way["highway"~"^(primary|secondary|tertiary|trunk)$"]({s},{w},{n},{e});
);
out geom;"""


def _ring(geom):
    return [px(p["lat"], p["lon"]) for p in geom if "lat" in p and "lon" in p]


def _join(ways):
    """Outer or inner ways of a multipolygon, joined end to end into closed rings."""
    rings, open_ = [], [list(w) for w in ways if len(w) >= 2]
    while open_:
        cur = open_.pop(0)
        changed = True
        while cur[0] != cur[-1] and changed:
            changed = False
            for i, w in enumerate(open_):
                if w[0] == cur[-1]:
                    cur += w[1:]
                elif w[-1] == cur[-1]:
                    cur += w[-2::-1]
                elif w[-1] == cur[0]:
                    cur = w[:-1] + cur
                elif w[0] == cur[0]:
                    cur = w[:0:-1] + cur
                else:
                    continue
                open_.pop(i)
                changed = True
                break
        if len(cur) >= 3:
            rings.append(cur)
    return rings


def features_from_osm(data):
    """Overpass JSON -> {"park": [rings], "hole": [rings], "water": [...], "street": [lines], "orange": [lines]}."""
    out = {"park": [], "park_hole": [], "water": [], "water_hole": [], "street": [], "orange": [], "stops": [], "cemetery": []}
    for el in data.get("elements", []):
        t = el.get("tags") or {}
        if t.get("railway") == "subway":
            kind = "orange"
        elif t.get("highway"):
            kind = "street"
        elif t.get("natural") == "water" or t.get("water"):
            kind = "water"
        else:
            kind = "park"
        if el.get("type") == "way":
            pts = _ring(el.get("geometry") or [])
            if len(pts) >= 2:
                out[kind].append(pts)
                if t.get("landuse") == "cemetery" and len(pts) >= 3:
                    out["cemetery"].append(pts)
        elif el.get("type") == "relation" and kind in ("park", "water"):
            outer, inner = [], []
            for m in el.get("members") or []:
                if m.get("type") != "way":
                    continue
                pts = [(p["lat"], p["lon"]) for p in m.get("geometry") or [] if "lat" in p]
                (inner if m.get("role") == "inner" else outer).append(pts)
            for r in _join(outer):
                out[kind].append([px(a, b) for a, b in r])
                if t.get("landuse") == "cemetery":
                    out["cemetery"].append(out[kind][-1])
            for r in _join(inner):
                out[kind + "_hole"].append([px(a, b) for a, b in r])
    return out


# ---- JP accents: real places (lat, lng), drawn the same over either map --------------
# Orange Line stations, north to south; the line runs on to Roxbury Crossing off the top.
STATIONS = {"Jackson Sq": (42.3231, -71.0996), "Stony Brook": (42.3171, -71.1043),
            "Green St": (42.3105, -71.1074), "Forest Hills": (42.3005, -71.1137)}
ORANGE_LINE = [(42.3313, -71.0955)] + list(STATIONS.values())
ACCENTS = {
    "monument": (42.3099, -71.1153),      # Soldiers' Monument, Monument Square
    "brewery": (42.3143, -71.1028),       # the Samuel Adams brewery by Stony Brook
    "stadium": (42.3073, -71.0924),       # White Stadium, Franklin Park (0.9.34: drawn a little further inside the park)
    "zoo": (42.3030, -71.0862),           # Franklin Park Zoo
    "summit": (42.2932, -71.1292),        # the top of Peters Hill
}
# 0.9.34: Circuit Drive, the road through Franklin Park, from the Shattuck circle by Morton
# Street, round the south of the golf course, then north past the zoo to Peabody Circle.
# Traced by hand, close rather than exact.
CIRCUIT = [(42.2989, -71.0999), (42.2967, -71.0977), (42.2964, -71.0939), (42.2992, -71.0916),
           (42.3026, -71.0908), (42.3059, -71.0893), (42.3085, -71.0870)]
PARK_ROAD = (128, 114, 86)       # a soft sandy line, drawn over the park's green
GOLF = [(42.3062, -71.0985), (42.3032, -71.0958), (42.3004, -71.0990), (42.2985, -71.0945)]


def _poly(pts, step=1.0):
    """A line through map pixels as 1-pixel steps, ints, inside the picture."""
    out = []
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        steps = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
        for i in range(steps):
            t = i / steps
            p = (round(x0 + (x1 - x0) * t), round(y0 + (y1 - y0) * t))
            if 0 <= p[0] < SIZE and 0 <= p[1] < SIZE and (not out or out[-1] != p):
                out.append(p)
    p = (round(pts[-1][0]), round(pts[-1][1]))
    if 0 <= p[0] < SIZE and 0 <= p[1] < SIZE and (not out or out[-1] != p):
        out.append(p)
    return out


def train_path():
    """The Orange Line as the frame's train runs it: pixels from the top edge to Forest Hills,
    and where on it each station is."""
    path = _poly([px(*p) for p in ORANGE_LINE], 0.5)
    stops = []
    for lat, lng in STATIONS.values():
        sx, sy = px(lat, lng)
        stops.append(min(range(len(path)), key=lambda i: (path[i][0] - sx) ** 2 + (path[i][1] - sy) ** 2))
    return path, stops


def _h(x, y, salt=0):
    v = (x * 73856093) ^ (y * 19349663) ^ (salt * 83492791)
    v = (v ^ (v >> 13)) * 1274126177
    return (v ^ (v >> 16)) & 0xffff


def _area(ring):
    a = 0.0
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        a += x0 * y1 - x1 * y0
    return abs(a) / 2


def _inside(ring, x, y):
    c = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi + 1e-9) + xi:
            c = not c
        j = i
    return c


def render(feat, n=SIZE, streets=True):
    """The map picture, from features in map pixels (0..128, scaled to n).
    n=128 is the full map with houses and places; smaller sizes (the bird of the day's
    little map) get the plain version."""
    k = n / SIZE
    full = n == SIZE and streets
    sc = lambda pts: [(x * k, y * k) for x, y in pts]
    im = Image.new("RGB", (n, n), BG)
    d = ImageDraw.Draw(im)
    pix = im.load()
    line = [px(*p) for p in ORANGE_LINE]
    if full:
        # the houses: a light speckle of dim roofs, so the neighbourhood reads as
        # neighbourhood without competing with the birds (0.9.30: calmer, no windows)
        for y in range(n):
            ly, oy = divmod(y, 3)
            shift = _h(ly, 7, 3) % 3
            for x in range(n):
                lx, ox = divmod(x + shift, 3)
                if ox == 2 or oy == 2:
                    continue
                if x >= 96 and y <= 8:
                    continue                                      # room for the date
                h = _h(lx, ly)
                if h % 20 < 7:
                    pix[x, y] = ROOFS[(h >> 4) % len(ROOFS)]
    if streets:
        for ln in feat.get("street", []) + feat.get("street2", []):
            d.line(sc(ln), fill=STREET, width=1)
    for ring in feat.get("park", []):
        if len(ring) >= 3 and (not full or _area(ring) >= 8):     # no tiny scraps of green
            d.polygon(sc(ring), fill=PARK)
    for ring in feat.get("park_hole", []):
        if len(ring) >= 3:
            d.polygon(sc(ring), fill=BG)
    # trees: only a gentle, sparse texture (0.9.30)
    for y in range(n):
        for x in range(n):
            if pix[x, y] != PARK:
                continue
            h = _h(x, y, 1)
            if full and h % 13 == 0:
                pix[x, y] = PARK2
            elif full and h % 17 == 0:
                pix[x, y] = PARK3
    if full:
        for i, (la, lo) in enumerate(GOLF):                       # fairways, each to a green
            gx, gy = px(la, lo)
            d.line([(gx - 3, gy + 2), (gx + 2, gy - 1)], fill=FAIRWAY, width=2)
            if i == len(GOLF) - 1:
                gx, gy = round(gx + 2), round(gy - 1)
                d.point((gx, gy - 1), fill=(240, 240, 240))
                d.point((gx, gy - 2), fill=(240, 240, 240))
                d.point((gx + 1, gy - 2), fill=(240, 50, 50))
    if full:
        d.line([px(*p) for p in CIRCUIT], fill=PARK_ROAD, width=1)   # Circuit Drive (0.9.34)
    for ring in feat.get("water", []):
        if len(ring) >= 3:
            d.polygon(sc(ring), fill=WATER, outline=SHORE)
    for ring in feat.get("water_hole", []):
        if len(ring) >= 3:
            d.polygon(sc(ring), fill=PARK)
    if full:
        # deeper water away from the shore, and a few ripples
        for y in range(n):
            for x in range(n):
                if pix[x, y] == WATER and all(pix[min(n - 1, max(0, x + dx)), min(n - 1, max(0, y + dy))]
                                              in (WATER, DEEP) for dx, dy in ((2, 0), (-2, 0), (0, 2), (0, -2))):
                    pix[x, y] = DEEP if _h(x, y, 2) % 71 else RIPPLE
    # the Orange Line, one pixel wide, and its stations as single dots (0.9.30: quieter)
    d.line(sc(line), fill=(205, 86, 10) if full else ORANGE, width=1)
    for lat, lng in STATIONS.values():
        x, y = (round(v * k) for v in px(lat, lng))
        d.point((x, y), fill=STOP)
    if full:
        _places(d, feat)
    return im


def _places(d, feat):
    P = lambda key: tuple(round(v) for v in px(*ACCENTS[key]))
    # Soldiers' Monument: a little white column on a step
    x, y = P("monument")
    d.rectangle((x - 1, y - 5, x - 1, y), fill=(0, 0, 0))
    d.rectangle((x + 1, y - 5, x + 1, y), fill=(0, 0, 0))
    for dy in range(-5, 1):
        d.point((x, y + dy), fill=(235, 235, 225))
    d.point((x, y - 6), fill=(160, 160, 150))
    d.rectangle((x - 1, y + 1, x + 1, y + 1), fill=(170, 170, 160))
    # the brewery: a long brick building with a lit sign and a chimney
    x, y = P("brewery")
    d.rectangle((x - 4, y - 1, x + 3, y + 2), fill=(165, 64, 40))
    d.line((x - 4, y - 2, x + 3, y - 2), fill=(110, 44, 30))           # the roof edge
    d.rectangle((x + 2, y - 5, x + 3, y - 3), fill=(165, 64, 40))      # the chimney
    d.line((x - 3, y, x - 1, y), fill=(255, 205, 90))                  # the sign
    # White Stadium: a bright white bowl round a green pitch with a white centre line
    x, y = P("stadium")
    d.ellipse((x - 6, y - 4, x + 6, y + 4), fill=(0, 0, 0))                 # a dark edge, so it stands off the park
    d.ellipse((x - 5, y - 3, x + 5, y + 3), fill=(42, 150, 54), outline=(240, 240, 235))
    d.line((x, y - 2, x, y + 2), fill=(225, 225, 220))
    d.point((x - 5, y - 2), fill=(240, 240, 235))
    d.point((x + 5, y + 2), fill=(240, 240, 235))
    # the zoo: a giraffe
    x, y = P("zoo")
    g, sp = (240, 180, 50), (150, 85, 20)
    art = ["gg..",
           ".g..",
           ".s..",
           ".g..",
           ".gsg",
           ".sgs",
           ".g.g",
           ".g.g"]
    for j, row in enumerate(art):
        for i, ch in enumerate(row):
            if ch != ".":
                d.point((x - 2 + i, y - 6 + j), fill=g if ch == "g" else sp)
    # and a zebra beside it, to the west (0.9.30)
    w, st = (240, 240, 240), (80, 80, 84)
    zeb = ["w.....",
           "wwswsw",
           ".swsws",
           ".w..w.",
           ".s..s."]
    for j, row in enumerate(zeb):
        for i, ch in enumerate(row):
            if ch != ".":
                d.point((x - 9 + i, y - 3 + j), fill=w if ch == "w" else st)
    # Peters Hill: the open grassy top
    x, y = P("summit")
    d.ellipse((x - 4, y - 3, x + 4, y + 3), fill=(52, 140, 52))
    d.ellipse((x - 2, y - 2, x + 2, y + 1), fill=(84, 170, 70))
    # Jamaica Pond: the boathouse on the east shore, and two sailboats
    pond = max(feat.get("water", []), key=lambda r: len(r) and (max(p[0] for p in r) - min(p[0] for p in r)),
               default=None)
    if pond:
        xs = [p[0] for p in pond]
        ys = [p[1] for p in pond]
        cy = round(min(ys) + (max(ys) - min(ys)) * 0.4)
        ex = max((p for p in pond if abs(p[1] - cy) < 4), key=lambda p: p[0], default=(max(xs), cy))
        bx = round(ex[0]) + 1
        d.rectangle((bx, cy - 1, bx + 2, cy), fill=(140, 60, 40))
        d.point((bx + 1, cy - 2), fill=(170, 80, 50))
        d.point((bx - 1, cy), fill=(120, 100, 80))
        mx, my = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        for sx, sy in ((mx - 3, my - 2), (mx + 3, my + 5)):
            sx, sy = round(sx), round(sy)
            d.point((sx, sy - 2), fill=(240, 240, 240))
            d.point((sx, sy - 1), fill=(240, 240, 240))
            d.point((sx + 1, sy - 1), fill=(240, 240, 240))
            d.point((sx - 1, sy), fill=(150, 100, 60))
            d.point((sx, sy), fill=(150, 100, 60))
            d.point((sx + 1, sy), fill=(150, 100, 60))


class JPMap:
    def __init__(self, folder):
        self.folder = folder
        self.path = os.path.join(folder, "map_osm.json")
        self.feat = None
        self.source = "rough outlines"
        self.tried = 0.0
        self.error = ""
        self._load()

    def _load(self):
        try:
            with open(self.path) as f:
                feat = json.load(f)
            if feat.get("park"):
                self.feat, self.source = feat, "OpenStreetMap"
        except (OSError, ValueError):
            pass

    def features(self):
        f = dict(self.feat or FALLBACK)
        f["stops"] = [px(*p) for p in STATIONS.values()]
        return f

    async def ensure(self, session, user_agent):
        """Ask OpenStreetMap once (again a day after a failure)."""
        if self.feat is not None or time.time() - self.tried < 86400:
            return False
        self.tried = time.time()
        q = QUERY.format(s=S - 0.002, w=W - 0.003, n=N + 0.002, e=E + 0.003)
        try:
            async with session.post(OVERPASS, data={"data": q}, headers={"User-Agent": user_agent},
                                    timeout=__import__("aiohttp").ClientTimeout(total=90)) as r:
                if r.status != 200:
                    self.error = f"OpenStreetMap answered {r.status}"
                    LOG.info("birds: map: %s", self.error)
                    return False
                data = await r.json(content_type=None)
        except Exception as e:   # noqa: BLE001  any failure: keep the rough map, try tomorrow
            self.error = f"OpenStreetMap unreachable ({type(e).__name__})"
            LOG.info("birds: map: %s", self.error)
            return False
        feat = features_from_osm(data)
        if len(feat["park"]) < 3:
            self.error = "OpenStreetMap sent too little to draw"
            return False
        os.makedirs(self.folder, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({k: [[(round(x, 2), round(y, 2)) for x, y in r] for r in v] for k, v in feat.items()}, f)
        os.replace(tmp, self.path)
        self.feat, self.source, self.error = feat, "OpenStreetMap", ""
        LOG.info("birds: map drawn from OpenStreetMap (%d green areas, %d ponds)", len(feat["park"]), len(feat["water"]))
        return True

    def picture(self, n=SIZE, streets=True):
        return render(self.features(), n, streets)
