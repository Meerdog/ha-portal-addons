# Changelog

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
