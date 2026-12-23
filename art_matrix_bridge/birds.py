"""Yesterday's birds in Jamaica Plain, for the frame's Birds mode (Bridge 0.9.29), and the
Bird gallery mode: every bird picture the add-on ships, one at a time (Bridge 0.9.30; soft glow behind each bird since 0.9.31).

Once a day, early in the morning, the add-on asks eBird (the Cornell Lab of
Ornithology's birding database) what birders saw in the map's box the day
before:

  1. the checklists people sent in for Suffolk and Norfolk counties that day
     (/product/lists), keeping those made inside the box;
  2. each of those checklists (/product/checklist/view), at most MAX_LISTS a
     day and each one only once, for the birds and how many;
  3. eBird's own "notable" list near JP (/data/obs/geo/recent/notable): birds
     that are rare for the area or the time of year, as eBird's reviewers see it;
  4. the English names of any species it hasn't seen before (/ref/taxonomy).

That's about 5 to 30 small requests a day. eBird needs a key: a free one from
an eBird account (ebird.org/api/keygen), pasted into the add-on's
`ebird_api_key` option (a password field). The key is never sent anywhere but
api.ebird.org and never logged. eBird's terms ask that the data be credited to
eBird wherever it is shown; the frame's bird page says "eBird".

From that it picks:
  - the bird of the day: eBird's notable birds first, then the bird that's
    seen least often here (from the add-on's own log of every day's list, kept
    in /share/art_matrix/birds/days.json; for the first month a list of
    everyday JP birds stands in), not the same bird two days running unless
    it's notable;
  - up to MAP_BIRDS birds for the map: the most unusual ones, plus one or two
    everyday birds for colour (a robin by the pond if there was one).

Bird pictures are Gemini pixel art made with the add-on's sprite art requests
(spriteart.py) under fixed names, so nothing here spends money:
    bird-<eBird species code>-map   a 16x14 sprite for the map
    bird-<eBird species code>-big   about 80x64 for the bird of the day page
A bird without one is drawn as a soft blue-grey stand-in shaped like its family until it has one.

Places: a checklist made at a birding hotspot is placed where the hotspot is.
One made at a private place (someone's yard) is moved to a 400 m grid and
called "near <the nearest park>", so the frame never points at a house.
"""
import asyncio
import datetime as dt
import io
import json
import logging
import math
import os
import random
import re
import time

import aiohttp
from PIL import Image, ImageDraw, ImageFilter

import birdcut
import birds_map

LOG = logging.getLogger("art_matrix_bridge")

API = "https://api.ebird.org/v2"
COUNTIES = ("US-MA-025", "US-MA-021")    # Suffolk (Boston), Norfolk (Brookline's side of the parks)
CENTRE = (42.31, -71.11)                  # for eBird's notable list: 3 km round this
MAX_LISTS = 30                            # checklists read a day, at most
MAP_BIRDS = 7
RUN_AT = (4, 30)                          # local time to fetch yesterday
FOLDER = "/share/art_matrix/birds"
SPRITES = "/share/art_matrix/sprites"
MAP_W, MAP_H = 16, 14                     # map sprite size asked of Gemini
BIG_W, BIG_H = 80, 64
KEEP_DAYS = 400

# everyday JP birds: used to judge "unusual" until the log has a month of days
COMMON = set("""amerob houspa eursta rocpig mallar3 cangoo amecro bkcchi blujay norcar moudov dowwoo
rebwoo tuftit whbnut houfin amegfi daejun sonspa whtspa norfli carwre comgra rewbla hergul ribgul
gbbgul mutswa buffle hoomer coohaw rethaw amebla haiwoo cedwax grbher wiltur normoc comrav turvul""".split())
COLOUR = ["amerob", "norcar", "blujay", "mallar3", "dowwoo", "bkcchi", "tuftit", "cangoo"]

# places to name a sighting by: (name, lat, lng)
PLACES = [("Jamaica Pond", 42.3188, -71.1203), ("Olmsted Park", 42.3240, -71.1170),
          ("the Arboretum", 42.3030, -71.1225), ("Peters Hill", 42.2930, -71.1300),
          ("Bussey Hill", 42.2990, -71.1230), ("Forest Hills Cemetery", 42.2955, -71.1060),
          ("Franklin Park", 42.3060, -71.0920), ("Scarboro Pond", 42.3045, -71.0955),
          ("the Southwest Corridor", 42.3130, -71.1060), ("Forest Hills", 42.3005, -71.1137),
          ("Hyde Square", 42.3210, -71.1100), ("Stony Brook", 42.3171, -71.1043)]

GOLD = (255, 190, 40)


def _now():
    return dt.datetime.now().astimezone()


def inside(lat, lng):
    return birds_map.S <= lat <= birds_map.N and birds_map.W <= lng <= birds_map.E


def nearest_place(lat, lng):
    k = math.cos(math.radians(lat))
    return min(PLACES, key=lambda p: (p[1] - lat) ** 2 + ((p[2] - lng) * k) ** 2)[0]


def count_of(s):
    """eBird's howManyStr: a number, or "X" for present but not counted."""
    try:
        return max(1, int(str(s).strip()))
    except (TypeError, ValueError):
        return 1


def _loc(item):
    loc = item.get("loc") or {}
    lat = loc.get("latitude", loc.get("lat", item.get("lat")))
    lng = loc.get("longitude", loc.get("lng", item.get("lng")))
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    hot = loc.get("isHotspot")
    if hot is None:
        hot = not item.get("locationPrivate", False)
    name = loc.get("name") or loc.get("locName") or item.get("locName") or ""
    return lat, lng, bool(hot), name


def place_for(lat, lng, hotspot):
    """(lat, lng, words) to show: private places moved to a 400 m grid."""
    if not hotspot:
        g = 0.0036
        lat = round(lat / g) * g
        lng = round(lng / (g / 0.74)) * (g / 0.74)
    return lat, lng, nearest_place(lat, lng)


# ---- the day's birds ---------------------------------------------------------------------

def summarise(lists, checklists, notable, names, day):
    """Everything seen on `day` inside the box, one entry per species.

    lists: checklist feed items; checklists: {subId: checklist}; notable: eBird
    notable observations; names: {code: {"comName", "sciName", "familyComName", "category", "reportAs"}}."""
    seen = {}
    where = {}
    for it in lists:
        sid = it.get("subId") or it.get("subID")
        loc = _loc(it)
        if sid and loc:
            where[sid] = loc
    nlists = 0
    for sid, cl in checklists.items():
        loc = where.get(sid)
        if not loc or not inside(loc[0], loc[1]):
            continue
        nlists += 1
        for o in cl.get("obs") or []:
            code = o.get("speciesCode")
            if not code:
                continue
            info = names.get(code) or {}
            cat = info.get("category", "species")
            if cat in ("issf", "form") and info.get("reportAs"):
                code = info["reportAs"]
            elif cat not in ("species", "issf", "form"):
                continue          # "gull sp.", hybrids and the like
            n = count_of(o.get("howManyStr"))
            s = seen.setdefault(code, {"code": code, "count": 0, "lists": 0, "spots": [], "notable": False})
            s["count"] += n
            s["lists"] += 1
            s["spots"].append((loc[0], loc[1], loc[2], n))
    for o in notable:
        try:
            when = (o.get("obsDt") or "")[:10]
            lat, lng = float(o["lat"]), float(o["lng"])
        except (KeyError, TypeError, ValueError):
            continue
        if when != day or not inside(lat, lng):
            continue
        code = o.get("speciesCode")
        if not code:
            continue
        s = seen.setdefault(code, {"code": code, "count": 0, "lists": 0, "spots": [], "notable": False})
        s["notable"] = True
        s["notable_spot"] = (lat, lng, not o.get("locationPrivate", False))
        if not s["lists"]:
            s["count"] = max(s["count"], count_of(o.get("howMany")))
            s["lists"] = 1
            s["spots"].append((lat, lng, not o.get("locationPrivate", False), s["count"]))
        if code not in names and o.get("comName"):
            names[code] = {"comName": o["comName"], "sciName": o.get("sciName", "")}
    for s in seen.values():
        info = names.get(s["code"]) or {}
        s["name"] = info.get("comName") or s["code"]
        s["sci"] = info.get("sciName", "")
        s["family"] = info.get("familyComName", "")
    return {"day": day, "lists": nlists, "species": seen}


def rarity(code, log):
    """0 (everyday) to 1 (never seen here before), from the log of past days."""
    days = [d for d in log if d != "_"]
    if len(days) < 30:
        return 0.15 if code in COMMON else 0.6
    seen = sum(1 for d in days if code in log[d])
    return 1.0 - seen / len(days)


def rank(day_sum, log, last_pick=None):
    """The species of a day, most interesting first."""
    out = []
    for s in day_sum["species"].values():
        score = (1000 if s["notable"] else 0) + 100 * rarity(s["code"], log)
        if s["lists"] == 1:
            score += 5
        if s["code"] == last_pick and not s["notable"]:
            score -= 60            # a new face each day when it can be
        out.append((score, -s["count"], s["code"], s))
    out.sort(key=lambda t: (-t[0], t[1], t[2]))
    return [t[3] for t in out]


def best_spot(s, prefer=None):
    if s.get("notable_spot"):
        lat, lng, hot = s["notable_spot"]
        return place_for(lat, lng, hot)
    spots = s["spots"]
    if prefer:
        k = math.cos(math.radians(prefer[0]))
        lat, lng, hot, _ = min(spots, key=lambda p: (p[0] - prefer[0]) ** 2 + ((p[1] - prefer[1]) * k) ** 2)
    else:
        lat, lng, hot, _ = max(spots, key=lambda p: p[3])
    return place_for(lat, lng, hot)


def choose(ranked):
    """(the bird of the day, the birds for the map)."""
    if not ranked:
        return None, []
    pick = ranked[0]
    unusual = [s for s in ranked if s["notable"] or s["code"] not in COMMON][:MAP_BIRDS - 1]
    chosen = list(unusual)
    codes = {s["code"] for s in chosen}
    for c in COLOUR:                     # everyday birds for colour, a robin first
        if len(chosen) >= MAP_BIRDS or len([s for s in chosen if s["code"] in COMMON]) >= 2:
            break
        s = next((s for s in ranked if s["code"] == c), None)
        if s and c not in codes:
            chosen.append(s)
            codes.add(c)
    for s in ranked:                     # a quiet day: fill up with whatever was seen
        if len(chosen) >= min(4, len(ranked)):
            break
        if s["code"] not in codes:
            chosen.append(s)
            codes.add(s["code"])
    if pick["code"] not in codes:
        chosen.insert(0, pick)
    return pick, chosen[:MAP_BIRDS]


# ---- pictures ----------------------------------------------------------------------------

SONG = ["...hh....", "..hhek...", ".wwhh....", "twwbbb...", "twwwbb...", ".twbb....", "...l.l..."]
DUCK = [".....hh..", "....hek..", "....hh...", ".bbbbbb..", "bbwwwbbb.", ".bbbbbb.."]
RAPTOR = ["..hh.....", ".hhek....", "wwhh.....", "wwwbb....", "wwwbb....", ".wbb.....", ".ttt.....", "..l.l...."]
OWL = ["h.....h", "hhhhhhh", "hxexexh", "hhhkhhh", "wbbbbbw", "wbbbbbw", ".l...l."]
TALL = ["..hhk", "..he.", "..h..", ".wwb.", "wwwb.", ".wb..", ".l...", ".l...", ".l..."]


def standin_kind(family, name=""):
    """0.9.41: which drawn stand-in suits a bird's family (eBird's familyComName), or its name."""
    f = f"{family} {name}".lower()
    for kind, words in (("owl", ("owl",)),
                        ("wood", ("woodpecker", "sapsucker", "flicker")),
                        ("heron", ("heron", "egret", "bittern", "ibis", "crane", "stork", "spoonbill")),
                        ("shore", ("sandpiper", "plover", "oystercatcher", "stilt", "avocet", "phalarope",
                                   "yellowlegs", "snipe", "dowitcher", "godwit", "curlew", "whimbrel")),
                        ("gull", ("gull", "tern", "skimmer", "jaeger", "kittiwake", "shearwater", "petrel",
                                  "gannet", "pelican", "alcid", "auk", "murre", "frigatebird", "booby")),
                        ("hawk", ("hawk", "eagle", "falcon", "vulture", "osprey", "kite", "harrier", "caracara",
                                  "kestrel", "merlin", "goshawk")),
                        ("duck", ("duck", "geese", "goose", "swan", "waterfowl", "loon", "grebe", "rail",
                                  "gallinule", "coot", "cormorant", "merganser", "teal", "scoter", "eider"))):
        if any(re.search(r"\b" + w + r"s?\b", f) for w in words):   # whole words: "waterfowl" isn't an owl
            return kind
    return "song"


STANDINS = {}


def standin(family, which="map", name=""):
    """0.9.41: a drawn stand-in bird (soft blue-grey, no markings) shaped like the bird's family,
    for a bird with no picture yet; which is "map" (about 16x14), "small" (tiles) or "big"."""
    key = (standin_kind(family, name), which)
    if key not in STANDINS:
        path = os.path.join(BUNDLED, "standin", f"{key[0]}-{which}.png")
        try:
            STANDINS[key] = Image.open(path).convert("RGBA")
        except Exception:   # noqa: BLE001
            STANDINS[key] = None
    p = STANDINS[key]
    return p.copy() if p is not None else None


def silhouette(family, notable=False, which="map", name=""):
    """A stand-in bird for one that has no picture yet: since 0.9.41 the drawn family stand-in,
    else the old plain pixel shape."""
    p = standin(family, which, name)
    if p is not None:
        if notable and which == "map":
            p.load()[0, p.height - 1] = GOLD + (255,)
        return p
    return _plain_silhouette(family, notable)


def _plain_silhouette(family, notable=False):
    """The plain stand-in bird (before 0.9.41)."""
    f = (family or "").lower()
    if "duck" in f or "geese" in f or "waterfowl" in f or "loon" in f or "grebe" in f:
        tpl = DUCK
    elif "owl" in f:
        tpl = OWL
    elif "hawk" in f or "eagle" in f or "falcon" in f or "vulture" in f:
        tpl = RAPTOR
    elif "heron" in f or "egret" in f:
        tpl = TALL
    else:
        tpl = SONG
    edge = GOLD if notable else (150, 140, 125)
    col = {"h": (120, 112, 100), "w": (95, 88, 80), "b": (175, 165, 150), "t": (95, 88, 80),
           "e": (240, 240, 230), "k": (200, 170, 90), "l": (110, 100, 90), "x": (175, 165, 150)}
    h, w = len(tpl), max(len(r) for r in tpl)
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    p = im.load()
    for y, row in enumerate(tpl):
        for x, c in enumerate(row):
            if c in col:
                p[x, y] = col[c] + (255,)
    if notable:
        p[0, h - 1] = edge + (255,)
    return im


BUNDLED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "birdart")
FILLS = os.path.join(BUNDLED, "fills.json")   # 0.9.41: which birds are on which Gemini sheet


def _art_names():
    try:
        with open(os.path.join(BUNDLED, "names.json")) as f:
            names = {k.lower(): v for k, v in json.load(f).items()}
    except (OSError, ValueError):
        names = {}
    for code, name in birdcut.fill_names(FILLS).items():   # 0.9.41
        names.setdefault(name.lower(), code)
    return names


ART_NAMES = None


def art_for(bird, which, sprites=SPRITES):
    """art() by the bird's eBird code, then by its common name (bundled names.json), so a
    picture still shows if eBird's code for a species differs from the file's name."""
    global ART_NAMES
    p = art(bird.get("code", ""), which, sprites)
    if p is None and bird.get("name"):
        if ART_NAMES is None:
            ART_NAMES = _art_names()
        alt = ART_NAMES.get(bird["name"].lower())
        if alt and alt != bird.get("code"):
            p = art(alt, which, sprites)
    return p


def art(code, which, sprites=SPRITES):
    """A bird's picture. A pick file in /share/.../bird-<code>-<which>/ wins (a redo you chose);
    then the hand-checked art that ships with the add-on; then any Gemini sprite in /share."""
    code = code.lower()
    folder = os.path.join(sprites, f"bird-{code}-{which}")
    tries = []
    try:
        with open(os.path.join(folder, "pick")) as f:
            tries.append(os.path.join(folder, f"sprite_{int(f.read().strip() or 1)}.png"))
    except (OSError, ValueError):
        pass
    tries.append(os.path.join(BUNDLED, f"{code}-{which}.png"))
    tries.append(os.path.join(sprites, birdcut.CUT, f"{code}-{which}.png"))   # 0.9.41: cut from the sheets
    tries.append(os.path.join(folder, "sprite_1.png"))
    for path in tries:
        if os.path.exists(path):
            try:
                p = Image.open(path).convert("RGBA")
            except Exception:   # noqa: BLE001
                continue
            return tidy_big(p) if which in ("big", "small") else p
    return None


INK = 52     # the big pictures' outline ink is darker than this; their insides were lifted above it


RIM = 0.62    # 0.9.35: an outline pixel becomes the body colour next to it, this much darker...
RIM_LIT = 70  # ...but never dimmer than this, so the edge still lights and the shape stays smooth


def smooth_edge(p):
    """0.9.35: a smoother outline for a big picture: lone stray pixels off the edge go, and
    one-pixel notches in the edge are filled with the colour around them. Thin parts (legs,
    feet, a beak) keep their pixels: a pixel goes only when it touches nothing at all."""
    p = p.copy()
    w, h = p.size
    for _ in range(2):
        px = p.load()
        solid = lambda x, y: 0 <= x < w and 0 <= y < h and px[x, y][3] >= 128
        drop, fill = [], []
        for y in range(h):
            for x in range(w):
                n4 = [(x + dx, y + dy) for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)) if solid(x + dx, y + dy)]
                n8 = sum(solid(x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy)
                if solid(x, y):
                    if n8 == 0:
                        drop.append((x, y))
                elif len(n4) >= 3:
                    cs = [px[q] for q in n4]
                    fill.append(((x, y), tuple(round(sum(c[i] for c in cs) / len(cs)) for i in range(3)) + (255,)))
        for q in drop:
            px[q] = (0, 0, 0, 0)
        for q, c in fill:
            px[q] = c
        if not drop and not fill:
            break
    return p


def tidy_big(p):
    """0.9.35: a big picture's dark outline turned into a slightly darker rim of the bird's own
    colour. 0.9.34 took the outline away, which left ragged edges (the outline was what kept the
    shape smooth); now the shape stays, and no bird shows a black ring against the glow.
    Thin dark parts (legs, feet, twigs) and dark patches stay, lifted so they light."""
    p = smooth_edge(p.convert("RGBA"))
    w, h = p.size
    px = p.load()
    solid = lambda x, y: 0 <= x < w and 0 <= y < h and px[x, y][3] >= 128
    dark = lambda c: c[3] >= 128 and max(c[:3]) < INK
    N8 = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
    done = set()
    edge = set()
    for y in range(h):
        for x in range(w):
            if dark(px[x, y]) and any(not solid(x + dx, y + dy) for dx, dy in N8[:4]):
                edge.add((x, y))
    for _ in range(2):                       # the outline is one or two pixels thick
        new = {}
        for x, y in edge:
            body = [px[x + dx, y + dy] for dx, dy in N8
                    if solid(x + dx, y + dy) and (x + dx, y + dy) not in done and (x + dx, y + dy) not in edge
                    and max(px[x + dx, y + dy][:3]) >= INK + 6]
            if not body:
                continue
            r, g, b = (sum(q[i] for q in body) / len(body) * RIM for i in range(3))
            m = max(r, g, b, 1)
            if m < RIM_LIT:
                k = RIM_LIT / m
                r, g, b = r * k, g * k, b * k
            new[(x, y)] = (min(255, round(r)), min(255, round(g)), min(255, round(b)), 255)
        for (x, y), c in new.items():
            px[x, y] = c
        done |= set(new)
        edge = {(x + dx, y + dy) for x, y in new for dx, dy in N8[:4]
                if solid(x + dx, y + dy) and dark(px[x + dx, y + dy]) and (x + dx, y + dy) not in done}
        if not edge:
            break
    for y in range(h):
        for x in range(w):
            c = px[x, y]
            if c[3] >= 128 and max(c[:3]) < INK:
                a = 56 - max(c[:3])
                px[x, y] = (c[0] + a, c[1] + a, min(255, c[2] + a + 6), 255)
    return p


def _ring(d, cx, cy, rx, ry, rgb, dots=18):
    for t in range(dots):
        if t % 2:
            continue
        a = t / dots * 2 * math.pi
        d.point((round(cx + rx * math.cos(a)), round(cy + ry * math.sin(a))), fill=rgb)


def layout(birds, sizes, n=128):
    """Where each bird's picture goes: centred on its place, nudged so none overlap."""
    boxes = []
    for b, (w, h) in zip(birds, sizes):
        x0, y0 = birds_map.px(b["lat"], b["lng"])
        best = None
        for r in range(0, 40, 2):
            for k in range(max(1, r * 2)):
                a = k / max(1, r * 2) * 2 * math.pi
                x = round(x0 - w / 2 + r * math.cos(a))
                y = round(y0 - h / 2 + r * math.sin(a))
                x = max(1, min(n - 1 - w, x))
                y = max(8, min(n - 14 - h, y))    # clear of the date (top) and the caption (bottom)
                if all(x + w + 1 <= bx or bx + bw + 1 <= x or y + h + 1 <= by or by + bh + 1 <= y
                       for bx, by, bw, bh in boxes):
                    best = (x, y)
                    break
            if best:
                break
        if best is None:
            best = (max(1, min(n - 1 - w, round(x0 - w / 2))), max(8, min(n - 14 - h, round(y0 - h / 2))))
        boxes.append((best[0], best[1], w, h))
    return boxes


def compose_map(base, birds, pics):
    """The map with the day's birds on it; returns (picture, [(x, y, w, h)])."""
    im = base.copy().convert("RGBA")
    sizes = [p.size for p in pics]
    boxes = layout(birds, sizes)
    d = ImageDraw.Draw(im)
    for b, p, (x, y, w, h) in zip(birds, pics, boxes):
        cx, cy = birds_map.px(b["lat"], b["lng"])
        if abs(cx - (x + w / 2)) > w / 2 + 2 or abs(cy - (y + h / 2)) > h / 2 + 2:
            d.point((round(cx), round(cy)), fill=(220, 220, 200))   # the true place, when nudged away
        if b["notable"]:
            _ring(d, x + w / 2 - 0.5, y + h / 2 - 0.5, w / 2 + 3, h / 2 + 3, GOLD, 22)
    for p, (x, y, w, h) in zip(pics, boxes):
        im.alpha_composite(outlined(p), (x - 1, y - 1))
    return im.convert("RGB"), boxes


def outlined(p):
    """The picture with a one-pixel dark edge round it (0.9.32), so a pale bird stands apart
    from water or grass: on the panel the edge is unlit LEDs."""
    a = p.getchannel("A").point(lambda v: 255 if v > 100 else 0)
    if own_edge_dark(p):                # 0.9.36: the picture has its own dark edge; a second made it 2 px
        out = Image.new("RGBA", (p.width + 2, p.height + 2), (0, 0, 0, 0))
        out.alpha_composite(p, (1, 1))
        return out
    big = Image.new("L", (p.width + 2, p.height + 2), 0)
    big.paste(a, (1, 1))
    edge = big.filter(ImageFilter.MaxFilter(3))
    out = Image.new("RGBA", big.size, (0, 0, 0, 0))
    out.paste(Image.new("RGBA", big.size, (0, 0, 0, 255)), (0, 0), edge)
    out.alpha_composite(p, (1, 1))
    return out


def own_edge_dark(p):
    """True when most of the picture's edge pixels are already dark (the map art drawn with an outline)."""
    px = p.convert("RGBA").load()
    W, H = p.size
    solid = lambda x, y: 0 <= x < W and 0 <= y < H and px[x, y][3] > 100
    edge = [(x, y) for y in range(H) for x in range(W) if solid(x, y)
            and not all(solid(x + dx, y + dy) for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)))]
    return bool(edge) and sum(max(px[x, y][:3]) < 60 for x, y in edge) > len(edge) / 2


STAR = ("..#..", "#####", ".###.", ".#.#.", "#...#")
STAR_RGB = (255, 215, 40)


def star(im, cx, cy, rgb=STAR_RGB):
    """A five-pointed star, five pixels across (0.9.35: no dark edge round it)."""
    px = im.load()
    pts = [(cx - 2 + x, cy - 2 + y) for y, row in enumerate(STAR) for x, c in enumerate(row) if c == "#"]
    for x, y in pts:
        if 0 <= x < im.width and 0 <= y < im.height:
            px[x, y] = rgb + (255,)


def glow(im, box, top, glow_rgb=None, peak=None, pad=12, inner=0.62, left=0, right=None, lit=None,
         ceiling=0, free=False):
    """The soft dusk-blue oval the gallery uses, drawn into im round box=(x0, y0, x1, y1),
    kept above top and between left and right."""
    glow_rgb = glow_rgb or GALLERY_GLOW
    peak = peak or GALLERY_PEAK
    n = im.width
    right = n if right is None else right
    cx = (box[0] + box[2]) / 2
    cy = (box[1] + box[3]) / 2
    w = (box[2] - box[0]) / 2 + pad
    h = (box[3] - box[1]) / 2 + pad
    m = max(w, h)
    if free:        # 0.9.34: the bird of the day's glow keeps its full size and is cut at the edges
        rx = max(4, (w + m) / 2)
        ry = max(4, (h + m) / 2)
        lo = (lit or LIT) / max(glow_rgb)
    else:
        rx = max(4, min((w + m) / 2, cx - left, right - cx))
        ry = max(4, min((h + m) / 2, cy - ceiling, top - cy))
        lo = (lit or LIT) / min(glow_rgb[:2])    # 0.9.36: the warm glow lets blue go unlit
    px = im.load()
    for y in range(max(0, int(cy - ry), ceiling), min(im.height, int(cy + ry) + 1, top)):
        for x in range(max(0, int(cx - rx), left), min(n, int(cx + rx) + 1, right)):
            d = math.hypot((x + 0.5 - cx) / rx, (y + 0.5 - cy) / ry)
            if d >= 1:
                continue
            v = peak - (peak - lo) * min(d / inner, 1) ** 1.4
            if d > inner and BAYER4[y % 4][x % 4] / 16 >= (1 - (d - inner) / (1 - inner)) ** 1.3:
                continue
            px[x, y] = (int(glow_rgb[0] * v), int(glow_rgb[1] * v), int(glow_rgb[2] * v), 255)


def compose_card(base_small, b, hero, n=128, star_at=None):
    """The bird of the day page's picture: the bird big in a soft glow, a small map with a
    yellow star where it was seen. Words are drawn by the frame itself: the title "Bird of the
    Day" above (0.9.33, at CARD_TITLE_Y) and the name and details below y=CARD_TEXT_Y."""
    im = Image.new("RGBA", (n, n), (0, 0, 0, 255))
    inset = base_small.convert("RGBA")
    top = CARD_HERO_TOP
    ix, iy = n - inset.width - 2, top
    if hero.width < 40:                  # only a small picture so far: show it larger, crisp
        k = max(1, min(4, 56 // max(hero.width, hero.height)))
        hero = hero.resize((hero.width * k, hero.height * k), Image.NEAREST)
    room = CARD_TEXT_Y - 2 - top
    if hero.height > room:
        k = room / hero.height             # 0.9.35: shrunk the way the lineup does, so edges stay clean
        hero = hero.convert("RGBa").resize((max(1, round(hero.width * k)), room), Image.BOX).convert("RGBA")
        hero.putalpha(hero.getchannel("A").point(lambda v: 255 if v > 64 else 0))
    hx = max(2, (ix - 2 - hero.width) // 2) if hero.width <= ix - 4 else (n - hero.width) // 2
    hy = max(top, CARD_TEXT_Y - 2 - hero.height)
    bb = hero.getchannel("A").getbbox()
    if bb:
        # 0.9.35: back to 0.9.33's dusk-blue glow (0.9.34's teal one was too bright)
        glow(im, (hx + bb[0], hy + bb[1], hx + bb[2], hy + bb[3]), CARD_TEXT_Y - 2,
             right=ix - 2 if hero.width <= ix - 4 else None, pad=11, peak=CARD_GLOW_PEAK,
             lit=CARD_GLOW_LIT, ceiling=top - 2, glow_rgb=glow_for(hero))
    # 0.9.34: a thin light-yellow edge round the little map
    ImageDraw.Draw(im).rectangle((ix - 1, iy - 1, ix + inset.width, iy + inset.height), outline=CARD_EDGE + (255,))
    im.alpha_composite(inset, (ix, iy))
    s = inset.width / 128
    cx, cy = birds_map.px(b["lat"], b["lng"])
    star(im, round(ix + cx * s), round(iy + cy * s))
    if star_at is not None:          # 0.9.38: the frame makes the star pulse, so it needs to know where
        star_at[:] = [round(ix + cx * s), round(iy + cy * s)]
    im.alpha_composite(hero, (hx, hy))
    return im.convert("RGB")


CARD_TEXT_Y = 76      # 0.9.32: room for larger words
CARD_TITLE_Y = 2      # 0.9.33: the frame writes "Bird of the Day" here, across the top
CARD_HERO_TOP = 14    # the bird and the small map start below the title
CARD_GLOW_PEAK = 150  # 0.9.33: brighter than the gallery's, so it still shows with the frame turned down
CARD_GLOW_LIT = 90    # the faintest glow drawn: about what still lights at 70% brightness
CARD_EDGE = (175, 165, 95)      # the little map's thin light-yellow edge
GALLERY_TEXT_Y = 106     # the gallery's words start here; the bird sits above


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


def gallery_names(sprites=SPRITES):
    """{code: common name} for every bird with a big picture: those that ship with the add-on and,
    since 0.9.41, those cut from the Gemini sheets in /share."""
    try:
        with open(os.path.join(BUNDLED, "names.json")) as f:
            names = {v: k for k, v in json.load(f).items()}
    except (OSError, ValueError):
        names = {}
    try:
        files = os.listdir(BUNDLED)
    except OSError:
        files = []
    out = {f[:-8]: names.get(f[:-8], f[:-8]) for f in sorted(files) if f.endswith("-big.png")}
    try:                                   # 0.9.41: and every bird cut from the Gemini sheets
        cut = os.listdir(os.path.join(sprites, birdcut.CUT))
    except OSError:
        cut = []
    fills = birdcut.fill_names(FILLS)
    for f in sorted(cut):
        if f.endswith("-big.png") and f[:-8] not in out:
            out[f[:-8]] = fills.get(f[:-8]) or names.get(f[:-8], f[:-8])
    return dict(sorted(out.items(), key=lambda kv: kv[1].lower()))


GALLERY_GLOW = (0.80, 0.88, 1.0)      # a dusk blue; every channel stays above the LEDs' dim limit
GALLERY_PEAK = 125
WARM_GLOW = (1.0, 0.70, 0.42)          # 0.9.36: warm amber behind dark and brown birds
WARM_BELOW = 75       # a bird whose middle brightness is below this gets the warm glow


def glow_for(hero):
    """0.9.36: the glow colour for a bird: warm amber for dark and brown birds (the black duck,
    crow, cormorant, grackle, hawks), so they stand out; the dusk blue for the rest."""
    lit = sorted(max(q[:3]) for q in hero.convert("RGBA").getdata() if q[3] > 100 and max(q[:3]) >= INK)
    if lit and lit[len(lit) // 2] < WARM_BELOW:
        return WARM_GLOW
    return GALLERY_GLOW
LIT = 62                               # channels much below ~60 don't light the panel at all
BAYER4 = ((0, 8, 2, 10), (12, 4, 14, 6), (3, 11, 1, 9), (15, 7, 13, 5))


def compose_gallery(hero, n=128, top=GALLERY_TEXT_Y - 2, glow=None, peak=GALLERY_PEAK, pad=12, inner=0.62):
    """A gallery page's picture: the bird in a soft oval of dusk light that fades out to black,
    centred above the words. The middle of the oval is a smooth gradient that stays lit; its
    outer part thins out as a fine dither, since the panel can't show light dimmer than that."""
    glow = glow or glow_for(hero)
    room = top - 2
    if hero.width > n - 4 or hero.height > room:
        hero = hero.copy()
        hero.thumbnail((n - 4, room), Image.NEAREST)
    x0 = (n - hero.width) // 2
    y0 = 2 + (room - hero.height) * 2 // 3     # sits a little low, near its name
    im = Image.new("RGBA", (n, n), (0, 0, 0, 255))
    bb = hero.getchannel("A").getbbox()
    if bb:
        cx = x0 + (bb[0] + bb[2]) / 2
        cy = y0 + (bb[1] + bb[3]) / 2
        w = (bb[2] - bb[0]) / 2 + pad
        h = (bb[3] - bb[1]) / 2 + pad
        m = max(w, h)
        rx = min((w + m) / 2, cx, n - cx)           # halfway between the bird's shape and a circle
        ry = min((h + m) / 2, cy, top - cy)
        lo = LIT / min(glow[:2])
        px = im.load()
        for y in range(max(0, int(cy - ry)), min(n, int(cy + ry) + 1)):
            for x in range(max(0, int(cx - rx)), min(n, int(cx + rx) + 1)):
                d = math.hypot((x + 0.5 - cx) / rx, (y + 0.5 - cy) / ry)
                if d >= 1:
                    continue
                v = peak - (peak - lo) * min(d / inner, 1) ** 1.4
                if d > inner and BAYER4[y % 4][x % 4] / 16 >= (1 - (d - inner) / (1 - inner)) ** 1.3:
                    continue
                px[x, y] = (int(glow[0] * v), int(glow[1] * v), int(glow[2] * v), 255)
    im.alpha_composite(hero, (x0, y0))
    return im.convert("RGB")


INSET = 38
LINEUP = 6            # 0.9.33: yesterday's birds side by side, larger than on the map
LINEUP_TOP = 10      # 0.9.36: room above for the date (Birds 0.7.0 writes it on a light band)
LINEUP_ROW = 49       # each row's height; the frame writes the picked-out bird's name below both rows
LINEUP_TEXT_Y = 109


LINEUP_FLOOR = 72     # 0.9.34: no part of a lineup bird darker than this, so legs and feet light up


def lift_dark(p, floor, knee=150):
    """0.9.34: the bird's dark parts brought up so they light on the panel, keeping their shading:
    brightness 0..knee is spread over floor..knee, keeping each pixel's hue."""
    p = p.copy()
    px = p.load()
    for y in range(p.height):
        for x in range(p.width):
            c = px[x, y]
            m = max(c[:3])
            if c[3] and m < knee:
                t = floor + m * (knee - floor) / knee
                if m == 0:
                    px[x, y] = (round(t), round(t), min(255, round(t) + 6), c[3])
                else:
                    f = t / m
                    px[x, y] = (min(255, round(c[0] * f)), min(255, round(c[1] * f)), min(255, round(c[2] * f)), c[3])
    return p


def lineup_picture(p, w, h):
    """A bird's big picture brought down to fit w x h. 0.9.34: shrunk with its colours weighted by
    how solid each pixel is, so thin legs and feet keep their own colour instead of fading into the
    dark, then given a hard edge and a floor of brightness (the panel can't show dimmer)."""
    bb = p.getchannel("A").getbbox()
    if bb:
        p = p.crop(bb)
    k = min(w / p.width, h / p.height, 1.0)
    if k < 1:
        p = p.convert("RGBa").resize((max(1, round(p.width * k)), max(1, round(p.height * k))),
                                     Image.BOX).convert("RGBA")
        p.putalpha(p.getchannel("A").point(lambda v: 255 if v > 64 else 0))
    else:
        p = p.copy()
    px = p.load()
    for y in range(p.height):
        for x in range(p.width):
            c = px[x, y]
            m = max(c[:3])
            if c[3] and m < LINEUP_FLOOR:
                if m == 0:
                    px[x, y] = (LINEUP_FLOOR, LINEUP_FLOOR, LINEUP_FLOOR + 6, 255)
                else:
                    f = LINEUP_FLOOR / m
                    px[x, y] = (min(255, round(c[0] * f)), min(255, round(c[1] * f)), min(255, round(c[2] * f)), 255)
    return p


LINEUP_BG = "tile"     # 0.9.38: what the six birds stand on: "tile", "glow", "panel" or "" (black)
LINEUP_TILE = (92, 122, 160)    # a light dusk blue; every channel lights at the frame's 70%
LINEUP_TILE_EDGE = (120, 150, 190)


def _round_rect(im, box, rgb, r=3, edge=None):
    """A filled rectangle with its corners cut round, and a 1 px lighter edge if asked."""
    d = ImageDraw.Draw(im)
    d.rounded_rectangle(box, radius=r, fill=rgb + (255,), outline=(edge + (255,)) if edge else None)


def lineup_backing(im, cells, style):
    """0.9.38: something behind each bird so brown and dark birds don't sit on black.
    cells: [(x0, y0, x1, y1)] for each bird's cell."""
    if style == "panel" and cells:
        x0 = min(c[0] for c in cells); y0 = min(c[1] for c in cells)
        x1 = max(c[2] for c in cells); y1 = max(c[3] for c in cells)
        _round_rect(im, (x0, y0, x1, y1), LINEUP_TILE, r=4, edge=LINEUP_TILE_EDGE)
    elif style == "tile":
        for c in cells:
            _round_rect(im, c, LINEUP_TILE, r=3, edge=LINEUP_TILE_EDGE)


def compose_lineup(pics, n=128, style=None, cells_out=None):
    """Up to six birds in two rows of three, each standing on the bottom of its cell; returns
    (picture, [(x, y, w, h)]) with each bird's box. 0.9.38: each bird on a light blue tile, whose
    corners (x0, y0, x1, y1) go into cells_out if given."""
    style = LINEUP_BG if style is None else style
    im = Image.new("RGBA", (n, n), (0, 0, 0, 255))
    k = len(pics)
    rows = [pics[:3], pics[3:]] if k > 3 else [pics]
    if k == 4:
        rows = [pics[:2], pics[2:]]
    elif k == 5:
        rows = [pics[:3], pics[3:]]
    boxes, cells, spots = [], [], []
    for r, row in enumerate(rows):
        cw = n // 3 if len(row) >= 3 else (44 if len(row) == 2 else 60)
        x_left = (n - cw * len(row)) // 2
        y_top = LINEUP_TOP + r * LINEUP_ROW if len(rows) == 2 else LINEUP_TOP + LINEUP_ROW // 2
        for c, p in enumerate(row):
            x = x_left + c * cw + (cw - p.width) // 2
            y = y_top + LINEUP_ROW - 3 - p.height
            spots.append((p, x, y))
            boxes.append((x, y, p.width, p.height))
            cells.append((x_left + c * cw + 1, y_top + 1, x_left + (c + 1) * cw - 2, y_top + LINEUP_ROW - 1))
    lineup_backing(im, cells, style)
    if cells_out is not None:
        cells_out[:] = cells if style in ("tile", "glow") else []
    for (p, x, y), (cx0, cy0, cx1, cy1) in zip(spots, cells):
        if style == "glow":
            bb = p.getchannel("A").getbbox()
            if bb:
                glow(im, (x + bb[0], y + bb[1], x + bb[2], y + bb[3]), cy1 + 1, pad=6, left=cx0,
                     right=cx1 + 1, ceiling=cy0, peak=CARD_GLOW_PEAK, lit=CARD_GLOW_LIT)
        im.alpha_composite(p, (x, y))
    return im.convert("RGB"), boxes


def png(im):
    buf = io.BytesIO()
    q = im.convert("RGB").quantize(colors=128, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    q.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ---- the service ---------------------------------------------------------------------------

class EBirdError(Exception):
    pass


class Birds:
    def __init__(self, session, key, enabled=True, folder=FOLDER, sprites=SPRITES, zone=None, version=""):
        self.session = session
        self.key = (key or "").strip()
        self.enabled = enabled
        self.folder = folder
        self.sprites = sprites
        self.zone = zone or (lambda: None)
        self.ua = f"ArtMatrixBridge/{version} (Home Assistant add-on)"
        self.map = birds_map.JPMap(folder)
        path, stops = birds_map.train_path()
        self.train = {"path": [list(p) for p in path], "stops": stops}   # the frame runs a train on it
        self.status = "starting" if enabled else "off"
        self.day = None           # the summary shown
        self.pick = None
        self.chosen = []
        self.map_png = None
        self.card_png = None
        self.lineup_png = None
        self.star = None          # 0.9.38: where the bird of the day's star is on its page
        self.art_sig = None
        self.gallery_cache = {}
        self.fetched_at = 0.0
        self.calls = 0
        self.names = self._read("names.json", {})
        self.log = self._read("days.json", {})
        self.last = self._read("day.json", None)

    # -- files
    def _read(self, name, default):
        try:
            with open(os.path.join(self.folder, name)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def _write(self, name, value):
        os.makedirs(self.folder, exist_ok=True)
        p = os.path.join(self.folder, name)
        with open(p + ".tmp", "w") as f:
            json.dump(value, f)
        os.replace(p + ".tmp", p)

    # -- eBird
    async def _get(self, path, params=None):
        self.calls += 1
        async with self.session.get(API + path, params=params or {},
                                    headers={"X-eBirdApiToken": self.key, "User-Agent": self.ua},
                                    timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status in (401, 403):
                raise EBirdError("eBird turned the key down: check ebird_api_key")
            if r.status == 429:
                raise EBirdError("eBird asked us to slow down")
            if r.status != 200:
                raise EBirdError(f"eBird answered {r.status}")
            return await r.json(content_type=None)

    async def fetch_day(self, day):
        y, m, d = day.split("-")
        lists = []
        for c in COUNTIES:
            got = await self._get(f"/product/lists/{c}/{int(y)}/{int(m)}/{int(d)}", {"maxResults": 200})
            lists += [it for it in got if isinstance(it, dict)]
        mine = []
        for it in lists:
            loc = _loc(it)
            if loc and inside(loc[0], loc[1]) and (it.get("subId") or it.get("subID")):
                mine.append(it)
        mine.sort(key=lambda it: -(it.get("numSpecies") or 0))
        cache = os.path.join(self.folder, "checklists")
        os.makedirs(cache, exist_ok=True)
        checklists = {}
        for it in mine[:MAX_LISTS]:
            sid = it.get("subId") or it.get("subID")
            p = os.path.join(cache, f"{sid}.json")
            try:
                with open(p) as f:
                    checklists[sid] = json.load(f)
                continue
            except (OSError, ValueError):
                pass
            cl = await self._get(f"/product/checklist/view/{sid}")
            checklists[sid] = {"obs": [{"speciesCode": o.get("speciesCode"), "howManyStr": o.get("howManyStr")}
                                       for o in cl.get("obs") or []]}
            with open(p, "w") as f:
                json.dump(checklists[sid], f)
            await asyncio.sleep(0.5)
        notable = await self._get("/data/obs/geo/recent/notable",
                                  {"lat": CENTRE[0], "lng": CENTRE[1], "dist": 3, "back": 2, "detail": "simple"})
        codes = {o.get("speciesCode") for cl in checklists.values() for o in cl["obs"]} - {None}
        missing = sorted(c for c in codes if c not in self.names)
        for i in range(0, len(missing), 50):
            got = await self._get("/ref/taxonomy/ebird", {"fmt": "json", "species": ",".join(missing[i:i + 50])})
            for t in got or []:
                self.names[t.get("speciesCode")] = {k: t.get(k, "") for k in
                                                    ("comName", "sciName", "familyComName", "category", "reportAs")}
        self._write("names.json", self.names)
        self._prune_cache(cache)
        return summarise(lists, checklists, notable or [], self.names, day)

    def _prune_cache(self, cache):
        cutoff = time.time() - 10 * 86400
        for f in os.listdir(cache):
            p = os.path.join(cache, f)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except OSError:
                pass

    # -- the day
    def take(self, day_sum):
        """Rank a day's birds, pick, remember, and draw."""
        self.log[day_sum["day"]] = sorted(day_sum["species"])
        for d in sorted(k for k in self.log if k != "_")[:-KEEP_DAYS]:
            self.log.pop(d, None)
        prev = (self.last or {}).get("pick") if (self.last or {}).get("day") != day_sum["day"] else \
            (self.last or {}).get("prev_pick")
        past = {d: set(v) for d, v in self.log.items() if d not in ("_", day_sum["day"])}
        ranked = rank(day_sum, past, prev)
        pick, chosen = choose(ranked)
        out = []
        for s in chosen:
            prefer = (42.3188, -71.1203) if s["code"] == "amerob" else None
            lat, lng, words = best_spot(s, prefer)
            out.append({"code": s["code"], "name": s["name"], "sci": s.get("sci", ""), "family": s.get("family", ""),
                        "notable": s["notable"], "count": s["count"], "lists": s["lists"],
                        "lat": round(lat, 5), "lng": round(lng, 5), "where": words,
                        "first": all(s["code"] not in v for v in past.values()) and len(past) >= 30})
        self.day = {"day": day_sum["day"], "lists": day_sum["lists"], "species": len(day_sum["species"]),
                    "notable": sum(1 for s in day_sum["species"].values() if s["notable"])}
        self.chosen = out
        self.pick = out[0] if pick else None
        if pick and out and out[0]["code"] != pick["code"]:
            self.pick = next((b for b in out if b["code"] == pick["code"]), out[0])
        self.last = {"day": day_sum["day"], "summary": self.day, "birds": out,
                     "pick": self.pick and self.pick["code"], "prev_pick": prev}
        self._write("day.json", self.last)
        self._write("days.json", self.log)
        self.art_sig = None
        self.draw()

    def _art_signature(self):
        sig = []
        for b in self.chosen:
            for w in ("map", "big"):
                folder = os.path.join(self.sprites, f"bird-{b['code'].lower()}-{w}")
                try:
                    sig.append((b["code"], w, os.path.getmtime(folder)))
                except OSError:
                    sig.append((b["code"], w, 0))
        return tuple(sig) + (self.map.source,)

    def draw(self):
        sig = self._art_signature()
        if sig == self.art_sig and self.map_png:
            return
        base = self.map.picture()
        pics = []
        for b in self.chosen:
            p = art_for(b, "map", self.sprites)
            if p is not None and (p.width > 24 or p.height > 20):
                p.thumbnail((24, 20), Image.NEAREST)
            pics.append(p if p is not None else silhouette(b["family"], b["notable"], "map", b.get("name", "")))
            b["art"] = p is not None
        im, boxes = compose_map(base, self.chosen, pics)
        for b, box in zip(self.chosen, boxes):
            b["box"] = list(box)
        self.map_png = png(im)
        if self.pick:
            hero = art_for(self.pick, "big", self.sprites)
            self.pick["big_art"] = hero is not None
            if hero is None:
                hero = (art_for(self.pick, "map", self.sprites)
                        or silhouette(self.pick["family"], self.pick["notable"], "big", self.pick.get("name", "")))
            spot = []
            self.card_png = png(compose_card(self.map.picture(INSET, streets=False), self.pick, hero, star_at=spot))
            self.star = spot or None
        missing = [b["name"] for b in self.chosen if not b.get("art")]
        if missing:
            LOG.info("birds: no picture yet for %s", ", ".join(missing))
        self.lineup_png = None
        line = self.chosen if len(self.chosen) <= LINEUP else [b for b in self.chosen if b is not self.pick]
        line = line[:LINEUP]
        for b in self.chosen:
            b["lbox"] = None
            b["lcell"] = None
        if line:
            lpics = []
            for b in line:
                # 0.9.39: a picture drawn at the tiles' own size, where there is one (the wood duck)
                p = art_for(b, "small", self.sprites) or art_for(b, "big", self.sprites)
                if p is None:
                    p = art_for(b, "map", self.sprites)
                    if p is not None:
                        k = max(1, min(3, 36 // max(p.width, p.height)))
                        p = p.resize((p.width * k, p.height * k), Image.NEAREST)
                if p is None:
                    p = standin(b["family"], "small", b.get("name", ""))
                if p is None:
                    p = silhouette(b["family"], b["notable"])
                    p = p.resize((p.width * 3, p.height * 3), Image.NEAREST)
                lpics.append(lineup_picture(p, 40, LINEUP_ROW - 6))
            cells = []
            im, lboxes = compose_lineup(lpics, cells_out=cells)
            for k, (b, box) in enumerate(zip(line, lboxes)):
                b["lbox"] = list(box)
                b["lcell"] = list(cells[k]) if k < len(cells) else None   # 0.9.38: the frame outlines it
            self.lineup_png = png(im)
        self.art_sig = sig

    # -- loop
    def yesterday(self):
        z = self.zone()
        now = dt.datetime.now(z) if z else _now()
        return (now.date() - dt.timedelta(days=1)).isoformat(), now

    async def cut_sheets(self):
        """0.9.41: cut the Gemini bird sheets in /share into one picture per bird (only new ones)."""
        try:
            if await asyncio.get_running_loop().run_in_executor(None, birdcut.cut_all, self.sprites, FILLS):
                global ART_NAMES
                ART_NAMES = None
                self.art_sig = None
        except Exception:   # noqa: BLE001
            LOG.exception("birds: cutting the bird sheets failed")

    async def run(self):
        if not self.enabled:
            return
        await self.cut_sheets()
        if self.last and self.last.get("birds"):
            self.chosen = self.last["birds"]
            self.pick = next((b for b in self.chosen if b["code"] == self.last.get("pick")), None)
            self.day = self.last.get("summary")
            self.draw()
        while True:
            try:
                if await self.map.ensure(self.session, self.ua):
                    self.art_sig = None
                day, now = self.yesterday()
                due = (now.hour, now.minute) >= RUN_AT or not self.last
                if not self.key:
                    self.status = "needs an eBird key (ebird_api_key)"
                elif due and (self.last or {}).get("day") != day:
                    await self.cut_sheets()
                    self.status = "asking eBird"
                    self.calls = 0
                    self.take(await self.fetch_day(day))
                    self.fetched_at = time.time()
                    self.status = "ok"
                    LOG.info("birds: %s: %d species on %d checklists, %d notable; bird of the day %s (%d calls)",
                             day, self.day["species"], self.day["lists"], self.day["notable"],
                             self.pick and self.pick["name"], self.calls)
                elif self.status not in ("ok",) and self.last:
                    self.status = "ok"
                self.draw()
                await asyncio.sleep(60)
            except EBirdError as e:
                self.status = str(e)
                LOG.warning("birds: %s", e)
                await asyncio.sleep(1800)
            except Exception as e:   # noqa: BLE001  never take the bridge down
                self.status = f"error: {type(e).__name__}"
                LOG.exception("birds: failed")
                await asyncio.sleep(1800)

    # -- answers
    def answer(self):
        self.draw() if self.chosen else None
        return {"status": self.status, "day": self.day, "map_source": self.map.source,
                "birds": [{k: b.get(k) for k in ("code", "name", "where", "notable", "count", "lists", "box",
                                                  "art", "first", "lbox", "lcell")} for b in self.chosen],
                "pick": None if not self.pick else {k: self.pick.get(k) for k in
                                                     ("code", "name", "sci", "where", "notable", "count", "lists",
                                                      "first", "big_art")},
                "text_y": CARD_TEXT_Y, "title_y": CARD_TITLE_Y, "lineup_text_y": LINEUP_TEXT_Y, "lineup_top": LINEUP_TOP,
                "star": self.star if self.pick else None,
                "credit": "eBird", "train": self.train,
                "v": abs(hash(self.art_sig)) % 100000 if self.art_sig else 0}

    # -- the gallery: every bird with a picture, one at a time
    def gallery(self, today=None):
        """The gallery's birds in today's order: yesterday's birds first, then the rest in an
        order that changes each day. Each with when it was last seen here, from the log."""
        names = gallery_names(self.sprites)
        days = sorted(d for d in self.log if d != "_")
        last, count = {}, {}
        for d in days:
            for c in self.log[d]:
                last[c] = d
                count[c] = count.get(c, 0) + 1
        newest = days[-1] if days else None
        today = today or (self.yesterday()[1].date().isoformat())
        rest = sorted(names)
        random.Random(today).shuffle(rest)
        first = [c for c in (self.log.get(newest) or []) if c in names] if newest else []
        order = first + [c for c in rest if c not in first]
        sig = abs(hash((today, tuple(order), tuple(sorted(last.items()))))) % 100000
        return {"day": newest, "v": sig, "text_y": GALLERY_TEXT_Y,
                "birds": [{"code": c, "name": names[c], "seen": last.get(c), "days": count.get(c, 0)}
                          for c in order]}

    def gallery_png(self, code):
        code = (code or "").lower()
        if code not in gallery_names(self.sprites):
            return None
        hero = art(code, "big", self.sprites)
        if hero is None:
            return None
        key = (code, _mtime(os.path.join(BUNDLED, f"{code}-big.png"))
               or _mtime(os.path.join(self.sprites, birdcut.CUT, f"{code}-big.png")))
        got = self.gallery_cache.get(code)
        if got and got[0] == key:
            return got[1]
        body = png(compose_gallery(hero))
        if len(self.gallery_cache) > 40:
            self.gallery_cache.clear()
        self.gallery_cache[code] = (key, body)
        return body

    def summary(self):
        need = [f"bird-{b['code']}-map ({b.get('name')})" for b in self.chosen if not b.get("art")]
        if self.pick and not self.pick.get("big_art"):
            need.append(f"bird-{self.pick['code']}-big")
        return {"status": self.status, "day": self.day, "pick": self.pick and self.pick["name"],
                "map": self.map.source, "map_error": self.map.error, "needs_art": need}
