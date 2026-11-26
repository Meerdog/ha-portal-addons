# Changelog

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
