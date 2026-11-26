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
    r = await dial.post("/dial/tap", json={"uid": "04:01:02:03:04:05:06"}, headers=h)
    assert (await r.json()) == {"known": True, "k": "a", "t": a["id"], "rev": app_obj.lib.rev}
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
