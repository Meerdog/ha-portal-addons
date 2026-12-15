"""The Harbor mode's day: how many boats of each kind came through Boston Harbor
today, and a ship of the day with a short profile (frame release 36).

The ship of the day is the most unusual big ship seen today: a kind that comes
rarely (cruise ships, LNG carriers, car carriers) or a ship not seen before
counts for more, and a longer ship a little more. Once chosen it stays unless a
clearly more unusual one comes in later. Until a big ship comes in after
midnight, yesterday's stays up.

Its profile comes from what the ship sends over AIS (kind, size, destination),
the add-on's own tracks (when it came in and left, earlier visits) and, once a
day for the chosen ship, Open Waters' detail for it, which carries registered
particulars from public sources such as Wikidata where they exist (year built,
builder, operator, tonnage, former names). Facts that aren't there are left out.
"""

import logging
import math
import time

LOG = logging.getLogger("art_matrix_bridge")

KINDS = ["lng", "tanker", "container", "autos", "cargo", "cruise", "ferry", "tug",
         "service", "fishing", "pleasure", "other"]
BIG = {"lng", "tanker", "container", "autos", "cargo", "cruise"}
ONE = {"lng": "LNG carrier", "tanker": "Tanker", "container": "Container ship",
       "autos": "Car carrier", "cargo": "Cargo ship", "cruise": "Cruise ship"}
RARE = {"cruise": 3.0, "lng": 2.5, "autos": 1.5, "cargo": 1.0, "container": 1.0, "tanker": 0.5}
KEEP_DAYS = 120
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
HOME = ("BOS", "BOSTON", "US BOS", "USBOS", "US-BOS", "CHELSEA", "EVERETT")

# the flag a ship's MMSI says it flies (its first three digits), for the common ones
MID = {}
for _codes, _flag in (
        ((205,), "Belgium"), ((209, 210, 212), "Cyprus"), ((211, 218), "Germany"),
        ((219, 220), "Denmark"), ((224, 225), "Spain"), ((226, 227, 228), "France"),
        ((215, 229, 248, 249, 256), "Malta"), ((230,), "Finland"), ((232, 233, 234, 235), "the UK"),
        ((236,), "Gibraltar"), ((237, 239, 240, 241), "Greece"), ((244, 245, 246), "the Netherlands"),
        ((247,), "Italy"), ((250,), "Ireland"), ((251,), "Iceland"), ((255, 263), "Portugal"),
        ((257, 258, 259), "Norway"), ((261,), "Poland"), ((265, 266), "Sweden"), ((269,), "Switzerland"),
        ((271,), "Turkey"), ((275,), "Latvia"), ((276,), "Estonia"), ((277,), "Lithuania"),
        ((304, 305), "Antigua and Barbuda"), ((308, 309, 311), "the Bahamas"), ((310,), "Bermuda"),
        ((312,), "Belize"), ((314,), "Barbados"), ((316,), "Canada"), ((319,), "the Cayman Islands"),
        ((303, 338, 366, 367, 368, 369), "the United States"), ((341,), "St Kitts and Nevis"),
        ((345,), "Mexico"), ((351, 352, 353, 354, 355, 356, 357, 370, 371, 372, 373, 374), "Panama"),
        ((375, 376, 377), "St Vincent"), ((378,), "the British Virgin Islands"),
        ((403,), "Saudi Arabia"), ((412, 413, 414), "China"), ((416,), "Taiwan"), ((419,), "India"),
        ((431, 432), "Japan"), ((440, 441), "South Korea"), ((466,), "Qatar"), ((470, 471), "the UAE"),
        ((477,), "Hong Kong"), ((518,), "the Cook Islands"), ((525,), "Indonesia"), ((533,), "Malaysia"),
        ((538,), "the Marshall Islands"), ((548,), "the Philippines"), ((563, 564, 565, 566), "Singapore"),
        ((567,), "Thailand"), ((574,), "Vietnam"), ((576, 577), "Vanuatu"), ((620,), "Comoros"),
        ((636, 637), "Liberia"), ((667,), "Sierra Leone"), ((671,), "Togo"), ((710,), "Brazil"),
        ((725,), "Chile"), ((730,), "Colombia")):
    for _c in _codes:
        MID[_c] = _flag

# keys Open Waters' detail may use for each fact; the first found wins
WANT = {
    "built": ("year_built", "yearbuilt", "built_year", "build_year", "built", "year_of_build",
              "completed", "inception", "launched"),
    "builder": ("builder", "shipbuilder", "shipyard", "manufacturer"),
    "operator": ("operator", "manager", "operated_by"),
    "owner": ("owner", "owned_by", "registered_owner"),
    "gt": ("gross_tonnage", "grosstonnage", "gt", "gross_tons", "tonnage"),
    "dwt": ("deadweight", "dwt", "deadweight_tonnage"),
    "former": ("former_names", "formernames", "previous_names", "former_name", "ex_names"),
    "flag": ("flag", "flag_state", "country_of_registry", "registry", "flag_country"),
    "beam": ("beam", "width", "breadth"),
    "length": ("length", "loa", "length_overall"),
    "dest": ("destination", "dest"),
    "home": ("home_port", "homeport", "port_of_registry"),
}


def metres(lat1, lon1, lat2, lon2):
    kx = 111320.0 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lon2 - lon1) * kx, (lat2 - lat1) * 111320.0)


def day_of(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


def hm(t, today):
    """'6:20am', or 'Sun 6:20am' when it isn't today."""
    lt = time.localtime(t)
    s = "%d:%02d%s" % (lt.tm_hour % 12 or 12, lt.tm_min, "am" if lt.tm_hour < 12 else "pm")
    if day_of(t) != today:
        s = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[lt.tm_wday] + " " + s
    return s


def nice(text):
    text = " ".join(str(text).split())
    if text != text.upper():
        return text
    return " ".join(w if len(w) <= 3 and w.isalpha() and w not in ("SEA", "BAY", "THE", "NEW") else w.title()
                    for w in text.split())


def _value(v):
    """A fact's value, from a plain value, {'value': ...} or a list of them."""
    if isinstance(v, dict):
        for k in ("value", "label", "name", "en"):
            if k in v:
                return _value(v[k])
        return None
    if isinstance(v, (list, tuple)):
        vals = [x for x in (_value(x) for x in v) if x not in (None, "")]
        return vals or None
    return v


def _leaves(doc, out, depth=0):
    if depth > 5:
        return
    if isinstance(doc, dict):
        for k, v in doc.items():
            key = str(k).lower().replace("-", "_").replace(" ", "_")
            if key in ("attribution", "sources", "provenance", "geometry"):
                continue
            val = _value(v) if not isinstance(v, dict) or "value" in v or "label" in v else None
            if val not in (None, "") and key not in out:
                out[key] = val
            if isinstance(v, (dict, list)):
                _leaves(v, out, depth + 1)
    elif isinstance(doc, list):
        for v in doc[:20]:
            _leaves(v, out, depth + 1)


def parse_detail(doc):
    """The facts we use from Open Waters' answer for one vessel."""
    leaves = {}
    _leaves(doc, leaves)
    got = {}
    for fact, keys in WANT.items():
        for k in keys:
            if k in leaves:
                got[fact] = leaves[k]
                break
    out = {}
    b = got.get("built")
    if b is not None:
        try:
            y = int(str(b if not isinstance(b, list) else b[0])[:4])
            if 1900 <= y <= 2100:
                out["built"] = y
        except ValueError:
            pass
    for f in ("builder", "operator", "owner", "flag", "home", "dest"):
        v = got.get(f)
        if isinstance(v, list):
            v = v[0]
        if isinstance(v, str) and v.strip() and not v.strip().isdigit():
            out[f] = nice(v.strip())[:40]
    for f in ("gt", "dwt", "beam", "length"):
        v = got.get(f)
        if isinstance(v, list):
            v = v[0]
        try:
            v = float(str(v).replace(",", "").split()[0])
            if v > 0:
                out[f] = v
        except (TypeError, ValueError, IndexError):
            pass
    v = got.get("former")
    if isinstance(v, str):
        v = [x.strip() for x in v.replace(";", ",").split(",")]
    if isinstance(v, list):
        names = [nice(x)[:24] for x in v if isinstance(x, str) and x.strip()]
        if names:
            out["former"] = names[:2]
    return out, sorted(leaves)[:60]


class Day:
    def __init__(self):
        self.date = day_of(time.time())
        self.since = self.date        # the first day the add-on kept these
        self.seen = {}                # mmsi -> kind, today
        self.pick = None              # today's ship of the day
        self.prev = None              # yesterday's card, until a big ship comes today
        self.visits = {}              # mmsi -> {"n": name, "k": kind, "d": [dates]} (big ships)
        self.details = {}             # mmsi -> parse_detail facts and "at"
        self.tried = {}               # mmsi -> when its detail was last asked for

    def load(self, doc):
        if not isinstance(doc, dict):
            return
        self.since = doc.get("since") or self.since
        self.visits = doc.get("visits") or {}
        self.details = doc.get("details") or {}
        self.prev = doc.get("prev")
        if doc.get("date") == self.date:
            self.seen = doc.get("seen") or {}
            self.pick = doc.get("pick")
        cut = day_of(time.time() - KEEP_DAYS * 86400)
        for m in list(self.visits):
            self.visits[m]["d"] = [d for d in self.visits[m].get("d", []) if d >= cut][-30:]
            if not self.visits[m]["d"]:
                del self.visits[m]
        for m in list(self.details):
            if self.details[m].get("at", 0) < time.time() - KEEP_DAYS * 86400:
                del self.details[m]

    def dump(self):
        return {"date": self.date, "since": self.since, "seen": self.seen, "pick": self.pick,
                "prev": self.prev, "visits": self.visits, "details": self.details}

    def roll(self, ships, now):
        """At midnight: keep yesterday's ship of the day for the night, start a new count."""
        today = day_of(now)
        if today == self.date:
            return
        if self.pick:
            card = self.card(ships, self.pick, now)
            if card:
                card["day"] = self.date
                self.prev = card
        self.date, self.seen, self.pick = today, {}, None

    def saw(self, ships, mmsi, s, now):
        self.roll(ships, now)
        self.seen[mmsi] = s["kind"]
        if s["kind"] in BIG:
            v = self.visits.setdefault(mmsi, {"d": []})
            v["n"], v["k"] = s["name"], s["kind"]
            if not v["d"] or v["d"][-1] != self.date:
                v["d"].append(self.date)
            self._choose(ships)

    def _score(self, mmsi, ships):
        s = ships.ships.get(mmsi) or {}
        kind = s.get("kind") or self.seen.get(mmsi)
        before = [d for d in (self.visits.get(mmsi) or {}).get("d", []) if d < self.date]
        novel = 0.0 if self.date == self.since else (3.0 if not before else 1.5 if len(before) == 1 else 0.0)
        return RARE.get(kind, 0) + novel + (s.get("len") or 0) / 150.0

    def _choose(self, ships):
        cands = [m for m, k in self.seen.items() if k in BIG]
        if not cands:
            return
        best = max(cands, key=lambda m: self._score(m, ships))
        if self.pick not in self.seen or self.pick is None or \
                self._score(best, ships) > self._score(self.pick, ships) + 1.0:
            if best != self.pick:
                self.pick = best
                LOG.info("ships: ship of the day is now %s", (ships.ships.get(best) or {}).get("name") or best)

    def wants_detail(self, now):
        """The ship whose detail to ask Open Waters for now, if any."""
        m = self.pick
        if not m:
            return None
        d = self.details.get(m)
        if d and now - d.get("at", 0) < 20 * 86400:
            return None
        if now - self.tried.get(m, 0) < 30 * 60:
            return None
        self.tried[m] = now
        return m

    def took_detail(self, mmsi, doc, now):
        facts, keys = parse_detail(doc)
        facts["at"] = now
        self.details[mmsi] = facts
        LOG.info("ships: details for %s: found %s (fields given: %s)", mmsi,
                 ", ".join(k for k in facts if k != "at") or "nothing we use", ", ".join(keys))
        if len(self.details) > 300:
            for m in sorted(self.details, key=lambda m: self.details[m].get("at", 0))[:50]:
                del self.details[m]

    # ---- what the frame gets ------------------------------------------------------

    def counts(self):
        return [sum(1 for k in self.seen.values() if k == kind) for kind in KINDS]

    def card(self, ships, mmsi, now):
        s = ships.ships.get(mmsi)
        if not s:
            return None
        d = self.details.get(mmsi) or {}
        facts = []
        length = s.get("len") or d.get("length")
        what = ONE.get(s["kind"], "Ship")
        if length:
            what += ", %s ft long" % format(int(round(length * 3.281)), ",")
            if d.get("beam"):
                what += " and %d ft wide" % round(d["beam"] * 3.281)
        facts.append(what)
        # when it came and went, from the add-on's own track
        today = day_of(now)
        tr = ships.tracks.get(mmsi) or []
        # its first fix inside the harbor (the add-on hears ships well out to sea)
        inside = [p for p in tr if p[2] < -70.86 and 42.25 < p[1] < 42.41]
        first = inside[0] if inside else (tr[0] if tr else None)
        live = now - s["seen"] < 20 * 60
        if first:
            later = [p for p in tr if 0 <= p[0] - first[0] < 3 * 3600]
            came = max(metres(first[1], first[2], p[1], p[2]) for p in later) > 1500
            if not came and now - first[0] > 47 * 3600:
                when = "Here 2 days or more"
            else:
                when = ("Came in at " if came else "Here since ") + hm(first[0], today)
            if not live:
                when += ", left at " + hm(s["seen"], today)
            elif s.get("moored") and s.get("place"):
                when += ", at " + s["place"]
            elif ships._going(s) == "out":
                when += ", heading out now"
            elif ships._going(s) == "in" and came:
                when += ", on its way in"
            facts.append(when)
        dest = s.get("dest") or d.get("dest") or ""
        if dest and not any(h in dest.upper() for h in HOME):
            facts.append("Bound for " + nice(dest))
        flag = d.get("flag")
        if not flag:
            try:
                flag = MID.get(int(str(mmsi)[:3]))
            except ValueError:
                flag = None
        if flag:
            facts.append("Flies the flag of " + flag)
        if d.get("built") and d.get("builder"):
            facts.append("Built in %d by %s" % (d["built"], d["builder"]))
        elif d.get("built"):
            facts.append("Built in %d" % d["built"])
        elif d.get("builder"):
            facts.append("Built by " + d["builder"])
        if d.get("operator"):
            facts.append("Run by " + d["operator"])
        elif d.get("owner"):
            facts.append("Owned by " + d["owner"])
        if d.get("gt"):
            facts.append("%s gross tons" % format(int(round(d["gt"])), ","))
        elif d.get("dwt"):
            facts.append("Carries up to %s tons" % format(int(round(d["dwt"])), ","))
        if d.get("former"):
            facts.append("Once called " + " and ".join(d["former"]))
        if length and length >= 241:
            facts.append("Longer than the Hancock Tower is tall")
        elif length and length >= 228:
            facts.append("Longer than the Prudential is tall")
        # earlier visits: the days it was here before this stay
        days = sorted(set((self.visits.get(mmsi) or {}).get("d", [])))
        stay = today
        while days and stay in days:
            t = time.mktime(time.strptime(stay, "%Y-%m-%d")) - 43200
            prev = day_of(t)
            if prev not in days:
                break
            stay = prev
        earlier = [x for x in days if x < stay]
        if earlier:
            facts.append("Last here %s %d" % (MONTHS[int(earlier[-1][5:7]) - 1], int(earlier[-1][8:10])))
        elif self.since < stay:
            facts.append("First visit I've seen since %s %d" % (MONTHS[int(self.since[5:7]) - 1],
                                                                 int(self.since[8:10])))
        # the same, as rows in a fixed order (Harbor 0.5.0 and newer): "" where unknown
        rows = [["Type", ONE.get(s["kind"], "Ship")]]
        size = ""
        if length:
            size = "%s ft long" % format(int(round(length * 3.281)), ",")
            if d.get("beam"):
                size = "%s x %d ft" % (format(int(round(length * 3.281)), ","), round(d["beam"] * 3.281))
        rows.append(["Size", size])
        built = ""
        if d.get("built"):
            built = str(d["built"]) + (", " + d["builder"] if d.get("builder") else "")
        elif d.get("builder"):
            built = d["builder"]
        rows.append(["Built", built])
        rows.append(["Flag", flag or ""])
        here = ""
        if first:
            if not came and now - first[0] > 47 * 3600:
                here = "2 days or more"
            else:
                here = ("In " if came else "Since ") + hm(first[0], today)
            if not live:
                here += ", left " + hm(s["seen"], today)
            elif s.get("moored") and s.get("place"):
                here += ", " + s["place"]
            elif ships._going(s) == "out":
                here += ", heading out"
            elif ships._going(s) == "in" and came:
                here += ", coming in"
        rows.append(["Here", here])
        rows.append(["To", nice(dest) if dest and not any(h in dest.upper() for h in HOME) else ""])
        if earlier:
            seen = "Last here %s %d" % (MONTHS[int(earlier[-1][5:7]) - 1], int(earlier[-1][8:10]))
        elif self.since < stay:
            seen = "First visit"
        else:
            seen = ""
        rows.append(["Seen", seen])
        if d.get("operator") or d.get("owner"):
            rows.append(["Line", d.get("operator") or d.get("owner")])
        if d.get("gt"):
            rows.append(["Tons", "%s gross" % format(int(round(d["gt"])), ",")])
        elif d.get("dwt"):
            rows.append(["Tons", "%s dwt" % format(int(round(d["dwt"])), ",")])
        return {"n": s.get("name") or "Unnamed", "k": KINDS.index(s["kind"]), "facts": facts, "rows": rows}

    def answer(self, ships, now):
        self.roll(ships, now)
        card = self.card(ships, self.pick, now) if self.pick else None
        if card:
            card["today"] = 1
        elif self.prev:
            card = dict(self.prev, today=0)
        return {"date": self.date, "c": self.counts(), "n": len(self.seen), "pick": card}
