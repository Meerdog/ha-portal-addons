# Changelog

## 0.9.41

- Birds: 122 more birds from around Jamaica Pond, the Arboretum, Franklin Park and Forest Hills get a picture, so the map, the six-bird tiles, Bird of the Day and the bird gallery can show them: rails, shorebirds, gulls and terns, loons and grebes, more ducks, geese and swans, herons, hawks, owls, falcons, flycatchers, vireos, swallows, finches, sparrows and 16 more warblers. Gemini drew them four to a sheet; the add-on cuts each sheet into one picture per bird (big, tile-size and map-size) the first time it starts, from the sheets in /share/art_matrix/sprites.
- Birds: a bird that still has no picture of its own now shows a soft blue-grey stand-in shaped like its family (songbird, duck, gull, hawk, owl, heron, sandpiper or woodpecker) in place of the plain little shape.
- Birds: eBird's newer names (Northern House Wren, Northern Yellow Warbler, Eastern Warbling Vireo, Black-crowned Night Heron) find their pictures too.

## 0.9.40

- Birds: twelve birds that came out too dark on the LED panel are redrawn so every part lights: Bald Eagle, American Crow, European Starling, Common Grackle, Red-winged Blackbird, Brown-headed Cowbird, Double-crested Cormorant, Eastern Screech-Owl, Turkey Vulture, Ring-necked Duck, Hooded Merganser and Eastern Towhee. Dark feathers now show as deep blues, browns and greens with lighter feather edges instead of black. Each has a copy drawn at the six-bird tiles' own size.
- Birds: a detailed Red Crossbill (it had no picture of its own), with tile-size and map copies.

## 0.9.39

- Birds: a new American Black Duck, redrawn for the LED panel: a warm mid-brown body with rows of lighter feather edges and a pale head, in place of the near-black body that hardly lit. The six-bird view uses a copy drawn at the tiles' own size.
- Birds: a new wood duck, redrawn for the LED panel: a bright green and violet crest, clear white face stripes, a blue back and gold flanks in place of the dark grey body that showed as a black slab. The six-bird view uses a copy drawn at the tiles' own size, so the face stripes and eye stay crisp.

## 0.9.38

- Birds: on the side-by-side view each bird stands on its own light blue tile, so brown and dark birds no longer sit on black. Birds 0.8.0 lights the edge of the tile whose bird is being named.
- Birds: the answer to the frame says where the Bird of the Day's star is on its page, so Birds 0.8.0 can make it pulse.

## 0.9.37

- Weather: the answer to the frame carries the time at home from Home Assistant (and its offset from UTC), so the weather mode's clock shows the right local time whatever the frame's own clock or time zone is set to. Needs Weather 0.7.7.

## 0.9.36

- Birds: dark and brown birds (the American Black Duck, crow, cormorant, grackle, hawks and others) sit in a warm amber glow in the Bird gallery and as Bird of the Day, so they stand out; the rest keep the dusk blue.
- Birds: map birds have a one-pixel edge (their own); 0.9.32's extra dark edge made it two.
- Birds: the side-by-side picture leaves room at the top for the day, which Birds 0.7.0 writes on a light band.

## 0.9.35

- Birds: the bird of the day's glow is back to 0.9.33's dusk blue (0.9.34's teal was too bright and washed the American Black Duck out); the light-yellow edge round the little map stays.
- Birds: big birds keep clean, smooth edges. In place of the dark outline, each edge pixel takes a darker shade of the colour next to it, and stray pixels along the edge are smoothed out. The bird of the day is shrunk the same careful way as the side-by-side view.
- Birds: the yellow star on the little map has no dark border.
- Birds: a new, cleaner picture of the Northern Cardinal.
- With Birds 0.6.1 (release 50), the map and side-by-side views move on right after their last bird, and views fade in and out.

## 0.9.34

- Birds: pictures of the Green-winged Teal and the American Herring Gull (also found as Herring Gull).
- Birds: the dark outline that some big pictures came with is taken off, so every bird looks alike and none has a black ring against the glow. Thin dark parts (legs, feet, twigs) stay.
- Birds: the side-by-side view keeps legs and feet whole when it shrinks a bird, and nothing in it is too dark to light.
- Birds: the log names any bird of the day's list that has no picture yet.
- Birds: the bird of the day's glow is teal-blue, wider and taller, and runs on behind the little map; the little map has a thin light-yellow edge; dark birds (the American Black Duck) are lifted so they show on the glow.
- Birds: White Stadium sits a little further inside Franklin Park, and Circuit Drive, the road through the park, is drawn.
- With Birds 0.6.0 (release 49), the map points at the named bird with a small arrow instead of dimming.

## 0.9.33

- Birds: a new lineup picture (/birds/lineup.png) with yesterday's birds side by side, larger than on the map, for Birds 0.5.0.
- Birds: the bird of the day page leaves room for a "Bird of the Day" title, and its glow is brighter and wider so it still shows with the frame turned down.

## 0.9.32
- Birds mode: the bird of the day sits in the same soft dusk-blue glow as the Bird gallery,
  and a small yellow star marks where it was seen on the little map. The page's words start
  a little higher (y 76) to make room for the larger words in Birds 0.4.0.
- Every bird on the map has a one-pixel dark edge, so a pale bird (a gull on the pond)
  stands apart from the water and grass.

## 0.9.31
- Bird gallery: each bird now sits in a soft oval of dusk-blue light that fades out to
  black, so its edges and dark outline read clearly (a crow no longer disappears into the
  black). The fade keeps to colours the panel can light and thins out as a fine dither.

## 0.9.30
- Birds mode: a calmer map so the birds stand out. Fewer, dimmer house roofs in one quiet
  colour family and no lit windows, quieter streets, a gentle park texture with no headstones
  or corridor strip, tiny scraps of green left out, fewer ripples on the pond, and a thin
  Orange Line with single-dot stations. White Stadium is a bigger, brighter white bowl, and
  a zebra joins the zoo's giraffe. The golf course stays as it was.
- Bird pictures for every bird that's regular in the map's area: 98 new or redone
  bird-of-the-day portraits (113 in all, from the Arboretum's checklist and Jamaica Pond's
  waterfowl, American Black Duck among them) and small map birds to match, each checked.
- Bird gallery mode (frame plugin nate_birdart, release 46): the bird pictures one at a
  time with their names, yesterday's birds first. New: `/birds/gallery`,
  `/birds/gallery/<code>.png`.
- Sprite art: the cleanup that takes out the magenta background no longer erases bright
  red. Pure reds (a cardinal, a scarlet tanager, a red-winged blackbird's shoulder) used to
  count as magenta fringe and went see-through.

## 0.9.29
- Birds mode: a fuller Jamaica Plain map. Rows of little house roofs between the parks, the
  Southwest Corridor's green strip under a wider Orange Line with Jackson Sq, Stony Brook,
  Green St and Forest Hills marked, more streets, rows of headstones in Forest Hills
  Cemetery, deeper water and sailboats on Jamaica Pond with the boathouse, and small
  landmarks: the Soldiers' Monument, the Sam Adams brewery, White Stadium, the zoo's
  giraffe, the golf course and the top of Peters Hill. `/birds` also sends the Orange Line's
  path so the frame can run a train on it (Birds 0.2.0).

## 0.9.28
- Birds mode (frame plugin nate_birds): yesterday's birds in Jamaica Plain from eBird, on a
  square map of Jamaica Pond, the Arboretum, Forest Hills and Franklin Park, plus a bird of
  the day page. Asked once a day early in the morning (about 5 to 30 small requests), with a
  free eBird key in the new `ebird_api_key` option. The map's park and pond shapes come from
  OpenStreetMap once (rough outlines until then). Bird pictures are the sprite art jobs
  `bird-<eBird code>-map` and `bird-<eBird code>-big`; a bird without one gets a plain
  silhouette, so the add-on itself never spends on art. New: `/birds`, `/birds/map.png`,
  `/birds/card.png`; option `birds` switches it off.
- Ships with 45 checked bird pictures (30 small map birds, redrawn by hand at 16x14 with an
  outline, and 15 bird-of-the-day portraits from Gemini with dark parts lifted so they light
  up). A sprite art job with a `pick` file in /share still wins over the shipped picture.

## 0.9.27
- Sprite art: ask Gemini with the v1beta request shape first. The v1 shape refused plain
  aspect ratios and sizes ("Invalid value"), and 0.9.26 stopped there instead of trying the
  other shape. Either shape now falls back to the other on that kind of refusal.

## 0.9.26
- Sprite art from Google's image models, without the chat back and forth. Ask through Home
  Assistant (`hassio.app_stdin` to this add-on with an `art` request: a short prompt and the
  sprite's size in LEDs). The add-on asks Gemini for one picture per variant on a flat magenta
  background, then shrinks it onto the exact grid: background keyed out, subject cropped and
  fitted, each LED the colour most of its patch shows, a small palette (or one you give), colours
  too dark to light an LED lifted to a dim shade, lone stray pixels removed. Results go on
  `sensor.art_matrix_art` (true-size PNGs in base64, small enough to read back) and in
  /share/art_matrix/sprites/<id>/ (the model's picture, the sprite, an 8x look).
  `redo` fits a job's pictures again at another size or palette without a new picture.
- New options: `gemini_api_key` (a password field; never logged or shown), `art_model`
  (default gemini-3.1-flash-image) and `art_daily_limit` (default 30 pictures a day).
  Gemini's image models have no free tier, so the key's Google Cloud project needs billing on.
  The sidebar page shows whether a key is set and today's pictures and rough cost.
- The add-on now takes input (`stdin: true`), for these requests.
## 0.9.25
- Ship of the day: the card also comes as rows in a fixed order (Type, Size, Built, Flag,
  Here, To, Seen, then Line and Tons when known; blank where unknown), so frame release 39's
  Harbor 0.5.0 can show it the same way every day on one page. The old list of facts stays
  for Harbor 0.4.0.

## 0.9.24
- Harbor mode: the add-on now keeps big ships' tracks (LNG carriers, tankers, container ships,
  car carriers, cargo ships and cruise ships) for 2 days, other boats' for 6 hours as before.
- New replay for frame release 36: `ships/lapse?replay=1&hours=24&boats=big&map=harbor|port`
  plays only the stretches when those ships were moving, back to back, each step with its
  clock time, so a day's few big ship moves fill the whole replay and the quiet hours are
  skipped. `boats` is `big`, `tugs` (big ships and tugs) or `all`; the plain time lapse takes
  `boats` and `map=port` too, and up to 48 hours.
- The day in the harbor, in the `day` part of `ships`: how many boats of each kind were seen
  today, and a ship of the day: the most unusual big ship seen today (rarer kinds and first
  visits count most), with a short profile from its AIS messages, the add-on's own tracks
  (when it came in and left, earlier visits) and, once a day, Open Waters' detail for it
  (year built, builder, operator, tonnage and former names where public records have them).
  It's kept in /data/ships.json with the tracks. The log says which facts the detail gave.
- `ships?maps=inner` sends only the maps asked for, so the frame gets a smaller answer.
## 0.9.23
- The Weather mode's porch page gets its inside temperature and humidity from the station's
  console (the indoor sensors, which the porch readings leave out), and today's sunrise and
  sunset from Home Assistant's sun. For the grid-style porch page in frame release 34.
  The porch log in history.db is unchanged (outdoor readings only).
- Corrects 0.9.21's note: the console-style page was frame release 33, not 32.

## 0.9.21
- The picture page (the girl) goes back to the forecast service's numbers by default; the porch
  station has its own console-style page (frame release 32). The new `porch_on_picture` option,
  off by default, puts the porch numbers back on the picture. It replaces
  `porch_station_on_picture`, which is no longer read (so a saved "on" from 0.9.18 doesn't carry).

## 0.9.20
- Fixes 0.9.18 and 0.9.19 not starting ("No module named 'station'"): the image now includes
  station.py, the porch station code. Nothing else changes.

## 0.9.19
- The history log now keeps your porch station too: a new `station` table in history.db, one row
  every 5 minutes with the outdoor temperature, feels like, dew point, humidity, wind, gust and
  direction, rain rate, today's and this event's rain, pressure and its 3-hour change, UV,
  sunlight and lightning, as Home Assistant gives them (with their units). It runs all the time,
  whatever the frame shows, and skips readings while the station is quiet. About 10 MB a year.
- The sidebar's History section shows the station's rows and last reading, and has a Porch
  station CSV download (`history/station.csv`, `?days=N` works too).

## 0.9.18
- Your own weather station for the frame's Weather mode (frame release 31). The add-on finds the
  station in Home Assistant by itself (the Ecowitt integration's sensors, or sensors named for an
  Ecowitt hub or station) and sends its outdoor temperature, feels like, dew point, humidity, wind,
  gusts and direction, rain rate and today's rain, pressure with its 3-hour trend (from Home
  Assistant's history), UV index and lightning, in the weather entity's units. The frame shows them
  on a new porch page beside the girl.
- The picture page uses the porch's temperature, feels like, humidity and wind (so the girl dresses
  for the porch), and shows rain when the rain gauge sees it and the forecast service doesn't.
- New options: `porch_station`, `porch_station_match`, `porch_station_on_picture`. The sidebar's
  weather line says which station sensor it reads. Only while the Weather mode shows: each sensor
  at most once a minute, the sensor list every 30 minutes, the pressure history every 15.

## 0.9.17
- Ships in Boston Harbor for the frame's new Harbor mode (frame release 30). The add-on asks
  Open Waters AIS (free, no account) for every ship in a box around the harbor once a minute,
  every 30 s while the frame shows the mode, and keeps 6 hours of tracks in /data/ships.json for
  the time lapse. Ships are sorted into kinds (LNG tankers, other tankers, container ships, car
  carriers, other cargo, cruise ships, ferries, tugs, pilot and police boats, fishing, pleasure),
  helped by where they tie up: Everett's LNG pier, the Autoport, Conley, the Cruiseport.
- New options: `ships` (on by default) and `ships_contact`, an email or web address that goes in
  the User-Agent Open Waters asks every app to send. The sidebar shows how many ships it sees.

## 0.9.16
- Lyrics keep in step when the WiiM's own entity gives the wrong song length or position. It was
  seen giving a new song the last song's length, with a position stuck at that length's end, for
  the whole song, so the song seemed over as soon as it began and the frame stopped following the
  lyrics. The add-on now also reads a second media player for the same WiiM (its DLNA entity,
  found by its name, or the new `position_player` option) and uses its length and position while
  it names the same song.
- Without a second player, a new song's length that is still the last song's isn't used until
  Home Assistant gives another, and a position at that old length's end is counted from the
  song's start instead, so the lyrics start with the song.
- A new song held back while its cover settles is counted from when it was first seen, not from
  when it went out, so its lyrics no longer start that many seconds late.
- When a song still plays on past its length after the 5 quick looks at the WiiM, the add-on
  keeps asking Home Assistant to look again, after 30 s, 60 s and then every 2 minutes, and
  takes a corrected length or position as soon as it comes. A changed length now reaches the
  frame straight away.

## 0.9.15
- A tidier Art Matrix sidebar page. The Now showing card shows just the song, with the lyrics and
  artist photo lookups folded under it behind "Lyrics and artist photo lookups". Auto-updates shows
  one line on what the newest release brought, with every recent release's notes behind "Recent
  releases". Nothing is gone: click either to open it, and the page remembers which you leave open.
  A warning that the WiiM isn't reporting the song's position still shows without opening anything.

## 0.9.14
- Scheduled modes still come on when the add-on can't be reached (frame release 29). Along with
  the screen's on and off times, the add-on now sends the frame the next 3 days' slots that show a
  mode. If the add-on is silent when one starts (for example while Home Assistant's computer is
  asleep), the frame puts that mode on by itself, from what it kept (weather up to 12 hours old),
  and puts back what was there when the slot ends. Older frame releases ignore it.

## 0.9.13
- The frame can carry on while Home Assistant or the add-on is down (frame release 28). With
  every answer, the add-on now tells the frame how long Home Assistant has been gone, if it
  is, so the frame can show a small dot after 3 minutes. It also sends the screen's on and off
  times from your schedules for the coming week, so the frame still switches itself on and off
  when it can't reach the add-on at all. Older frame releases ignore both.

## 0.9.12
- The frame no longer flips to another mode for a few seconds in the middle of a song. Home
  Assistant can lose the WiiM's picture for a moment, or a cover download can time out, and the
  add-on then told the frame there was no cover, so the frame handed the screen on until the
  picture came back. While the same song (or the same album) is still playing or paused, the
  add-on now keeps the cover it has.

## 0.9.11
- Lyrics no longer get stuck on the now playing card. After a song is moved to the WiiM midway,
  the WiiM can give the wrong length for it, so the song seemed to have ended and the frame held
  the card for the rest of it. When two fresh looks at the WiiM still put the same song past its
  length, the add-on stops passing that length on and the lyrics carry on. The "Song positions"
  download notes it ("song length ... is wrong").
- A song running past its length is no longer mistaken for a jump back to its end.

## 0.9.10
- New albums show sooner. When the cover starts to change, the add-on asks Home Assistant to
  look at the WiiM again after 1, 2.5 and 4.5 seconds instead of waiting to hear of it. Only a
  few looks per change: the WiiM is never polled fast all the time, which can make it stop
  answering.
- Albums started from the M5 Dial show the moment the WiiM names them. The add-on listens for
  the Album Dial add-on's events (a card read; with Dial firmware 0.15.2, also an album picked
  on the Dial itself). With Album Dial 0.2.1 the event names the album, so the frame skips the
  usual settle wait for it and holds back the album the WiiM had before, for up to 20 seconds.
## 0.9.9
- Lyrics catch up on their own: while a song plays, the add-on asks Home Assistant to look at
  the WiiM again every 30 seconds (after the song's first 20), so a drift between the lyrics and
  the song can't build up for long. The frame eases out any small difference. Each look's
  difference shows in the "Song positions" download ("30 s look: off by ...").

## 0.9.8
- Lyrics stay with the song all the way through. A single odd position from the WiiM in the
  middle of a song (the bar jumping back to the start, say) is no longer taken as a seek: the
  add-on keeps its own count, asks Home Assistant to look at the WiiM again, and only follows a
  jump the WiiM gives twice. Seeks still count, a second or so later.
- The right lyrics for the song: at a change of song the WiiM can still give the last song's
  length, which could pick the lyrics of another version (a radio edit or a live take), so they
  ran ahead or behind and seemed to start at a chorus. The new song is now looked up with no
  length, and 12 seconds in, once the length is the song's own, the version is checked again and
  a closer one replaces it.
- The last song's carried-on count is only watched for in the first 30 seconds of a song.
- The song's tempo (from Deezer, when it has one) goes to the frame for its song bar to pulse.
- The Art Matrix page's History section has a "Song positions" download: the last few hundred
  positions Home Assistant gave and what the frame was sent, to see where lyrics went off.
- The frame no longer sits on the last lines of a song's lyrics when Home Assistant misses the
  change to the next song: once a playing song has run 4 seconds past its length with no word of
  the next one, the add-on asks Home Assistant to look at the WiiM again (up to 5 times, 6 seconds
  apart), and says so in its log.

## 0.9.6
- Lyrics stay with the song from one song to the next: 5 and 12 seconds into each song the
  add-on asks Home Assistant to look at the WiiM again, once the song is clearly playing, and
  takes that clean figure. A figure that is only the last song's count (still running, stuck, or
  turning up again during a fade between songs) is never taken for the new song's place, so the
  lyrics no longer jump to a chorus. Seeks still count.

## 0.9.5
- Lyrics on time from the first line of each song: when one song ran into the next, 0.9.3 and
  0.9.4 counted the new song from the moment Home Assistant heard of it, a few seconds after it
  really began, so the lyrics ran that much late all song. The song is now counted from when the
  last one ended.

## 0.9.4
- Lyrics no longer run late: 0.9.3 could take a new song's own position (when the WiiM told Home
  Assistant about the song a few seconds late) for the last song's count carrying on, and count
  the song from 0, so the lyrics lagged for the whole song. Now only a figure that follows on
  from the last song is set aside.

## 0.9.3
- Lyrics start at the top of the next song: when one song ran straight into the next, the WiiM
  could carry on counting from the last song's place, so the frame's lyrics began part-way
  through (often at a chorus). The new song is counted from its start until the WiiM's own
  figure catches up.

## 0.9.2
- Lyrics for the second and later songs: at a change of song the WiiM can still report the last
  song's length (or artist) for a moment, and 0.9.1 then turned down every match and remembered
  the song as having no lyrics. The length now only picks between versions of a song, a change of
  artist starts a new lookup, a plain search is tried last, and "no timed lyrics" is asked again
  after half an hour.
- The sidebar lists the last few lyrics lookups and what came of each.

## 0.9.1
- Artist photos and lyrics now arrive: 0.9.0 read only the first piece of each answer from
  Deezer and LRCLIB, so photos came out cut off and longer lyrics answers couldn't be read.
- The sidebar says when the WiiM isn't reporting where the song is (lyrics need it).

## 0.9.0
- WiiM Art pages: the add-on looks up a photo of the artist (Deezer's public catalogue) and the
  song's timed lyrics (LRCLIB), and tells the frame where the song is, so the album display can
  show an artist page and lyrics in time with the music. Goes with frame release 16 (WiiM Art 0.4.0).
- What leaves the house: the artist's name to Deezer; the title, artist, album and length to
  LRCLIB. New options `artist_photos` and `lyrics` (both on) switch each off.
- A photo is used only when Deezer's artist has exactly the same name; only lyrics with timings
  are kept. Both lookups are remembered, misses too.

## 0.8.1
- Weather map: rain and snow on the radar get their own colours, light green through yellow to
  red, and a thin dark edge, so light rain is no longer the same blue as the coast and the sea.
  The frame's map page shows a matching "Rain" key (frame release 15, Weather 0.7.1).

## 0.8.0
- Status mode: a new frame screen of tiles showing how the house is doing. Give any entity the
  label "Art Matrix" in Home Assistant (option `status_label`) and it gets a tile; presence and
  batteries are grouped, pending updates show while there are some. Goes with frame release 13.
- Alerts: Home Assistant automations fire `art_matrix_alert` (levels info, heads_up, urgent) and
  `art_matrix_alert_clear`. OK on the remote fires `art_matrix_alert_acked`;
  `sensor.art_matrix_alert` shows what's on screen.
- Quiet: a new helper `input_boolean.art_matrix_quiet` keeps info and heads-up alerts off the
  screen; urgent ones still show.
- New options `status_*` and `alert_*`.

## 0.7.0
- Schedules: between two times on chosen days, show a mode, set the brightness and switch the
  screen on or off (for example screen on at 8:00 with Weather at 60 %, off at 9:30). Edited in
  a new Schedule section on the sidebar page, which works on a phone.
- During a slot, the knob, the remote, the Home Assistant helpers or a new album still win for
  the rest of it. When it ends, each setting still at the slot's value goes back. Back-to-back
  slots hand over directly; slots can run past midnight.
- No frame plugin change.

## 0.6.9
- First version in this repository (earlier versions were installed by hand).
- History log: the weather entity every 10 minutes, and every train at the home stop
  (first and last prediction, timetable time, and when it really arrived and left, to
  about 30 s; dropped, cancelled and skipped trains too), plus each prediction change of
  30 s or more. Kept in `/share/art_matrix/history.db`, about 60 to 80 MB a year.
- Sidebar page: History section with the latest trains and downloads (weather, trains and
  predictions as CSV, or the whole database).
- New options `history` and `history_stop`. Maps the share folder; the image adds SQLite
  and time zone data.

## 0.6.8
- Radar map refreshes on the frame after an add-on restart; map preview on the sidebar page.
