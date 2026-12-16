"""Art Matrix Bridge: WiiM album art -> 128x128 JPEG -> Pimoroni Art Matrix.

Runs as a Home Assistant add-on. It listens to Home Assistant's websocket for
state changes on one media_player (the WiiM), so it hears about a new album
as soon as Home Assistant does (the WiiM integration is local push over UPnP).
It downloads the cover once per album, resizes and tunes it for an LED panel,
and keeps it in memory and on disk.

The frame asks GET /frame?rev=N. If N is already the newest revision the
request is held open until something changes (or `wait` seconds pass, then
204). The changed state comes back in the same response as the image, so a new
album reaches the frame in one round trip with no polling delay.

Endpoints
  GET  /frame?rev=N&wait=25   long-poll for the frame (image/jpeg + X-* headers)
  GET  /art/<key>.jpg         a cached cover
  GET  /now                   current state as JSON
  GET  /artist/<key>.jpg      the playing artist's photo, 128x128 (see extras.py)
  GET  /lyrics/<key>.txt      the playing song's synced lyrics, "ms|words" a line
  GET  /                      preview page: what the frame would show, scaled up

Photos mode (see photos.py)
  GET  /photos                keys of the pictures in Media > art_matrix
  GET  /photo/<key>.jpg       one of them, 128x128

Weather mode (see weather.py and wxmap.py)
  GET  /weather?map=1         today, 7 days, alerts; with map=1 the radar map's details
  GET  /weather/map.png       the local radar map, 128x128 PNG

History (see history.py): weather every 10 minutes, the porch station every 5
and every train at the home stop, logged all the time to /share/art_matrix/history.db for later analysis.
Browsed and downloaded (CSV, or the whole database) from the sidebar page.

Frame updates (see updates.py; autoupdate.py fetches new ones from the home
portal when the auto_update option is on)
  GET  /plugin/manifest       newest plugin files with their SHA-256 hashes
  GET  /plugin/file/<plugin>/<file>  one of those files

Home Assistant sidebar page (ingress, port 8100, only reachable through HA, so
only signed-in Home Assistant users can upload)
  GET  /                      upload plugins, see the frame's version, preview
  POST /upload                a zip of plugin folders (wiim_art/, nate_photos/)
  GET  /status                JSON for that page
  GET  /history               the log's counts, latest readings and trains
  GET  /history/<table>.csv   weather, trains, predictions or station (?days=N)
  GET  /history/history.db    a copy of the whole log
  GET  /schedule              time-of-day schedules and what they're doing
  POST /schedule              {"slots": [...], "enabled": bool} replaces them

Schedules (see schedule.py): between two times on chosen days, show a mode, set
the brightness and switch the screen on or off, for example screen on at 8:00
with Weather and off at 9:30. The knob, the remote or a new album still win
during a slot; at its end the rest goes back.

Status mode and alerts (see home.py and alerts.py)
  GET  /home                  the Status screen's tiles, from entities labelled
                              "Art Matrix" in Home Assistant, and alerts waiting
  Alerts come from Home Assistant automations as art_matrix_alert events and
  reach the frame in the long-poll (X-Alert-* headers).

Home Assistant controls (see controls.py): the add-on makes helpers for the
frame's mode, brightness, auto dim, screen and MBTA stop, and passes changes
to the frame in the same long-poll (X-Ctl headers). The frame reports what it
is doing on every request, and the helpers follow the remote.

It never sends the WiiM a command.
"""

import asyncio
import collections
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections import OrderedDict

import aiohttp
from aiohttp import web

import tune
from controls import Controls, HaLink, friendly, spawn
from mbta import Mbta
from birds import Birds
from ships import Ships
from spriteart import SpriteArt
from photos import PhotoLibrary
from updates import PluginStore, UploadError, unpack
from weather import Weather
from station import Station
from wxmap import RadarMap
from home import Home
from alerts import Alerts
from sky import Sky
from autoupdate import AutoUpdate
from history import History
from extras import ArtistPhotos, Lyrics, Tempo
from schedule import Scheduler, ScheduleError
from weather import _zone

LOG = logging.getLogger("art_matrix_bridge")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

ADDON_VERSION = "0.9.36"   # sent to Open Waters in the User-Agent (ships.py)
OPTIONS_PATH = "/data/options.json"
CACHE_DIR = "/data/cache"
MEDIA_DIR = "/media"
SUPERVISOR = "http://supervisor/core"
WS_URL = "ws://supervisor/core/websocket"


def find_token():
    """The Supervisor's token for this add-on, and where it came from.

    The base image starts us through s6-overlay's /init, which can run CMD with
    a cleaned environment, so SUPERVISOR_TOKEN isn't always in os.environ. s6
    keeps the container's own environment as one file per variable."""
    for name in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value, f"environment ({name})"
    for folder in ("/run/s6/container_environment", "/var/run/s6/container_environment"):
        for name in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
            try:
                with open(os.path.join(folder, name)) as f:
                    value = f.read().strip()
            except OSError:
                continue
            if value:
                return value, f"{folder}/{name}"
    return "", "nowhere"


TOKEN, TOKEN_FROM = find_token()

# Coalesce the burst of state changes a track change produces (title first,
# picture a moment later) into one update for the frame.
SETTLE_S = 0.08
KEEP_IN_STEP_S = 30   # how often a playing song's place is looked at again
# Give up waiting for a slow cover after this and send the state without it.
ART_TIMEOUT_S = 4.0
KEEP_COVER_STATES = ("playing", "paused", "buffering")   # music not stopped: a missing picture is a blip
# 0.9.16: once a song looks over with no next song, Home Assistant is asked to
# look at the WiiM 5 times, 6 s apart; after that it keeps asking, further apart
# each time (seconds), for as long as the same song plays on past its length.
LATE_LOOKS = (30, 60, 120)
# Switching albums (the M5 Dial, a new queue) can flash the old album and the
# one the WiiM last had before the new one arrives. While music was playing in
# the last minute, a new cover waits until it has been the same, and playing,
# for this long (the add-on's cover_settle_s option; 0 sends every change at
# once). The first cover after the music has been off goes out straight away.
RECENT_PLAY_S = 60
HOLD_MAX_FACTOR = 3
# 0.9.10: once a cover starts to change, Home Assistant is asked to look at the
# WiiM again after these waits (seconds), so the new album is heard of sooner.
# A handful of looks per change, never steady fast polling: asked too often,
# the WiiM's own web server can stop answering.
HURRY_LOOKS = (1.0, 1.5, 2.0)
# When the Album Dial add-on says the Dial started an album (its
# album_dial_card / album_dial_play events), these looks follow, and that
# album goes out the moment the WiiM names it; anything else (the album the
# WiiM had before) waits, for up to EXPECT_S.
DIAL_EVENTS = ("album_dial_card", "album_dial_play")
DIAL_LOOKS = (0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0)
EXPECT_S = 20.0
MEMORY_CACHE = 300
MAX_WAIT_S = 30
# Cover files kept on disk (newest first); older ones are removed once a day.
# About 15 KB each, so this is some 30 MB.
COVERS_KEPT = 2000
# Cache keys are letters and digits only. They come straight from the address
# of /art/<key>.jpg and /photo/<key>.jpg on the frame's port (open to the
# network) and become file names. aiohttp's routing happens to refuse a key
# with a slash in it today; this makes sure of it here rather than relying
# on that.
KEY_OK = re.compile(r"^[A-Za-z0-9]{1,64}$")
# Home Assistant's ingress proxy: the only address allowed to reach port 8100
INGRESS_PEERS = {"172.30.32.2"}

def load_options():
    defaults = {
        "media_player": "media_player.wiim_ultra",
        "art_size": 128,
        "jpeg_quality": 92,
        "sharpen": 60,
        "saturation": 1.08,
        "frame_token": "",
        "photo_folder": "art_matrix",
        "photo_fit": "crop",
        "mbta_api_key": "",
        "ships": True,
        "ships_contact": "",
        "birds": True,
        "ebird_api_key": "",
        "cover_settle_s": 4.0,
        "weather_entity": "weather.forecast_home",
        "weather_alerts": True,
        "weather_map": True,
        "porch_station": True,
        "porch_station_match": "",
        "porch_on_picture": False,
        "starmap_latitude": "",
        "starmap_longitude": "",
        "history": True,
        "history_stop": "Stony Brook",
        "auto_update": False,
        "auto_update_url": "",
        "auto_update_minutes": 5,
        "auto_update_cf_client_id": "",
        "auto_update_cf_client_secret": "",
        "status_label": "Art Matrix",
        "status_temp_low": None,
        "status_temp_high": None,
        "status_battery_low": 20,
        "status_show_updates": True,
        "alert_info_seconds": 10,
        "alert_heads_up_seconds": 30,
        "alert_quiet_brightness_floor": 30,
        "alert_urgent_wakes_screen": True,
        "artist_photos": True,
        "lyrics": True,
        "gemini_api_key": "",
        "art_model": "gemini-3.1-flash-image",
        "art_daily_limit": 30,
    }
    try:
        with open(OPTIONS_PATH) as f:
            defaults.update(json.load(f))
    except (OSError, ValueError):
        LOG.warning("no options file, using defaults")
    return defaults


OPT = load_options()


def _opt_num(name):
    """A number option that may be left empty."""
    try:
        value = OPT.get(name)
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def ascii_fold(text, limit=80):
    """Header-safe, LED-font-safe text: accents folded, anything else dropped."""
    if not text:
        return ""
    folded = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    return " ".join(folded.split())[:limit]


def album_key(name):
    """An album name boiled down for comparing: no "(Remastered ...)" or
    "[Deluxe]", no " - 2011 Remaster", lower case letters and digits only."""
    name = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", name or "")
    name = re.sub(r"\s-\s.*$", "", name)
    return re.sub(r"[^0-9a-z]+", "", name.casefold())


def album_matches(want, got):
    a, b = album_key(want), album_key(got)
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)))


def art_key(picture):
    """Stable id for a cover. The proxy URL's token rotates, so drop the query
    except Home Assistant's `cache` value, which changes with the image."""
    if not picture:
        return "none"
    base, _, query = picture.partition("?")
    cache = ""
    for part in query.split("&"):
        if part.startswith("cache="):
            cache = part
    return hashlib.sha1(f"{base}?{cache}".encode()).hexdigest()[:16]


def tune_for_leds(raw, size, quality, sharpen, saturation, fit="crop"):
    """A cover as 128x128 JPEG with the add-on's own settings (see tune.py)."""
    return tune.render(raw, size, {"resample": "lanczos", "sharpen": sharpen, "gamma": 1.0,
                                   "contrast": 1.0, "saturation": saturation, "format": "jpeg",
                                   "fit": fit, "quality": quality})


def make_cover(raw, fit=None):
    """A cover or photo for the frame, made the way the cover test last saved
    ("Use this"), or with the add-on's settings."""
    params = tune.base_params(OPT)
    if fit:
        params["fit"] = fit
    return tune.render(raw, OPT["art_size"], params)


def tuning_sig():
    """Short tag for the current settings, added to cover keys so a change of
    settings makes the frame load the cover again."""
    text = json.dumps(tune.base_params(OPT), sort_keys=True)
    return hashlib.sha1(text.encode()).hexdigest()[:4]


TEST_IDLE_S = 5 * 60   # a cover test ends this long after the last version was shown
TEST_UNWATCHED_S = 60  # ...or this long after the Art Matrix page was closed


class ArtCache:
    def __init__(self):
        self.mem = OrderedDict()
        os.makedirs(CACHE_DIR, exist_ok=True)

    def get(self, key):
        if not KEY_OK.match(key or ""):
            return None
        if key in self.mem:
            self.mem.move_to_end(key)
            return self.mem[key]
        path = os.path.join(CACHE_DIR, f"{key}.jpg")
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return None
        try:
            os.utime(path)  # in use: prune() removes the longest unused first
        except OSError:
            pass
        self.put(key, data, write=False)
        return data

    def has(self, key):
        """True if the picture is already made, without loading it."""
        return bool(KEY_OK.match(key or "")) and (
            key in self.mem or os.path.exists(os.path.join(CACHE_DIR, f"{key}.jpg")))

    def prune(self, photo_keys=None, keep=()):
        """Tidy the files on disk: covers beyond the newest COVERS_KEPT go, and
        so do photos (p<key>.jpg) that are no longer in the folder, when
        photo_keys says which are. Returns how many files were removed."""
        covers, doomed = [], []
        try:
            names = os.listdir(CACHE_DIR)
        except OSError:
            return 0
        for name in names:
            key, ext = os.path.splitext(name)
            if ext != ".jpg" or key in keep or key in self.mem:
                continue
            path = os.path.join(CACHE_DIR, name)
            if key.startswith("p"):       # a photo; cover keys are hex
                if photo_keys is not None and key[1:] not in photo_keys:
                    doomed.append(path)
                continue
            try:
                covers.append((os.path.getmtime(path), path))
            except OSError:
                pass
        covers.sort(reverse=True)
        doomed += [path for _, path in covers[COVERS_KEPT:]]
        removed = 0
        for path in doomed:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
        return removed

    def put(self, key, data, write=True):
        if not KEY_OK.match(key or ""):
            return
        self.mem[key] = data
        self.mem.move_to_end(key)
        while len(self.mem) > MEMORY_CACHE:
            self.mem.popitem(last=False)
        if write:
            try:
                with open(os.path.join(CACHE_DIR, f"{key}.jpg"), "wb") as f:
                    f.write(data)
            except OSError as e:
                LOG.warning("couldn't write cache: %s", e)


# what the frame usually has, offered on the schedule page until it reports its own list
USUAL_MODES = ["wiim_art", "nate_weather", "nate_mbta", "nate_photos", "nate_tessellate",
               "nate_metamorph", "nate_starmap", "nate_aquarium", "nate_zen", "nate_jungle",
               "nate_train", "nate_station", "nate_harbor", "nate_birds", "nate_birdart"]


class Bridge:
    def __init__(self, session):
        self.session = session
        self.cache = ArtCache()
        # Starts from the clock, not 0, so it can't happen to equal the rev the
        # frame kept from before a restart of the add-on. When it did (say both
        # at 1) the frame was told "nothing new" and kept the old cover until
        # the next track. Small enough for the frame's 31-bit integers.
        self.rev = int(time.time()) % 500_000_000
        self.publishing = asyncio.Lock()
        self.state = {"state": "unknown", "key": "none", "title": "", "artist": "", "album": "",
                      "artist_key": "", "lyrics_key": "", "bpm": 0, "changed": time.time()}
        # where the song is: (seconds, when that was true (epoch), playing), from
        # Home Assistant's media_position; None when the WiiM doesn't say
        self.position = None
        self.duration = None
        # 0.9.11: a song length the WiiM keeps giving although the song is plainly
        # still playing past it (seen after a song is moved to the WiiM midway):
        # (title, artist, length). Not passed on, so the frame keeps the lyrics.
        self.bad_duration = None
        # 0.9.16: a second media player for the same WiiM (its DLNA one, say) whose
        # song length and position are used while it names the same song. The
        # WiiM's own entity was seen keeping the last song's length and its end
        # position for a whole song.
        self.alt_entity = None
        self.alt = None           # that player's latest state
        # 0.9.16: (title, artist, length) when the length given for a new song is
        # still the last song's; not used until Home Assistant gives another
        self.carried_len = None
        self.hold_wait = 0.0      # how long the last new song was held for its cover (s)
        # seconds to take off Home Assistant's position: at a change of song the
        # WiiM can carry on counting from the last song's place (see new_song_position)
        self.pos_offset = None
        # the last song's count, run on from the change of song: (seconds, when),
        # so a figure from the WiiM that is only that count carrying on (during a
        # fade, say) is never taken for this song's place
        self.old_clock = None
        self.recheck_task = None
        # a jump in the WiiM's figure that hasn't been confirmed yet: (seconds, when)
        self.jump_pending = None
        # the last few hundred song positions, for the sidebar's "Song position log"
        self.pos_log = collections.deque(maxlen=400)
        self.song_since = time.time()
        self.in_step_ask = 0.0        # when keep_in_step last asked
        self.artist_photos = ArtistPhotos(session, self.cache, make_cover,
                                          OPT.get("artist_photos", True) is not False)
        self.lyrics = Lyrics(session, OPT.get("lyrics", True) is not False)
        self.tempo = Tempo(session, self.lyrics.enabled)
        self.extras_task = None
        self.extras_args = None      # the last song's lookup, for a second look once its length settles
        self.changed = asyncio.Condition()
        self.pending = None  # latest raw HA state waiting to settle
        self.settle_task = None
        self.held = None     # (cover key, first seen, raw state) of a cover waiting out a switch
        self.release_task = None
        self.last_played = 0.0  # when a cover was last shown with music playing
        self.expect = None    # {"album", "artist", "until", "why"}: the album the Dial just started
        self.dial_subs = {}   # websocket ids of our Album Dial event subscriptions
        self.hurry_gen = 0    # a newer burst of looks stops an older one
        self.hurry_task = None
        self.timings = {}
        self.plugin = PluginStore()
        self.photos = PhotoLibrary(
            os.path.join(MEDIA_DIR, OPT["photo_folder"].strip("/")), self.cache,
            lambda raw: make_cover(raw, OPT["photo_fit"]))
        self.frame_seen = None  # what the frame last told us: version, update status, when
        self.frame_boot = None  # the number the frame gives its current start
        self.frame_starts = []  # [{"at", "why", "first"}], newest first: the frame's restarts
        self.frame_dips = 0     # times its supply has dipped since it started
        self.mbta = Mbta(session, OPT.get("mbta_api_key") or "")
        self.ships = Ships(session, OPT.get("ships", True) is not False, OPT.get("ships_contact") or "",
                           ADDON_VERSION)
        self.art = SpriteArt(OPT, self.post_state)
        self.birds = Birds(session, OPT.get("ebird_api_key") or "", OPT.get("birds", True) is not False,
                           zone=self.local_zone, version=ADDON_VERSION)
        self.weather = Weather(session, SUPERVISOR, TOKEN, OPT.get("weather_entity") or "",
                               OPT.get("weather_alerts", True) is not False)
        self.weather.map = RadarMap(session, self.weather, OPT.get("weather_map", True) is not False)
        self.weather.station = Station(session, SUPERVISOR, TOKEN, OPT.get("porch_station", True) is not False,
                                       OPT.get("porch_station_match") or "",
                                       OPT.get("porch_on_picture", False) is True)
        self.history = History(self.mbta, self.weather, OPT.get("history", True) is not False,
                               OPT.get("history_stop") or "Stony Brook")
        self.sky = Sky(session, SUPERVISOR, TOKEN, OPT.get("starmap_latitude"), OPT.get("starmap_longitude"))
        self.controls = Controls(self.wake_frame)
        self.schedule = Scheduler(self.controls, self.local_zone)
        self.auto = AutoUpdate(session, self.plugin, self.plugin_changed, OPT.get("auto_update"),
                               OPT.get("auto_update_url") or "", OPT.get("auto_update_minutes") or 5,
                               cf_id=OPT.get("auto_update_cf_client_id") or "",
                               cf_secret=OPT.get("auto_update_cf_client_secret") or "")
        self.ha_status = "Connecting to Home Assistant."
        self.ha_lost = time.monotonic()  # when the link to Home Assistant went; None while signed in
        self.tune_sig = tuning_sig()
        self.picture = None       # the playing cover's address in Home Assistant
        self.last_raw = None      # (cover key, original image bytes) of the last cover fetched
        self.test = None          # a cover test (tune.CoverTest) while one is open
        self.frame_rev, self.frame_show = -1, ""   # what the frame last said it has and shows
        self.test_generation = 0
        self.test_ended = ""      # why the last cover test ended, for the page
        self.test_task = None
        self.entity_problem = ""
        self.controls.post_state = self.post_state
        self.home = Home(OPT.get("status_label") or "Art Matrix", OPT.get("weather_entity") or "",
                         (_opt_num("status_temp_low"), _opt_num("status_temp_high")),
                         _opt_num("status_battery_low") or 20, bool(OPT.get("status_show_updates", True)))
        self.alerts = Alerts(self.wake_frame, self.post_state,
                             info_s=_opt_num("alert_info_seconds") or 10,
                             heads_up_s=_opt_num("alert_heads_up_seconds") or 30,
                             floor=int(_opt_num("alert_quiet_brightness_floor") or 0),
                             wake=bool(OPT.get("alert_urgent_wakes_screen", True)))
        self.controls.on_extra = self.on_extra_helper

    # ---- Home Assistant side -------------------------------------------------

    async def watch_home_assistant(self):
        entity = OPT["media_player"]
        while True:
            ws = None
            try:
                # max_msg_size=0: get_states on a big Home Assistant can pass aiohttp's 4 MB default
                async with self.session.ws_connect(WS_URL, heartbeat=30, max_msg_size=0) as ws:
                    link = HaLink(ws)
                    await ws.receive_json()  # auth_required
                    await ws.send_json({"type": "auth", "access_token": TOKEN})
                    auth = await ws.receive_json()
                    if auth.get("type") != "auth_ok":
                        if TOKEN:
                            self.ha_status = ("Home Assistant refused the add-on's sign-in "
                                              f"({auth.get('message') or auth.get('type')}). "
                                              "Uninstall and reinstall the add-on to get a new token.")
                        else:
                            self.ha_status = ("The add-on has no Home Assistant token. "
                                              "Check that Home Assistant API access is on for it.")
                        raise RuntimeError(f"auth failed: {auth}")
                    self.ha_status = "Signed in to Home Assistant, loading."
                    self.ha_lost = None

                    await ws.send_json({"id": 1, "type": "get_states"})
                    await ws.send_json({"id": 2, "type": "subscribe_trigger",
                                        "trigger": {"platform": "state", "entity_id": entity}})
                    LOG.info("connected to Home Assistant, watching %s", entity)

                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        data = json.loads(msg.data)
                        if (link.got(data) or self.controls.on_event(data)
                                or self.home.on_event(data) or self.alerts.on_event(data)
                                or self.on_dial_event(data)):
                            continue
                        if data.get("id") == 1 and data.get("type") == "result":
                            states = data.get("result") or []
                            found = False
                            self.alt_entity = self.pick_alt_player(entity, states)
                            if self.alt_entity:
                                await ws.send_json({"id": 3, "type": "subscribe_trigger",
                                                    "trigger": {"platform": "state",
                                                                "entity_id": self.alt_entity}})
                                LOG.info("song length and position also from %s while it names the "
                                         "same song", self.alt_entity)
                                for st in states:
                                    if st.get("entity_id") == self.alt_entity:
                                        self.alt = st
                            for st in states:
                                if st.get("entity_id") == entity:
                                    found = True
                                    self.on_state(st)
                            players = sorted(st.get("entity_id", "") for st in states
                                             if st.get("entity_id", "").startswith("media_player."))
                            if found:
                                self.ha_status = f"Connected, watching {entity}."
                                self.entity_problem = ""
                            else:
                                self.entity_problem = (
                                    f"{entity} isn't in Home Assistant. Set media_player in the add-on's "
                                    "Configuration to the WiiM's entity: "
                                    + (", ".join(players[:12]) or "no media players found") + ".")
                                self.ha_status = "Connected, but " + self.entity_problem
                                LOG.warning(self.entity_problem)
                            # its calls are answered by this loop, so it runs beside it
                            spawn(self.controls.attach(link, states))
                            spawn(self.home.attach(link, states))
                            spawn(self.alerts.attach(link))
                            spawn(self.watch_dial(link))
                        elif data.get("type") == "event" and data.get("id") == 2:
                            to_state = (((data.get("event") or {}).get("variables") or {})
                                        .get("trigger") or {}).get("to_state")
                            if to_state:
                                self.on_state(to_state)
                        elif data.get("type") == "event" and data.get("id") == 3:
                            to_state = (((data.get("event") or {}).get("variables") or {})
                                        .get("trigger") or {}).get("to_state")
                            if to_state:
                                self.on_alt_state(to_state)
            except Exception as e:  # noqa: BLE001
                LOG.warning("Home Assistant connection lost (%s), retrying", e)
            else:
                LOG.warning("Home Assistant closed the connection (%s), retrying",
                            ws.close_code if ws is not None else "?")
            if self.ha_lost is None:
                self.ha_lost = time.monotonic()
            self.controls.detach()
            self.home.detach()
            self.alerts.detach()
            self.dial_subs = {}
            await asyncio.sleep(3)

    def on_extra_helper(self, entity, state):
        """A helper of ours that isn't one of the frame's controls."""
        from controls import QUIET
        if entity == QUIET:
            self.alerts.set_quiet(state == "on")

    @staticmethod
    def pick_alt_player(entity, states):
        """The second media player to take the song's length and position from:
        the position_player option, or else another media player with the same
        name as the WiiM's (the WiiM's DLNA entity is named after it too). None
        when there is none, or the option is "none"."""
        want = str(OPT.get("position_player") or "").strip()
        if want.lower() == "none":
            return None
        players = {st.get("entity_id"): st for st in states
                   if str(st.get("entity_id", "")).startswith("media_player.")}
        if want:
            if want in players and want != entity:
                return want
            LOG.warning("position_player %s isn't a media player in Home Assistant", want)
            return None
        main = players.get(entity)
        name = ((main or {}).get("attributes") or {}).get("friendly_name")
        if not name:
            return None
        same = sorted(e for e, st in players.items()
                      if e != entity and (st.get("attributes") or {}).get("friendly_name") == name)
        return same[0] if same else None

    def alt_figures(self, attrs, state):
        """attrs with the second player's length and position in place of the
        WiiM entity's, when that player is playing (or paused) the same song and
        gives both. Returns (attrs, True when they were used)."""
        alt = self.alt
        if not alt or state not in ("playing", "paused"):
            return attrs, False
        a = alt.get("attributes") or {}
        if alt.get("state") != state or not a.get("media_duration") or a.get("media_position") is None:
            return attrs, False
        if (ascii_fold(a.get("media_title")) != ascii_fold(attrs.get("media_title"))
                or not ascii_fold(attrs.get("media_title"))):
            return attrs, False
        artist = ascii_fold(attrs.get("media_artist") or attrs.get("media_album_artist"))
        alt_artist = ascii_fold(a.get("media_artist") or a.get("media_album_artist"))
        if artist and alt_artist and artist != alt_artist:
            return attrs, False
        merged = dict(attrs)
        for k in ("media_duration", "media_position", "media_position_updated_at"):
            merged[k] = a.get(k)
        return merged, True

    def on_alt_state(self, st):
        """The second player moved on: if it is the song on show, its figures
        go to the frame (through the WiiM entity's last state)."""
        self.alt = st
        last = getattr(self, "last_state", None)
        # a cover waiting out a switch goes out on its own timer, with these figures
        if last is not None and self.pending is None and self.held is None:
            self.on_state(last)

    def on_state(self, st):
        self.timings["ha_event"] = time.monotonic()
        self.pending = st
        if self.settle_task is None or self.settle_task.done():
            self.settle_task = spawn(self.settle())

    async def settle(self):
        # Keep going while updates arrive, so one that lands during a cover
        # download isn't dropped.
        while self.pending is not None:
            await asyncio.sleep(SETTLE_S)
            st, self.pending = self.pending, None
            if st is not None:
                await self.publish(st)

    # ---- the Album Dial ------------------------------------------------------

    async def watch_dial(self, link):
        """Listen for the Album Dial add-on's events: a card read, or (Dial
        firmware 0.15.2 on) an album started from the Dial's own menu."""
        subs = {}
        for event in DIAL_EVENTS:
            try:
                r = await link.call({"type": "subscribe_events", "event_type": event})
            except Exception as e:  # noqa: BLE001
                LOG.info("couldn't listen for %s: %s", event, e)
                continue
            if r.get("success"):
                subs[r.get("id")] = event
        self.dial_subs = subs

    def on_dial_event(self, data):
        """A websocket event message. True if it was one of the Dial's."""
        kind = self.dial_subs.get(data.get("id"))
        if kind is None:
            return False
        if data.get("type") == "event":
            self.dial_started(((data.get("event") or {}).get("data")) or {}, kind)
        return True

    def dial_started(self, body, kind):
        if kind == "album_dial_card" and not body.get("known"):
            return  # a blank card: nothing plays
        album = ascii_fold(body.get("album"))
        why = "the Dial started " + (repr(album) if album else "an album")
        if album and not album_matches(album, self.state.get("album")):
            self.expect = {"album": album, "artist": ascii_fold(body.get("artist")),
                           "until": time.monotonic() + EXPECT_S, "why": why}
            LOG.info("%s: showing it as soon as the WiiM names it", why)
            self.hurry(DIAL_LOOKS, why, done=lambda: self.expect is None)
        else:
            LOG.info("%s: looking at the WiiM sooner", why)
            self.hurry(DIAL_LOOKS, why)

    def hurry(self, waits, why, done=None, replace=True):
        """A few quick looks at the WiiM, through Home Assistant, ending early
        once done() is true. Unless replace, a burst already under way
        carries on instead."""
        if not replace and self.hurry_task is not None and not self.hurry_task.done():
            return
        self.hurry_gen += 1
        self.hurry_task = spawn(self._hurry(self.hurry_gen, waits, why, done))

    async def _hurry(self, gen, waits, why, done):
        for wait in waits:
            await asyncio.sleep(wait)
            if gen != self.hurry_gen or (done is not None and done()):
                return
            await self.refresh_wiim(why)

    def _expected(self, st, key):
        """With the Dial's album awaited: False to send this state now (it is
        that album, or nothing is awaited any more), True to hold it."""
        exp = self.expect
        if exp is None:
            return None
        now = time.monotonic()
        if now > exp["until"]:
            LOG.info("%s, but the WiiM didn't name it in %d s", exp["why"], EXPECT_S)
            self.expect = None
            return None
        attrs = st.get("attributes") or {}
        if album_matches(exp["album"], ascii_fold(attrs.get("media_album_name"))):
            LOG.info("%s: here it is", exp["why"])
            self.expect, self.held = None, None
            return False
        if key[:16] == self.state["key"][:16]:
            return False  # still the album shown: nothing changes on the frame
        if self.held is None or self.held[0] != key:
            LOG.info("holding %s while the Dial's album is on its way", key)
            self.held = (key, now, st)
        else:
            self.held = (key, self.held[1], st)
        if self.release_task is None or self.release_task.done():
            self.release_task = spawn(self._release(exp["until"] - now))
        return True

    def _hold_for_switch(self, st, key, state):
        """True if this cover should wait: music was playing a moment ago and
        the cover is changing. Keeps the latest state and releases it once the
        same cover has been playing for cover_settle_s."""
        settle = float(OPT.get("cover_settle_s") or 0)
        now = time.monotonic()
        if self.state["state"] == "playing" and self.state["key"] != "none":
            self.last_played = now
        waiting = self._expected(st, key)
        if waiting is not None:
            return waiting
        if (settle <= 0 or key[:16] == self.state["key"][:16]
                or now - self.last_played > RECENT_PLAY_S):
            self.held = None
            return False
        if self.held is None or self.held[0] != key:
            self.held = (key, now, st)
            if key != "none":
                LOG.info("cover changing: holding %s until it settles", key)
                self.hurry(HURRY_LOOKS, "a new cover", done=lambda: self.held is None, replace=False)
                picture = (st.get("attributes") or {}).get("entity_picture")
                if self.cache.get(key) is None and picture:
                    spawn(self._prefetch(picture, key))
        else:
            self.held = (key, self.held[1], st)
        waited = now - self.held[1]
        if waited >= settle and (state == "playing" or waited >= settle * HOLD_MAX_FACTOR):
            self.held = None
            self.hold_wait = waited   # 0.9.16: the song began this long before it goes out
            return False
        due = settle if state == "playing" else settle * HOLD_MAX_FACTOR
        if self.release_task is None or self.release_task.done():
            self.release_task = spawn(self._release(due - waited))
        return True

    def _keep_cover(self, new):
        """The cover key to keep when `new` has none but is still the same song
        (or the same album) and music hasn't stopped: Home Assistant's
        entity_picture can drop out for a few seconds mid-song, and a download
        can time out. Sending "none" then made the frame hand the screen to its
        next mode until the picture came back. None when there is nothing to keep."""
        old = self.state
        if new["key"] != "none" or old.get("key", "none") == "none":
            return None
        if new["state"] not in KEEP_COVER_STATES or old.get("state") not in KEEP_COVER_STATES:
            return None
        same_song = new["title"] == old.get("title") and new["artist"] == old.get("artist")
        same_album = bool(new["album"]) and new["album"] == old.get("album")
        if not (same_song or same_album):
            return None
        if self.cache.get(old["key"]) is None:
            return None
        return old["key"]

    async def _release(self, delay):
        await asyncio.sleep(max(0.05, delay) + 0.02)
        self.release_task = None  # so a cover that changed meanwhile can set a new timer
        held = self.held
        if held is not None:
            await self.publish(held[2])

    async def _prefetch(self, picture, key):
        try:
            await asyncio.wait_for(self.fetch_art(picture, key), ART_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001
            LOG.info("couldn't fetch the waiting cover yet (%s)", e)

    async def publish(self, st):
        # One at a time. publish() waits on the cover download, and it is
        # called from three places (Home Assistant's events, the timer that
        # releases a held cover, "Use this"); two running at once could finish
        # out of order and leave the older state as the current one.
        async with self.publishing:
            await self._publish(st)

    async def _publish(self, st):
        attrs = st.get("attributes") or {}
        picture = attrs.get("entity_picture")
        key = art_key(picture)
        if key != "none":
            key += self.tune_sig
        new = {
            "state": st.get("state", "unknown"),
            "key": key,
            "title": ascii_fold(attrs.get("media_title")),
            "artist": ascii_fold(attrs.get("media_artist") or attrs.get("media_album_artist")),
            "album": ascii_fold(attrs.get("media_album_name")),
        }
        kept = self._keep_cover(new)
        if kept:
            # Home Assistant dropped the picture for a moment: carry on with the cover we have
            key = new["key"] = kept
            picture = self.picture
        if self._hold_for_switch(st, key, new["state"]):
            return
        hold_wait, self.hold_wait = self.hold_wait, 0.0
        self.picture, self.last_state = picture, st
        was_playing = self.state.get("state") == "playing"
        old_raw, old_dur = self._raw_position(), self.duration
        # 0.9.16: the second player's length and position, when it names this song
        attrs, trusted = self.alt_figures(attrs, new["state"])
        moved = self.note_position(attrs, new["state"], trusted)
        # the artist counts too: at a change of song the WiiM can name the new
        # title a moment before the new artist, and the lyrics are looked up by both
        same = all(self.state.get(k) == new[k] for k in ("state", "key", "title", "artist"))
        if same:
            if moved:
                await self.nudge()   # a seek: the frame's lyrics need the new place
            if self.duration and old_dur and abs(self.duration - old_dur) > 2:
                self.second_look("the song's length changed")
                await self.nudge()   # 0.9.16: the frame's song bar and end need the new length
            return
        # the artist's photo carries on through their next song; lyrics are per song
        new["artist_key"] = self.state.get("artist_key", "") if new["artist"] == self.state.get("artist") else ""
        same_song = new["title"] == self.state.get("title") and new["artist"] == self.state.get("artist")
        new["lyrics_key"] = self.state.get("lyrics_key", "") if same_song else ""
        new["bpm"] = self.state.get("bpm", 0) if same_song else 0
        hint = self.duration
        if not same_song:
            ran_on = was_playing and new["state"] == "playing"
            if trusted:
                # the second player's own figures for this song: nothing carried over
                self.pos_offset, self.jump_pending, self.old_clock = None, None, None
                self.carried_len = None
                self.song_since = time.time()
            else:
                self.new_song_position(ran_on, old_raw, old_dur, hold_wait, new)
            if not trusted and hint and old_dur and abs(hint - old_dur) < 1:
                # still the last song's length, most likely (the WiiM tells the
                # new one a little later): no hint, or the lyrics could be
                # picked for the wrong version of the song
                hint = None
            if new["state"] == "playing" and new["title"]:
                if self.recheck_task is not None and not self.recheck_task.done():
                    self.recheck_task.cancel()
                self.recheck_task = spawn(self.recheck())
        raw = (str(attrs.get("media_artist") or attrs.get("media_album_artist") or ""),
               str(attrs.get("media_title") or ""), str(attrs.get("media_album_name") or ""),
               hint)

        if key != "none" and self.cache.get(key) is None:
            t0 = time.monotonic()
            try:
                await asyncio.wait_for(self.fetch_art(picture, key), ART_TIMEOUT_S)
                LOG.info("cover %s ready in %.0f ms", key, (time.monotonic() - t0) * 1000)
            except Exception as e:  # noqa: BLE001
                kept = self._keep_cover(dict(new, key="none"))
                if kept:
                    LOG.warning("cover fetch failed (%s), keeping the cover on show", e)
                    new["key"] = kept
                else:
                    LOG.warning("cover fetch failed (%s), sending state without it", e)
                    new["key"] = "none"

        new["changed"] = time.time()
        test = self.test
        if (test is not None and test.index is not None and new["key"] != "none"
                and new["key"][:16] != test.source_key):
            self.stop_test("the album changed")
        async with self.changed:
            self.state = new
            self.rev += 1
            self.changed.notify_all()
        if new["title"] and (self.artist_photos.enabled or self.lyrics.enabled):
            self.extras_args = (new["artist"], new["title"], *raw[:3])
            self.extras_task = spawn(self.find_extras(new["artist"], new["title"], *raw))
        took = (time.monotonic() - self.timings.get("ha_event", time.monotonic())) * 1000
        LOG.info("rev %d: %s | %s - %s (%.0f ms after HA event)",
                 self.rev, new["state"], new["artist"], new["title"], took)

    async def fetch_art(self, picture, key):
        if picture.startswith(("http://", "https://")):
            url, headers = picture, {}
        else:
            url, headers = SUPERVISOR + picture, {"Authorization": f"Bearer {TOKEN}"}
        async with self.session.get(url, headers=headers) as resp:
            resp.raise_for_status()
            raw = await resp.read()
        self.last_raw = (key[:16], raw)
        loop = asyncio.get_running_loop()
        jpeg = await loop.run_in_executor(None, make_cover, raw)
        self.cache.put(key, jpeg)

    def new_song_position(self, ran_on, old_raw=None, old_dur=None, hold_wait=0.0, new=None):
        """A new song. When one song ran straight into the next and the WiiM's
        figure simply carries on from where the last song had got to, that is
        the last song's count, not this one's: count this song from now
        instead, until the WiiM's own figure stops agreeing with that (it
        caught up, or a seek). A figure that doesn't follow on from the last
        song (the WiiM told Home Assistant late, say) is this song's own and
        is trusted as it is.

        Home Assistant only hears of the new song at its next look at the WiiM,
        a few seconds after the song began, so "from now" would leave the lyrics
        that much late. When the last song had run to its end, the new one began
        when it did, so it is counted from there instead.

        0.9.16: a song held back for its cover (hold_wait seconds) began that
        long before it went out, so it is counted from there. And the WiiM can
        give the new song the last song's length, with a position at or past
        that length's end, for a whole song: that length isn't used (see
        song_length) and the song is counted from its start, whether or not
        the music ran straight on."""
        self.pos_offset, self.jump_pending = None, None
        self.song_since = time.time()
        self.old_clock = (old_raw, time.time(), old_dur) if ran_on and old_raw is not None else None
        self.carried_len = None
        pos = self._raw_position()
        follows = (ran_on and pos is not None and old_raw is not None and pos > 8
                   and abs(pos - old_raw) < 4)
        # the last song's length again, with a position that is the last song's
        # too (at or past that length's end, or its count running on): two songs
        # of the same length that each start at 0 aren't taken for this
        same_len = bool(self.duration and old_dur and abs(self.duration - old_dur) < 1.5)
        at_old_end = same_len and pos is not None and pos > 8 and pos >= old_dur - 4
        carried = same_len and (at_old_end or follows)
        if carried and new is not None:
            self.carried_len = (new.get("title"), new.get("artist"), self.duration)
            LOG.info("new song but the WiiM still gives the last song's length (%.0f s): "
                     "not using it until Home Assistant gives another", self.duration)
        if follows or at_old_end:
            since = hold_wait
            if follows and old_dur and old_dur - 3 <= old_raw <= old_dur + 15:
                # the last song ran out (old_raw - old_dur) seconds ago
                since = max(0.0, old_raw - old_dur)
            self.pos_offset = pos - since
            LOG.info("new song but the WiiM carries on the last song's %.0f s: counting from %.1f s",
                     pos, since)

    def note_position(self, attrs, state, trusted=False):
        """Keep where the song is. True when it jumped (a seek), not just ran on.
        trusted: the figures are the second player's (0.9.16), taken as they are."""
        try:
            self.duration = float(attrs["media_duration"]) if attrs.get("media_duration") else None
        except (TypeError, ValueError):
            self.duration = None
        if self.bad_duration and (trusted
                                  or self.bad_duration[:2] != (self.state.get("title"), self.state.get("artist"))
                                  or self.duration is None or abs(self.duration - self.bad_duration[2]) > 1):
            self.bad_duration = None
        if self.carried_len and (trusted
                                 or self.carried_len[:2] != (self.state.get("title"), self.state.get("artist"))
                                 or self.duration is None or abs(self.duration - self.carried_len[2]) > 1):
            if self.duration and self.carried_len[:2] == (self.state.get("title"), self.state.get("artist")):
                LOG.info("%s: Home Assistant now gives its own length, %.0f s",
                         self.state.get("title"), self.duration)
            self.carried_len = None
        pos, at = attrs.get("media_position"), attrs.get("media_position_updated_at")
        # 0.9.11: unclamped, so a song running past its (wrong) length isn't taken
        # for a jump back to its end each time the WiiM gives a fresh figure
        old = self.position_now(clamp=False)
        was_playing = self.position is not None and self.position[2]
        try:
            from datetime import datetime
            stamp = datetime.fromisoformat(str(at)).timestamp() if at else time.time()
            self.position = (float(pos), stamp, state == "playing") if pos is not None else None
        except (TypeError, ValueError):
            self.position = None
        if state != "playing" or time.time() - self.song_since > 30:
            # after a pause, or 30 s into a song, the WiiM's figure is this song's own
            self.old_clock = None
        raw = self._raw_position()
        note = ""
        if trusted and raw is not None and old is not None:
            # 0.9.16: the second player's figure is this song's own: take it as it is
            if self.pos_offset is not None or self.jump_pending is not None:
                note = "second player's figure"
            self.pos_offset, self.jump_pending, self.old_clock = None, None, None
        elif raw is None or old is None:
            self.pos_offset, self.jump_pending = None, None
        elif self._old_count(raw):
            # still (or again) the last song's count carrying on, perhaps stalled or
            # jumped during the fade: keep counting this song where we had it
            self.pos_offset = raw - old
            note = "last song's count, ignored"
        elif abs(raw - old) <= 2.5 or not (was_playing and state == "playing"):
            # this song's own figure, close to ours (or after a pause or a stop): trust it
            self.pos_offset, self.jump_pending = None, None
        elif self.pos_offset is not None and self.jump_pending is None:
            # we were counting past the last song's figure at a change of song,
            # and the WiiM now gives this song's own: it caught up, trust it
            self.pos_offset = None
            note = "the WiiM caught up with the new song"
        elif self._confirms_jump(raw):
            # the WiiM said the same jump twice: a real seek
            self.pos_offset, self.jump_pending = None, None
            note = "jump confirmed"
        else:
            # one figure that jumps while the song plays on: a hiccup, or a seek?
            # Keep counting where we were and ask the WiiM again; a second figure
            # that agrees with the jump makes it real
            self.jump_pending = (raw, time.time())
            self.pos_offset = raw - old
            note = f"jump to {raw:.1f} s held until the WiiM says it again"
            spawn(self.refresh_wiim("check a jump"))
        if not note and old is not None and raw is not None and time.time() - self.in_step_ask < 10:
            note = f"30 s look: off by {raw - old:+.1f} s"
        new = self.position_now(clamp=False)
        self.pos_log.append((time.time(), self.state.get("title") or "", state,
                             self.position[0] if self.position else None, raw, new, self.duration, note))
        return old is not None and new is not None and abs(new - old) > 2.5

    def _confirms_jump(self, raw):
        if self.jump_pending is None:
            return False
        was, at = self.jump_pending
        if time.time() - at > 60:
            self.jump_pending = None
            return False
        return abs(raw - (was + time.time() - at)) < 2.5

    def _old_count(self, raw):
        """True when raw is only the last song's count: run on to now, or stuck
        where it was at the change of song or at the last song's end."""
        if self.old_clock is None:
            return False
        was, at, dur = self.old_clock
        return (abs(raw - (was + time.time() - at)) < 6 or abs(raw - was) < 6
                or (dur is not None and abs(raw - dur) < 4))

    async def refresh_wiim(self, why):
        """Ask Home Assistant to look at the WiiM now. True if it took the ask."""
        try:
            async with self.session.post(
                    f"{SUPERVISOR}/api/services/homeassistant/update_entity",
                    headers={"Authorization": f"Bearer {TOKEN}"},
                    json={"entity_id": [OPT["media_player"]] + ([self.alt_entity] if self.alt_entity else [])},
                    timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status < 300:
                    return True
                LOG.info("couldn't ask Home Assistant to look at the WiiM (%s): HTTP %d", why, resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            LOG.info("couldn't ask Home Assistant to look at the WiiM (%s): %s", why, e)
        return False

    async def recheck(self):
        """Ask Home Assistant to look at the WiiM again 5 and 12 seconds into a
        song, once it is clearly playing (past any fade), for a clean figure."""
        for wait in (5, 7):
            await asyncio.sleep(wait)
            if not await self.refresh_wiim("a song's position"):
                return
        await asyncio.sleep(3)
        self.second_look("12 s in")

    def second_look(self, why):
        """Look again at which version of the lyrics fits, now that the song's
        length is its own."""
        args = self.extras_args
        if (args is None or not self.song_length() or self.state.get("state") != "playing"
                or (args[0], args[1]) != (self.state.get("artist"), self.state.get("title"))):
            return
        LOG.debug("lyrics second look (%s)", why)
        spawn(self.find_extras(*args, self.song_length(), settled=True))

    def song_length(self):
        """The song's length in seconds, or None when unknown or not to be trusted."""
        if self.bad_duration:
            return None
        if self.carried_len and self.carried_len[:2] == (self.state.get("title"), self.state.get("artist")):
            return None   # 0.9.16: still the last song's length
        return self.duration

    def past_end(self):
        """Seconds the playing song has run past its own length (0 if not)."""
        if self.state.get("state") != "playing" or not self.song_length():
            return 0.0
        raw = self._raw_position()
        if raw is None:
            return 0.0
        return max(0.0, raw - (self.pos_offset or 0.0) - self.duration)

    async def distrust_length(self, over):
        """Fresh figures from the WiiM still put the same song past its own
        length: the length is wrong, not the song over. Stop passing it on, so
        the frame goes back to the lyrics instead of holding the now playing card."""
        song = (self.state.get("title"), self.state.get("artist"))
        self.bad_duration = (song[0], song[1], self.duration)
        LOG.info("%s - %s: the WiiM still says it is %.0f s past its %.0f s length after a fresh "
                 "look, so that length is wrong; the frame keeps the lyrics going",
                 song[1], song[0], over, self.duration or 0)
        self.pos_log.append((time.time(), song[0] or "", self.state.get("state"),
                             self.position[0] if self.position else None, self._raw_position(),
                             self.position_now(), self.duration,
                             f"song length {self.duration:.0f} s is wrong (still playing {over:.0f} s past it)"))
        await self.nudge()

    async def watch_song_end(self):
        """A song that runs out with no word of the next one means Home Assistant
        missed the change (the frame would sit on the last lines of the lyrics):
        ask it to look at the WiiM again, 4 s past the end and then every 6 s,
        up to 5 times a song; then (0.9.16) after 30 s, 60 s and every 2 minutes
        while the same song plays on past its length."""
        asked, song, first_ask, late_at = 0, None, None, None
        while True:
            await asyncio.sleep(2)
            try:
                now_song = (self.state.get("title"), self.state.get("artist"))
                if now_song != song:
                    asked, song, first_ask, late_at = 0, now_song, None, None
                over = self.past_end()
                if over == 0:
                    asked, first_ask, late_at = 0, None, None
                # 0.9.11: two looks made and a figure from after the first one
                # still has this song past its end: the length is what's wrong
                if (asked >= 2 and over >= 4 + 6 * asked - 2 and first_ask and self.position
                        and self.position[1] > first_ask):
                    await self.distrust_length(over)
                    continue
                if over >= 4 + 6 * asked and asked < 5:
                    first_ask = first_ask or time.time()
                    asked += 1
                    LOG.info("%s - %s ran out %.0f s ago with no next song: asking Home Assistant "
                             "to look at the WiiM again (%d of 5)", song[1], song[0], over, asked)
                    await self.refresh_wiim("a song ran out")
                    if asked == 5:
                        late_at = time.time() + LATE_LOOKS[0]
                elif asked >= 5 and late_at is not None and time.time() >= late_at and over < 3600:
                    # 0.9.16: it still plays on with no word of a next song or a new
                    # length: keep asking, further apart, so a late answer is heard
                    late = asked - 5
                    asked += 1
                    LOG.info("%s - %s still %.0f s past its length: asking Home Assistant to look "
                             "at the WiiM again (late look %d)", song[1], song[0], over, late + 1)
                    await self.refresh_wiim("a song ran out")
                    late_at = time.time() + LATE_LOOKS[min(late + 1, len(LATE_LOOKS) - 1)]
            except Exception as e:  # noqa: BLE001
                LOG.warning("song end watch: %s", e)

    async def keep_in_step(self):
        """While a song plays, ask Home Assistant to look at the WiiM again every
        30 seconds, so a drift between the lyrics and the song never builds up
        for long: the frame eases out any small difference a fresh figure shows.
        (Gentle on the WiiM: one look each 30 s, past each song's first 20 s,
        when the 5 and 12 s looks have already been made.)"""
        while True:
            await asyncio.sleep(KEEP_IN_STEP_S)
            try:
                if (self.state.get("state") == "playing" and self.song_length()
                        and time.time() - self.song_since > 20 and self.past_end() == 0):
                    self.in_step_ask = time.time()
                    await self.refresh_wiim("keep the lyrics in step")
            except Exception as e:  # noqa: BLE001
                LOG.warning("keep in step: %s", e)

    def _raw_position(self):
        """Home Assistant's own figure, run on to now, with no offset."""
        if self.position is None:
            return None
        pos, stamp, playing = self.position
        return pos + max(0.0, time.time() - stamp) if playing else pos

    def position_now(self, clamp=True):
        """Seconds into the song now, or None (held at the song's end unless clamp=False)."""
        pos = self._raw_position()
        if pos is None:
            return None
        if self.pos_offset is not None:
            pos -= self.pos_offset
        if clamp and self.song_length():
            pos = min(pos, self.duration)
        return max(0.0, pos)

    async def nudge(self):
        async with self.changed:
            self.rev += 1
            self.changed.notify_all()

    async def find_extras(self, artist, title, raw_artist, raw_title, raw_album, duration, settled=False):
        akey, lkey, bpm = await asyncio.gather(
            self.artist_photos.lookup(raw_artist),
            self.lyrics.lookup(raw_artist, raw_title, raw_album, duration, settled),
            self.tempo.lookup(raw_artist, raw_title))
        async with self.changed:
            s = self.state
            if s.get("artist") != artist or s.get("title") != title:
                return   # the song changed meanwhile
            if ((akey or "") == s.get("artist_key") and (lkey or "") == s.get("lyrics_key")
                    and (bpm or 0) == s.get("bpm", 0)):
                return
            self.state = {**s, "artist_key": akey or "", "lyrics_key": lkey or "", "bpm": bpm or 0}
            self.rev += 1
            self.changed.notify_all()

    async def handle_lyrics(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        data = self.lyrics.text(request.match_info["key"])
        if data is None:
            return web.Response(status=404)
        return web.Response(body=data, content_type="text/plain", headers={"Cache-Control": "no-store"})

    async def handle_artist(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        key = request.match_info["key"]
        art = self.cache.get(key) if key.startswith("a") else None
        if art is None:
            return web.Response(status=404)
        return web.Response(body=art, content_type=tune.content_type(art))

    async def post_state(self, entity, state, attributes):
        # a read-only sensor; Home Assistant keeps it until it restarts
        try:
            async with self.session.post(f"{SUPERVISOR}/api/states/{entity}",
                                         headers={"Authorization": f"Bearer {TOKEN}"},
                                         json={"state": state, "attributes": attributes}) as resp:
                if resp.status < 300:
                    return True
                LOG.warning("couldn't update %s: HTTP %d", entity, resp.status)
        except aiohttp.ClientError as e:
            LOG.warning("couldn't update %s: %s", entity, e)
        return False

    async def wake_frame(self):
        async with self.changed:
            self.changed.notify_all()

    # ---- frame side ----------------------------------------------------------

    def authorised(self, request):
        token = OPT.get("frame_token") or ""
        return not token or request.headers.get("X-Frame-Token") == token

    def view(self):
        """What the frame should show: the cover test's picture while one is
        on the frame, otherwise what's playing."""
        test = self.test
        if test is not None and test.index is not None:
            self.check_test()
        if test is not None and test.index is not None:
            v = test.variants[test.index]
            return {"state": "playing", "key": test.key(test.index), "title": v["label"],
                    "artist": f"Cover test {test.index + 1} of {len(test.variants)}",
                    "album": "-"}, v["image"]
        art = self.cache.get(self.state["key"]) if self.state["key"] != "none" else None
        return self.state, art

    def frame_headers(self):
        # Never send an empty header value: the frame's HTTP client strips the
        # line before splitting on ": ", so "X-Album: " fails to parse.
        s, _ = self.view()
        test = self.test
        extra = {}
        if test is not None and test.index is not None:
            extra["X-Tune"] = f"{test.index + 1}/{len(test.variants)} {test.variants[test.index]['label']}"
        return {**extra,
            "X-Rev": str(self.rev),
            "X-State": s["state"] or "unknown",
            "X-Art-Key": s["key"] or "none",
            "X-Title": s["title"] or "-",
            "X-Artist": s["artist"] or "-",
            "X-Album": s["album"] or "-",
            # the extra pages (extras.py); a cover test has none
            "X-Artist-Photo": s.get("artist_key") or "-",
            "X-Lyrics": s.get("lyrics_key") or "-",
            "X-Bpm": str(s.get("bpm") or 0),
            "X-Pos": self._ms(None if test is not None and test.index is not None else self.position_now()),
            "X-Dur": self._ms(self.song_length()),
            "X-Plugin-Version": self.plugin.version or "none",
            **self.controls.header(),
            **self.home.header(),
            **self.alerts.header(),
            # frame release 28: how long Home Assistant has been gone (its dot),
            # and the screen's on/off times to keep for when the add-on is gone too
            "X-Ha-Down": self.ha_down_s(),
            "X-Sched": self.schedule.frame_header(),
            # frame release 29: the modes the schedule shows, for the same reason
            "X-Sched-Modes": self.schedule.frame_modes_header(),
            "Cache-Control": "no-store",
        }

    def ha_down_s(self):
        lost = self.ha_lost
        return "0" if lost is None else str(int(time.monotonic() - lost))

    @staticmethod
    def _ms(seconds):
        return "-" if seconds is None else str(int(seconds * 1000))

    async def handle_frame(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        try:
            have = int(request.query.get("rev", "-1"))
        except ValueError:
            have = -1
        try:
            wait = min(float(request.query.get("wait", "25")), MAX_WAIT_S)
        except ValueError:
            wait = MAX_WAIT_S
        if "pv" in request.query:  # the frame (the preview page doesn't send it)
            self.frame_rev, self.frame_show = have, request.query.get("show", "")
            self.frame_seen = {"version": request.query["pv"], "update": request.query.get("us", ""),
                               "at": time.time(), "address": request.remote}
        if "bid" in request.query:
            self.note_frame(request.query)
        self.controls.on_report(request.query)
        self.alerts.on_report(request.query)
        self.on_test_step(request.query)
        # the preview page doesn't take part in controls: its rev never holds it up
        ctl = request.query.get("cr", str(self.controls.rev)) if "show" in request.query else None
        # an older frame plugin doesn't send ar: alerts never hold it up either
        arev = request.query.get("ar") if "show" in request.query else None

        def news():
            return (self.rev != have or self.plugin.version != offered
                    or (ctl is not None and str(self.controls.rev) != ctl)
                    or (arev is not None and str(self.alerts.rev) != arev))

        offered = self.plugin.version
        if not news():
            async with self.changed:
                try:
                    # also answer at once for a new plugin or a control change
                    await asyncio.wait_for(self.changed.wait_for(news), wait)
                except asyncio.TimeoutError:
                    return web.Response(status=204, headers=self.frame_headers())

        if have == self.rev:
            # only controls (or the plugin offer) changed: the frame has this cover already
            return web.Response(status=200, body=b"", headers=self.frame_headers(),
                                content_type="application/octet-stream")
        _, art = self.view()
        return web.Response(status=200, body=art or b"", headers=self.frame_headers(),
                            content_type=tune.content_type(art) if art else "application/octet-stream")

    def note_frame(self, query):
        """Keep a record of the frame's restarts and of dips in its power.

        The frame sends a number for its current start (bid), why it started
        (why: a note its updater left, or "power" / "restart" from the chip),
        and how often the panel's driver has cut the light since because the
        supply sagged (pt). Each change is logged with the time, so "it reset
        again" can be looked up here and in the add-on's Log tab."""
        bid = query.get("bid", "")
        if bid and bid != self.frame_boot:
            first = self.frame_boot is None      # we have only just started ourselves
            self.frame_boot, self.frame_dips = bid, 0
            why = {"power": "the power came on, or its RESET button",
                   "restart": "it restarted without leaving a note (its Reboot button, the rescue timer, or a crash)",
                   }.get(query.get("why", ""), ascii_fold(query.get("why", "")) or "unknown")
            self.frame_starts = ([{"at": time.time(), "why": why, "first": first}] + self.frame_starts)[:10]
            if first:
                LOG.info("frame is up; its last start: %s", why)
            else:
                LOG.warning("frame restarted: %s", why)
        try:
            dips = int(query.get("pt", "0"))
        except ValueError:
            dips = 0
        if dips > self.frame_dips:
            LOG.warning("frame: its power supply dipped and the panel blanked (%d since it started)", dips)
        self.frame_dips = max(dips, 0)

    async def handle_art(self, request):
        art = self.cache.get(request.match_info["key"])
        if art is None:
            return web.Response(status=404)
        return web.Response(body=art, content_type=tune.content_type(art))

    # ---- cover test (Art Matrix page) ------------------------------------------

    def bump(self):
        """The frame should take another look at what it shows."""
        self.rev += 1
        if self.test is not None:
            self.test.shown_rev = self.rev
        spawn(self.wake_frame())

    def show_test(self, i):
        test = self.test
        test.index = i % len(test.variants)
        test.started = time.monotonic()
        self.bump()

    def stop_test(self, why="stopped"):
        if self.test is not None and self.test.index is not None:
            self.test.index = None
            self.test_ended = why
            LOG.info("cover test ended: %s", why)
            self.rev += 1
            spawn(self.wake_frame())

    def check_test(self):
        """End a cover test nobody is looking at, so it can't keep the frame on
        an old cover: 5 minutes after the last version was shown, or a minute
        after the Art Matrix page was closed."""
        test = self.test
        if test is None or test.index is None:
            return
        now = time.monotonic()
        if now - test.started > TEST_IDLE_S:
            self.stop_test("nothing new was shown for 5 minutes")
        elif now - max(test.page_seen, test.started) > TEST_UNWATCHED_S:
            self.stop_test("the Art Matrix page was closed")

    async def watch_test(self):
        while self.test is not None and self.test.index is not None:
            await asyncio.sleep(5)
            self.check_test()

    def on_test_step(self, query):
        """The frame's round arrows while a test is on it: &tsq=<press count>&tsd=<net steps>."""
        test = self.test
        seq = query.get("tsq")
        if test is None or test.index is None or not seq or seq == test.last_seq:
            return
        test.last_seq = seq
        if query.get("tsx") == "1":
            self.stop_test("BACK on the remote")
            return
        try:
            d = int(query.get("tsd", "0"))
        except ValueError:
            return
        if d:
            test.index = (test.index + d) % len(test.variants)
            test.started = time.monotonic()
            self.rev += 1
            test.shown_rev = self.rev

    async def current_raw(self):
        """The playing cover's original image."""
        key = self.state["key"][:16]
        if key == "none" or not self.picture:
            return None
        if self.last_raw is not None and self.last_raw[0] == key:
            return self.last_raw[1]
        picture = self.picture
        if picture.startswith(("http://", "https://")):
            url, headers = picture, {}
        else:
            url, headers = SUPERVISOR + picture, {"Authorization": f"Bearer {TOKEN}"}
        async with self.session.get(url, headers=headers) as resp:
            resp.raise_for_status()
            raw = await resp.read()
        self.last_raw = (key, raw)
        return raw

    async def open_test(self, raw, name):
        loop = asyncio.get_running_loop()
        self.test_generation += 1
        test = await loop.run_in_executor(None, tune.CoverTest, raw, name, OPT["art_size"],
                                          tune.base_params(OPT), self.test_generation)
        test.page_seen = time.monotonic()
        # the cover playing when the test began: if the album changes, the test ends
        test.source_key = self.state["key"][:16]
        self.test, self.test_ended = test, ""
        self.show_test(0)  # straight onto the frame: what it shows now, to compare with
        if self.test_task is None or self.test_task.done():
            self.test_task = spawn(self.watch_test())
        return test

    def test_status(self):
        saved, label = tune.load_saved()
        return {"test": self.test.summary() if self.test else None, "frame": self.frame_state(),
                "using": label if saved else "the add-on's settings", "ended": self.test_ended}

    def frame_state(self):
        """Whether the version picked is on the frame yet, for the page."""
        test = self.test
        if test is None or test.index is None:
            return ""
        if not self.frame_seen or time.time() - self.frame_seen["at"] > 60:
            return "The frame hasn't checked in for a minute: is it on?"
        if self.frame_rev < test.shown_rev:
            return "Sending to the frame..."
        if self.frame_show and self.frame_show != "wiim_art":
            return f"Sent, but the frame shows {self.frame_show}: update the frame's plugins"
        label = test.variants[test.index]["label"]
        return f"On the frame now: {test.index + 1} of {len(test.variants)}, {label}"


    async def handle_test(self, request):
        """GET: the test as JSON. POST action=start|show|stop|use|reset, i=<variant>."""
        if request.method == "GET":
            if self.test is not None:
                self.test.page_seen = time.monotonic()
            return web.json_response(self.test_status())
        form = await request.post()
        action = form.get("action", "")
        try:
            i = int(form.get("i", "0"))
        except ValueError:
            i = 0
        try:
            if action == "start":
                raw = await self.current_raw()
                if raw is None:
                    return web.json_response({"ok": False, "error": "Nothing is playing. Play an album, or choose a picture."}, status=400)
                s = self.state
                await self.open_test(raw, f"{s['artist']} - {s['title']}".strip(" -") or "the playing cover")
            elif action == "picture":
                upload = form.get("file")
                if upload is None or not hasattr(upload, "file"):
                    return web.json_response({"ok": False, "error": "Choose a picture first."}, status=400)
                raw = upload.file.read(12 * 1024 * 1024)
                try:
                    await self.open_test(raw, upload.filename or "your picture")
                except Exception:  # noqa: BLE001  not an image
                    return web.json_response({"ok": False, "error": "That file isn't a picture the add-on can read."}, status=400)
            elif self.test is None:
                return web.json_response({"ok": False, "error": "Start a test first."}, status=400)
            elif action == "show":
                self.show_test(i)
            elif action == "stop":
                self.stop_test("you pressed Stop")
            elif action == "use":
                v = self.test.variants[i % len(self.test.variants)]
                tune.save(v["params"], v["label"])
                LOG.info("cover settings now: %s %s", v["label"], v["params"])
                await self.apply_new_settings()
            elif action == "reset":
                tune.forget()
                await self.apply_new_settings()
            else:
                return web.json_response({"ok": False, "error": "unknown action"}, status=400)
        except aiohttp.ClientError as e:
            return web.json_response({"ok": False, "error": f"couldn't get the cover: {e}"}, status=502)
        return web.json_response({"ok": True, **self.test_status()})

    async def apply_new_settings(self):
        """After "Use this" or a reset: photos and the playing cover are made
        again with the new settings, and the frame reloads the cover."""
        self.stop_test("you chose a version")
        self.tune_sig = tuning_sig()
        for key in [k for k in self.cache.mem if k.startswith("p")]:
            del self.cache.mem[key]
        try:
            for name in os.listdir(CACHE_DIR):
                if name.startswith("p"):
                    os.remove(os.path.join(CACHE_DIR, name))
        except OSError:
            pass
        st = getattr(self, "last_state", None)
        if st is not None:
            await self.publish(st)

    async def handle_test_image(self, request):
        test = self.test
        try:
            i = int(request.match_info["i"])
            data = test.variants[i]["image"]
        except (AttributeError, ValueError, IndexError, TypeError):
            return web.Response(status=404)
        return web.Response(body=data, content_type=tune.content_type(data),
                            headers={"Cache-Control": "no-store"})

    async def handle_now(self, _request):
        return web.json_response({"rev": self.rev, **self.state})

    async def handle_index(self, _request):
        return web.Response(content_type="text/html", text=PREVIEW_PAGE)

    # ---- photos ----------------------------------------------------------------

    async def handle_photo_list(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        return web.json_response(self.photos.listing())

    async def handle_photo(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        data = await self.photos.get(request.match_info["key"])
        if data is None:
            return web.Response(status=404)
        return web.Response(body=data, content_type="image/jpeg")

    # ---- MBTA ------------------------------------------------------------------

    async def handle_mbta(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        body = await self.mbta.answer(home=request.query.get("home", "")[:40],
                                      want_stations=request.query.get("stations") == "1")
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    # ---- ships (Harbor mode) -------------------------------------------------------

    async def handle_ships(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        only = [w for w in request.query.get("maps", "").split(",") if w]
        body = self.ships.answer(small=request.query.get("small", "1") != "0", only=only)
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    async def handle_ships_lapse(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        try:
            hours = float(request.query.get("hours", "2"))
        except ValueError:
            hours = 2.0
        which = request.query.get("map", "harbor")
        boats = request.query.get("boats", "all")
        small = request.query.get("small", "0") == "1"
        if request.query.get("replay") == "1":
            body = self.ships.replay(hours, which, boats, small=small)
        else:
            body = self.ships.lapse(hours, which, small=small, boats=boats)
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    # ---- birds (Birds mode) -------------------------------------------------------

    async def handle_birds(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        return web.json_response(self.birds.answer(), headers={"Cache-Control": "no-store"})

    async def handle_birds_picture(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        self.birds.draw() if self.birds.chosen else None
        body = {"map": self.birds.map_png, "card": self.birds.card_png,
                "lineup": self.birds.lineup_png}.get(request.match_info["which"])
        if body is None:
            return web.Response(status=404)
        return web.Response(body=body, content_type="image/png", headers={"Cache-Control": "no-store"})

    async def handle_birds_gallery(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        return web.json_response(self.birds.gallery(), headers={"Cache-Control": "no-store"})

    async def handle_birds_gallery_picture(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        body = await asyncio.get_running_loop().run_in_executor(
            None, self.birds.gallery_png, request.match_info["code"])
        if body is None:
            return web.Response(status=404)
        return web.Response(body=body, content_type="image/png", headers={"Cache-Control": "max-age=3600"})

    # ---- weather ----------------------------------------------------------------

    async def handle_weather(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        return web.json_response(await self.weather.answer(want_map=request.query.get("map") == "1"),
                                 headers={"Cache-Control": "no-store"})

    async def handle_weather_map(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        data = await self.weather.map.get_png()
        if data is None:
            return web.Response(status=503, headers={"Retry-After": "60"})
        return web.Response(body=data, content_type="image/png", headers={"Cache-Control": "no-store"})

    async def handle_panel_map(self, _request):
        """The radar map for the sidebar page, so it can be looked at without
        waiting for the frame's Weather mode (no frame token: ingress only)."""
        data = await self.weather.map.get_png()
        if data is None:
            return web.Response(status=503, headers={"Retry-After": "30", "Cache-Control": "no-store"})
        return web.Response(body=data, content_type="image/png", headers={"Cache-Control": "no-store"})

    async def handle_panel_map_info(self, _request):
        m = self.weather.map
        m.want()
        return web.json_response({**m.info(), "summary": m.summary(), "on": m.on},
                                 headers={"Cache-Control": "no-store"})

    # ---- history (sidebar page only) ---------------------------------------------

    async def handle_history(self, _request):
        return web.json_response(await self.history.summary(), headers={"Cache-Control": "no-store"})

    async def handle_position_log(self, request):
        """The last few hundred song positions: what Home Assistant said and what
        the frame was sent, to see where lyrics went off."""
        rows = ["time,song,state,ha_position_s,ha_now_s,sent_s,length_s,note"]
        for at, song, state, pos, raw, sent, dur, note in list(self.pos_log):
            cells = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)), song, state,
                     "" if pos is None else f"{pos:.1f}", "" if raw is None else f"{raw:.1f}",
                     "" if sent is None else f"{sent:.1f}", "" if not dur else f"{dur:.1f}", note]
            rows.append(",".join('"' + str(c).replace('"', '""') + '"' if any(ch in str(c) for ch in ',"\n')
                                 else str(c) for c in cells))
        return web.Response(text="\n".join(rows) + "\n", content_type="text/csv", charset="utf-8", headers={
            "Content-Disposition": f'attachment; filename="art-matrix-song-positions-{time.strftime("%Y-%m-%d")}.csv"',
            "Cache-Control": "no-store"})

    async def handle_history_csv(self, request):
        what = request.match_info["table"]
        if what not in ("weather", "trains", "predictions", "station") or self.history.db is None:
            return web.Response(status=404, text="No such log.")
        try:
            days = max(1, min(int(request.query.get("days", "0")), 100000)) if request.query.get("days") else None
        except ValueError:
            days = None
        data = await asyncio.to_thread(self.history.export, what, days)
        stamp = time.strftime("%Y-%m-%d")
        return web.Response(body=data, content_type="text/csv", charset="utf-8", headers={
            "Content-Disposition": f'attachment; filename="art-matrix-{what}-{stamp}.csv"',
            "Cache-Control": "no-store"})

    async def handle_history_db(self, _request):
        if self.history.db is None:
            return web.Response(status=404, text="The log isn't running.")
        data = await asyncio.to_thread(self.history.copy)
        stamp = time.strftime("%Y-%m-%d")
        return web.Response(body=data, content_type="application/vnd.sqlite3", headers={
            "Content-Disposition": f'attachment; filename="art-matrix-history-{stamp}.db"',
            "Cache-Control": "no-store"})

    # ---- schedules (sidebar page only) ------------------------------------------

    def local_zone(self):
        """Home Assistant's time zone (read with its location), else Boston's."""
        w = self.weather
        if w.home is None and time.time() - w.home_at > 600:
            spawn(w._read_home())
        return w._tz() or _zone("America/New_York")

    def schedule_view(self):
        c = self.controls
        names = c.modes or USUAL_MODES   # before the frame has listed its rotation
        modes = [{"name": m, "label": friendly(m)} for m in names]
        return {**self.schedule.summary(), "modes": modes,
                "labels": {m: friendly(m) for m in set(c.modes) | {s["mode"] for s in self.schedule.slots if s.get("mode")}}}

    async def handle_schedule(self, request):
        if request.method == "POST":
            try:
                body = await request.json()
            except (ValueError, UnicodeDecodeError):
                return web.json_response({"ok": False, "error": "that wasn't JSON"}, status=400)
            if not isinstance(body, dict):
                return web.json_response({"ok": False, "error": "that wasn't a schedule"}, status=400)
            try:
                slots = body.get("slots", self.schedule.slots)
                self.schedule.replace(slots, body.get("enabled"))
            except ScheduleError as e:
                return web.json_response({"ok": False, "error": str(e)}, status=400)
            await self.schedule.step()   # a slot that covers now starts straight away
            return web.json_response({"ok": True, **self.schedule_view()}, headers={"Cache-Control": "no-store"})
        return web.json_response(self.schedule_view(), headers={"Cache-Control": "no-store"})

    # ---- status mode and alerts ----------------------------------------------------

    async def handle_home(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        body = self.home.answer()
        body["waiting"] = self.alerts.waiting()
        body["quiet"] = self.alerts.quiet
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    async def handle_alert_test(self, request):
        """The add-on page's test buttons (and Clear)."""
        form = await request.post()
        level = form.get("level", "heads_up")
        if level == "clear":
            self.alerts.clear()
        else:
            self.alerts.add({"id": f"test_{level}", "level": level, "title": {
                "info": "Test info", "heads_up": "Washer", "urgent": "Back door"}.get(level, "Test"),
                "line1": {"info": "Just so you know", "heads_up": "The load is done",
                          "urgent": "Open 30 min"}.get(level, ""),
                "line2": "A test from the add-on", "icon": {"heads_up": "washer", "urgent": "door"}.get(level, "bell")})
        return web.json_response(self.status())

    # ---- star map ---------------------------------------------------------------

    async def handle_sky(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        return web.json_response(await self.sky.answer(), headers={"Cache-Control": "no-store"})

    # ---- plugin updates --------------------------------------------------------

    async def handle_manifest(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        return web.json_response(self.plugin.manifest)

    async def handle_plugin_file(self, request):
        if not self.authorised(request):
            return web.Response(status=403)
        data = self.plugin.read(f"{request.match_info['plugin']}/{request.match_info['name']}")
        if data is None:
            return web.Response(status=404)
        return web.Response(body=data, content_type="application/octet-stream")

    async def handle_upload(self, request):
        uploads = []
        try:
            reader = await request.multipart()
            async for part in reader:
                if part.filename:
                    uploads.append((part.filename, bytes(await part.read(decode=False))))
            if not uploads:
                raise UploadError("no files were chosen")
            changed = self.plugin.replace(unpack(uploads))
        except UploadError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        if changed:
            LOG.info("plugin %s uploaded (%d files)", self.plugin.version, len(self.plugin.manifest["files"]))
            await self.plugin_changed()
        return web.json_response({"ok": True, "changed": changed, **self.status()})

    async def plugin_changed(self):
        async with self.changed:
            self.changed.notify_all()  # wakes the frame's waiting request

    async def handle_autoupdate_check(self, _request):
        await self.auto.check()
        return web.json_response(self.status())

    async def housekeeping(self):
        """Once a day (and a minute after starting): clear out cover files
        beyond the newest COVERS_KEPT, and photos that have left the folder.
        The cache was never emptied before, so it only ever grew."""
        await asyncio.sleep(60)
        while True:
            try:
                # only when the folder has been read and has pictures, so an
                # unreachable media folder doesn't throw away every photo made
                photo_keys = set(self.photos.by_key) if self.photos.photos else None
                keep = {self.state["key"], self.state.get("artist_key") or ""}
                removed = await asyncio.get_running_loop().run_in_executor(
                    None, self.cache.prune, photo_keys, keep)
                if removed:
                    LOG.info("cache: removed %d old files", removed)
            except Exception as e:  # noqa: BLE001
                LOG.warning("cache tidy failed: %s", e)
            await asyncio.sleep(24 * 3600)

    def status(self):
        seen = self.frame_seen
        listing = self.photos.listing()["photos"]
        return {
            "version": self.plugin.version,
            "files": self.plugin.manifest["files"],
            "plugins": self.plugin.plugins,
            "uploaded_at": self.plugin.uploaded_at,
            "frame": None if seen is None else {**seen, "ago_s": round(time.time() - seen["at"])},
            "frame_starts": [{"why": s["why"], "first": s["first"], "ago_s": round(time.time() - s["at"])}
                             for s in self.frame_starts[:5]],
            "frame_dips": self.frame_dips,
            "now": {"rev": self.rev, **self.state, "position_s": self.position_now(), "duration_s": self.duration},
            "extras": {"artist_photos": self.artist_photos.enabled, "artist_photo_last": self.artist_photos.last,
                       "lyrics": self.lyrics.enabled, "lyrics_last": self.lyrics.last,
                       "lyrics_recent": self.lyrics.recent},
            "photos": {"folder": OPT["photo_folder"], "count": len(listing),
                       "skipped": len(self.photos.failed), "keys": listing[:24]},
            "mbta": self.mbta.summary(),
            "ships": self.ships.summary(),
            "birds": self.birds.summary(),
            "art": self.art.summary(),
            "weather": self.weather.summary(),
            "sky": self.sky.summary(),
            "auto": self.auto.summary(),
            "controls": self.controls.summary(),
            "schedule": self.schedule.summary(),
            "home": self.home.summary(),
            "alerts": self.alerts.summary(),
            "ha": self.ha_status,
            "entity_problem": self.entity_problem,
        }

    async def handle_status(self, _request):
        return web.json_response(self.status())

    async def handle_panel(self, _request):
        return web.Response(content_type="text/html", text=PANEL_PAGE)


@web.middleware
async def ingress_only(request, handler):
    if request.remote not in INGRESS_PEERS:
        return web.Response(status=403, text="Open this page from Home Assistant's sidebar.")
    return await handler(request)


PREVIEW_PAGE = """<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Art Matrix Bridge</title>
<style>body{background:#111;color:#ddd;font:15px system-ui;margin:16px;text-align:center}
img{width:min(90vw,512px);image-rendering:pixelated;background:#000;border-radius:6px}
p{opacity:.8}</style>
<h3>Art Matrix Bridge</h3><img id=art alt=""><p id=meta>waiting...</p>
<script>
let rev=-1;
async function loop(){
  while(true){
    try{
      const r=await fetch(`/frame?rev=${rev}&wait=25`);
      if(r.status===200){
        rev=+r.headers.get('X-Rev');
        const b=await r.blob();
        document.getElementById('art').src=b.size?URL.createObjectURL(b):'';
        document.getElementById('meta').textContent=
          `${r.headers.get('X-State')} | ${r.headers.get('X-Artist')} - ${r.headers.get('X-Title')} (rev ${rev})`;
      }
    }catch(e){await new Promise(s=>setTimeout(s,2000));}
  }
}
loop();
</script>"""


PANEL_PAGE = """<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Art Matrix</title>
<style>
:root{color-scheme:light dark;--bg:#f4f5f7;--fg:#1c1c1c;--muted:#6b6b6b;--card:#fff;--line:#dcdde1;--ok:#1b7f3b;--bad:#b3261e;--accent:#5b4fd0}
@media (prefers-color-scheme:dark){:root{--bg:#111;--fg:#e6e6e6;--muted:#9a9a9a;--card:#1c1c1c;--line:#333;--ok:#5bc27a;--bad:#f2867e;--accent:#a99cff}}
body{background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif;margin:0;padding:16px}
main{max-width:1280px;margin:auto}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px;margin:0 0 22px}
section{min-width:0;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
section>:last-child{margin-bottom:0}
h1{font-size:20px;margin:4px 0 14px}
h2{font-size:15px;margin:0 0 8px}
.group{margin:0 0 8px;font-size:12px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
p{margin:0 0 10px}
.muted{color:var(--muted)}.ok{color:var(--ok)}.bad{color:var(--bad)}
button{font:inherit;padding:9px 16px;border-radius:8px;border:1px solid var(--line);background:var(--fg);color:var(--bg);cursor:pointer}
button.quiet{background:transparent;color:var(--fg)}
input[type=file]{max-width:100%;margin:0 0 10px}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.row input[type=file]{flex:1 1 180px;margin:0}
hr{border:0;border-top:1px solid var(--line);margin:14px 0}
ul{margin:0 0 10px;padding-left:18px}
.now{display:flex;gap:14px;align-items:flex-start}
.now img{flex:none;width:160px;height:160px;image-rendering:pixelated;background:#000;border-radius:6px}
.now p{margin:0}
.now #meta{margin:0 0 6px}
details.log{margin:8px 0 10px;font-size:14px}
details.log summary{cursor:pointer;color:var(--muted);width:max-content;max-width:100%}
details.log summary:hover{color:var(--fg)}
details.log ul{margin:8px 0 0}details.log li{margin:0 0 6px}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;margin:0 0 10px}
dt{color:var(--muted)}dd{margin:0;min-width:0;overflow-wrap:anywhere}
#thumbs{display:grid;grid-template-columns:repeat(auto-fill,minmax(48px,1fr));gap:6px}
#thumbs img{width:100%;height:auto;aspect-ratio:1;image-rendering:pixelated;background:#000;border-radius:4px}
.tune{display:grid;grid-template-columns:minmax(260px,340px) 1fr;gap:20px;align-items:start}
@media (max-width:700px){.tune{grid-template-columns:1fr}.now img{width:128px;height:128px}}
#tgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.tv{border:1px solid var(--line);border-radius:8px;padding:8px}
.tv.on{border-color:var(--ok);box-shadow:0 0 0 2px var(--ok)}
.tv img{display:block;width:100%;height:auto;aspect-ratio:1;image-rendering:pixelated;background:#000;border-radius:6px;margin:0 0 6px}
.tv b{display:block}.tv p{margin:2px 0 6px;font-size:13px}
.tv button{padding:5px 9px;font-size:13px;margin:2px 4px 0 0}
.wxmap{display:flex;flex-wrap:wrap;gap:20px;align-items:flex-start}
.wxpic{position:relative;flex:none;width:384px;max-width:100%;aspect-ratio:1;background:#08285f;border-radius:8px;overflow:hidden}
.wxpic img{display:block;width:100%;height:100%;image-rendering:pixelated}
.wxpic i{position:absolute;left:50%;top:50%;width:9px;height:9px;margin:-4.5px;border-radius:50%;background:#fff;box-shadow:0 0 0 2px #000,0 0 10px 4px rgba(255,255,255,.55);animation:wxp 2s ease-in-out infinite}
@keyframes wxp{50%{opacity:.35}}
.wxpic span{position:absolute;left:8px;bottom:8px;padding:3px 8px;border-radius:6px;background:rgba(0,0,0,.65);color:#fff;font-size:13px}
.wxpic span.old{color:#ffbf47}
.wxpic em{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;padding:20px;text-align:center;font-style:normal;color:#cfd8ea}
.wxside{flex:1 1 220px;min-width:0}
.hist{display:grid;grid-template-columns:minmax(260px,1fr) minmax(300px,1.6fr);gap:20px;align-items:start}
@media (max-width:760px){.hist{grid-template-columns:1fr}}
a.btn{display:inline-block;font:inherit;font-size:14px;padding:7px 12px;border-radius:8px;border:1px solid var(--line);color:var(--fg);text-decoration:none}
a.btn:hover{border-color:var(--accent)}
.tbl{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
th{font-weight:600;color:var(--muted);font-size:12px}
td.late{color:var(--bad)}td.early{color:var(--ok)}
.sched{display:grid;grid-template-columns:minmax(240px,1fr) minmax(300px,2fr);gap:20px;align-items:start}
@media (max-width:760px){.sched{grid-template-columns:1fr}}
.switch{display:flex;gap:10px;align-items:center;margin:0 0 10px;font-weight:600}
.switch input{width:22px;height:22px;margin:0}
#slots{display:grid;gap:10px;margin:0 0 12px}
.slot{border:1px solid var(--line);border-radius:10px;padding:12px;display:grid;gap:10px}
.slot.live{border-color:var(--ok);box-shadow:0 0 0 2px var(--ok)}
.slot.off{opacity:.55}
.slot .top{display:flex;gap:8px;align-items:center}
.slot select,.slot input[type=time]{font:inherit;font-size:16px;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg);min-width:0}
.slot .top select{flex:1 1 auto}
.slot .times{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.slot .times input{flex:1 1 120px}
.slot .opts{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px}
.days{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:6px;max-width:360px}
.days button{min-width:0;padding:9px 0;font-size:14px;background:transparent;color:var(--fg)}
.days button.on{background:var(--accent);border-color:var(--accent);color:#fff}
.slot .x{padding:8px 12px;background:transparent;color:var(--bad)}
.slot label.on{display:flex;gap:6px;align-items:center;font-size:14px;color:var(--muted)}
.slot .tag{font-size:13px;color:var(--ok)}
</style>
<main>
<h1>Art Matrix</h1>

<p class=group>The frame</p>
<div class=grid>
<section>
  <h2>Now showing</h2>
  <div class=now><img id=art alt=""><div><p id=meta>nothing yet</p><p id=xwarn class=bad hidden></p></div></div>
  <details class=log id=xdet hidden><summary>Lyrics and artist photo lookups</summary><ul id=xlog class=muted></ul></details>
</section>
<section>
  <h2>Versions</h2>
  <dl>
    <dt>Frame running</dt><dd><b id=fver>not heard from</b> <span id=fstate class=muted></span></dd>
    <dt>Uploaded</dt><dd><b id=ver>none yet</b> <span id=when class=muted></span></dd>
  </dl>
  <p class=muted id=plist></p>
  <p class=muted id=fstarts></p>
</section>
<section>
  <h2>Update the frame</h2>
  <p class=muted>Pick the art_matrix_plugins zip Claude gave you. The frame installs it by itself within seconds and restarts.</p>
  <form id=f class=row><input type=file id=files name=files multiple accept=".zip,.py,.html,.json,.png">
  <button>Upload</button></form>
  <p id=msg></p>
  <hr>
  <h2>Auto-updates</h2>
  <p id=auto class=muted>Off.</p>
  <p id=anew class=muted hidden></p>
  <details class=log id=adet hidden><summary id=asum>Recent releases</summary><ul id=ahist class=muted></ul></details>
  <button id=acheck class=quiet style="display:none">Check now</button>
</section>
</div>

<p class=group>Schedule</p>
<section class=sched>
  <div>
    <label class=switch><input type=checkbox id=son checked> Schedules on</label>
    <p id=snow>Loading...</p>
    <p class=muted>A slot can pick a mode (kept on screen), set the brightness and switch the screen on or off. Anything you change during a slot, with the knob, the remote or a new album, wins for the rest of it. When the slot ends, the rest goes back: the mode and brightness to what they were, the screen off (or back on).</p>
    <p id=slast class=muted></p>
  </div>
  <div>
    <div id=slots></div>
    <p class=row><button class=quiet id=sadd>Add a slot</button><button id=ssave disabled>Save</button></p>
    <p id=smsg></p>
  </div>
</section>

<p class=group>Modes and Home Assistant</p>
<div class=grid>
<section>
  <h2>Photos mode</h2>
  <p class=muted>Add pictures in Media &gt; <b id=pfolder>art_matrix</b>. New ones show up within a few minutes.</p>
  <p id=pcount>No photos yet.</p>
  <div id=thumbs></div>
</section>
<section>
  <h2>MBTA mode</h2>
  <p id=mbta class=muted>Not used yet. The add-on asks the MBTA for the map only while the frame shows this mode (the history log below asks for the home stop twice a minute).</p>
  <hr>
  <h2>Harbor mode</h2>
  <p id=ships class=muted>Starting. Ships in Boston Harbor from Open Waters AIS, asked once a minute (every 30 s while the frame shows the mode) and kept for 6 hours (2 days for big ships) for the time lapse and replay.</p>
  <hr>
  <h2>Birds mode</h2>
  <p id=birds class=muted>Starting. Yesterday's birds in Jamaica Plain from eBird, asked once a day early in the morning (needs a free eBird key in ebird_api_key).</p>
  <hr>
  <h2>Sprite art</h2>
  <p id=art class=muted>Pixel-art sprites from Gemini, asked for through Home Assistant (see the add-on's Documentation tab).</p>
  <h2>Weather mode</h2>
  <p id=wx class=muted>Not used yet. The frame's pages read the weather entity only while this mode shows (the history log below reads it every 10 minutes).</p>
  <hr>
  <h2>Star map</h2>
  <p id=sky class=muted>Not used yet.</p>
</section>
<section>
  <h2>Status mode and alerts</h2>
  <p class=muted>Tiles are the entities with the label <b id=hlabel>Art Matrix</b> in Home Assistant (an entity's settings &gt; Labels). Alerts come from automations: see the README.</p>
  <p id=hsum class=muted>Waiting for Home Assistant.</p>
  <ul id=htiles></ul>
  <p id=alnow class=muted></p>
  <p><button data-al=info>Test info</button> <button data-al=heads_up>Test heads-up</button> <button data-al=urgent>Test urgent</button> <button class=quiet data-al=clear>Clear all alerts</button></p>
</section>
<section>
  <h2>Home Assistant controls</h2>
  <p id=ctl class=muted>Waiting for Home Assistant.</p>
</section>
</div>

<p class=group>Weather map</p>
<section class=wxmap>
  <div class=wxpic><img id=wximg alt="Radar map round home"><i></i><span id=wxchip hidden></span><em id=wxwait>Making the map...</em></div>
  <div class=wxside>
    <p class=muted>The radar map from the frame's Weather mode, three times as big. It's the same 128 x 128 picture, with home in the middle; the frame draws the dot and the time over it too.</p>
    <p id=wxinfo class=muted></p>
    <p class=muted>New radar comes every 5 minutes, and this page fetches it while it's open.</p>
    <p><button class=quiet id=wxreload>Reload the map</button></p>
  </div>
</section>

<p class=group>History</p>
<section class=hist>
  <div>
    <h2>Weather and train log</h2>
    <p id=hinfo class=muted>Starting the log...</p>
    <dl>
      <dt>Weather</dt><dd id=hwx>none yet</dd>
      <dt>Trains</dt><dd id=htr>none yet</dd>
      <dt>Porch station</dt><dd id=hst>none yet</dd>
      <dt>Size</dt><dd id=hsize>-</dd>
      <dt>File</dt><dd id=hpath class=muted>-</dd>
    </dl>
    <p class=muted>Weather every 10 minutes, your porch station every 5, and every train at the stop: when it was first predicted, what that said, and when it really came and went (to about 30 s). Times in the files are local.</p>
    <p class=row>
      <a class=btn href="history/weather.csv" download>Weather CSV</a>
      <a class=btn href="history/trains.csv" download>Trains CSV</a>
      <a class=btn href="history/predictions.csv" download>Predictions CSV</a>
      <a class=btn href="history/station.csv" download>Porch station CSV</a>
      <a class=btn href="history/history.db" download>Whole database</a>
      <a class=btn href="song-positions.csv" download>Song positions (lyrics timing)</a>
    </p>
  </div>
  <div>
    <h2>Latest trains at <span id=hstop>Stony Brook</span></h2>
    <div class=tbl><table><thead><tr><th>Toward</th><th>First told</th><th>Came</th><th>Left</th><th>Off by</th></tr></thead>
    <tbody id=hrows><tr><td colspan=5 class=muted>No trains logged yet.</td></tr></tbody></table></div>
    <p id=hlate class=muted></p>
  </div>
</section>

<p class=group>Cover tuning</p>
<section class=tune>
  <div>
    <p class=muted>Shows one cover several ways, at the frame's 128 x 128, so you can pick what looks best on the LEDs. Covers are made with: <b id=tusing>the add-on's settings</b>.</p>
    <p><button id=tstart>Test the playing cover</button></p>
    <p class=muted>Or test a picture of your own:</p>
    <input type=file id=tfile accept="image/*">
    <p id=tmsg></p>
    <p><button class=quiet id=treset hidden>Back to the add-on's settings</button></p>
  </div>
  <div id=tbox hidden>
    <p class=muted id=tname></p>
    <p class=muted>The frame shows them as you pick them here (tap a picture), or step through them with the remote's round arrows; each name pops up on the frame. The test ends by itself after 15 minutes.</p>
    <p><b id=tframe></b></p>
    <p><button id=tstop>Stop the test: back to what's playing</button></p>
    <div id=tgrid></div>
  </div>
</section>
</main>
<script>
const $=id=>document.getElementById(id);
function esc(t){return String(t).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function ago(s){if(s<90)return s+' s ago';if(s<5400)return Math.round(s/60)+' min ago';return Math.round(s/3600)+' h ago';}
async function refresh(){
  try{
    const s=await (await fetch('status')).json();
    $('ver').textContent=s.version||'none yet';
    $('when').textContent=s.uploaded_at?'('+ago(Math.round(Date.now()/1000-s.uploaded_at))+')':'';
    $('plist').textContent=s.plugins.length?'Plugins: '+s.plugins.join(', '):'';
    const f=s.frame;
    if(f){
      const same=f.version===s.version;
      $('fver').textContent=f.version;
      $('fver').className=same?'ok':'';
      const st={downloading:'downloading',trial:'checking the new version',failed:'last update failed, old version kept'}[f.update]||'';
      $('fstate').textContent=[same?'up to date':(st||'update pending'),'seen '+ago(f.ago_s)].join(', ');
    }
    const fs=s.frame_starts||[];
    $('fstarts').textContent=(fs.length?fs.map(x=>(x.first?'Running when the add-on started; its last start: ':'Restarted '+ago(x.ago_s)+': ')+x.why).join('. ')+'.':'')
      +(s.frame_dips?` Its power supply has dipped ${s.frame_dips} time${s.frame_dips>1?'s':''} since it started (the panel blanks when it does).`:'');
    const ph=s.photos;
    $('pfolder').textContent=ph.folder;
    $('pcount').textContent=ph.count?`${ph.count} photo${ph.count>1?'s':''}`+(ph.skipped?`, ${ph.skipped} couldn't be read`:''):'No photos yet.';
    const want=ph.keys.join();
    if($('thumbs').dataset.k!==want){$('thumbs').dataset.k=want;
      $('thumbs').innerHTML=ph.keys.map(k=>`<img src="photo/${k}.jpg" alt="">`).join('');}
    const m=s.mbta;
    if(m.frame_asked_s_ago!==null)$('mbta').textContent=(m.status==='ok'?`${m.trains} trains, updated ${ago(m.updated_s_ago)}`:m.status)
      +`. MBTA calls in the last minute: ${m.calls_last_minute} (limit 20 without a key).`;
    const ar=s.art;
    if(ar)$('art').textContent=(ar.key?`Gemini key set, model ${ar.model}.`:'No Gemini key yet: paste it into gemini_api_key on the Configuration tab.')
      +` Pictures today: ${ar.pictures_today} of ${ar.daily_limit} (about $${(ar.dollars_today||0).toFixed(2)}).`
      +(ar.id?` Last job: ${ar.id}, ${ar.state}${ar.message?': '+ar.message:''}`:'');
    const bd=s.birds;
    if(bd)$('birds').textContent=(bd.day?`${bd.day.day}: ${bd.day.species} kinds of bird on ${bd.day.lists} checklists; bird of the day ${bd.pick||'none'}. `:'')
      +(bd.status==='ok'?'':`${bd.status}. `)+`Map: ${bd.map}${bd.map_error?' ('+bd.map_error+')':''}.`
      +(bd.needs_art&&bd.needs_art.length?` Birds without a picture yet: ${bd.needs_art.length}.`:'');
    const sh=s.ships;
    if(sh)$('ships').textContent=(sh.status==='ok'?`${sh.ships} ships in the harbor (${sh.big} big ones), updated ${ago(sh.updated_s_ago)}`:sh.status)
      +`. Open Waters calls in the last minute: ${sh.calls_last_minute} (limit 120).`;
    const w=s.weather;
    $('wx').textContent=w.asked_ago_s===null?`Entity: ${w.entity||'not set'}. Not used yet.`:`${w.status}. Frame last asked ${ago(w.asked_ago_s)}.`;
    const h=s.home,al=s.alerts;
    $('hlabel').textContent=h.label;
    $('hsum').textContent=h.problem||`${h.entities} labelled. On screen: ${h.summary.text}`+(h.more?` (${h.more} more not shown)`:'')+'.';
    $('hsum').className=h.problem?'bad':'muted';
    const tl=h.tiles.map(t=>`<li>${esc(t.n)} ${esc(t.v)} <span class=muted>(${t.l})</span></li>`).join('');
    if($('htiles').innerHTML!==tl)$('htiles').innerHTML=tl;
    $('alnow').textContent=(al.showing?`On the frame: ${al.showing.title} (${al.showing.level}). `:'No alert on the frame. ')
      +(al.waiting.length?`Waiting: ${al.waiting.map(w=>w.title).join(', ')}. `:'')+(al.quiet?'Quiet hours are on.':'');
    const k=s.sky;
    $('sky').textContent=k.asked_ago_s===null?`Place: ${k.where}. Not used yet.`:`Sky over ${k.status}. Frame last asked ${ago(k.asked_ago_s)}.`;
    const a=s.auto;
    if(!a.enabled){$('auto').textContent='Off. Switch on auto_update in the add-on’s Configuration tab and the frame gets new plugins from your home portal by itself.';$('auto').className='muted';}
    else{$('auto').textContent=a.result+(a.ok&&a.source?` Read from ${a.source.split('/')[2]}.`:'')+(a.checked_ago_s===null?'':` Checked ${ago(a.checked_ago_s)}, every ${a.minutes} min.`);
      $('auto').className=a.ok===false?'bad':'muted';}
    $('acheck').style.display=a.enabled?'':'none';
    // release notes fold away: one line for the newest, the rest behind a toggle
    const hs=a.history||[],cut=t=>(t||'').replace(/^Release \\d+:\\s*/,'');
    const hist=hs.map(h=>{const t=cut(h.notes);
      return `<li>Release ${h.release}, installed ${ago(h.ago_s)}${t?': '+esc(t)+(h.notes.length>=300?'…':''):''}</li>`;}).join('');
    if($('ahist').innerHTML!==hist)$('ahist').innerHTML=hist;
    let first=hs.length?cut(hs[0].notes).split(/(?<=[.!?])\\s/)[0]:'';
    if(first.length>160)first=first.slice(0,first.lastIndexOf(' ',157))+'…';
    $('anew').textContent=first?`New in release ${hs[0].release}: ${first[0].toUpperCase()+first.slice(1)}`:'';
    $('anew').hidden=!first;
    $('asum').textContent=`Recent releases (${hs.length})`;
    $('adet').hidden=!hs.length;
    const c=s.controls;
    if(c.error){$('ctl').textContent=c.error+'. The README shows how to make them by hand.';$('ctl').className='bad';}
    else if(c.ready){$('ctl').textContent='Ready: Art Matrix mode, brightness, auto dim, screen and MBTA stop are in Settings > Devices & services > Helpers.'
      +(s.frame?'':' Waiting for the frame to check in.');$('ctl').className='muted';}
    else{$('ctl').textContent=s.ha;$('ctl').className=/refused|no Home Assistant token|isn't in/.test(s.ha)?'bad':'muted';}
    const n=s.now;
    // the song stays in view; the lookup log folds away under it
    const x=s.extras||{},log=[];
    if(x.artist_photos)log.push('Artist photo: '+(x.artist_photo_last||'none looked up yet'));
    if(x.lyrics){const r=x.lyrics_recent||[];
      if(r.length)r.forEach(l=>{const m=/^(\\d\\d:\\d\\d) (.*)$/.exec(l);log.push(m?`${m[1]} lyrics: ${m[2]}`:'Lyrics: '+l);});
      else log.push('Lyrics: '+(x.lyrics_last||'none looked up yet'));}
    const lg=log.map(l=>`<li>${esc(l)}</li>`).join('');
    if($('xlog').innerHTML!==lg)$('xlog').innerHTML=lg;
    $('xdet').hidden=!log.length;
    const warn=x.lyrics&&n&&n.key!=='none'&&n.position_s==null;
    $('xwarn').textContent=warn?"The WiiM isn't reporting where the song is, so the frame can't show lyrics.":'';
    $('xwarn').hidden=!warn;
    $('meta').textContent=s.entity_problem||(n.key==='none'?'nothing playing':`${n.artist} - ${n.title} (${n.state})`);
    if(n.key!=='none')$('art').src='art/'+n.key+'.jpg';else $('art').removeAttribute('src');
  }catch(e){}
}
$('f').onsubmit=async e=>{
  e.preventDefault();
  const fd=new FormData();for(const file of $('files').files)fd.append('files',file,file.name);
  if(!$('files').files.length){$('msg').textContent='Choose the zip first.';return;}
  $('msg').textContent='Uploading...';$('msg').className='muted';
  try{
    const r=await (await fetch('upload',{method:'POST',body:fd})).json();
    if(r.ok){$('msg').textContent=r.changed?'Uploaded '+r.version+'. The frame will pick it up now.':'Same files as before, nothing to do.';$('msg').className='ok';}
    else{$('msg').textContent='Not uploaded: '+r.error;$('msg').className='bad';}
  }catch(err){$('msg').textContent='Upload failed: '+err;$('msg').className='bad';}
  refresh();
};
for(const id of ['xdet','adet']){const d=$(id);  // remember which logs are open
  try{d.open=localStorage.getItem('am_'+id)==='1';}catch(e){}
  d.ontoggle=()=>{try{localStorage.setItem('am_'+id,d.open?'1':'0');}catch(e){}};}
$('acheck').onclick=async()=>{$('acheck').disabled=true;
  try{await fetch('autoupdate/check',{method:'POST'});}catch(e){}
  $('acheck').disabled=false;refresh();};
let tgen=null;
function kb(n){return (n/1024).toFixed(1)+' KB';}
function drawTest(r){
  $('tusing').textContent=r.using;
  $('treset').hidden=r.using==="the add-on's settings";
  const t=r.test;$('tbox').hidden=!t;if(!t)return;
  $('tname').textContent='Testing: '+t.name;
  const sig=t.name+t.variants.length+t.gen;
  if($('tgrid').dataset.k!==sig){$('tgrid').dataset.k=sig;
    $('tgrid').innerHTML=t.variants.map((v,i)=>`<div class=tv id=tv${i}><img data-a=show data-i=${i} style="cursor:pointer" src="test/${i}.img?g=${t.gen}" alt=""><b>${v.label}</b><p class=muted>${v.desc}. ${v.format==='png'?'PNG':'JPEG'}, ${kb(v.bytes)}</p><button data-a=show data-i=${i}>Show on frame</button><button class=quiet data-a=use data-i=${i}>Use this</button></div>`).join('');}
  t.variants.forEach((v,i)=>$('tv'+i).classList.toggle('on',t.showing===i));
  $('tstop').hidden=t.showing===null;
  $('tframe').textContent=r.frame||(t.showing===null&&r.ended?`Test ended (${r.ended}). The frame is back on what's playing; tap a picture to show it again.`:'');
}
async function act(action,i,file){
  const fd=new FormData();fd.append('action',action);if(i!==undefined)fd.append('i',i);
  if(file)fd.append('file',file,file.name);
  if(action==='start'||action==='picture'){$('tmsg').textContent='Making the versions...';$('tmsg').className='muted';}
  try{
    const r=await (await fetch('test',{method:'POST',body:fd})).json();
    if(!r.ok){$('tmsg').textContent=r.error;$('tmsg').className='bad';return;}
    $('tmsg').textContent=action==='use'?'Saved. Covers and photos are made this way from now on.':action==='reset'?"Back to the add-on's settings.":'';
    $('tmsg').className='ok';drawTest(r);
  }catch(err){$('tmsg').textContent='Failed: '+err;$('tmsg').className='bad';}
}
$('tstart').onclick=()=>act('start');
$('tfile').onchange=()=>{if($('tfile').files.length)act('picture',undefined,$('tfile').files[0]);};
$('tstop').onclick=()=>act('stop');
$('treset').onclick=()=>act('reset');
$('tgrid').onclick=e=>{const b=e.target.closest('[data-a]');if(b)act(b.dataset.a,b.dataset.i);};
let wxrev=-1;
document.querySelectorAll('[data-al]').forEach(b=>b.onclick=async()=>{
  const fd=new FormData();fd.append('level',b.dataset.al);
  try{await fetch('alert/test',{method:'POST',body:fd});}catch(e){}
  refresh();});
function hm12(h,m){return `${h%12||12}:${String(m).padStart(2,'0')} ${h<12?'AM':'PM'}`;}
async function refreshMap(force){
  try{
    const i=await (await fetch('weather/map',{cache:'no-store'})).json();
    if(!i.on){$('wxwait').textContent='The map is off: switch on weather_map in the add-on’s Configuration tab.';$('wxwait').hidden=false;$('wxinfo').textContent='';return;}
    if(!i.ok){$('wxwait').textContent=i.status||'Making the map...';$('wxwait').hidden=!!$('wximg').getAttribute('src');}
    const parts=[];
    if(i.hm){const old=i.age_min>=30;
      $('wxchip').textContent=old?`Radar ${i.age_min} min old`:'Radar '+hm12(i.hm[0],i.hm[1]);
      $('wxchip').className=old?'old':'';$('wxchip').hidden=false;
      parts.push(`Radar from ${hm12(i.hm[0],i.hm[1])}, ${i.age_min} min ago.`);}
    if(i.ok)parts.push(i.rain>0?`Rain or snow on ${Math.max(1,Math.round(i.rain*100))}% of the map.`:'No rain or snow on the map (the frame says “No rain nearby”).');
    if(i.status&&i.ok)parts.push(i.status+'.');
    $('wxinfo').textContent=parts.join(' ');$('wxinfo').className='muted';
    if(i.ok&&(i.rev!==wxrev||force)){
      wxrev=i.rev;
      const r=await fetch('weather/map.png?r='+i.rev+'&t='+Date.now(),{cache:'no-store'});
      if(r.ok){$('wximg').src=URL.createObjectURL(await r.blob());$('wxwait').hidden=true;}
    }
  }catch(e){$('wxinfo').textContent='Couldn’t reach the add-on: '+e;$('wxinfo').className='bad';}
}
$('wxreload').onclick=()=>refreshMap(true);
async function refreshTest(){try{drawTest(await (await fetch('test')).json());}catch(e){}}
function clock(t){if(!t)return '-';const d=new Date(t*1000);return hm12(d.getHours(),d.getMinutes());}
function mins(s){const m=Math.round(s/60);return m===0?'on time':m>0?`${m} min late`:`${-m} min early`;}
function mb(n){return n<1e6?(n/1024).toFixed(0)+' KB':(n/1e6).toFixed(1)+' MB';}
async function refreshHistory(){
  try{
    const h=await (await fetch('history',{cache:'no-store'})).json();
    if(!h.on){$('hinfo').textContent='Not logging: '+(h.problem||'starting');$('hinfo').className=h.problem?'bad':'muted';return;}
    $('hinfo').textContent=(h.since?'Logging since '+new Date(h.since*1000).toLocaleDateString(undefined,{month:'short',day:'numeric',year:'numeric'})+'.':'Logging.')+(h.note?' '+h.note+'.':'');
    $('hinfo').className='muted';
    const w=h.weather,t=h.trains;
    $('hwx').textContent=(w.rows??0).toLocaleString()+' readings'+(w.status==='ok'&&w.last?`, last ${ago(w.ago_s)}: ${w.last.condition}, ${w.last.temp}${w.last.unit}`:w.status==='ok'?'':` (${w.status})`);
    $('htr').textContent=(t.rows??0).toLocaleString()+' trains, '+(t.predictions??0).toLocaleString()+' prediction changes'+(t.status==='ok'?`, ${t.due} due now`:` (${t.status})`);
    const s=h.station||{};
    $('hst').textContent=(s.rows??0).toLocaleString()+' readings'+(s.status==='ok'&&s.last?`, last ${ago(s.ago_s)}: ${s.last.temp}${s.last.unit}, ${s.last.humidity??'-'}% humidity`:s.status==='ok'?'':` (${s.status})`);
    $('hsize').textContent=mb(h.size)+(h.per_year_mb!==null?`, about ${h.per_year_mb} MB a year at this rate`:', about 70 to 90 MB a year');
    $('hpath').textContent=h.path;
    $('hstop').textContent=h.stop;
    const rows=t.recent.map(r=>{
      const real=r.arrived||r.departed,off=real&&r.first_pred?real-r.first_pred:null;
      const cls=off===null?'':off>=120?'late':off<=-60?'early':'';
      const lead=r.first_pred&&r.first_seen?Math.round((r.first_pred-r.first_seen)/60):null;
      const said=r.outcome==='departed'?clock(r.first_pred)+(lead!==null?` <span class=muted>(${lead} min ahead)</span>`:''):r.outcome;
      return `<tr><td>${esc(r.headsign||(r.direction?'Oak Grove':'Forest Hills'))}</td><td>${said}</td><td>${clock(r.arrived)}</td><td>${clock(r.departed)}</td><td class=${cls}>${off===null?'-':mins(off)}</td></tr>`;}).join('');
    $('hrows').innerHTML=rows||'<tr><td colspan=5 class=muted>No trains logged yet.</td></tr>';
    $('hlate').textContent=t.late_n?`Last 7 days: trains first predicted 10 or more minutes out came ${mins(t.late_avg_s).replace('on time','right on time')} on average (${t.late_n} trains).`:'';
  }catch(e){$('hinfo').textContent='Couldn’t reach the add-on: '+e;$('hinfo').className='bad';}
}
const DAYS=['M','T','W','T','F','S','S'],DAYN=['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'];
const BRIS=[5,10,15,20,30,40,50,60,70,80,90,100];
const SCREENS=[['','Screen: leave as is'],['on','Screen on at the start, off at the end'],['off','Screen off during the slot, on after']];
let sch=null,sdirty=false,sedit=[];
function t12(hm){if(!hm)return '';const [h,m]=hm.split(':').map(Number);return hm12(h,m);}
function label(m){return !m||m==='auto'?'Automatic':(sch&&sch.labels[m])||m;}
function says(set){const p=[];if(set.scr===true)p.push('screen on');if(set.scr===false)p.push('screen off');
  if(set.mode)p.push(label(set.mode));if(set.bri!=null)p.push(set.bri+'% brightness');return p.join(', ');}
function backText(set,before,skip){const back=[];let scr='';
  for(const f of Object.keys(set)){if(skip.includes(f))continue;
    if(f==='scr')scr=set.scr?'the screen turns off':'the screen comes back on';
    else if(f==='mode')back.push(label((before.mode)||'auto'));
    else if(before.bri!=null)back.push(before.bri+'% brightness');}
  const p=[];if(back.length)p.push('back to '+back.join(' and '));if(scr)p.push(scr);return p.join(', and ');}
const FN={mode:'mode',bri:'brightness',scr:'screen'};
function drawSlots(){
  const live=sch&&sch.running?sch.running.id:null;
  const modes=sch?sch.modes:[];
  $('slots').innerHTML=sedit.length?sedit.map((x,i)=>{
    const opts=[{name:'',label:'Mode: leave as is'},...(modes.some(m=>m.name===x.mode)||!x.mode?modes:[{name:x.mode,label:label(x.mode)+' (not on the frame now)'},...modes])];
    const bris=BRIS.includes(+x.bri)||x.bri==null?BRIS:[+x.bri,...BRIS].sort((a,b)=>a-b);
    return `<div class="slot${x.id===live&&!sdirty?' live':''}${x.on?'':' off'}" data-i=${i}>
      <div class=top><select data-f=mode aria-label="Mode">${opts.map(m=>`<option value="${esc(m.name)}"${m.name===(x.mode||'')?' selected':''}>${esc(m.label)}</option>`).join('')}</select>
      <button class=x data-f=del aria-label="Remove this slot">Remove</button></div>
      <div class=times><input type=time data-f=start value="${x.start}" aria-label="Starts"><span class=muted>to</span><input type=time data-f=end value="${x.end}" aria-label="Ends"></div>
      <div class=opts><select data-f=screen aria-label="Screen">${SCREENS.map(([v,t])=>`<option value="${v}"${v===(x.screen||'')?' selected':''}>${t}</option>`).join('')}</select>
      <select data-f=bri aria-label="Brightness"><option value=""${x.bri==null?' selected':''}>Brightness: leave as is</option>${bris.map(b=>`<option value=${b}${+x.bri===b&&x.bri!=null?' selected':''}>Brightness ${b}%</option>`).join('')}</select></div>
      <div class=days>${DAYS.map((d,j)=>`<button type=button data-f=day data-d=${j} class="${x.days.includes(j)?'on':''}" aria-label="${DAYN[j]}" aria-pressed=${x.days.includes(j)}>${d}</button>`).join('')}</div>
      <label class=on><input type=checkbox data-f=on${x.on?' checked':''}> On${x.end<=x.start&&x.end?' · runs past midnight':''}${x.id===live&&!sdirty?' <span class=tag>· running now</span>':''}</label>
    </div>`;}).join(''):'<p class=muted>No slots yet. Add one, for example the screen on at 8:00 AM with Weather, and off at 9:30.</p>';
  $('ssave').disabled=!sdirty;
}
function drawSched(){
  if(!sch)return;
  $('son').checked=sch.enabled;
  const r=sch.running,n=sch.next;let t;
  if(!sch.enabled)t='Schedules are off. The frame works as usual.';
  else if(r){const b=backText(r.set,r.before,r.changed);
    t=`Running until ${t12(r.ends)}: ${says(r.set)}.`+(r.changed.length?` You changed the ${r.changed.map(f=>FN[f]).join(' and ')} since, so the schedule leaves ${r.changed.length>1?'those':'that'} alone.`:'')+(b?` Then ${b}.`:'');}
  else if(n)t=`Next: ${says(n.set)}, ${n.today?'today':n.tomorrow?'tomorrow':'on '+DAYN[['Mon','Tue','Wed','Thu','Fri','Sat','Sun'].indexOf(n.day)]} at ${t12(n.start)}.`;
  else t=sch.slots.length?'No slot is due in the next week.':'Nothing scheduled.';
  $('snow').textContent=t;
  const L=sch.last;
  let lt='';
  if(L&&L.what==='start')lt=`Last: a slot started at ${t12(L.at)} (${says(L.set)}).`;
  else if(L){const bk=L.back||{},parts=[];
    if('mode' in bk||'bri' in bk)parts.push('back to '+[('mode' in bk)?label(bk.mode):'',('bri' in bk)?bk.bri+'% brightness':''].filter(Boolean).join(' and '));
    if('scr' in bk)parts.push(bk.scr?'screen back on':'screen off');
    lt=`Last: a slot ended at ${t12(L.at)}`+(parts.length?': '+parts.join(', '):'')+'.'
      +((L.kept||[]).length?` You'd changed the ${L.kept.map(f=>FN[f]).join(' and ')}, so ${L.kept.length>1?'they':'it'} stayed.`:'');}
  $('slast').textContent=lt;
  if(!sdirty){sedit=sch.slots.map(x=>({...x,days:[...x.days]}));}
  drawSlots();
}
async function refreshSched(){try{sch=await (await fetch('schedule',{cache:'no-store'})).json();drawSched();}catch(e){}}
async function saveSched(extra){
  $('smsg').textContent='Saving...';$('smsg').className='muted';
  try{
    const r=await (await fetch('schedule',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({slots:sedit,enabled:$('son').checked,...(extra||{})})})).json();
    if(!r.ok){$('smsg').textContent='Not saved: '+r.error;$('smsg').className='bad';return;}
    sch=r;sdirty=false;$('smsg').textContent='Saved.';$('smsg').className='ok';drawSched();
  }catch(err){$('smsg').textContent='Not saved: '+err;$('smsg').className='bad';}
}
function touch(){sdirty=true;$('smsg').textContent='Not saved yet.';$('smsg').className='muted';drawSlots();}
$('slots').addEventListener('click',e=>{const b=e.target.closest('button[data-f]');if(!b)return;
  const x=sedit[+b.closest('.slot').dataset.i];
  if(b.dataset.f==='del')sedit.splice(sedit.indexOf(x),1);
  else{const d=+b.dataset.d,k=x.days.indexOf(d);if(k>=0){if(x.days.length>1)x.days.splice(k,1);}else{x.days.push(d);x.days.sort();}}
  touch();});
$('slots').addEventListener('change',e=>{const el=e.target,f=el.dataset.f;if(!f)return;
  const x=sedit[+el.closest('.slot').dataset.i];
  if(f==='on')x.on=el.checked;else if(f==='bri')x.bri=el.value===''?null:+el.value;else x[f]=el.value;touch();});
$('sadd').onclick=()=>{const m=sch&&sch.modes.find(m=>m.name==='nate_weather');
  sedit.push({id:'',mode:m?m.name:'',bri:null,screen:'on',start:'08:00',end:'09:30',days:[0,1,2,3,4,5,6],on:true});touch();};
$('ssave').onclick=()=>saveSched();
$('son').onchange=()=>saveSched(sdirty?{}:{slots:sch.slots});
refreshSched();setInterval(()=>{if(!document.hidden)refreshSched();},15000);
refreshHistory();setInterval(()=>{if(!document.hidden)refreshHistory();},30000);
refresh();refreshTest();refreshMap();setInterval(refresh,3000);setInterval(refreshTest,1000);
setInterval(()=>{if(!document.hidden)refreshMap();},20000);
</script>"""


async def main():
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
    bridge = Bridge(session)

    app = web.Application()
    app.router.add_get("/", bridge.handle_index)
    app.router.add_get("/frame", bridge.handle_frame)
    app.router.add_get("/art/{key}.jpg", bridge.handle_art)
    app.router.add_get("/now", bridge.handle_now)
    app.router.add_get("/artist/{key}.jpg", bridge.handle_artist)
    app.router.add_get("/lyrics/{key}.txt", bridge.handle_lyrics)
    app.router.add_get("/photos", bridge.handle_photo_list)
    app.router.add_get("/photo/{key}.jpg", bridge.handle_photo)
    app.router.add_get("/mbta", bridge.handle_mbta)
    app.router.add_get("/ships", bridge.handle_ships)
    app.router.add_get("/birds", bridge.handle_birds)
    app.router.add_get("/birds/{which:map|card|lineup}.png", bridge.handle_birds_picture)
    app.router.add_get("/birds/gallery", bridge.handle_birds_gallery)
    app.router.add_get("/birds/gallery/{code}.png", bridge.handle_birds_gallery_picture)
    app.router.add_get("/ships/lapse", bridge.handle_ships_lapse)
    app.router.add_get("/weather", bridge.handle_weather)
    app.router.add_get("/weather/map.png", bridge.handle_weather_map)
    app.router.add_get("/sky", bridge.handle_sky)
    app.router.add_get("/home", bridge.handle_home)
    app.router.add_get("/plugin/manifest", bridge.handle_manifest)
    app.router.add_get("/plugin/file/{plugin}/{name}", bridge.handle_plugin_file)

    panel = web.Application(middlewares=[ingress_only], client_max_size=16 * 1024 * 1024)
    panel.router.add_get("/", bridge.handle_panel)
    panel.router.add_post("/upload", bridge.handle_upload)
    panel.router.add_get("/status", bridge.handle_status)
    panel.router.add_get("/weather/map.png", bridge.handle_panel_map)
    panel.router.add_post("/alert/test", bridge.handle_alert_test)
    panel.router.add_get("/weather/map", bridge.handle_panel_map_info)
    panel.router.add_get("/history", bridge.handle_history)
    panel.router.add_get("/history/history.db", bridge.handle_history_db)
    panel.router.add_get("/history/{table}.csv", bridge.handle_history_csv)
    panel.router.add_get("/song-positions.csv", bridge.handle_position_log)
    panel.router.add_post("/autoupdate/check", bridge.handle_autoupdate_check)
    panel.router.add_get("/schedule", bridge.handle_schedule)
    panel.router.add_post("/schedule", bridge.handle_schedule)
    panel.router.add_get("/test", bridge.handle_test)
    panel.router.add_post("/test", bridge.handle_test)
    panel.router.add_get("/test/{i}.img", bridge.handle_test_image)
    panel.router.add_get("/art/{key}.jpg", bridge.handle_art)
    panel.router.add_get("/photo/{key}.jpg", bridge.handle_photo)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", 8099).start()
    panel_runner = web.AppRunner(panel, access_log=None)
    await panel_runner.setup()
    await web.TCPSite(panel_runner, "0.0.0.0", 8100).start()
    asyncio.create_task(bridge.alerts.run())
    LOG.info("Home Assistant token: %s", f"found in {TOKEN_FROM}, {len(TOKEN)} characters"
             if TOKEN else "MISSING (looked in the environment and /run/s6/container_environment)")
    LOG.info("listening on :8099 (frame) and :8100 (Home Assistant sidebar)")
    if bridge.plugin.version:
        LOG.info("offering plugin %s", bridge.plugin.version)
    spawn(bridge.photos.keep_up())
    spawn(bridge.housekeeping())
    spawn(bridge.watch_song_end())
    spawn(bridge.keep_in_step())
    spawn(bridge.auto.run())
    spawn(bridge.history.run())
    spawn(bridge.ships.run())
    spawn(bridge.birds.run())
    spawn(bridge.schedule.run())
    spawn(bridge.art.run())
    spawn(bridge.art.read_input())
    await bridge.watch_home_assistant()


if __name__ == "__main__":
    asyncio.run(main())
