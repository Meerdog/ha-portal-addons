# Art Matrix Bridge

Feeds the Pimoroni Art Matrix (128 x 128 LED frame) from Home Assistant: the WiiM's
album art, photos from Media > art_matrix, live MBTA trains, the weather with a local
radar map, the star map, and new frame plugins. It also logs the weather and the trains
at the home stop to a small database for later analysis. It never sends the WiiM a command.

Open **Art Matrix** in Home Assistant's sidebar for the frame's status, plugin uploads,
the weather map, cover tuning and the history log (with CSV and database downloads).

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
