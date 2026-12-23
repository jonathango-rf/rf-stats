# rf-stats

`stats.py` — per-operator session counts and times for the RoboForce capture
stations. It runs **on the station PC**, reading sessions straight out of
`/opt/roboforce-core-apps` (`captures*`, `upload`, `successfully_uploaded`).

```
python3 stats.py
```

It is an interactive board and nothing else: there are no command-line options,
and it needs a terminal. Run with options, or piped, it says so and exits.

Stdlib only — no install, no virtualenv. Durations prefer MCAP timestamps,
falling back to `realsense_log.csv` and then head-image count, so a session
missing one source still reports.

The board opens straight on the report, the way it was last left, and re-scans
every 10 seconds, or at once on Enter, which makes it usable as a live progress
board while a station records. The header and TOTAL stay in place while up/down
and PgUp/PgDn scroll the rows between them; left/right pan a table wider than the
window, and `o` changes the row order (name, sessions, time). Sessions whose
`session_meta.json` cannot be read are counted in a line under the table.

Press `s` for one settings page: time (a day, the last 7 days, or all time), data
folder, which `session_meta.json` fields to group by (rows group in the order you
tick them; fields inside nested objects list as `camera_fps.head`), the row order, the Score and Last columns, and the station name.
Settings are saved to `~/.rf-stats.json`.

Every refresh (the 10 second one, Enter, or `w`) saves the sessions behind the
board (same time and data folder) to `records/rf-stats-<station>-<day>.json`, in
the folder `stats.py` lives in (git ignores it). Each day has one file, and a
board spanning several days fills one per day. Saving only ever adds: a session
already in a day's file is skipped, and one since deleted from disk stays. A file
is a list with one object per session:

| Key | From |
|---|---|
| `session` | the session's folder under the Location it was found in |
| `datetime` | when `session_meta.json` was written |
| `task_type`, `operator`, `robot_id` | `task_type`, `operator_name`, `robot_id`; `operator` is `layout.operator` where a session has one, as a UMI take does |
| `duration_s` | the session's duration in seconds, or `null` |
| `metadata` | the whole `session_meta.json` |

A session counts as already saved when its `session` matches one in the file, so
one sitting in two folders is saved once; keep that key as it is if you edit a file
by hand. A row saved before `session` existed is matched on its `datetime`,
`task_type`, `operator` and `robot_id` instead.

## Collecting every station

`collect.py` runs on one central machine and merges every station's `records/`
into one file per day, `collect/consolidated/rf-stats-all-<day>.json`: the same objects,
each with a `station` key in front, in the order they were recorded.

Each also gets `collect/summary/rf-stats-summary-<day>.json`, rebuilt from it on
every run: a list with one object per robot, operator, task and status, across stations.

| Key | From |
|---|---|
| `date` | the day |
| `robot_id`, `operator`, `task` | `robot_id`, `operator`, `task_type`, grouped without regard to case |
| `status` | `good` or `bad` for a `session_meta.json` `status` of `save_good` or `save_bad`; any other status as it is, `unknown` when absent |
| `total_sessions` | how many sessions that is |
| `avg_time_s` | their average `duration_s`, over those that have one, or `null` |

List the stations in `stations.txt` beside it (git ignores it), one ssh target per
line. `stats.py` is expected in `~/Workspace/operator-scripts/rf-stats` on each;
a station that keeps it elsewhere is written `rf@ur3:/another/folder`.

```
rf@ur1
rf@ur2
```

Then run it nightly from cron (`crontab -e`):

```
30 23 * * * cd /path/to/rf-stats && python3 collect.py >> collect.log 2>&1
```

Each run, per station, it runs `python3 stats.py --export` over ssh (what a
refresh of the board saves, for the last 7 days of the station's saved Location,
of `~/Workspace/roboforce-core-apps` and of a UMI laptop's `~/capture`, so the board
need not be open), then rsyncs `records/` into
`collect/collected/<ssh target>/`. A station that is down is logged as `FAILED`, the rest
still merge, and it catches up on a later night. Needs key-based ssh from the
central machine's cron user to each station, `rsync` on both ends, and the ssh
user to be the one whose `~/.rf-station` names the station.

### Adding a station

`setup-station.sh` puts all of that in place on a new station PC. Run it there, as
the user the collector will ssh in as, with the station's Shift Report name:

```
wget -qO- https://raw.githubusercontent.com/jonathango-rf/rf-stats/main/setup-station.sh | bash -s -- UR8
```

It installs what is missing (sshd, `rsync`, `git`, `python3`), starts sshd, lets
the collector's key log in, clones this repo where `collect.py` expects it, saves
the name, and runs the export once. It ends by printing the two commands to run on
the collector: one to trust the station's host key, one to add it to
`stations.txt`. It skips whatever is already done, so it is safe to run again.

The collector's public key is written into the script as `COLLECTOR_KEY`; change
it there if the collector moves to another machine or user.

## Handing numbers to the Shift Report

Press `c` for the day as one pasteable code, so numbers never have to be retyped
into the rf-admin Shift Report. The screen shows a one-line check — station,
date, operator count — then the code as a QR code, with the code text under it.
`c` there copies the text via `pbcopy`, `wl-copy`, `xclip`, or `xsel`.

The code follows the board's time setting: the day shown, or the last day of a
span, since a code stands for one day's report. (All time gives every session,
dated today.)

### Getting the code onto a phone

The clipboard only helps on the station PC. The QR code lets a phone camera pick
the code up off the screen and carry it anywhere — whoever needs the numbers is
rarely sitting at the station.

Scanning it opens the phone's mail app on a draft that is already addressed,
subject-lined with the station and date, and carrying the code in the body —
nothing left but to send it. The address is `CODE_EMAIL` in `stats.py`.

That wrapping is not decoration. A bare code scans as plain text, which iOS
decodes and then throws away — the camera says "no usable data" and leaves
nothing to copy. Phone cameras only act on payloads they recognise, so the code
travels as a mail link:

```
mailto:?subject=UR1%202026-09-09%20station%20stats&body=RF2%3AAg0pAQAD...
```

The QR code is always drawn dark-on-light, whatever the terminal's colours are:
inverted, most phones will not read it. A twelve-operator day needs a window
about 70 columns by 36 rows; below that the board says so rather than showing a
clipped code that would scan as nothing.

### Naming a station once

The first time `c` is pressed on a machine it asks for the station name and
writes it to `~/.rf-station`. Set it to the label the Shift Report uses for that
station and every later code routes itself to the right block. The settings page
(`s`) changes it later.

The name is resolved most-explicit-first:

1. `$RF_STATION` — a one-off override that does **not** overwrite the saved name
2. `~/.rf-station` — what was saved earlier
3. the machine's hostname, as a last resort

If the file can't be written, the name still applies to the run in hand.

The paste box on the other end lives in the rf-admin repo, documented in
`docs/station-stats-code.md`.

### Code format

Codes are `RF2:` followed by base64url over a packed binary body. The earlier
`RF1:` codes spelled the same numbers out as JSON, which ran past a thousand
characters on a busy day — far too dense to scan. RF2 is about five times
shorter and carries exactly the same numbers.

**A station on RF2 needs a Shift Report that understands it**, so deploy the
tracker first. The tracker still accepts `RF1:` codes, so stations can be updated
one at a time.

## Tests

```
python3 -m unittest
```

Stdlib only, like the script. Every fixture is built in a temp folder, so the
tests need neither `data/` nor a station, and never touch `~/.rf-stats.json` or
`~/.rf-station`.

## Fixtures

`data/` holds sample sessions for trying the script out without a station: open
the board, press `s`, and point Location at the `data` folder.

It is gigabytes of recordings, so it is deliberately **not** tracked — clone
this repo and the folder simply will not be there.
