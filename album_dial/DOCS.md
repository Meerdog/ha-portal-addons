# Album Dial

Keeps the M5 Dial's album library in Home Assistant: albums, sets and the NFC cards
that start them. Open **Albums** in the sidebar (it works on the phone app too) to:

- **Add an album** by pasting a Spotify album link, or with **Use what's playing now**,
  which reads the WiiM's media player. Title, artist, year and cover come from Spotify's
  public pages, and you can fix any of them by hand or upload your own picture.
- **Make sets**, choose which ones show on the Dial and in what order.
- **Link cards.** Tap a blank card on the Dial and it shows up on the Cards page to link
  to an album or a set. Cards paired on the Dial itself show up here too.
- **Import or export a CSV** with Artist, Album, Year, Album URI and Set columns.

The Dial (firmware 0.15 or newer) checks port 8097 about once a minute, and every
10 seconds for two minutes after a new card is tapped, and only downloads again when
something changed. It takes the whole album list (every album with a Spotify link, up
to 150), the sets shown on the Dial (up to 12) and the cards, and fetches 240 x 240
covers from here before trying Spotify. Cards paired on the Dial, or through the phone
app, are sent here first, so nothing paired on the Dial is lost. Once the Dial syncs
with Home Assistant, this page holds the list: an album list sent from the phone app
is replaced at the next check. The add-on never sends the WiiM a command.

The Dial finds the add-on by itself when its Home Assistant webhook (`hook`) is set:
it uses the same host on port 8097. To point it elsewhere, set `lib` on the Dial to
the add-on's address (`http://<host>:8097`), or `off` to stop syncing.

## Options
- `media_player`: the WiiM's entity, for "Use what's playing now".
- `dial_token`: a word the Dial sends with each request (`X-Dial-Token`). Set the same
  one on the Dial as `libkey`. Without it, anyone on your home network can read the
  library (album names and cards, nothing else).
- `card_events`: fires an `album_dial_card` event in Home Assistant on each card tap
  (`uid`, `known`, and `kind`/`to` for a linked card, plus `album`/`artist` for an album
  card), and, with Dial firmware 0.15.2 or newer, an `album_dial_play` event (`id`,
  `album`, `artist`) when an album is started from the Dial's own menu. The Art Matrix
  Bridge (0.9.10 or newer) uses them to show the new album sooner.

## Data
`/data/library.json` and `/data/covers/`, kept across updates and included in
Home Assistant backups. Nothing personal lives in this repository.

## The Dial's side
See [DIAL.md](DIAL.md) for the endpoints the Dial firmware uses.
