"""Album Dial: the M5 Dial's album library, managed from Home Assistant.

Two small web servers:
- Home Assistant sidebar page (ingress, port 8100, only reachable through HA):
  the Albums, Sets and Cards pages and the JSON API behind them.
- The Dial's endpoint (port 8097 on the home network): the Dial fetches the
  library and 240 px covers from it, and reports the cards it reads.

The library is /data/library.json and covers are /data/covers/<id>.jpg, so
they survive add-on updates and stay out of the code repository.
It reads the media player's state for "use what's playing". Since 0.3.0 the
page's Play button starts an album on the WiiM through SpotifyPlus in Home
Assistant (spotifyplus.player_media_play_context); nothing else commands it.
"""
import asyncio
import json
import logging
import os
import time
from pathlib import Path

import aiohttp
from aiohttp import web

import spotify
from library import ALBUM_ID, ID_OK, Library, LibraryError, clean_uid, spotify_album_id

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("album_dial")

DATA = Path(os.environ.get("ALBUM_DIAL_DATA", "/data"))
OPTIONS_PATH = DATA / "options.json"
COVERS = DATA / "covers"
SUPERVISOR = "http://supervisor/core"
INGRESS_PEERS = {"172.30.32.2"}
HERE = Path(__file__).resolve().parent
COVER_GAP_S = 1.5
COVER_RETRY_S = 6 * 3600


def find_token():
    for name in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    for folder in ("/run/s6/container_environment", "/var/run/s6/container_environment"):
        for name in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
            try:
                value = Path(folder, name).read_text().strip()
            except OSError:
                continue
            if value:
                return value
    return ""


def load_options():
    opts = {"media_player": "media_player.ultra", "dial_token": "", "card_events": True,
            "spotify_player": "", "spotify_device": ""}
    try:
        opts.update(json.loads(OPTIONS_PATH.read_text()))
    except (OSError, ValueError):
        pass
    return opts


def spawn(coro):
    task = asyncio.ensure_future(coro)
    task.add_done_callback(lambda t: t.cancelled() or not t.exception()
                           or LOG.error("background task failed: %r", t.exception()))
    return task


class App:
    def __init__(self, session, opts, token):
        self.session = session
        self.opts = opts
        self.token = token
        COVERS.mkdir(parents=True, exist_ok=True)
        self.lib = Library(str(DATA / "library.json"))
        self.cover_wanted = asyncio.Event()
        self.cover_failed = {}
        self.page = (HERE / "panel.html").read_text()

    # ---- helpers -------------------------------------------------------------

    def cover_path(self, aid):
        return COVERS / f"{aid}.jpg"

    def store_cover(self, aid, raw):
        jpeg = spotify.dial_jpeg(raw)
        tmp = self.cover_path(aid).with_suffix(".tmp")
        tmp.write_bytes(jpeg)
        os.replace(tmp, self.cover_path(aid))
        self.lib.cover_changed(aid)

    async def cover_from_url(self, aid, url):
        if not spotify.cover_ok(url):
            return False
        raw = await spotify.fetch_image(self.session, url)
        self.store_cover(aid, raw)
        return True

    async def covers_loop(self):
        """Fetch a cover for each album with a Spotify link and none yet."""
        while True:
            todo = [a for a in self.lib.data["albums"]
                    if a.get("uri") and not a.get("cover")
                    and time.time() - self.cover_failed.get(a["id"], 0) > COVER_RETRY_S]
            if not todo:
                self.cover_wanted.clear()
                await self.cover_wanted.wait()
                continue
            a = todo[0]
            try:
                details = await spotify.album_details(self.session, a["uri"])
                if not await self.cover_from_url(a["id"], details.get("cover_url")):
                    raise LookupError("no cover")
                LOG.info("cover for %s", a["title"])
            except (LookupError, OSError, aiohttp.ClientError, TimeoutError, ValueError) as e:
                self.cover_failed[a["id"]] = time.time()
                LOG.warning("no cover for %s yet: %s", a["title"], e)
            await asyncio.sleep(COVER_GAP_S)

    async def ha_state(self, entity):
        async with self.session.get(f"{SUPERVISOR}/api/states/{entity}",
                                    headers={"Authorization": f"Bearer {self.token}"}) as r:
            if r.status != 200:
                raise LookupError(f"Home Assistant answered {r.status} for {entity}")
            return await r.json()

    async def fire_event(self, data, event="album_dial_card"):
        if not self.opts.get("card_events", True) or not self.token:
            return
        try:
            async with self.session.post(f"{SUPERVISOR}/api/events/{event}",
                                         headers={"Authorization": f"Bearer {self.token}"},
                                         json=data) as r:
                await r.read()
        except (aiohttp.ClientError, TimeoutError) as e:
            LOG.warning("couldn't send the card event: %s", e)

    async def ha_call(self, path, data):
        """POST to Home Assistant's API: (status, text of the answer)."""
        async with self.session.post(f"{SUPERVISOR}/api/{path}", json=data,
                                     headers={"Authorization": f"Bearer {self.token}"},
                                     timeout=aiohttp.ClientTimeout(total=40)) as r:
            return r.status, (await r.text())[:300]

    async def spotify_player(self):
        """The SpotifyPlus media player: the option, or the first one Home Assistant has."""
        name = (self.opts.get("spotify_player") or "").strip()
        if name:
            return name
        async with self.session.get(f"{SUPERVISOR}/api/states",
                                    headers={"Authorization": f"Bearer {self.token}"}) as r:
            if r.status != 200:
                raise LookupError(f"Home Assistant answered {r.status}")
            states = await r.json()
        found = sorted(s.get("entity_id", "") for s in states
                       if str(s.get("entity_id", "")).startswith("media_player.spotifyplus"))
        if not found:
            raise LookupError("Couldn't find SpotifyPlus in Home Assistant. Set spotify_player "
                              "in the add-on's options.")
        return found[0]

    async def play_album(self, album):
        """Starts the album on the WiiM through SpotifyPlus. The Spotify Connect name
        is the spotify_device option, else the WiiM entity's name in Home Assistant;
        if Spotify doesn't know that name, SpotifyPlus's default device is used."""
        player = await self.spotify_player()
        device = (self.opts.get("spotify_device") or "").strip()
        tries = [device] if device else []
        if not device:
            try:
                state = await self.ha_state(self.opts.get("media_player") or "")
                name = str((state.get("attributes") or {}).get("friendly_name") or "").strip()
                if name:
                    tries.append(name)
            except (LookupError, aiohttp.ClientError, TimeoutError):
                pass
            tries.append("*")
        status, text = 0, ""
        for dev in tries:
            status, text = await self.ha_call("services/spotifyplus/player_media_play_context",
                                              {"entity_id": player, "context_uri": album["uri"],
                                               "device_id": dev})
            if status == 200:
                LOG.info("playing %s on %s through %s", album["title"], dev, player)
                return dev
            LOG.warning("SpotifyPlus couldn't play on %s (%s): %s", dev, status, text)
        if status in (400, 404) and "spotifyplus" in text.lower() and "not found" in text.lower():
            raise LookupError("SpotifyPlus isn't set up in Home Assistant.")
        raise LookupError("Spotify didn't start it. Check that the Ultra is on, then try again.")

    # ---- sidebar page --------------------------------------------------------

    async def page_index(self, _request):
        return web.Response(text=self.page, content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def api_library(self, _request):
        return web.json_response(self.lib.page_view())

    async def api_lookup(self, request):
        body = await read_json(request)
        try:
            details = await spotify.album_details(self.session, str(body.get("link") or ""))
        except (LookupError, aiohttp.ClientError, TimeoutError) as e:
            return refuse(str(e) if isinstance(e, LookupError) else "Couldn't reach Spotify just now.")
        found = self.lib.album_by_uri(details["uri"])
        return web.json_response({**details, "have": found["id"] if found else None})

    async def api_nowplaying(self, _request):
        entity = self.opts.get("media_player") or ""
        try:
            state = await self.ha_state(entity)
        except (LookupError, aiohttp.ClientError, TimeoutError) as e:
            return refuse(f"Couldn't read {entity}: {e}")
        attrs = state.get("attributes") or {}
        if state.get("state") not in ("playing", "paused") or not attrs.get("media_title"):
            return refuse("Nothing is playing on the Ultra right now.")
        content = str(attrs.get("media_content_id") or "")
        out = {"uri": "", "title": attrs.get("media_album_name") or "",
               "artist": attrs.get("media_album_artist") or attrs.get("media_artist") or "",
               "year": None, "cover_url": "", "track": attrs.get("media_title") or "",
               "picture": bool(attrs.get("entity_picture"))}
        if content and ("spotify" in content):
            try:
                details = await spotify.album_details(self.session, content)
                out.update({k: v for k, v in details.items() if v})
            except (LookupError, aiohttp.ClientError, TimeoutError):
                pass
        if not out["title"]:
            return refuse("The Ultra didn't say which album this is. Paste the album's link instead.")
        found = self.lib.album_by_uri(out["uri"]) if out["uri"] else \
            self.lib.album_by_name(out["artist"], out["title"])
        out["have"] = found["id"] if found else None
        return web.json_response(out)

    async def nowplaying_picture(self):
        state = await self.ha_state(self.opts.get("media_player") or "")
        picture = (state.get("attributes") or {}).get("entity_picture") or ""
        if picture.startswith("/"):
            return await spotify.fetch_image(self.session, SUPERVISOR + picture,
                                             {"Authorization": f"Bearer {self.token}"})
        if spotify.cover_ok(picture):
            return await spotify.fetch_image(self.session, picture)
        raise LookupError("no picture")

    async def api_add_album(self, request):
        body = await read_json(request)
        sets = [s for s in body.get("sets") or [] if isinstance(s, str) and ID_OK.match(s)]
        try:
            album = self.lib.add_album(body.get("title"), body.get("artist"), body.get("year"),
                                       body.get("uri") or "", sets)
        except LibraryError as e:
            return refuse(str(e))
        try:
            if body.get("from_now") and not album["uri"]:
                self.store_cover(album["id"], await self.nowplaying_picture())
            elif body.get("cover_url"):
                await self.cover_from_url(album["id"], str(body["cover_url"]))
        except (LookupError, OSError, aiohttp.ClientError, TimeoutError, ValueError) as e:
            LOG.warning("cover for %s later: %s", album["title"], e)
        self.cover_wanted.set()
        return web.json_response({"album": self.lib.album(album["id"]), "rev": self.lib.rev})

    async def api_edit_album(self, request):
        aid = checked_id(request)
        body = await read_json(request)
        fields = {k: body[k] for k in ("title", "artist", "year", "uri", "sets") if k in body}
        if "sets" in fields and not isinstance(fields["sets"], list):
            return refuse("bad sets")
        try:
            album = self.lib.edit_album(aid, fields)
        except LibraryError as e:
            return refuse(str(e))
        if "uri" in fields and album.get("uri") and not album.get("cover"):
            self.cover_failed.pop(aid, None)
            self.cover_wanted.set()
        return web.json_response({"album": album, "rev": self.lib.rev})

    async def api_remove_album(self, request):
        aid = checked_id(request)
        album = self.lib.remove_album(aid)
        if album:
            try:
                self.cover_path(aid).unlink()
            except FileNotFoundError:
                pass
        return web.json_response({"removed": bool(album), "rev": self.lib.rev})

    async def api_album_cover(self, request):
        aid = checked_id(request)
        if not self.lib.album(aid):
            return refuse("That album isn't in the library any more.")
        raw = None
        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            part = await reader.next()
            if part is not None:
                raw = await part.read(decode=False)
        else:
            raw = await request.read()
        if not raw:
            return refuse("No picture came with that.")
        try:
            self.store_cover(aid, raw)
        except (OSError, ValueError, Exception) as e:  # Pillow raises its own errors
            LOG.warning("bad cover upload: %r", e)
            return refuse("That picture couldn't be read.")
        return web.json_response({"album": self.lib.album(aid), "rev": self.lib.rev})

    async def api_play(self, request):
        album = self.lib.album(request.match_info["id"])
        if not album:
            return refuse("No such album.", 404)
        if not album.get("uri"):
            return refuse("This album has no Spotify link yet.")
        if not self.token:
            return refuse("The add-on can't reach Home Assistant.")
        try:
            device = await self.play_album(album)
        except (LookupError, aiohttp.ClientError, TimeoutError) as e:
            return refuse(str(e) if isinstance(e, LookupError) else "Couldn't reach Home Assistant just now.")
        aid = spotify_album_id(album["uri"])
        spawn(self.fire_event({"id": aid, "album": album["title"], "artist": album["artist"]},
                              "album_dial_play"))
        return web.json_response({"ok": True, "device": device})

    async def api_save_set(self, request):
        body = await read_json(request)
        sid = body.get("id") or None
        if sid is not None and not (isinstance(sid, str) and ID_OK.match(sid)):
            return refuse("bad set")
        albums = body.get("albums")
        if albums is not None:
            albums = [a for a in albums if isinstance(a, str) and ID_OK.match(a)]
        try:
            s = self.lib.save_set(sid, body.get("name"), body.get("dial", True), albums,
                                  body.get("sort") or "added")
        except LibraryError as e:
            return refuse(str(e))
        return web.json_response({"set": s, "rev": self.lib.rev})

    async def api_remove_set(self, request):
        sid = checked_id(request)
        return web.json_response({"removed": bool(self.lib.remove_set(sid)), "rev": self.lib.rev})

    async def api_link_card(self, request):
        body = await read_json(request)
        to = body.get("to")
        if body.get("kind") == "all":
            to = ""
        elif not (isinstance(to, str) and ID_OK.match(to)):
            return refuse("Pick what the card should do.")
        try:
            card = self.lib.link_card(body.get("uid"), body.get("kind"), to)
        except LibraryError as e:
            return refuse(str(e))
        return web.json_response({"card": card, "rev": self.lib.rev})

    async def api_forget_card(self, request):
        uid = clean_uid(request.match_info["uid"])
        if not uid:
            raise web.HTTPNotFound()
        return web.json_response({"removed": bool(self.lib.forget_card(uid)), "rev": self.lib.rev})

    async def api_dismiss(self, request):
        body = await read_json(request)
        uid = clean_uid(body.get("uid"))
        if uid:
            self.lib.dismiss_unknown(uid)
        return web.json_response({"ok": True})

    async def api_import(self, request):
        raw = await request.read()
        if len(raw) > 2_000_000:
            return refuse("That file is too big.")
        try:
            added, skipped, _ = self.lib.import_csv(raw.decode("utf-8-sig", "replace"))
        except LibraryError as e:
            return refuse(str(e))
        self.cover_wanted.set()
        return web.json_response({"added": added, "skipped": skipped, "rev": self.lib.rev})

    async def api_export(self, _request):
        return web.Response(text=self.lib.export_csv(), content_type="text/csv",
                            headers={"Content-Disposition": 'attachment; filename="album-dial.csv"'})

    async def cover(self, request):
        aid = checked_id(request)
        path = self.cover_path(aid)
        if not path.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "max-age=86400"})

    # ---- the Dial ------------------------------------------------------------

    def dial_ok(self, request):
        token = self.opts.get("dial_token") or ""
        return not token or request.headers.get("X-Dial-Token") == token

    async def dial_library(self, request):
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        try:
            have = int(request.query.get("rev", "0"))
        except ValueError:
            have = 0
        rev = self.lib.rev
        # either way the Dial now has this rev: it's current, or about to be
        self.lib.dial_seen = {"rev": rev, "at": int(time.time())}
        if have == rev:
            return web.json_response({"rev": rev, "same": True})
        return web.json_response(self.lib.dial_view(), dumps=lambda o: json.dumps(
            o, ensure_ascii=False, separators=(",", ":")))

    async def dial_cover(self, request):
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        return await self.cover(request)

    async def dial_tap(self, request):
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        body = await read_json(request)
        try:
            card = self.lib.tapped(body.get("uid"))
        except LibraryError:
            return refuse("bad uid")
        uid = clean_uid(body.get("uid"))
        if card:
            event = {"uid": uid, "known": True, "kind": card["kind"], "to": card["to"]}
            # 0.2.1: the album's name, so the Art Matrix Bridge can show it the
            # moment the WiiM names it
            album = self.lib.album(card["to"]) if card["kind"] == "album" else None
            if album:
                event.update(album=album["title"], artist=album["artist"])
            spawn(self.fire_event(event))
            return web.json_response({"known": True, "k": "a" if card["kind"] == "album" else "s",
                                      "t": card["to"], "rev": self.lib.rev})
        spawn(self.fire_event({"uid": uid, "known": False}))
        return web.json_response({"known": False, "rev": self.lib.rev})

    async def dial_play(self, request):
        """0.2.1, for Dial firmware 0.15.2: the Dial is starting an album from
        its own menu. Fires album_dial_play with the album's name."""
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        body = await read_json(request)
        aid = spotify_album_id(str(body.get("uri") or "")) or spotify_album_id(
            "spotify:album:" + str(body.get("id") or ""))
        if not aid:
            return refuse("bad album id")
        event = {"id": aid}
        album = self.lib.album_by_uri(f"spotify:album:{aid}")
        if album:
            event.update(album=album["title"], artist=album["artist"])
        spawn(self.fire_event(event, "album_dial_play"))
        return web.json_response({"ok": True, "known": album is not None})

    async def dial_pair(self, request):
        """Pairing done on the Dial itself (tap a blank card while an album
        plays): the Dial tells us, so the page and the Dial agree."""
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        body = await read_json(request)
        uri = str(body.get("uri") or "")
        album = self.lib.album_by_uri(uri) if uri else None
        try:
            if not album:
                album = self.lib.add_album(body.get("title") or "Untitled album", body.get("artist"),
                                           body.get("year"), uri)
                self.cover_wanted.set()
            card = self.lib.link_card(body.get("uid"), "album", album["id"])
        except LibraryError as e:
            return refuse(str(e))
        return web.json_response({"k": "a", "t": album["id"], "uid": card["uid"], "rev": self.lib.rev})

    async def dial_albums_txt(self, request):
        """Firmware 0.15: the library as plain lines, ready for the Dial's flash."""
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        try:
            have = int(request.query.get("rev", "0"))
        except ValueError:
            have = 0
        rev = self.lib.rev
        self.lib.dial_seen = {"rev": rev, "at": int(time.time())}
        text = f"SAME {rev}\n" if have == rev else self.lib.dial_text()
        # A plain body with its length: the Dial writes it to flash as it comes.
        return web.Response(text=text, content_type="text/plain", charset="utf-8")

    async def dial_spotify_cover(self, request):
        """The 240 px cover by the album's Spotify id (the only id the Dial keeps)."""
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        sid = request.match_info["sid"]
        album = self.lib.album_by_spotify(sid) if ALBUM_ID.match(sid) else None
        path = self.cover_path(album["id"]) if album else None
        if not path or not path.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    async def dial_card(self, request):
        """A card paired or unpaired on the Dial (or by the phone app through it)."""
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        body = await read_json(request)
        known = self.lib.album_by_spotify(str(body.get("target") or ""))
        try:
            self.lib.dial_card(body.get("uid"), body.get("target"), body.get("title"),
                               body.get("artist"), body.get("year"))
        except LibraryError as e:
            return refuse(str(e))
        if not known and ALBUM_ID.match(str(body.get("target") or "")):
            self.cover_wanted.set()
        return web.json_response({"ok": True, "rev": self.lib.rev})

    async def dial_seed(self, request):
        """Firmware 0.15, once before its first sync: what the Dial held until now."""
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        text = (await request.read()).decode("utf-8", "replace")
        result = self.lib.dial_seed(text)
        LOG.info("the Dial's own list merged in: %(added)d albums added, %(linked)d links filled in, "
                 "%(cards)d cards", result)
        if result["added"] or result["linked"]:
            self.cover_wanted.set()
        return web.json_response({**result, "rev": self.lib.rev})

    async def dial_ping(self, request):
        if not self.dial_ok(request):
            raise web.HTTPUnauthorized(text="wrong dial token")
        return web.json_response({"rev": self.lib.rev, "app": "album_dial"})


# ---- small helpers -------------------------------------------------------------

def refuse(message, status=400):
    return web.json_response({"error": message}, status=status)


async def read_json(request):
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest(text="expected JSON")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return body


def checked_id(request):
    aid = request.match_info["id"]
    if not ID_OK.match(aid):
        raise web.HTTPNotFound()
    return aid


@web.middleware
async def ingress_only(request, handler):
    if request.remote not in INGRESS_PEERS:
        return web.Response(status=403, text="Open this page from Home Assistant's sidebar.")
    return await handler(request)


def panel_app(app, middlewares=(ingress_only,)):
    p = web.Application(middlewares=list(middlewares), client_max_size=10 * 1024 * 1024)
    r = p.router
    r.add_get("/", app.page_index)
    r.add_get("/api/library", app.api_library)
    r.add_post("/api/lookup", app.api_lookup)
    r.add_get("/api/nowplaying", app.api_nowplaying)
    r.add_post("/api/albums", app.api_add_album)
    r.add_patch("/api/albums/{id}", app.api_edit_album)
    r.add_delete("/api/albums/{id}", app.api_remove_album)
    r.add_post("/api/albums/{id}/cover", app.api_album_cover)
    r.add_post("/api/albums/{id}/play", app.api_play)
    r.add_post("/api/sets", app.api_save_set)
    r.add_delete("/api/sets/{id}", app.api_remove_set)
    r.add_post("/api/cards", app.api_link_card)
    r.add_delete("/api/cards/{uid}", app.api_forget_card)
    r.add_post("/api/unknown/dismiss", app.api_dismiss)
    r.add_post("/api/import", app.api_import)
    r.add_get("/api/export.csv", app.api_export)
    r.add_get("/cover/{id}.jpg", app.cover)
    return p


def dial_app(app):
    d = web.Application(client_max_size=64 * 1024)
    r = d.router
    r.add_get("/dial/ping", app.dial_ping)
    r.add_get("/dial/library", app.dial_library)
    r.add_get("/dial/cover/{id}.jpg", app.dial_cover)
    r.add_post("/dial/tap", app.dial_tap)
    r.add_post("/dial/play", app.dial_play)
    r.add_post("/dial/pair", app.dial_pair)
    r.add_get("/dial/albums.txt", app.dial_albums_txt)
    r.add_get("/dial/scover/{sid}.jpg", app.dial_spotify_cover)
    r.add_post("/dial/card", app.dial_card)
    r.add_post("/dial/seed", app.dial_seed)
    return d


async def main():
    opts = load_options()
    token = find_token()
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    app = App(session, opts, token)
    runners = []
    for web_app, port in ((dial_app(app), 8097), (panel_app(app), 8100)):
        runner = web.AppRunner(web_app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        runners.append(runner)
    LOG.info("library: %d albums, %d sets, %d cards (rev %d)", len(app.lib.data["albums"]),
             len(app.lib.data["sets"]), len(app.lib.data["cards"]), app.lib.rev)
    LOG.info("listening on :8097 (the Dial) and :8100 (Home Assistant sidebar); Home Assistant token %s",
             "found" if token else "MISSING")
    if not opts.get("dial_token"):
        LOG.warning("no dial_token set: anyone on the home network can read the library")
    spawn(app.covers_loop())
    app.cover_wanted.set()
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
