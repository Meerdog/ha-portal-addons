"""Extra pages for WiiM Art: the artist's photo and the song's synced lyrics.

Artist photos come from Deezer's public catalogue (api.deezer.com, no account
or key). The search is by the artist's name, and a photo is used only when
Deezer's artist has the same name, so a near miss shows nothing rather than
the wrong person.

Lyrics come from LRCLIB (lrclib.net, a free open lyrics database, no key).
Only lyrics with timings are kept, because the page follows the song line by
line. The frame learns where the song is from the WiiM's position in Home
Assistant (media_position and media_position_updated_at), sent in the
long-poll's X-Pos header.

What leaves the house: the artist's name to Deezer, and the song's title,
artist, album and length to LRCLIB. Both are switched off with the add-on's
artist_photos and lyrics options.

Both lookups are cached in memory for the add-on's life (misses too, so a
song with no lyrics is asked about once), and photos are kept on disk with
the covers.
"""
import asyncio
import hashlib
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from urllib.parse import urlsplit

import aiohttp

LOG = logging.getLogger("art_matrix_bridge")

DEEZER_SEARCH = "https://api.deezer.com/search/artist"
DEEZER_TRACKS = "https://api.deezer.com/search/track"
DEEZER_TRACK = "https://api.deezer.com/track/"
DEEZER_IMAGE_HOSTS = (".dzcdn.net",)
LRCLIB = "https://lrclib.net/api"
HEADERS = {"User-Agent": "ArtMatrixBridge/0.9 (Home Assistant add-on; personal use)"}
TIMEOUT = aiohttp.ClientTimeout(total=12)
MAX_JSON = 1_000_000
MAX_IMAGE = 4_000_000
REMEMBERED = 400           # lookups (hits and misses) kept in memory
MISS_RETRY_S = 6 * 3600    # a failed lookup (network) is tried again after this
NO_LYRICS_RETRY_S = 1800   # "no timed lyrics" is asked again after this
MAX_LINES = 240
LINE_CHARS = 120
LRC_LINE = re.compile(r"^\s*((?:\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\])+)(.*)$")
LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def fold(text, limit=LINE_CHARS):
    """Accents folded, anything the frame's fonts can't draw dropped."""
    if not text:
        return ""
    folded = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    return " ".join(folded.split())[:limit]


def same_name(a, b):
    """Two artist names that mean the same artist: case, accents, "the" and
    punctuation aside ("The Beatles" = "Beatles", "Beyonce" = "Beyonce")."""
    def norm(s):
        s = fold(s, 200).lower().replace("&", "and")
        s = re.sub(r"[^a-z0-9 ]+", " ", s)
        s = " ".join(s.split())
        return s[4:] if s.startswith("the ") else s
    return bool(norm(a)) and norm(a) == norm(b)


def main_artist(name):
    """The first of several credited artists: "A, B", "A & B", "A feat. B"."""
    first = re.split(r"\s*(?:,|;| feat\.? | ft\.? | featuring | x | & | and | with )\s*",
                     name or "", maxsplit=1, flags=re.I)[0]
    return first.strip()


def plain_title(title):
    """The title without " - Remastered 2011", "(feat. X)", "[Live]" and the like."""
    t = re.sub(r"\s+-\s+.*(remaster|version|edit|mix|live|mono|stereo|deluxe|bonus).*$", "", title or "", flags=re.I)
    t = re.sub(r"\s*[\(\[][^\)\]]*(feat|with|remaster|version|edit|live|mono|stereo|bonus)[^\)\]]*[\)\]]", "", t,
               flags=re.I)
    return t.strip() or (title or "").strip()


def parse_lrc(text):
    """LRC text -> [(ms, line)], sorted, blank lines kept (they mark gaps)."""
    out = []
    for raw in (text or "").splitlines():
        m = LRC_LINE.match(raw)
        if not m:
            continue
        words = fold(m.group(2))
        for mm, ss, frac in LRC_TIME.findall(m.group(1)):
            ms = (int(mm) * 60 + int(ss)) * 1000
            if frac:
                ms += int((frac + "00")[:3])
            out.append((ms, words))
    out.sort(key=lambda p: p[0])
    # drop repeated blanks, and a blank at the very start
    tidy = []
    for ms, words in out:
        if not words and (not tidy or not tidy[-1][1]):
            continue
        tidy.append((ms, words))
    return tidy[:MAX_LINES]


def lyrics_text(lines):
    """What the frame reads: one "ms|words" a line."""
    return "".join(f"{ms}|{words.replace('|', '/')}\n" for ms, words in lines).encode("ascii", "ignore")


class _Memo:
    """Answers kept by key, with misses retried after MISS_RETRY_S."""

    def __init__(self):
        self.items = OrderedDict()

    def get(self, key):
        hit = self.items.get(key)
        if hit is None:
            return None
        value, at, final = hit
        if value is None and not final and time.time() - at > MISS_RETRY_S:
            return None
        if value is None and final == "soon" and time.time() - at > NO_LYRICS_RETRY_S:
            return None
        self.items.move_to_end(key)
        return hit

    def put(self, key, value, final=True):
        self.items[key] = (value, time.time(), final)
        self.items.move_to_end(key)
        while len(self.items) > REMEMBERED:
            self.items.popitem(last=False)


async def _read_all(r, limit, what="answer"):
    """The whole body, however many pieces it comes in. (A single
    content.read(n) returns only what has arrived so far, often 16 KB.)"""
    body = bytearray()
    async for chunk in r.content.iter_chunked(65536):
        body += chunk
        if len(body) > limit:
            raise LookupError(f"{what} too big")
    return bytes(body)


async def _json(session, url, params):
    async with session.get(url, params=params, headers=HEADERS, timeout=TIMEOUT) as r:
        if r.status == 404:
            return None
        if r.status != 200:
            raise LookupError(f"{urlsplit(url).hostname} answered {r.status}")
        body = await _read_all(r, MAX_JSON)
        import json
        return json.loads(body)


class ArtistPhotos:
    def __init__(self, session, cache, make_image, enabled=True):
        self.session, self.cache, self.make_image = session, cache, make_image
        self.enabled = enabled
        self.memo = _Memo()
        self.last = ""     # for the sidebar page and the log

    @staticmethod
    def key_for(artist):
        return "a" + hashlib.sha1(fold(artist, 200).lower().encode()).hexdigest()[:15]

    async def lookup(self, artist):
        """The photo's cache key, or None. Never raises."""
        if not self.enabled or not artist:
            return None
        key = self.key_for(artist)
        hit = self.memo.get(key)
        if hit is not None:
            return hit[0]
        if self.cache.has(key):
            self.memo.put(key, key)
            return key
        try:
            found = await self._find(artist)
            if found is None and main_artist(artist) != artist:
                found = await self._find(main_artist(artist))
            if found is None:
                self.last = f"{fold(artist)}: no photo with that name"
                self.memo.put(key, None)
                return None
            raw = await self._image(found)
            loop = asyncio.get_running_loop()
            jpeg = await loop.run_in_executor(None, self.make_image, raw)
        except Exception as e:  # noqa: BLE001  network, Deezer, a bad picture
            LOG.info("artist photo for %r: %s", artist, e)
            self.last = f"{fold(artist)}: lookup failed ({e})"
            self.memo.put(key, None, final=False)
            return None
        self.cache.put(key, jpeg)
        self.memo.put(key, key)
        self.last = f"{fold(artist)}: photo found"
        LOG.info("artist photo for %r ready", artist)
        return key

    async def _find(self, name):
        data = await _json(self.session, DEEZER_SEARCH, {"q": name, "limit": 10})
        for item in (data or {}).get("data") or []:
            if not same_name(item.get("name", ""), name):
                continue
            url = item.get("picture_xl") or item.get("picture_big") or ""
            parts = urlsplit(url)
            # Deezer's stand-in for "no photo" has an empty picture id: /artist//...
            if (parts.scheme == "https" and parts.hostname
                    and parts.hostname.endswith(DEEZER_IMAGE_HOSTS) and "/artist//" not in parts.path):
                return url
            return None
        return None

    async def _image(self, url):
        async with self.session.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=False) as r:
            if r.status != 200:
                raise LookupError(f"photo answered {r.status}")
            return await _read_all(r, MAX_IMAGE, "photo")


class Lyrics:
    def __init__(self, session, enabled=True):
        self.session = session
        self.enabled = enabled
        self.memo = _Memo()
        self.texts = OrderedDict()   # key -> bytes for the frame
        self.lengths = {}            # memo key -> length (s) of the version picked
        self.last = ""
        self.recent = []             # the last few lookups, newest first, for the sidebar

    @staticmethod
    def key_for(artist, title, album):
        text = f"{fold(artist, 200)}|{fold(title, 200)}|{fold(album, 200)}".lower()
        return "l" + hashlib.sha1(text.encode()).hexdigest()[:15]

    @staticmethod
    def version_key(key, length):
        """The frame's key for one version of a song's lyrics: another version
        (a different length) gets another key, so the frame fetches it again."""
        if not length:
            return key
        return "l" + hashlib.sha1(f"{key}|{round(length)}".encode()).hexdigest()[:15]

    def text(self, key):
        return self.texts.get(key)

    def _keep(self, key, lines, length):
        vkey = self.version_key(key, length)
        self.texts[vkey] = lyrics_text(lines)
        while len(self.texts) > 60:
            self.texts.popitem(last=False)
        self.memo.put(key, vkey)
        self.lengths[key] = length
        while len(self.lengths) > 400:
            self.lengths.pop(next(iter(self.lengths)))
        return vkey

    def _note(self, text):
        self.last = text
        self.recent = [time.strftime("%H:%M ") + text] + self.recent[:4]

    async def lookup(self, artist, title, album, duration, settled=False):
        """The lyrics' key (see text()), or None. Never raises.

        `duration` is only a hint (None for none). With `settled`, the song's
        length is known to be its own (well into the song): lyrics found
        earlier for a version of another length (an edit, a live take, picked
        with a stale length at a change of song) are looked up again, and a
        closer version replaces them."""
        if not self.enabled or not artist or not title:
            return None
        key = self.key_for(artist, title, album)
        hit = self.memo.get(key)
        if hit is not None:
            had = self.lengths.get(key)
            if not (settled and hit[0] and duration and had and abs(had - duration) > 2):
                return hit[0]
            try:
                lines, length = await self._find(artist, title, album, duration)
            except Exception as e:  # noqa: BLE001
                LOG.info("lyrics for %r, second look: %s", title, e)
                return hit[0]
            if not lines or not length or abs(length - duration) >= abs(had - duration):
                return hit[0]
            vkey = self._keep(key, lines, length)
            self._note(f"{fold(title)}: {len(lines)} lines (the {length:.0f} s version, not {had:.0f} s)")
            LOG.info("lyrics for %r: switched to the %.0f s version (song is %.0f s, had %.0f s)",
                     title, length, duration, had)
            return vkey
        try:
            lines, length = await self._find(artist, title, album, duration)
        except Exception as e:  # noqa: BLE001
            LOG.info("lyrics for %r: %s", title, e)
            self._note(f"{fold(title)}: lookup failed ({e})")
            self.memo.put(key, None, final=False)
            return None
        if not lines:
            self._note(f"{fold(title)}: no timed lyrics on LRCLIB")
            self.memo.put(key, None, final="soon")
            return None
        vkey = self._keep(key, lines, length)
        self._note(f"{fold(title)}: {len(lines)} lines")
        LOG.info("lyrics for %r ready (%d lines, %s version)", title, len(lines),
                 f"{length:.0f} s" if length else "unknown length")
        return vkey

    async def _find(self, artist, title, album, duration):
        """(the song's timed lines or None, that version's length or None). The length Home Assistant gives is
        only a hint: at a change of song the WiiM can still be reporting the
        last song's length for a moment, so a length that doesn't match never
        rules lyrics out; it only picks between versions of the same song."""
        tries = [(artist, title), (main_artist(artist), plain_title(title))]
        seen = set()
        for who, what in tries:
            if (who, what) in seen:
                continue
            seen.add((who, what))
            if duration and album:
                params = {"artist_name": who, "track_name": what, "album_name": album,
                          "duration": str(int(round(duration)))}
                item = await _json(self.session, f"{LRCLIB}/get", params)
                lines = self._lines(item)
                if lines:
                    return lines, self._length(item) or float(duration)
            found = await _json(self.session, f"{LRCLIB}/search", {"artist_name": who, "track_name": what})
            lines, length = self._best(found, who, None, duration)
            if lines:
                return lines, length
        # one more way in: a plain search, kept only for a close title by the same artist
        who, what = main_artist(artist), plain_title(title)
        found = await _json(self.session, f"{LRCLIB}/search", {"q": f"{who} {what}"})
        return self._best(found, who, what, duration)

    @classmethod
    def _best(cls, found, who, what, duration):
        """Of LRCLIB's answers, the timed lyrics by this artist (and, given
        `what`, with this title) whose length is closest to the song's, and
        that version's length: (lines, length) or (None, None)."""
        picks = []
        for n, item in enumerate(found if isinstance(found, list) else []):
            if not isinstance(item, dict) or not same_name(item.get("artistName", ""), who):
                continue
            if what is not None and not same_name(plain_title(item.get("trackName", "")), what):
                continue
            lines = cls._lines(item)
            if not lines:
                continue
            length = cls._length(item)
            off = abs(length - duration) if duration and length else 0
            picks.append((off, n, lines, length))
        if not picks:
            return None, None
        picks.sort(key=lambda p: (p[0], p[1]))
        return picks[0][2], picks[0][3]

    @staticmethod
    def _length(item):
        try:
            return float(item.get("duration") or 0) or None
        except (AttributeError, TypeError, ValueError):
            return None

    @staticmethod
    def _lines(item):
        if not isinstance(item, dict) or item.get("instrumental"):
            return None
        lines = parse_lrc(item.get("syncedLyrics") or "")
        return lines if sum(1 for _, w in lines if w) >= 3 else None


class Tempo:
    """A song's beats per minute from Deezer's track details (Deezer gives 0
    for many songs: then None, and the frame's song bar doesn't pulse)."""

    def __init__(self, session, enabled=True):
        self.session = session
        self.enabled = enabled
        self.memo = _Memo()

    async def lookup(self, artist, title):
        if not self.enabled or not artist or not title:
            return None
        key = f"{fold(artist, 200)}|{fold(title, 200)}".lower()
        hit = self.memo.get(key)
        if hit is not None:
            return hit[0]
        try:
            bpm = await self._find(artist, title)
        except Exception as e:  # noqa: BLE001
            LOG.info("tempo for %r: %s", title, e)
            self.memo.put(key, None, final=False)
            return None
        self.memo.put(key, bpm, final=True if bpm else "soon")
        if bpm:
            LOG.info("tempo for %r: %d bpm", title, bpm)
        return bpm

    async def _find(self, artist, title):
        who, what = main_artist(artist), plain_title(title)
        found = await _json(self.session, DEEZER_TRACKS,
                            {"q": f'artist:"{who}" track:"{what}"', "limit": 10})
        items = found.get("data") if isinstance(found, dict) else None
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            name = (item.get("artist") or {}).get("name", "") if isinstance(item.get("artist"), dict) else ""
            if not same_name(name, who) or not same_name(plain_title(item.get("title") or ""), what):
                continue
            tid = item.get("id")
            if not isinstance(tid, int):
                continue
            info = await _json(self.session, f"{DEEZER_TRACK}{tid}", {})
            try:
                bpm = float((info or {}).get("bpm") or 0)
            except (AttributeError, TypeError, ValueError):
                bpm = 0
            # Deezer's figure is sometimes doubled or halved: keep it in a range
            # a pulse can follow
            while bpm > 200:
                bpm /= 2
            while 0 < bpm < 60:
                bpm *= 2
            return int(round(bpm)) or None
        return None
