import asyncio
"""Run from the add-on folder: python3 -m pytest tests -q
Uses made-up albums and fake Spotify answers; nothing goes to the network."""
import io
import json
import os
import sys
import tempfile

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.environ["ALBUM_DIAL_DATA"] = tempfile.mkdtemp()

from PIL import Image  # noqa: E402

import albumdial  # noqa: E402
import spotify  # noqa: E402
from library import Library, LibraryError, clean_uid, spotify_album_id  # noqa: E402

AID1 = "1" * 22
AID2 = "2" * 22


def png(color=(200, 80, 40), size=(300, 200)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


# ---- library ------------------------------------------------------------------

def test_links_and_uids():
    assert spotify_album_id(f"https://open.spotify.com/album/{AID1}?si=abc") == AID1
    assert spotify_album_id(f"https://open.spotify.com/intl-de/album/{AID1}") == AID1
    assert spotify_album_id(f"spotify:album:{AID1}") == AID1
    assert spotify_album_id("https://example.com/album/" + AID1) is None
    assert clean_uid("04 a1 b2 c3 d4 e5 80") == "04:A1:B2:C3:D4:E5:80"
    assert clean_uid("04:A1") is None


def test_library_flow(tmp_path):
    lib = Library(str(tmp_path / "lib.json"))
    s = lib.save_set(None, "Quiet mornings")
    a = lib.add_album("Harbor Lights", "The Saltmarsh Band", "2019", f"spotify:album:{AID1}", [s["id"]])
    b = lib.add_album("No Link Yet", "Somebody", None, "")
    with pytest.raises(LibraryError):
        lib.add_album("Harbor Lights again", "x", None, f"https://open.spotify.com/album/{AID1}")
    lib.link_card("04:11:22:33:44:55:66", "album", a["id"])
    lib.link_card("04:99:88:77", "set", s["id"])
    # a second card for the same album moves the link
    lib.link_card("04:AA:BB:CC", "album", a["id"])
    assert [c["uid"] for c in lib.data["cards"] if c["kind"] == "album"] == ["04:AA:BB:CC"]
    view = lib.dial_view()
    assert [x["id"] for x in view["albums"]] == [a["id"]]  # no-link album left off
    assert view["sets"][0]["a"] == [a["id"]]
    assert {c["k"] for c in view["cards"]} == {"a", "s"}
    rev = lib.rev
    assert lib.tapped("04:de:ad:be:ef") is None
    assert lib.data["unknown"][0]["uid"] == "04:DE:AD:BE:EF"
    assert lib.rev == rev  # a tap doesn't make the Dial re-download
    lib.remove_album(a["id"])
    assert not [c for c in lib.data["cards"] if c["kind"] == "album"]
    assert s["albums"] == []
    again = Library(str(tmp_path / "lib.json"))
    assert again.album(b["id"])["title"] == "No Link Yet"


def test_csv_round_trip(tmp_path):
    lib = Library(str(tmp_path / "lib.json"))
    text = ("Artist,Album,Year,Album URI,Set\n"
            f"Ada Quill,Tidewater,2024,spotify:album:{AID1},Everyday\n"
            "Mara Vell,Lamplighter,2021,,Everyday; Late night\n"
            f"Ada Quill,Tidewater,2024,spotify:album:{AID1},Kids\n")
    added, skipped, _ = lib.import_csv(text)
    assert (added, skipped) == (2, 1)
    assert [a["title"] for a in lib.data["albums"]] == ["Tidewater", "Lamplighter"]
    names = {s["name"]: len(s["albums"]) for s in lib.data["sets"]}
    assert names == {"Everyday": 2, "Late night": 1, "Kids": 1}
    out = lib.export_csv()
    assert "Tidewater" in out and "Everyday; Kids" in out


def test_set_sort(tmp_path):
    lib = Library(str(tmp_path / "lib.json"))
    ids = [lib.add_album(t, r, y, f"spotify:album:{str(i) * 22}")["id"]
           for i, (t, r, y) in enumerate([("B", "Zed", 2001), ("A", "Amy", 1999), ("C", "Max", 1980)], 1)]
    s = lib.save_set(None, "All", True, ids, "year")
    assert [a["title"] for a in lib.ordered(s)] == ["C", "A", "B"]


def test_dial_jpeg_is_baseline_240():
    jpeg = spotify.dial_jpeg(png())
    im = Image.open(io.BytesIO(jpeg))
    assert im.size == (240, 240) and im.format == "JPEG"
    assert not im.info.get("progressive") and not im.info.get("progression")


def test_cover_hosts():
    assert spotify.cover_ok("https://i.scdn.co/image/abc")
    assert not spotify.cover_ok("http://i.scdn.co/image/abc")
    assert not spotify.cover_ok("https://i.scdn.co.evil.example/image")
    assert not spotify.cover_ok("https://192.168.1.1/x.jpg")


# ---- web routes ---------------------------------------------------------------

@pytest.fixture
def app_obj(tmp_path, monkeypatch):
    monkeypatch.setattr(albumdial, "DATA", tmp_path)
    monkeypatch.setattr(albumdial, "COVERS", tmp_path / "covers")

    async def details(_session, link):
        aid = spotify_album_id(link)
        if not aid:
            raise LookupError("That isn't a Spotify album link")
        return {"uri": f"spotify:album:{aid}", "title": "Tidewater", "artist": "Ada Quill",
                "year": 2024, "cover_url": "https://i.scdn.co/image/fake"}

    async def image(_session, _url, headers=None):
        return png()

    monkeypatch.setattr(spotify, "album_details", details)
    monkeypatch.setattr(spotify, "fetch_image", image)
    return albumdial.App(None, {"media_player": "media_player.ultra", "dial_token": "t0k"}, "")


async def test_panel_and_dial(aiohttp_client, app_obj):
    panel = await aiohttp_client(albumdial.panel_app(app_obj, middlewares=()))
    dial = await aiohttp_client(albumdial.dial_app(app_obj))

    r = await panel.get("/")
    assert r.status == 200 and "Albums" in await r.text()
    r = await panel.post("/api/lookup", json={"link": f"https://open.spotify.com/album/{AID1}"})
    d = await r.json()
    assert d["title"] == "Tidewater" and d["have"] is None
    r = await panel.post("/api/sets", json={"name": "Everyday", "dial": True})
    sid = (await r.json())["set"]["id"]
    r = await panel.post("/api/albums", json={**d, "sets": [sid]})
    a = (await r.json())["album"]
    assert a["cover"] == 1
    r = await panel.get(f"/cover/{a['id']}.jpg")
    assert r.status == 200 and r.content_type == "image/jpeg"
    r = await panel.post("/api/albums", json={**d, "sets": [sid]})
    assert r.status == 400 and "already" in (await r.json())["error"]

    # the Dial needs the token
    r = await dial.get("/dial/library")
    assert r.status == 401
    h = {"X-Dial-Token": "t0k"}
    r = await dial.get("/dial/library", headers=h)
    lib = await r.json()
    assert lib["albums"][0]["u"] == f"spotify:album:{AID1}" and lib["sets"][0]["n"] == "Everyday"
    r = await dial.get(f"/dial/library?rev={lib['rev']}", headers=h)
    assert (await r.json())["same"] is True
    r = await dial.get(f"/dial/cover/{a['id']}.jpg", headers=h)
    assert r.status == 200

    # an unknown card shows on the page; linking it reaches the Dial
    r = await dial.post("/dial/tap", json={"uid": "04:01:02:03:04:05:06"}, headers=h)
    assert (await r.json())["known"] is False
    page = await (await panel.get("/api/library")).json()
    assert page["unknown"][0]["uid"] == "04:01:02:03:04:05:06"
    assert page["dial"]["rev"] == lib["rev"]
    r = await panel.post("/api/cards", json={"uid": "04:01:02:03:04:05:06", "kind": "album", "to": a["id"]})
    assert r.status == 200
    fired = []
    async def fire(data, event="album_dial_card"):
        fired.append((event, data))
    app_obj.fire_event = fire
    r = await dial.post("/dial/tap", json={"uid": "04:01:02:03:04:05:06"}, headers=h)
    assert (await r.json()) == {"known": True, "k": "a", "t": a["id"], "rev": app_obj.lib.rev}
    await asyncio.sleep(0)
    assert fired[-1] == ("album_dial_card", {"uid": "04:01:02:03:04:05:06", "known": True, "kind": "album",
                                             "to": a["id"], "album": "Tidewater", "artist": "Ada Quill"}), fired

    # 0.2.1: an album started from the Dial's menu
    r = await dial.post("/dial/play", json={"id": AID1})
    assert r.status == 401
    r = await dial.post("/dial/play", json={"id": AID1}, headers=h)
    assert (await r.json()) == {"ok": True, "known": True}
    await asyncio.sleep(0)
    assert fired[-1] == ("album_dial_play", {"id": AID1, "album": "Tidewater", "artist": "Ada Quill"}), fired
    r = await dial.post("/dial/play", json={"id": AID2}, headers=h)
    assert (await r.json())["known"] is False
    r = await dial.post("/dial/play", json={"id": "nope"}, headers=h)
    assert r.status == 400
    r = await dial.get(f"/dial/library?rev={lib['rev']}", headers=h)
    assert len((await r.json())["cards"]) == 1

    # pairing on the Dial itself
    r = await dial.post("/dial/pair", headers=h, json={"uid": "04:AA:BB:CC:DD", "uri": f"spotify:album:{AID2}",
                                                       "title": "Lamplighter", "artist": "Mara Vell"})
    assert r.status == 200
    assert app_obj.lib.album_by_uri(f"spotify:album:{AID2}")["title"] == "Lamplighter"

    # edit, picture upload, CSV, removal
    r = await panel.patch(f"/api/albums/{a['id']}", json={"year": "2023", "sets": []})
    assert (await r.json())["album"]["year"] == 2023
    r = await panel.post(f"/api/albums/{a['id']}/cover", data={"file": io.BytesIO(png((10, 10, 200)))})
    assert (await r.json())["album"]["cover"] == 2
    r = await panel.post(f"/api/albums/{a['id']}/cover", data=b"not a picture")
    assert r.status == 400
    r = await panel.get("/api/export.csv")
    assert "Lamplighter" in await r.text()
    r = await panel.delete(f"/api/albums/{a['id']}")
    assert (await r.json())["removed"] is True
    r = await panel.get(f"/cover/{a['id']}.jpg")
    assert r.status == 404
    r = await panel.get("/cover/..%2Flibrary.jpg")
    assert r.status == 404


async def test_panel_is_ingress_only(aiohttp_client, app_obj):
    panel = await aiohttp_client(albumdial.panel_app(app_obj))
    r = await panel.get("/api/library")
    assert r.status == 403


# ---- firmware 0.15: the plain-text library --------------------------------------

def parse_dial_text(text):
    lines = text.splitlines()
    assert lines[0].startswith("REV ") and lines[-1].startswith("END ")
    a = [ln[2:] for ln in lines if ln.startswith("A ")]
    c = [ln[2:] for ln in lines if ln.startswith("C ")]
    v = [ln[2:] for ln in lines if ln.startswith("V ")]
    assert lines[-1] == f"END {len(a)} {len(c)}"
    return a, c, v


def test_dial_text_names_and_limits(tmp_path):
    lib = Library(str(tmp_path / "lib.json"))
    long_set = lib.save_set(None, "Saturday mornings, slow")
    twin = lib.save_set(None, "Saturday mornings, fast")
    hidden = lib.save_set(None, "Hidden", dial=False)
    a = lib.add_album("Sœurs de l’été — a very long title that goes past what fits", "Björk Ødegård",
                      1997, "spotify:album:"+AID1, [long_set["id"], twin["id"], hidden["id"]])
    lib.add_album("No link", "Someone")
    lib.add_album("Second", "Ada Quill", 1990, "spotify:album:"+AID2)
    lib.link_card("04:A1:B2:C3", "album", a["id"])
    lib.link_card("04:11:22:33", "set", twin["id"])
    lib.link_card("04:99:88:77", "all", "")
    lib.link_card("04:55:66:77", "set", hidden["id"])
    albums, cards, _ = parse_dial_text(lib.dial_text())
    assert albums[0].startswith(AID2 + "\t1990\tAda Quill\tSecond\t")  # by year
    aid, year, artist, title, sets = albums[1].split("\t")
    assert (aid, year, artist) == (AID1, "1997", "Bjork Odegard")
    assert title.isascii() and len(title) <= 47 and title.startswith("Soeurs de l'ete - a very")
    names = sets.split(",")
    assert len(names) == 2 and all(len(n) <= 15 and n.isascii() for n in names)
    assert names[0] != names[1]
    assert sorted(cards) == sorted([f"04A1B2C3 {AID1}", f"04112233 ={names[1]}", "04998877 =*"])
    assert len(albums) == 2  # the album without a link stays off


def test_dial_card_from_the_dial(tmp_path):
    lib = Library(str(tmp_path / "lib.json"))
    s = lib.save_set(None, "Jazz")
    lib.add_album("Known", "Ada", 2001, "spotify:album:"+AID1, [s["id"]])
    lib.dial_card("04A1B2C3", AID1)
    assert lib.card("04:A1:B2:C3")["kind"] == "album"
    lib.dial_card("04A1B2C3", "=jazz")
    assert lib.card("04:A1:B2:C3") == {**lib.card("04:A1:B2:C3"), "kind": "set", "to": s["id"]}
    lib.dial_card("04A1B2C3", "=*")
    assert lib.card("04:A1:B2:C3")["kind"] == "all"
    lib.dial_card("04A1B2C4", AID2, "From the Dial", "Mara Vell", 1988)
    assert lib.album_by_spotify(AID2)["title"] == "From the Dial"
    lib.dial_card("04A1B2C3", "-")
    assert lib.card("04:A1:B2:C3") is None
    with pytest.raises(LibraryError):
        lib.dial_card("04A1B2C3", "=Nope")
    with pytest.raises(LibraryError):
        lib.dial_card("xyz", AID1)


async def test_dial_text_routes(aiohttp_client, app_obj):
    dial = await aiohttp_client(albumdial.dial_app(app_obj))
    h = {"X-Dial-Token": "t0k"}
    assert (await dial.get("/dial/albums.txt")).status == 401
    app_obj.lib.add_album("Tidewater", "Ada Quill", 2024, "spotify:album:"+AID1)
    r = await dial.get("/dial/albums.txt?rev=0", headers=h)
    assert r.status == 200 and r.headers["Content-Length"] and r.content_type == "text/plain"
    text = await r.text()
    albums, cards, _ = parse_dial_text(text)
    assert albums == [f"{AID1}\t2024\tAda Quill\tTidewater\t"]
    rev = int(text.split()[1])
    assert await (await dial.get(f"/dial/albums.txt?rev={rev}", headers=h)).text() == f"SAME {rev}\n"
    assert (await dial.get(f"/dial/scover/{AID1}.jpg", headers=h)).status == 404
    a = app_obj.lib.album_by_spotify(AID1)
    app_obj.store_cover(a["id"], png())
    r = await dial.get(f"/dial/scover/{AID1}.jpg", headers=h)
    assert r.status == 200 and (await r.read())[:2] == b"\xff\xd8"
    _, _, v = parse_dial_text(await (await dial.get("/dial/albums.txt", headers=h)).text())
    assert v == [f"{AID1} 1"]
    r = await dial.post("/dial/card", headers=h, json={"uid": "04A1B2C3", "target": AID1})
    assert (await r.json())["ok"] is True
    _, cards, _ = parse_dial_text(await (await dial.get("/dial/albums.txt", headers=h)).text())
    assert cards == [f"04A1B2C3 {AID1}"]
    r = await dial.post("/dial/card", headers=h, json={"uid": "04A1B2C3", "target": "=Nope"})
    assert r.status == 400


async def test_dial_seed(aiohttp_client, app_obj):
    dial = await aiohttp_client(albumdial.dial_app(app_obj))
    h = {"X-Dial-Token": "t0k"}
    lib = app_obj.lib
    lib.add_album("Café Nights", "Zoë Lark", None)  # from a CSV, no link yet
    lib.add_album("Tidewater", "Ada Quill", 2024, "spotify:album:" + AID1)
    jazz = lib.save_set(None, "Jazz")
    aid3 = "3" * 22
    seed = (f"A {AID2}\t1999\tZoe Lark\tCafe Nights\tJazz\n"
            f"A {aid3}\t2010\tMara Vell\tLamplighter\tEmily,Jazz\n"
            f"A {AID1}\t2024\tAda Quill\tTidewater\t\n"
            f"C 04A1B2C3 {aid3}\nC 04112233 =Emily\nC 04998877 =*\nC 0455 =Nope\n")
    r = await dial.post("/dial/seed", data=seed.encode(), headers=h)
    d = await r.json()
    assert (d["added"], d["linked"], d["cards"]) == (1, 1, 3)
    cafe = lib.album_by_spotify(AID2)
    assert cafe["title"] == "Café Nights" and cafe["year"] == 1999
    assert cafe["id"] in jazz["albums"] and lib.album_by_spotify(aid3)["id"] in jazz["albums"]
    emily = next(s for s in lib.data["sets"] if s["name"] == "Emily")
    assert lib.card("04:11:22:33")["to"] == emily["id"]
    assert len(lib.data["albums"]) == 3
    # a second seed changes nothing
    d = await (await dial.post("/dial/seed", data=seed.encode(), headers=h)).json()
    assert (d["added"], d["linked"], d["cards"]) == (0, 0, 0)


async def test_play_through_spotifyplus(aiohttp_client, app_obj, monkeypatch):
    """0.3.0: the Play button, against a fake Home Assistant."""
    calls, events = [], []
    names = {"ok": "*"}

    async def ha_call(path, data):
        calls.append((path, data))
        return (200, "[]") if data.get("device_id") == names["ok"] else (500, "Internal Server Error")

    async def ha_state(entity):
        return {"entity_id": entity, "attributes": {"friendly_name": "Ultra"}}

    class States:
        status = 200
        async def json(self):
            return [{"entity_id": "media_player.ultra"},
                    {"entity_id": "media_player.spotifyplus_nate"}]
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class Session:
        def get(self, url, headers=None):
            assert url.endswith("/api/states")
            return States()

    async def fire(data, event="album_dial_card"):
        events.append((event, data))

    app_obj.session, app_obj.token = Session(), "tok"
    monkeypatch.setattr(app_obj, "ha_call", ha_call)
    monkeypatch.setattr(app_obj, "ha_state", ha_state)
    monkeypatch.setattr(app_obj, "fire_event", fire)
    panel = await aiohttp_client(albumdial.panel_app(app_obj, middlewares=()))

    a = app_obj.lib.add_album("Tidewater", "Ada Quill", 2024, "spotify:album:" + AID1)
    b = app_obj.lib.add_album("No Link", "Ada Quill", 2020, "")
    assert (await panel.post(f"/api/albums/{b['id']}/play")).status == 400
    assert (await panel.post("/api/albums/nope/play")).status == 404

    # The WiiM's HA name isn't its Spotify name: falls back to SpotifyPlus's default device.
    r = await panel.post(f"/api/albums/{a['id']}/play")
    assert r.status == 200 and (await r.json())["device"] == "*"
    assert [c[1]["device_id"] for c in calls] == ["Ultra", "*"]
    path, data = calls[0]
    assert path == "services/spotifyplus/player_media_play_context"
    assert data["entity_id"] == "media_player.spotifyplus_nate"
    assert data["context_uri"] == "spotify:album:" + AID1
    await asyncio.sleep(0)
    assert events == [("album_dial_play", {"id": AID1, "album": "Tidewater", "artist": "Ada Quill"})]

    # Options win: the named player and device, one call.
    calls.clear()
    names["ok"] = "WiiM Ultra"
    app_obj.opts.update(spotify_player="media_player.spotifyplus_other", spotify_device="WiiM Ultra")
    r = await panel.post(f"/api/albums/{a['id']}/play")
    assert r.status == 200
    assert calls == [("services/spotifyplus/player_media_play_context",
                      {"entity_id": "media_player.spotifyplus_other",
                       "context_uri": "spotify:album:" + AID1, "device_id": "WiiM Ultra"})]

    # Spotify refuses: a plain error on the page.
    names["ok"] = "nothing"
    r = await panel.post(f"/api/albums/{a['id']}/play")
    assert r.status == 400 and "Ultra is on" in (await r.json())["error"]
