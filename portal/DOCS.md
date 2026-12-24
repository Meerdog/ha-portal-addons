# Home Portal

Serves the pages Claude publishes to your GitHub content repo (`Meerdog/portal-content`).
Claude commits a page; this add-on pulls the repo every few seconds and serves it.
Nothing on Home Assistant changes when you publish, update, unpublish or restore.

## Setup (once)

1. **GitHub token.** github.com → Settings → Developer settings → Personal access tokens →
   **Fine-grained tokens** → Generate new token.
   - Repository access: **Only select repositories** → `portal-content`
   - Permissions → Repository permissions: **Contents: Read-only**,
     **Commit statuses: Read and write** (optional; shows ✓/✗ on each publish commit)
   - Expiration: up to a year; put a reminder in your calendar.
2. Paste it into this add-on's **Configuration** tab as `github_token`. Leave the rest as is.
3. **Start** the add-on and turn on **Start on boot**, **Watchdog** and **Auto update**.
4. Open the web UI (port 8099). You should see the portal's home page.

## Addresses

| Address | What |
|---|---|
| `/` | Home page: one card per listed page |
| `/p/<slug>/` | A page (not for hidden pages) |
| `/r/<id>/` | A page's unlisted link; the only way into a hidden page |
| `/lib/<name>/<version>/` | Shared engines and libraries |
| `/api/health` | Sync state, for checking |
| `/tv/` | The Frame TV app in a browser, to try it (home network only) |
| `/api/tv/feed.json` | What the TV app shows, built from Home Assistant (home network only) |

On the separate share port (8098), and nothing else:

| Address | What |
|---|---|
| `/` | Front page: public pages marked listed (none by default, so it says "Nothing here") |
| `/s/<token>/` | A share link, until it expires; after that it says the link has expired. Public pages never expire |
| `/<name>/` | A short address you gave a link on the Sharing screen; opens the same page, with the same end date and pausing |
| `/lib/<name>/<version>/` | Only the engine versions a live share uses |

## Options

- `github_repo` — the content repo, `owner/name`.
- `github_token` — see above.
- `branch` — default `main`.
- `poll_seconds` — how often to check for new commits (default 30).
- `portal_title` — the home page heading.
- `public_url` — later, your outside address (for example `https://portal.example.com`), used in links.
- `webhook_secret` — later, with a GitHub webhook to `<public_url>/hook`, pages go live instantly.
- `count_usage` — count page views (default on). See Usage and alerts.
- `spike_views_15min` — views of one page in 15 minutes that raise an alert (default 30; 0 = off).
- `spike_visitors_hour` — different people on one page in an hour that raise an alert (default 15; 0 = off).
- `pause_visitors_hour` — different people in an hour that pause a no-sign-in page by itself (default 50; 0 = never).
  Pages behind sign-in are never paused by themselves.
- `share_url` — the share host's outside address, used to show full links on the sharing
  screens (default `https://share.tango.trading`).
- `notify_service` — your phone's notify service, for example `mobile_app_pixel_9_pro`
  (Developer tools → Actions, search "notify."). Empty = alerts only show in Home Assistant.
- `wiki_mode` — the BookStack wiki sync: `off`, `preview` (default; reads the wiki and lists
  what it would change, changes nothing) or `live`. See Wiki sync.
- `wiki_url` — BookStack's address inside Home Assistant (default `http://a0d7b954-bookstack`,
  the BookStack app from the Home Assistant community repository).
- `wiki_token_id`, `wiki_token_secret` — the BookStack API token for the sync user. Hidden in the log.
- `wiki_shelf` — the shelf the synced books go on (default `Projects`; empty = no shelf).
- `wiki_max_removals` — the most pages one run may send to the recycle bin before it stops and
  asks (default 5).
- `tv_feed` — serve the Frame TV feed and app (default on). See TV feed.
- `tv_media_player` — the speaker the Music screen follows. Empty = the WiiM in the office
  (`media_player.office_ultra`, then `media_player.ultra`), else whatever is playing.
- `tv_weather_entity` — the weather entity. Empty = the first `weather.` entity.
- `tv_station` — the Orange Line station for the Trains screen (default `Stony Brook`; `off` hides it).
- `tv_mbta_api_key` — optional MBTA key, for more requests per minute. Hidden in the log.
- `tv_home_entities` — entities for the Home screen, comma separated, up to 6. Empty = heating,
  temperature sensors and the Art Matrix alert.
- `tv_wiki_pages` — how many recently changed wiki pages the Wiki screen shows (default 3; 0 hides it).
  Needs the wiki token.
- `scenes_feed` — let pages read the Art Matrix frame's live scenes (default on). See Live scenes.
- `scenes_bridge` — where the Art Matrix Bridge answers inside Home Assistant (default
  `http://c19af449-art-matrix-bridge:8099`).
- `scenes_frame_token` — only if the Bridge has a `frame_token`: the same value. Hidden in the log.
- `scenes_station` — the Orange Line station for train times (default `Stony Brook`).

## Share links

Share links are for things you want to send to someone without them signing in. Each one
has a long random link and an end date (7 days unless you ask for another, at most 90).
They're served on their own port, so the public share address can never reach the portal.

Setup (once), in the **Cloudflared** add-on's Configuration (⋮ → Edit in YAML), add a second host:

```yaml
additional_hosts:
  - hostname: portal.tango.trading
    service: http://c19af449-home-portal:8099
  - hostname: share.tango.trading
    service: http://c19af449-home-portal:8098
```

Restart Cloudflared. Do **not** add `share.tango.trading` to Cloudflare Access; if your Access
application covers `*.tango.trading`, add a separate application for `share.tango.trading`
with a **Bypass – Everyone** policy. Leave port 8098 empty under Network; the tunnel reaches it
inside Home Assistant.

## Public pages

A public page is a share link with no end date: anyone with the link can open it, with no
sign-in, until you pause or revoke it. Claude makes one with
`share publish <page> --forever` (Home Portal 0.3.0 or newer; older versions ignore it, so
the link just says "Not found"). Add `--listed` to also show it on the share host's front
page; without it, only people you send the link to can find it. Everything else works as
for share links: the same address, no-store and noindex headers, `/lib/` engines only.

## Usage and alerts

The add-on counts one view each time a page is opened (not its scripts or images), on the
portal, share links and public pages. Link previews and crawlers are counted apart as bots.
People are counted with a hash of the address and browser mixed with a random value that
changes every day and is never saved, so no addresses are kept and days can't be linked.
Counts live in the add-on's own `/data/usage.db`.

**Portal usage** in the Home Assistant sidebar shows, per page: views in the last hour,
today and the last 7 days, people today, a 14-day bar chart, and recent alerts. Each live
page has a **Pause** button: it works at once, the link stays the same and says the page is
taking a break, and **Resume** brings it back. Claude can also pause from the content repo
(`share pause <id>` / `share resume <id>`), which takes effect within the poll interval.

When one page passes `spike_views_15min` or `spike_visitors_hour`, you get a Home Assistant
notification (and a phone notification if `notify_service` is set) that opens Portal usage.
At most one alert per page per hour. If a no-sign-in page passes `pause_visitors_hour`, it is
paused by itself and the alert says so. Each alert also fires a `home_portal_usage_spike`
event, for your own automations.

## Sharing from Home Assistant

Each row on **Portal usage** has a **Sharing** button. For a portal page it shows who can open
it on the portal and every no-sign-in link to it, and lets you:

- **Make a no-sign-in link** for 1, 7, 30 or 90 days, or with no end date, and optionally list
  it on the share front page. The link serves the page straight from the portal, so later
  updates show on it.
- **Change a link's end date**, **list or unlist** it, **copy** it, or **end** it now.
- **Back to sign-in only**: end every link made here for that page at once.
- **Give it a short address**, like `share.tango.trading/stall-street`, so the link is easy
  to type or say. The secret link keeps working too. A short address is easy to guess, so
  anyone who tries it can open the page; it asks you to confirm first. **Remove short address**
  takes it off. A removed name, or the name of an ended link, is retired: it answers "This link
  has ended" and can only be given again to the same page, never another one. Names use
  lowercase letters, digits and dashes; a few (like `s`, `lib`, `api`) are kept for the host.

Anything that lets more people in (a new link, removing an end date, listing, turning an
ended link back on) asks you to confirm first. Ending or shortening a link happens at once.

Links made by Claude in the content repo can be changed the same way. Those changes stay on
Home Assistant (in `/data/links.json`), because the add-on only reads the repo; if Claude later
changes the same link in the repo, the repo version wins. Links made here live only in the
add-on's data, so they survive updates and restarts but not uninstalling the add-on.

## Saving from pages

A page can keep what you enter on Home Assistant instead of in the browser. It saves a
small JSON document with `PUT /api/store/<slug>/<key>` and reads it back with
`GET /api/store/<slug>/<key>`. The documents live in `/data/pagestore/<slug>/`, so they
survive add-on updates and are in Home Assistant backups. Every save keeps the copy before
it (the last 60), and `?versions` lists them. A save sent with `If-Match` is refused (409)
when another tab or device saved in between, so two devices can't silently overwrite each
other. Up to 4 MB per document and 50 documents per page. Share links and the usage page
can't read or write it.

Whoever can open a page can also read and change what it saved, the same as opening the
page itself.

## Wiki sync

The portal can keep a BookStack wiki in step with the `wiki/` folder of the content repo.
Claude writes Markdown there; after each new commit the portal adds or updates the matching
books, chapters and pages in BookStack, over the home network. Nothing is exposed outside.

```
wiki/<book>/book.md                  the book's name and description (optional)
wiki/<book>/NN-<page>.md             a page; NN sets the order; the first "# " line is its name
wiki/<book>/<chapter>/chapter.md     a chapter (optional)
wiki/<book>/<chapter>/NN-<page>.md   a page in that chapter
```

A file can start with `---` lines holding `name:` and `tags: hardware, status=live`.
`[[book/page]]` or `[[book/page|text]]` links to another synced page.

**Pictures.** Write `![what it shows](.images/name.png)` in a page, with the file beside the
page (here in `wiki/<book>/.images/`). PNG, JPEG, GIF or WebP, up to 4 MB. BookStack removes
SVG drawn into a page and `data:` images, so the sync uploads each picture to the page's
image gallery and links the page to it. A changed file is uploaded again and the old upload
deleted. Until a picture is uploaded the page shows its text in brackets. The sync user needs
permission to create images (Settings → Roles → Images: Create All).

**Your edits win.** Everything the sync makes carries the tags `source: claude-sync` and
`sync-key`. It remembers how each item looked right after its last write; if you edit it in
BookStack, it leaves your version alone. When the repo file changes too, the Wiki screen
asks which version to keep (and sends an alert). The sync never touches anything it did not
make, and never touches an item you tag `sync = off`. When a file goes from the repo, its
page goes to BookStack's recycle bin, unless you had edited it; more than
`wiki_max_removals` at once stops and asks. A page you delete in BookStack is not made
again unless you press Recreate.

**Setup (once):**
1. In BookStack, sign in and change the default admin password if you have not.
2. Settings → Roles → Create new role "Wiki sync": tick **Access system API**; under Asset
   permissions give Shelves, Books, Chapters and Pages **Create: All**, **View: All**, and
   **Edit** and **Delete: Own**, and Images **Create: All** and **Delete: Own**. Save.
3. Settings → Users → Add new user "Claude sync" with that role (any email; it never signs in).
4. Open that user, Create Token under API Tokens, set an expiry a year out, and save. Copy
   the token ID and secret.
5. Update this add-on, and type them into `wiki_token_id` and `wiki_token_secret` on the
   Configuration tab. Save and restart.
6. Open Portal usage → Wiki sync. It runs in `preview` first and lists what it would add.
   When that looks right, set `wiki_mode` to `live`.

The Wiki screen shows the last run, choices that wait on you, and a Run now button. Each run
also posts a `portal/wiki` status on the content repo's commit. If BookStack runs with SSL
on, set `wiki_url` to its https address with a certificate that matches it.

## TV feed

The Frame TV app (Tango TV) reads `http://<home-assistant-ip>:8099/api/tv/feed.json` every
20 seconds and draws its screens: Music, Trains, Weather, Home, Wiki and Calm, plus its own
Settings. Open `http://<home-assistant-ip>:8099/tv/` in a browser to see the same app; arrow
keys move like the remote, Enter holds a screen, Backspace shows the screen list.

The feed is built here from Home Assistant (no token to set up) and the MBTA. It only answers
on the home network: anything that comes through the Cloudflare tunnel, or from a public
address, gets 403. It only reads; nothing on the TV can change Home Assistant or the speakers.

Installing the app on the TV is separate: turn on Developer Mode on the TV, then send
`TangoTV.wgt` from your PC with Apps2Samsung.

## Live scenes

Pages on the portal can show the Art Matrix frame's live data by fetching `/data/scenes/all.json`
(weather, ships, birds and trains together) or one part of it (`weather.json`, `ships.json`,
`birds.json`, `trains.json`), and the pictures `/data/scenes/weather/map.png`,
`/data/scenes/birds/map.png`, `card.png`, `lineup.png`, the Bird gallery list `/data/scenes/birds/gallery.json` and its pictures `/data/scenes/birds/gallery/<code>.png`.
They're the same answers the frame gets from the Art Matrix Bridge, so a page and the frame
always agree.

The portal asks the Bridge itself, over Home Assistant's internal network; pages never see a
Home Assistant token or the Bridge's frame token. It only answers on the home network (anything
through the Cloudflare tunnel gets 403, and the page says it only works at home), only reads,
and passes on nothing but that list. Answers are reused for 10 seconds, so many open pages
don't add load on the Bridge. Share links can't use `/data/`.


Every page is served with a security policy that runs it in a sealed-off origin and only
lets it load from the portal and from outside sites it declares in `report-sites`.
`report-audience` is enforced once the portal sits behind Cloudflare Access; on the home
network alone, anyone on your Wi-Fi can open any page. A share link is open to anyone
who has the link until it expires or is revoked, and is never indexed; a public page is the
same with no end date, and is listed only if you ask. The Portal usage page is reachable only
through Home Assistant. The wiki token stays in the add-on options and is never logged; the
sync user can only edit and delete what it made itself.
