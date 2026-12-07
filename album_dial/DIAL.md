# What the Dial talks to

Port 8097 on the Home Assistant host. Every request carries `X-Dial-Token` when the
add-on's `dial_token` option is set (401 otherwise). JSON in and out, UTF-8.

## GET /dial/library?rev=N
`N` is the rev the Dial already has (0 the first time).
- Same rev: `{"rev": N, "same": true}`.
- Otherwise the whole library the Dial needs:
  ```json
  {"rev": 42,
   "sets":   [{"id": "1a2b3c4d", "n": "Everyday", "a": ["9f8e7d6c", "..."]}],
   "albums": [{"id": "9f8e7d6c", "u": "spotify:album:...", "t": "Title", "r": "Artist", "y": 1997, "c": 2}],
   "cards":  [{"u": "04:A1:B2:C3:D4:E5:80", "k": "a", "t": "9f8e7d6c"},
              {"u": "04:11:22:33", "k": "s", "t": "1a2b3c4d"}]}
  ```
  Sets come in Dial order, only the ones shown on the Dial, each with its albums in
  order. `albums` holds every album in those sets or on a card, and only albums with a
  Spotify link. `c` is the cover's version: fetch the cover again when it changes.
  `k` is `a` (play this album) or `s` (open this set).

Suggested polling: every 60 s, and right after waking. About 150 bytes an album.

## GET /dial/cover/{id}.jpg
240 x 240 baseline JPEG (the Dial's decoder reads baseline only), about 15 to 25 KB.

## POST /dial/tap  `{"uid": "04:A1:..."}`
Send for every card read. Answers `{"known": true, "k": "a", "t": "9f8e7d6c", "rev": 42}`
or `{"known": false, "rev": 42}`. An unknown card appears on the Cards page to link.
The Dial should still act on its own copy first, so cards work when HA is down.

## POST /dial/play  `{"id": "<22-character Spotify album id>"}` (0.2.1)
Send when the Dial starts an album from its own menu, just before asking Spotify. Answers
`{"ok": true, "known": true}` and fires `album_dial_play` in Home Assistant, which the Art
Matrix Bridge uses to show the album sooner. Nothing depends on the answer.

## POST /dial/pair  `{"uid": "...", "uri": "spotify:album:...", "title": "...", "artist": "..."}`
After pairing a card on the Dial itself. Adds the album if it's new and links the card.
Answers `{"k": "a", "t": "<album id>", "uid": "...", "rev": 43}`.

## GET /dial/ping
`{"rev": 42, "app": "album_dial"}`, to check the address and token in the Dial's setup.

## Firmware 0.15: the plain-text library

The Dial keeps its list as lines in its flash, so it takes the library in the same
shape and writes it to a file as it arrives (no JSON parsing, little memory).

### GET /dial/albums.txt?rev=N
- Same rev: one line, `SAME 42`.
- Otherwise, with a Content-Length:
  ```
  REV 42
  A <spotify album id>\t<year>\t<artist>\t<title>\t<set>,<set>
  C <card uid, hex without colons> <spotify album id | =<set> | =*>
  V <spotify album id> <cover version>
  END <albums> <cards>
  ```
  `A` lines are exactly the Dial's `/albums.txt` lines: every album with a Spotify link,
  at most 150, by year. Names are plain ASCII, the artist at most 31 characters, the
  title 47, a set 15 (no commas, unique). Only sets shown on the Dial, at most 12.
  `=*` is a card that goes back to every album. `V` lines are for albums with a cover
  here; when the version changes, the Dial drops its copy and fetches it again. The
  Dial applies the file only if `END` matches what it counted.

### GET /dial/scover/{spotify album id}.jpg
The 240 px cover by Spotify id (404 if there is none yet: the Dial then asks Spotify).

### POST /dial/card `{"uid": "04A1B2C3", "target": "<id | =Set | =* | ->", "title", "artist", "year"}`
A card paired (or, with `-`, unpaired) on the Dial or through the phone app. The Dial
sends these before it asks for the library, so its own pairs aren't overwritten. An
album id not in the library adds the album. Answers `{"ok": true, "rev": 43}`, or 400
with `{"error": ...}` for one that can't be applied (the Dial drops it).

### POST /dial/seed (text/plain, `A` and `C` lines as above)
Sent once, before the Dial's first sync, and again after its list came from the phone
app or the add-on started over: the albums and cards the Dial holds. They are merged
in (never removed): new albums are added, an album here without a link gets the Dial's
link when the artist and title match, set memberships are added, and cards this
library doesn't know are linked. Answers `{"added", "linked", "cards", "rev"}`.
