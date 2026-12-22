#!/usr/bin/env python3
"""Pull every station's records/ to this machine and merge them into one JSON file a day.

For cron on one central machine. stations.txt beside this script names a station a line,
by its ssh target (blank lines and # comments are skipped). stats.py is looked for in
~/Workspace/operator-scripts/rf-stats there; `ssh-target:/another/folder` names another.

Each run, for every station: `stats.py --export` over ssh, so records/ is fresh even with
the board closed, then rsync of records/ into collected/<ssh-target>/. Then each day found
there is rebuilt as consolidated/rf-stats-all-<day>.json: every station's sessions in the
order they were recorded, each with a "station" key in front of what stats.py saved.

A station that fails is reported and the rest still merge; the exit status is then 1.
"""
import glob
import json
import os
import re
import shlex
import subprocess
import sys
from collections import defaultdict

from stats import EXPORT_KEY

HERE = os.path.dirname(os.path.abspath(__file__))
STATIONS_FILE = os.path.join(HERE, "stations.txt")
COLLECTED_DIR = os.path.join(HERE, "collected")
OUT_DIR = os.path.join(HERE, "consolidated")

# BatchMode: cron cannot answer a password prompt, so fail instead of hanging on one.
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
TIMEOUT = 600
# Under the ssh user's home, which is where both ssh and rsync start from. Left without
# a ~ because that is quoted on its way to the station's shell, and so never expanded.
STATION_FOLDER = "Workspace/operator-scripts/rf-stats"
RECORD_NAME = re.compile(r"rf-stats-(.+)-(\d{4}-\d{2}-\d{2})\.json")


def read_stations(path):
    """[(ssh target, folder holding stats.py)] from a stations file."""
    stations = []
    with open(path) as f:
        for line in f:
            line = line.split("#")[0].strip()
            if not line:
                continue
            target, _, folder = line.partition(":")
            if not target:
                raise ValueError("%s: expected an ssh target, got %r" % (path, line))
            folder = (folder or STATION_FOLDER).rstrip("/")
            stations.append((target, folder[2:] if folder.startswith("~/") else folder))
    return stations


def pull(target, folder, dest):
    """Refresh a station's records/ and copy it into dest. Nothing here is ever deleted,
    as records/ itself only ever grows."""
    os.makedirs(dest, exist_ok=True)
    export = subprocess.run(SSH + [target, "python3 %s --export" % shlex.quote(folder + "/stats.py")],
                            timeout=TIMEOUT)
    # Fetched even when the export failed: what the board saved is still worth having.
    subprocess.run(["rsync", "-a", "-e", " ".join(SSH), "%s:%s/records/" % (target, folder), dest + "/"],
                   check=True, timeout=TIMEOUT)
    export.check_returncode()


def merge(collected, out_dir):
    """Rebuild a file per day from every station file under collected/, and return
    (days written, problems). A day with a file that cannot be read keeps the file it
    had, rather than lose that station's sessions from it."""
    by_day = defaultdict(list)
    for path in sorted(glob.glob(os.path.join(collected, "*", "rf-stats-*.json"))):
        name = RECORD_NAME.fullmatch(os.path.basename(path))
        if name:
            by_day[name.group(2)].append((name.group(1), path))
    os.makedirs(out_dir, exist_ok=True)
    problems = []
    # shortcut: every day is rebuilt on every run; skip days whose files are unchanged
    # if a run ever gets slow.
    for day, files in by_day.items():
        rows = {}
        try:
            for station, path in files:
                with open(path) as f:
                    for row in json.load(f):
                        # Keyed as stats.py tells sessions apart, so a station collected
                        # twice (its ssh target renamed, say) is not counted twice.
                        key = row.get("session") or tuple(str(row[k]) for k in EXPORT_KEY)
                        rows.setdefault((station, key), {"station": station, **row})
        except (OSError, ValueError, TypeError, KeyError) as e:
            problems.append("%s: %r" % (path, e))
            continue
        out = os.path.join(out_dir, "rf-stats-all-%s.json" % day)
        with open(out + ".tmp", "w") as f:
            json.dump(sorted(rows.values(), key=lambda r: (r["datetime"], r["station"])),
                      f, ensure_ascii=False, indent=2)
        os.replace(out + ".tmp", out)
    return len(by_day) - len(problems), problems


def main():
    problems = []
    for target, folder in read_stations(STATIONS_FILE):
        try:
            pull(target, folder, os.path.join(COLLECTED_DIR, re.sub(r"[^\w.-]+", "_", target)))
        except (subprocess.SubprocessError, OSError) as e:
            problems.append("%s: %s" % (target, e))
    days, unreadable = merge(COLLECTED_DIR, OUT_DIR)
    for problem in problems + unreadable:
        print("FAILED", problem, file=sys.stderr)
    print("Merged %d day(s) into %s" % (days, OUT_DIR))
    sys.exit(1 if problems or unreadable else 0)


if __name__ == "__main__":
    main()
