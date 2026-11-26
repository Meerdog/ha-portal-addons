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

## Options
- `media_player`: the WiiM's entity.
- `frame_token`: must match the token in the frame's settings.
- `mbta_api_key`: optional; the add-on stays under the MBTA's 20 calls a minute without one.
- `weather_entity`, `weather_alerts`, `weather_map`: the Weather mode.
- `starmap_latitude`, `starmap_longitude`: optional; Home Assistant's home location otherwise.
- `history`, `history_stop`: the weather and train log (on, Stony Brook by default).
  The database is `/share/art_matrix/history.db`.
- `auto_update_*`: fetch new frame plugins from the home portal by itself.

## Moving from a local copy
Stop the local add-on first, then copy its Configuration options and its Network port
(the frame's endpoint, 8099/tcp by default) into this one before starting it. The history
log is in the share folder, so it carries on where it left off.
