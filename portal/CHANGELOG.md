# Changelog

## 0.1.0
- First version: syncs the content repo, home page of cards, single and multi-file pages,
  hidden pages with unlisted links, versioned engines under /lib, sandboxing security policy,
  commit statuses, optional GitHub webhook.

## 0.1.1
- Errors are logged with details and answered with a message instead of a dropped connection.
- Logs its settings (token hidden) at start.

## 0.1.2
- Logs every incoming connection and runs a self-test at start, to trace connection problems.

## 0.2.0
- Share links: a second listener (port 8098) serves `shares/` from the content repo at
  `/s/<token>/`, without sign-in, until each share's end date. Expired links answer 410.
  Serves only the engine versions live shares use, sends no-store and noindex headers, and
  knows nothing else about the portal.
- Shared rules version 2.

## 0.2.1
- Fixes the add-on slowly running out of threads (502 errors from the tunnel, then
  "can't start new thread" and "Resource temporarily unavailable" sync errors): idle
  keep-alive connections are now closed after 120 seconds instead of holding a thread forever.
- Runs with an init process, so background processes git leaves behind are cleaned up.
- `/api/health` reports the number of running threads.

## 0.3.0
- Public pages: share links with no end date (`"expires": "never"`), optionally listed on the
  share host's front page. Shared rules version 3.
- Usage counts for every page, share link and public page: views per hour, people per day
  (daily hash, no addresses kept), bot views apart. Stored in /data/usage.db.
- **Portal usage** sidebar page (ingress) with Pause / Resume per page.
- Spike alerts to Home Assistant and your phone (`notify_service`), and automatic pausing of
  no-sign-in pages past `pause_visitors_hour`. Fires `home_portal_usage_spike` events.
- A paused page answers "Taking a break" (503) and keeps its link.

## 0.4.0
- **Sharing** screen for every row on Portal usage: make no-sign-in links to a portal page
  (1/7/30/90 days or no end date, optionally listed), copy, change the end date, list or
  unlist, end one or all. Steps that let more people in ask you to confirm first.
- Change or end share links Claude made in the content repo from the same screen; the change
  is kept on Home Assistant until the repo changes that link again.
- An ended link answers "This link has ended" (410).
- New option `share_url` for showing full links.

## 0.5.0
- **Page data store**: a page can save small JSON documents on Home Assistant at
  `/api/store/<slug>/<key>` (GET and PUT), so what you enter on a page survives reloads,
  other devices and cleared browsers, and goes into Home Assistant backups. Each save keeps
  the previous copy (60 per document), and a page can list and reopen earlier saves.
  Stale saves from another open tab are refused instead of overwriting newer answers.
  Only the portal listener answers; share links and the usage page do not.

## 0.6.0
- **Short addresses** for no-sign-in links: on the Sharing screen, give a link a name and it
  also opens at `share.tango.trading/<name>/`, with the same end date, pausing and usage
  counting as the secret link, which keeps working. Asks you to confirm, since a short name
  is easy to guess. Removing a name, or ending its link, retires the name: it says the link
  has ended and is never moved to another page.
- Listed public pages on the share front page use their short address when they have one.
- Portal usage shows a link's short address under its title.
