"""Album details from Spotify's public pages, with no account or key.

- oEmbed (open.spotify.com/oembed) gives the album's title and cover.
- The album's own web page carries the artist and year in its meta tags.
- A track's web page names its album (music:album), which is how "use what's
  playing" finds the album when the WiiM reports a track.

Only Spotify's own hosts are ever fetched, whatever the link pasted in says.
"""
import html
import io
import re
from urllib.parse import urlsplit

import aiohttp
from PIL import Image

from library import spotify_album_id

PAGE_HOST = "open.spotify.com"
SHORT_HOSTS = {"spotify.link", "spotify.app.link"}
COVER_HOSTS = ("i.scdn.co", "mosaic.scdn.co")
COVER_SIZE = 240
HEADERS = {"User-Agent": "AlbumDial/0.1 (Home Assistant add-on)", "Accept-Language": "en"}
MAX_PAGE = 2_000_000
MAX_IMAGE = 8_000_000


def track_id(text):
    m = re.search(r"spotify:track:([0-9A-Za-z]{22})\b", text or "") or \
        re.search(r"open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-zA-Z]{2})?/)?track/([0-9A-Za-z]{22})\b", text or "")
    return m.group(1) if m else None


def _meta(page, prop):
    for pat in (rf'<meta[^>]+(?:property|name)="{re.escape(prop)}"[^>]+content="([^"]*)"',
                rf'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="{re.escape(prop)}"'):
        m = re.search(pat, page)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


async def _get(session, url, limit):
    async with session.get(url, headers=HEADERS, allow_redirects=False,
                           timeout=aiohttp.ClientTimeout(total=12)) as r:
        if r.status != 200:
            raise LookupError(f"Spotify answered {r.status}")
        body = await r.content.read(limit + 1)
        if len(body) > limit:
            raise LookupError("Spotify's answer was too big")
        return body


async def resolve_short(session, link):
    """spotify.link/... share links redirect to open.spotify.com; follow one hop."""
    parts = urlsplit(link if "://" in link else "https://" + link)
    if parts.hostname not in SHORT_HOSTS:
        return link
    async with session.get(f"https://{parts.hostname}{parts.path}", headers=HEADERS,
                           allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10)) as r:
        target = r.headers.get("Location", "")
    if urlsplit(target).hostname != PAGE_HOST:
        raise LookupError("That short link doesn't lead to Spotify")
    return target


async def album_details(session, link):
    """{'uri', 'title', 'artist', 'year', 'cover_url'} for a Spotify album link."""
    link = await resolve_short(session, (link or "").strip())
    aid = spotify_album_id(link)
    if not aid:
        tid = track_id(link)
        if tid:
            aid = await album_of_track(session, tid)
    if not aid:
        raise LookupError("That isn't a Spotify album link")
    page_url = f"https://{PAGE_HOST}/album/{aid}"
    out = {"uri": f"spotify:album:{aid}", "title": "", "artist": "", "year": None, "cover_url": ""}
    try:
        import json
        body = await _get(session, f"https://{PAGE_HOST}/oembed?url={page_url}", 200_000)
        data = json.loads(body)
        out["title"] = str(data.get("title") or "")
        out["cover_url"] = str(data.get("thumbnail_url") or "")
    except (LookupError, ValueError, aiohttp.ClientError, TimeoutError):
        pass
    try:
        page = (await _get(session, page_url, MAX_PAGE)).decode("utf-8", "replace")
        # og:description reads like "Artist · Album · 2001 · 12 songs."
        desc = _meta(page, "og:description")
        bits = [b.strip() for b in desc.split("·")]
        if len(bits) >= 3:
            out["artist"] = out["artist"] or bits[0]
            m = re.search(r"\b(1[89]\d\d|20\d\d)\b", " ".join(bits[1:]))
            if m:
                out["year"] = int(m.group(1))
        release = _meta(page, "music:release_date")
        if not out["year"] and release[:4].isdigit():
            out["year"] = int(release[:4])
        out["title"] = out["title"] or _meta(page, "og:title")
        out["cover_url"] = out["cover_url"] or _meta(page, "og:image")
    except (LookupError, aiohttp.ClientError, TimeoutError):
        pass
    if not out["title"]:
        raise LookupError("Spotify didn't say which album that is")
    return out


async def album_of_track(session, tid):
    page = (await _get(session, f"https://{PAGE_HOST}/track/{tid}", MAX_PAGE)).decode("utf-8", "replace")
    return spotify_album_id(_meta(page, "music:album"))


def cover_ok(url):
    host = urlsplit(url or "").hostname or ""
    return url.startswith("https://") and (host in COVER_HOSTS or host.endswith(".spotifycdn.com"))


async def fetch_image(session, url, headers=None):
    async with session.get(url, headers=headers or HEADERS, allow_redirects=False,
                           timeout=aiohttp.ClientTimeout(total=15)) as r:
        if r.status != 200:
            raise LookupError(f"cover answered {r.status}")
        body = await r.content.read(MAX_IMAGE + 1)
    if len(body) > MAX_IMAGE:
        raise LookupError("cover too big")
    return body


def dial_jpeg(raw):
    """A 240 x 240 baseline JPEG (the Dial's decoder can't read progressive ones)."""
    with Image.open(io.BytesIO(raw)) as im:
        im = im.convert("RGB")
        w, h = im.size
        side = min(w, h)
        im = im.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
        im = im.resize((COVER_SIZE, COVER_SIZE), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88, progressive=False, optimize=False, subsampling=2)
        return out.getvalue()
