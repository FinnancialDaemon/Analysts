# Radar notes (operations and statistics)

Written 2026-11-24 after the radar audit. Nothing here is installed or changed by the code: every system setting below is the person's decision.

## Cron and macOS sleep

`daily_after_close.sh` runs from cron (Mon-Fri, after the US close). A Mac that is asleep at that time does not run cron jobs, and cron does not catch up when it wakes
(it simply misses that day). The radar then has no row for that as_of; a later manual run of `analysts radar run` logs the latest completed session, and an explicit
past `--as_of` is logged as retro and excluded from the scoreboard by default.

The script never starts Postgres or the feeders (the person starts Postgres on demand on purpose). If DataFeeder (127.0.0.1:8703) or Postgres is down it writes
`FAILED: dependency down (...)` to `~/.analysts/logs/daily_after_close.log`, writes `radar not run: dependency down` to `radar_digest_latest.txt` (the last good digest is
kept in `radar_digest_last_good.txt`), shows a macOS notification and exits non-zero. If only Postgres is down the Registrar nightly pass is skipped and recorded.
The radar JSON of each run goes to `~/.analysts/logs/radar_run_YYYYMMDD.json`, not into the log.

Optional commands the person could run (his decision; none were run):

    # wake the Mac shortly before the cron time (example: 17:25 local, cron at 17:30; adjust to the real cron line)
    sudo pmset repeat wake MTWRF 17:25
    # inspect / remove it
    pmset -g sched
    sudo pmset repeat cancel

A wake only helps while the lid is open or on power with a display or clamshell setup that allows it; a Mac on battery with the lid closed may sleep again before the job ends.

Alternative: a launchd agent, which runs a missed StartCalendarInterval job when the Mac wakes (cron does not). Example `~/Library/LaunchAgents/local.analysts.daily_after_close.plist`:

    <?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
    <plist version="1.0"><dict>
      <key>Label</key><string>local.analysts.daily_after_close</string>
      <key>ProgramArguments</key><array><string>/bin/bash</string><string>/Users/<user>/.analysts/bin/daily_after_close.sh</string></array>
      <key>StartCalendarInterval</key><array>
        <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>17</integer><key>Minute</key><integer>30</integer></dict>
        <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>17</integer><key>Minute</key><integer>30</integer></dict>
        <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>17</integer><key>Minute</key><integer>30</integer></dict>
        <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>17</integer><key>Minute</key><integer>30</integer></dict>
        <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>17</integer><key>Minute</key><integer>30</integer></dict>
      </array>
    </dict></plist>

    launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.analysts.daily_after_close.plist     # enable (and remove the cron line, or it runs twice)
    launchctl bootout  gui/$(id -u) ~/Library/LaunchAgents/local.analysts.daily_after_close.plist      # disable

The radar run is idempotent per (version, as_of) (a second run of the same date is ignored whole), so a double run is harmless but wasteful.

## Scoreboard interval: span gate (min_span_multiple)

Forward windows of neighbouring as_of dates overlap. A moving-block bootstrap needs enough independent windows; with, for example, h=60 and 30 contiguous dates there is
no valid block start, the interval collapses to [m, m] and any positive mean passed. Now an interval is computed only when the span of logged as_of sessions
(last minus first benchmark session index, plus one) is at least K x h; otherwise the scoreboard says `insufficient independent windows (span S sessions < K x h)`
and reports no edge. K is the person's politics: the optional profile key `min_span_multiple` (integer 1..1000). When the key is absent the code uses 10, labelled
"example default 10, not a recommendation"; the key is not added to existing profiles, so their hashes and versions do not change (the adopted v2 hash was re-checked).

Measured on zero-edge simulations (h=20, overlapping h-session sums of daily noise, 150 runs, nominal one-sided level 5%, the criterion "interval lower bound above zero"):

| logged span (sessions) | false edge rate |
| --- | --- |
| 30 (ungated, the old behaviour) | about 45% |
| 100 | about 20% |
| 400 | about 21% |
| 1000 | about 11% |

So K=10 removes the degenerate case but a percentile moving-block interval with few independent windows is still anti-conservative: at span 10 x h the false-edge rate is
roughly 20%, and only a span of around 50 x h approaches double the nominal rate. A person who wants the edge line to be conservative should set a larger K and
treat "interval above zero" as necessary, not sufficient. At the example profile (horizons 20 and 60) K=10 means about 200 and 600 logged sessions before any interval appears.

## Other labels

- The digest column `own-names above 50d (n)` is above/counted of the person's own watchlist names mapped to a sector (the average is the profile's `breadth_average`), not
  constituent breadth; shares are not comparable across sectors with different counts. JSON keys (`breadth`) are unchanged.
- Scoreboard entry is the as_of close, which cannot be traded: results are optimistic by about one session. The computation is unchanged on purpose (changing it would change the experiment).
- `looks`: `runs` counts invocations of `radar run`; a duplicate of an as_of date is ignored and not logged again, so distinct as_of dates are the number of looks that count.
