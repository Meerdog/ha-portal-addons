# Art Matrix Bridge

Feeds the Pimoroni Art Matrix (128 x 128 LED frame) from Home Assistant: the WiiM's
album art, photos from Media > art_matrix, live MBTA trains, the weather with a local
radar map, the star map, and new frame plugins. It also logs the weather and the trains
at the home stop to a small database for later analysis. It never sends the WiiM a command.

Open **Art Matrix** in Home Assistant's sidebar for the frame's status, plugin uploads,
the weather map, cover tuning, schedules and the history log (with CSV and database downloads).

## Schedules
On the sidebar page, a slot runs between two times on the days you pick. It can show a
mode (kept on screen), set the brightness and switch the screen on or off: for example
the screen on at 8:00 with Weather at 60 %, and off at 9:30. Anything you change during a
slot (the knob, the remote, the Home Assistant helpers, a new album) wins for the rest of
it. When the slot ends, each setting it still holds goes back: the mode and brightness to
what they were, the screen off (or back on, for a slot that turns it off). Slots can run
past midnight. They're kept in the add-on's own data, in Home Assistant's time zone.

The frame (release 28 or newer) keeps a copy of the coming week's screen on and off times.
If it can't reach the add-on, it still switches itself on and off at those times. From
release 29 (with add-on 0.9.14) it keeps the next 3 days' scheduled modes too: a slot's mode still comes on
at its start, and what was there comes back at its end. A mode that needs Home Assistant, like
the train times, can't come on that way; the weather can, from what the frame kept (up to 12
hours old).

## When Home Assistant is down
The add-on tells the frame how long Home Assistant has been gone. After about 3 minutes
without Home Assistant (or without the add-on), the frame shows a small dim dot in its top
right corner. After 5 minutes without the add-on, it moves on from modes that need fresh
data (trains, Status) to ones that don't: the calm scenes, Tessellate, the last weather
it had (up to 12 hours old, marked "HA offline"), photos it kept and the last album cover
(marked "last played"). When the add-on answers again, the dot goes and a mode you had
pinned comes back.

## Status mode and alerts
The Status mode (frame release 13 or newer) shows a tile for each entity you give the label
**Art Matrix** in Home Assistant (an entity's settings > Labels). Alerts come from your
automations as events:

```yaml
action:
  - event: art_matrix_alert
    event_data:
      id: back_door     # optional; the same id replaces or clears it
      level: urgent     # info | heads_up | urgent
      title: Back door
      line1: Open 30 min
```

`art_matrix_alert_clear` (with an `id`, or none for all) clears them. While
`input_boolean.art_matrix_quiet` is on, info and heads-up alerts wait on the Status screen;
urgent ones still show. OK on the remote fires `art_matrix_alert_acked`.

## Options
- `media_player`: the WiiM's entity.
- `position_player` (optional): a second media player for the same WiiM, such as its DLNA entity, whose song length and position the add-on uses while it names the same song. Left empty, the add-on picks another media player with the same name as the WiiM's, if there is one. Set it to `none` to use only the WiiM's entity.
- `frame_token`: must match the token in the frame's settings.
- `mbta_api_key`: optional; the add-on stays under the MBTA's 20 calls a minute without one.
- `ships`: on by default; ships in Boston Harbor for the Harbor mode, from Open Waters AIS (no account needed).
- `ships_contact`: optional email or web address sent to Open Waters with each request, as it asks apps to do.
- `birds`: Birds mode (on). It asks eBird once a day for yesterday's birds in Jamaica Plain.
- `ebird_api_key`: your free eBird key, from an eBird account at ebird.org/api/keygen. Without it Birds mode only shows its map.
- `weather_entity`, `weather_alerts`, `weather_map`: the Weather mode.
- `porch_station`: on by default; finds your own weather station (an Ecowitt, through Home Assistant's Ecowitt integration) for the Weather mode's porch page (frame release 31 or newer; the grid page from release 34 also shows the console's inside temperature and today's sunrise and sunset).
- `porch_station_match` (optional): words that the station's entity ids all hold, if the add-on picks the wrong sensors or the station comes some other way (MQTT, say).
- `porch_on_picture`: off by default, so the picture page (the girl) shows the forecast service's numbers. Switch on to put the porch's temperature, feels like, humidity and wind there instead, and show rain when the rain gauge sees it and the forecast service doesn't. (It replaces `porch_station_on_picture` from 0.9.18 to 0.9.20, which is no longer read.)
- `starmap_latitude`, `starmap_longitude`: optional; Home Assistant's home location otherwise.
- `history`, `history_stop`: the weather, porch station and train log (on, Stony Brook by default).
  The porch station is logged every 5 minutes while `porch_station` is on and a station is found.
  The database is `/share/art_matrix/history.db`.
- `auto_update_*`: fetch new frame plugins from the home portal by itself.
- `artist_photos`, `lyrics`: the WiiM Art artist and lyrics pages (frame release 16 or newer).
  They send the artist's name to Deezer, and the song's title, artist, album and length to
  LRCLIB. Switch either off to keep that at home.
- `status_*`: the Status mode's label, temperature and battery thresholds, update tiles.
- `alert_*`: how long alerts hold the screen, quiet brightness, urgent wakes the screen.

## Moving from a local copy
Stop the local add-on first, then copy its Configuration options and its Network port
(the frame's endpoint, 8099/tcp by default) into this one before starting it. The history
log is in the share folder, so it carries on where it left off.

## Birds mode

Yesterday's birds in Jamaica Plain, from eBird checklists sent in for the box round Jamaica
Pond, the Arboretum, Forest Hills and Franklin Park, plus eBird's own list of birds that are
rare here. The add-on picks the most unusual bird as the bird of the day, and up to 7 birds
for the map (one or two everyday birds among them for colour). A sighting at a private place
is moved to a 400 m grid and named by the nearest park. It keeps a log of each day's species
in /share/art_matrix/birds, so after a month "unusual" means unusual for this patch.

Bird pictures come from sprite art jobs with fixed names: `bird-<eBird species code>-map`
(16x14 LEDs) and `bird-<eBird species code>-big` (about 80x64). The Birds line on this
add-on's page lists the birds still without a picture. A `pick` file holding a number picks
that variant. The add-on ships checked pictures for 113 birds: everything that's regular in
the map's area, from the Arboretum's checklist and Jamaica Pond's waterfowl.

## Bird gallery mode

Every bird picture the add-on ships, one at a time on black with the bird's name and, when
the Birds mode has seen it, "seen yesterday" or "last seen Dec 3". Yesterday's birds come
first, then the rest in an order that changes each day. Frame plugin `nate_birdart`; it
reads `/birds/gallery` and `/birds/gallery/<code>.png`.

## Sprite art (Gemini)
Pixel-art sprites from Google's image models, for frame scenes. Claude asks for them through
Home Assistant, so nothing has to be copied between chats.

**Setting up:** make an API key in Google AI Studio (aistudio.google.com, Get API key), turn on
billing for its project (image models have no free tier: roughly 5 to 7 cents a picture with the
default model), and paste the key into `gemini_api_key` on this add-on's Configuration tab.
`art_daily_limit` caps pictures a day (30 by default).

**Asking for a sprite** (Developer tools > Actions, an automation, or Claude):

```yaml
action: hassio.app_stdin
data:
  app: <this add-on's slug, e.g. c19af449_art_matrix_bridge>
  input:
    art:
      id: container-ship-big        # optional; letters, digits, dashes
      prompt: a large container ship, side view, bow to the left, stacked red, blue and green containers
      width: 48                     # LEDs
      height: 16
      colours: 12                   # most colours in the sprite (2-64), or palette: ["#1e2a3c", ...]
      align: bottom                 # center (default), bottom or top
      variants: 2                   # pictures to ask for (1-4), each charged
      min_level: 32                 # lift colours darker than this so the LED lights (0 = off)
      reference_png: <base64 PNG>   # optional true-size sprite whose style to match
```

Other fields: `style` (extra words for the prompt), `model`, `size` (512, 1K, 2K or 4K; 512 for
sprites up to 64 LEDs, 1K above), `raw_prompt: true` (send `prompt` as is), `despeckle: false`.
`{art: {redo: <id>, width: 32, height: 12}}` fits the same pictures again for free;
`{art: {get: <id>, variant: 2, preview: 128}}` puts a job back on the sensor with a bigger look at
one of the model's pictures.

`sensor.art_matrix_art` is `working`, `ready` or `error`, with the job's `id`, `message` and
`variants`: each has `sprite_png` (the true-size sprite, base64 PNG) and `raw_preview_png` (a
small look at the model's picture). Files are in /share/art_matrix/sprites/<id>/.

