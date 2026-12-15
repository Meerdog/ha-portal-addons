"""The Birds mode's map of Jamaica Plain (Bridge 0.9.28).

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
PARK = (0, 78, 24)
PARK2 = (18, 112, 38)            # a sprinkle of lighter green: tree tops
WATER = (8, 56, 140)
SHORE = (50, 120, 200)
STREET = (58, 52, 50)
ORANGE = (210, 85, 0)
STOP = (255, 200, 120)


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
    "orange": [_s([(520, 0), (470, 70), (444, 108), (415, 175), (372, 280), (333, 366)])],
    "stops": [_s([(444, 108)])[0], _s([(415, 175)])[0], _s([(333, 366)])[0]],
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
  way["highway"~"^(primary|secondary|trunk)$"]({s},{w},{n},{e});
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
    out = {"park": [], "park_hole": [], "water": [], "water_hole": [], "street": [], "orange": [], "stops": []}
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
        elif el.get("type") == "relation" and kind in ("park", "water"):
            outer, inner = [], []
            for m in el.get("members") or []:
                if m.get("type") != "way":
                    continue
                pts = [(p["lat"], p["lon"]) for p in m.get("geometry") or [] if "lat" in p]
                (inner if m.get("role") == "inner" else outer).append(pts)
            for r in _join(outer):
                out[kind].append([px(a, b) for a, b in r])
            for r in _join(inner):
                out[kind + "_hole"].append([px(a, b) for a, b in r])
    return out


def render(feat, n=SIZE, streets=True):
    """The map picture, from features in map pixels (0..128, scaled to n)."""
    k = n / SIZE
    sc = lambda pts: [(x * k, y * k) for x, y in pts]
    im = Image.new("RGB", (n, n), BG)
    d = ImageDraw.Draw(im)
    if streets:
        for line in feat.get("street", []):
            d.line(sc(line), fill=STREET, width=1)
    for ring in feat.get("park", []):
        if len(ring) >= 3:
            d.polygon(sc(ring), fill=PARK)
    for ring in feat.get("park_hole", []):
        if len(ring) >= 3:
            d.polygon(sc(ring), fill=BG)
    # tree tops: a light, even sprinkle over the green
    px_ = im.load()
    for y in range(n):
        for x in range(n):
            if px_[x, y] == PARK and (x * 3 + y * 5) % 7 == 0:
                px_[x, y] = PARK2
    for ring in feat.get("water", []):
        if len(ring) >= 3:
            d.polygon(sc(ring), fill=WATER, outline=SHORE)
    for ring in feat.get("water_hole", []):
        if len(ring) >= 3:
            d.polygon(sc(ring), fill=PARK)
    for line in feat.get("orange", []):
        d.line(sc(line), fill=ORANGE, width=1)
    for x, y in feat.get("stops", []) or [sc([p])[0] for p in []]:
        d.point((round(x * k), round(y * k)), fill=STOP)
    return im


# Orange Line stations, real places (lat, lng)
STATIONS = {"Stony Brook": (42.3171, -71.1043), "Green St": (42.3105, -71.1074),
            "Forest Hills": (42.3005, -71.1137)}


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
