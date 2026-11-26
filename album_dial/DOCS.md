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

The Dial fetches the library and 240 x 240 covers over Wi-Fi from port 8097 and only
downloads again when something changed. The add-on never sends the WiiM a command.

## Options
- `media_player`: the WiiM's entity, for "Use what's playing now".
- `dial_token`: a word the Dial sends with each request (`X-Dial-Token`). Set the same
  one on the Dial. Without it, anyone on your home network can read the library.
- `card_events`: fires an `album_dial_card` event in Home Assistant on each card tap
  (`uid`, `known`, and `kind`/`to` for a linked card), for automations.

## Data
`/data/library.json` and `/data/covers/`, kept across updates and included in
Home Assistant backups. Nothing personal lives in this repository.

## The Dial's side
See [DIAL.md](DIAL.md) for the endpoints the Dial firmware uses.
