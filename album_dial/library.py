"""The album library: albums, sets and NFC cards, kept as one JSON file.

Everything the Dial needs comes from here. Each change bumps `rev`, and the
Dial asks for the library with the rev it already has, so it only downloads
when something changed.

Kept deliberately small (an ESP32-S3 without PSRAM reads the Dial's copy):
ids are 8 hex characters, and the Dial's view leaves out anything it doesn't use.
"""
import csv
import io
import json
import os
import re
import secrets
import time

ID_OK = re.compile(r"^[0-9a-f]{8}$")
ALBUM_ID = re.compile(r"^[0-9A-Za-z]{22}$")
UID_OK = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){3,9}$")
SORTS = ("added", "artist", "year", "title")
MAX_ALBUMS = 2000
MAX_SETS = 100
MAX_CARDS = 500
UNKNOWN_KEPT = 5
TEXT_MAX = 120


def new_id():
    return secrets.token_hex(4)


def clean_text(value, limit=TEXT_MAX):
    value = "" if value is None else str(value)
    value = re.sub(r"[\x00-\x1f\x7f]", " ", value).strip()
    return re.sub(r"\s+", " ", value)[:limit]


def clean_year(value):
    m = re.search(r"\b(1[89]\d\d|20\d\d)\b", str(value or ""))
    return int(m.group(1)) if m else None


def spotify_album_id(text):
    """The 22-character album id from a Spotify album link or URI, or None."""
    text = (text or "").strip()
    m = re.search(r"spotify:album:([0-9A-Za-z]{22})\b", text)
    if not m:
        m = re.search(r"open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-zA-Z]{2})?/)?album/([0-9A-Za-z]{22})\b", text)
    return m.group(1) if m else None


def album_uri(text):
    aid = spotify_album_id(text)
    return f"spotify:album:{aid}" if aid else ""


def clean_uid(text):
    """A card's UID as upper-case hex pairs with colons (04:A1:...), or None."""
    hexes = re.sub(r"[^0-9A-Fa-f]", "", str(text or "")).upper()
    if len(hexes) % 2 or not 8 <= len(hexes) <= 20:
        return None
    uid = ":".join(hexes[i:i + 2] for i in range(0, len(hexes), 2))
    return uid if UID_OK.match(uid) else None


class LibraryError(ValueError):
    """A change the library refuses; the message is shown on the page."""


class Library:
    def __init__(self, path):
        self.path = path
        self.data = {"rev": 1, "albums": [], "sets": [], "cards": [], "unknown": []}
        self.dial_seen = {"rev": 0, "at": 0}
        self.load()

    # ---- storage -------------------------------------------------------------

    def load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            # keep the broken file for a look later instead of overwriting it
            os.replace(self.path, self.path + f".broken-{int(time.time())}")
            return
        for key in ("albums", "sets", "cards", "unknown"):
            data.setdefault(key, [])
        data["rev"] = int(data.get("rev") or 1)
        self.data = data

    def save(self, bump=True):
        if bump:
            self.data["rev"] += 1
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, self.path)

    @property
    def rev(self):
        return self.data["rev"]

    # ---- lookups -------------------------------------------------------------

    def album(self, aid):
        return next((a for a in self.data["albums"] if a["id"] == aid), None)

    def set(self, sid):
        return next((s for s in self.data["sets"] if s["id"] == sid), None)

    def card(self, uid):
        return next((c for c in self.data["cards"] if c["uid"] == uid), None)

    def album_by_uri(self, uri):
        return next((a for a in self.data["albums"] if uri and a.get("uri") == uri), None)

    def album_by_name(self, artist, title):
        key = (artist.casefold(), title.casefold())
        return next((a for a in self.data["albums"]
                     if (a["artist"].casefold(), a["title"].casefold()) == key), None)

    # ---- albums --------------------------------------------------------------

    def add_album(self, title, artist="", year=None, uri="", sets=(), save=True):
        title, artist = clean_text(title), clean_text(artist)
        if not title:
            raise LibraryError("The album needs a title.")
        uri = album_uri(uri) if uri else ""
        found = self.album_by_uri(uri) if uri else self.album_by_name(artist, title)
        if found:
            raise LibraryError(f"{found['title']} is already in the library.")
        if len(self.data["albums"]) >= MAX_ALBUMS:
            raise LibraryError("The library is full.")
        album = {"id": new_id(), "uri": uri, "title": title, "artist": artist,
                 "year": clean_year(year), "added": int(time.time()), "cover": 0}
        self.data["albums"].insert(0, album)
        for sid in sets:
            s = self.set(sid)
            if s and album["id"] not in s["albums"]:
                s["albums"].append(album["id"])
        if save:
            self.save()
        return album

    def edit_album(self, aid, fields):
        album = self.album(aid)
        if not album:
            raise LibraryError("That album isn't in the library any more.")
        if "title" in fields:
            title = clean_text(fields["title"])
            if not title:
                raise LibraryError("The album needs a title.")
            album["title"] = title
        if "artist" in fields:
            album["artist"] = clean_text(fields["artist"])
        if "year" in fields:
            album["year"] = clean_year(fields["year"])
        if "uri" in fields:
            uri = album_uri(fields["uri"]) if fields["uri"] else ""
            if fields["uri"] and not uri:
                raise LibraryError("That isn't a Spotify album link.")
            other = self.album_by_uri(uri)
            if other and other is not album:
                raise LibraryError(f"{other['title']} already uses that link.")
            album["uri"] = uri
        if "sets" in fields:
            wanted = {sid for sid in fields["sets"] if self.set(sid)}
            for s in self.data["sets"]:
                if s["id"] in wanted and aid not in s["albums"]:
                    s["albums"].append(aid)
                elif s["id"] not in wanted and aid in s["albums"]:
                    s["albums"].remove(aid)
        self.save()
        return album

    def cover_changed(self, aid):
        album = self.album(aid)
        if album:
            album["cover"] = int(album.get("cover") or 0) + 1
            self.save()

    def remove_album(self, aid):
        album = self.album(aid)
        if not album:
            return None
        self.data["albums"].remove(album)
        for s in self.data["sets"]:
            if aid in s["albums"]:
                s["albums"].remove(aid)
        self.data["cards"] = [c for c in self.data["cards"]
                              if not (c["kind"] == "album" and c["to"] == aid)]
        self.save()
        return album

    # ---- sets ----------------------------------------------------------------

    def save_set(self, sid, name, dial=True, albums=None, sort="added"):
        name = clean_text(name, 40)
        if not name:
            raise LibraryError("Give the set a name.")
        other = next((s for s in self.data["sets"]
                      if s["name"].casefold() == name.casefold() and s["id"] != sid), None)
        if other:
            raise LibraryError(f"There's already a set called {other['name']}.")
        if sid:
            s = self.set(sid)
            if not s:
                raise LibraryError("That set isn't there any more.")
        else:
            if len(self.data["sets"]) >= MAX_SETS:
                raise LibraryError("That's as many sets as the Dial can hold.")
            s = {"id": new_id(), "albums": []}
            self.data["sets"].append(s)
        s["name"], s["dial"] = name, bool(dial)
        s["sort"] = sort if sort in SORTS else "added"
        if albums is not None:
            keep = [aid for aid in s["albums"] if aid in albums]
            s["albums"] = keep + [aid for aid in albums if aid not in keep and self.album(aid)]
        self.save()
        return s

    def remove_set(self, sid):
        s = self.set(sid)
        if not s:
            return None
        self.data["sets"].remove(s)
        self.data["cards"] = [c for c in self.data["cards"]
                              if not (c["kind"] == "set" and c["to"] == sid)]
        self.save()
        return s

    def ordered(self, s):
        albums = [self.album(aid) for aid in s["albums"]]
        albums = [a for a in albums if a]
        sort = s.get("sort", "added")
        if sort == "artist":
            albums.sort(key=lambda a: (a["artist"].casefold(), a.get("year") or 0))
        elif sort == "year":
            albums.sort(key=lambda a: (a.get("year") or 9999, a["artist"].casefold()))
        elif sort == "title":
            albums.sort(key=lambda a: a["title"].casefold())
        return albums

    # ---- cards ---------------------------------------------------------------

    def link_card(self, uid, kind, to):
        uid = clean_uid(uid)
        if not uid:
            raise LibraryError("That isn't a card number the Dial reads.")
        if kind == "album":
            if not self.album(to):
                raise LibraryError("Pick an album for the card.")
            # one card per album: linking moves the album's old card off it
            self.data["cards"] = [c for c in self.data["cards"]
                                  if c["uid"] == uid or not (c["kind"] == "album" and c["to"] == to)]
        elif kind == "set":
            if not self.set(to):
                raise LibraryError("Pick a set for the card.")
        else:
            raise LibraryError("A card plays an album or opens a set.")
        card = self.card(uid)
        if card:
            card["kind"], card["to"] = kind, to
        else:
            if len(self.data["cards"]) >= MAX_CARDS:
                raise LibraryError("That's as many cards as the Dial can hold.")
            card = {"uid": uid, "kind": kind, "to": to, "added": int(time.time()), "seen": 0}
            self.data["cards"].insert(0, card)
        self.data["unknown"] = [u for u in self.data["unknown"] if u["uid"] != uid]
        self.save()
        return card

    def forget_card(self, uid):
        card = self.card(uid)
        if card:
            self.data["cards"].remove(card)
            self.save()
        return card

    def dismiss_unknown(self, uid):
        before = len(self.data["unknown"])
        self.data["unknown"] = [u for u in self.data["unknown"] if u["uid"] != uid]
        if len(self.data["unknown"]) != before:
            self.save(bump=False)

    def tapped(self, uid):
        """The Dial read a card. Returns the card, or None (and remembers the
        UID so the page can offer to link it). Doesn't change the Dial's rev."""
        uid = clean_uid(uid)
        if not uid:
            raise LibraryError("bad uid")
        now = int(time.time())
        card = self.card(uid)
        if card:
            card["seen"] = now
            self.save(bump=False)
            return card
        self.data["unknown"] = [u for u in self.data["unknown"] if u["uid"] != uid]
        self.data["unknown"].insert(0, {"uid": uid, "at": now})
        del self.data["unknown"][UNKNOWN_KEPT:]
        self.save(bump=False)
        return None

    # ---- views ---------------------------------------------------------------

    def page_view(self):
        d = self.data
        return {"rev": d["rev"], "albums": d["albums"], "sets": d["sets"], "cards": d["cards"],
                "unknown": d["unknown"], "dial": self.dial_seen}

    def dial_view(self):
        """What the Dial keeps: the sets shown on it in order, every album in
        them or on a card, and the cards. Short keys keep it small."""
        sets = [s for s in self.data["sets"] if s.get("dial", True)]
        wanted = []
        out_sets = []
        for s in sets:
            ids = [a["id"] for a in self.ordered(s) if a.get("uri")]
            out_sets.append({"id": s["id"], "n": s["name"], "a": ids})
            wanted += ids
        cards = []
        for c in self.data["cards"]:
            if c["kind"] == "album":
                a = self.album(c["to"])
                if not a or not a.get("uri"):
                    continue
                wanted.append(a["id"])
            cards.append({"u": c["uid"], "k": "a" if c["kind"] == "album" else "s", "t": c["to"]})
        seen, albums = set(), []
        for aid in wanted:
            if aid in seen:
                continue
            seen.add(aid)
            a = self.album(aid)
            albums.append({"id": a["id"], "u": a["uri"], "t": a["title"], "r": a["artist"],
                           "y": a.get("year") or 0, "c": a.get("cover") or 0})
        return {"rev": self.rev, "sets": out_sets, "albums": albums, "cards": cards}

    # ---- CSV -----------------------------------------------------------------

    def import_csv(self, text):
        """Rows of Artist, Album, Year, Album URI, Set (Set may list several,
        separated by ; or |). Returns (added, skipped, new albums)."""
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise LibraryError("That file is empty.")
        cols = {re.sub(r"[^a-z]", "", (c or "").lower()): c for c in reader.fieldnames}

        def col(row, *names):
            for n in names:
                if n in cols:
                    return row.get(cols[n]) or ""
            return ""

        if "album" not in cols and "title" not in cols:
            raise LibraryError("The file needs an Album column.")
        added, skipped, new = 0, 0, []
        for row in reader:
            title = col(row, "album", "title")
            artist = col(row, "artist")
            uri = col(row, "albumuri", "uri", "spotify", "link")
            set_ids = []
            for name in re.split(r"[;|]", col(row, "set", "sets")):
                name = clean_text(name, 40)
                if not name:
                    continue
                s = next((x for x in self.data["sets"] if x["name"].casefold() == name.casefold()), None)
                if not s:
                    s = {"id": new_id(), "name": name, "dial": True, "sort": "added", "albums": []}
                    self.data["sets"].append(s)
                set_ids.append(s["id"])
            try:
                album = self.add_album(title, artist, col(row, "year"), uri, set_ids, save=False)
            except LibraryError:
                existing = (self.album_by_uri(album_uri(uri)) if album_uri(uri) else None) \
                    or self.album_by_name(clean_text(artist), clean_text(title))
                if existing:
                    for sid in set_ids:
                        s = self.set(sid)
                        if existing["id"] not in s["albums"]:
                            s["albums"].append(existing["id"])
                skipped += 1
                continue
            added += 1
            new.append(album)
        # imported rows read top to bottom; add_album puts each first
        if new:
            ids = {a["id"] for a in new}
            self.data["albums"] = new + [a for a in self.data["albums"] if a["id"] not in ids]
        self.save()
        return added, skipped, new

    def export_csv(self):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Artist", "Album", "Year", "Album URI", "Set", "Card"])
        for a in self.data["albums"]:
            sets = "; ".join(s["name"] for s in self.data["sets"] if a["id"] in s["albums"])
            card = next((c["uid"] for c in self.data["cards"]
                         if c["kind"] == "album" and c["to"] == a["id"]), "")
            w.writerow([a["artist"], a["title"], a.get("year") or "", a.get("uri") or "", sets, card])
        return out.getvalue()
