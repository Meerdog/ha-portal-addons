# Changelog

## 0.3.0
- A Play button on each album (on its cover, and in the album's page) starts it on the
  WiiM through SpotifyPlus in Home Assistant. It works without the Dial and fires the same
  `album_dial_play` event, so the Art Matrix frame shows the album sooner.
- New options `spotify_player` (the SpotifyPlus media player; blank finds it) and
  `spotify_device` (the WiiM's Spotify Connect name; blank tries the WiiM's name in Home
  Assistant, then SpotifyPlus's default device).

## 0.2.1
- A card tap's `album_dial_card` event now names the album (`album`, `artist`) for an album
  card.
- `/dial/play` (for Dial firmware 0.15.2): the Dial says which album it is starting from its
  menu, and the add-on fires an `album_dial_play` event with the album's name. The Art Matrix
  Bridge 0.9.10 uses both to show a new album sooner.
## 0.2.0
- For Dial firmware 0.15: the library as plain lines (`/dial/albums.txt`), covers by
  Spotify id, and `/dial/card` for cards paired on the Dial or through the phone app.
- The Dial now takes every album with a Spotify link (up to 150), not only those in
  sets, with set names it can show.
- `/dial/seed`: before its first sync the Dial sends what it holds, so nothing on it is
  lost; albums imported without a link get the Dial's link.
- A card can now go back to all albums.

## 0.1.0
- First version: Albums sidebar page with Albums, Sets and Cards, adding albums from a
  Spotify link or what the WiiM is playing, set order and Dial visibility, card linking
  (from a tap on the Dial or by number), cover upload, CSV import and export.
- Dial endpoint on port 8097: library with revs, 240 px covers, card taps and pairing.
