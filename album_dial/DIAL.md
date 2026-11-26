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

## POST /dial/pair  `{"uid": "...", "uri": "spotify:album:...", "title": "...", "artist": "..."}`
After pairing a card on the Dial itself. Adds the album if it's new and links the card.
Answers `{"k": "a", "t": "<album id>", "uid": "...", "rev": 43}`.

## GET /dial/ping
`{"rev": 42, "app": "album_dial"}`, to check the address and token in the Dial's setup.
