#!/usr/bin/env python3
import base64
import contextlib
import csv
import curses
import glob
import io
import json
import locale
import os
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, date, timedelta
from collections import defaultdict

FPS = 30

CORE_APPS = "/opt/roboforce-core-apps"
LOCAL_CORE_APPS = os.path.expanduser("~/Workspace/roboforce-core-apps")
# Where a UMI laptop's pull_takes.sh copies the Pi's takes: a folder a take, straight in it.
UMI_CAPTURE = os.path.expanduser("~/capture")

MCAP_MAGIC = b"\x89MCAP0\r\n"
MCAP_OP_FOOTER = 0x02
MCAP_OP_MESSAGE_INDEX = 0x07
MCAP_OP_CHUNK_INDEX = 0x08
MCAP_OP_STATISTICS = 0x0B
MCAP_FOOTER_SIZE = 9 + 20  # opcode + length prefix + payload

# Publishers occasionally stamp their first message from a monotonic clock instead of
# system time, leaving a stray ~1e15 log_time (a few days of uptime) among real epoch
# nanoseconds. Such a stamp poisons the summary's message_start_time. Anything below
# this floor (~2001-09-09) cannot be an epoch-ns stamp for a recording made today.
MCAP_CLOCK_FLOOR_NS = 10**18


def mcap_message_index_min(f, offset, floor):
    """Return the smallest log_time >= floor in the MessageIndex record at offset, or None."""
    f.seek(offset)
    op, length = struct.unpack("<BQ", f.read(9))
    if op != MCAP_OP_MESSAGE_INDEX:
        return None
    payload = f.read(length)
    # uint16 channel_id, then a uint32-byte-length-prefixed array of (uint64 log_time, uint64 offset)
    (array_bytes,) = struct.unpack("<I", payload[2:6])
    smallest = None
    for i in range(6, min(6 + array_bytes, len(payload) - 15), 16):
        (log_time,) = struct.unpack("<Q", payload[i:i + 8])
        if log_time >= floor and (smallest is None or log_time < smallest):
            smallest = log_time
    return smallest


def mcap_span(path):
    """Return (start_ns, end_ns) covering an MCAP file's messages, or None.

    Reads only the footer, summary section, and -- when a chunk's start stamp is
    implausible -- that chunk's message indexes, so cost is independent of file size.
    Returns None for any file that is not a complete, non-empty MCAP; callers fall
    back to another duration source. Recordings still being written have no footer.
    """
    try:
        size = os.path.getsize(path)
        if size < 2 * len(MCAP_MAGIC) + MCAP_FOOTER_SIZE:
            return None
        with open(path, "rb") as f:
            if f.read(len(MCAP_MAGIC)) != MCAP_MAGIC:
                return None
            f.seek(-len(MCAP_MAGIC), os.SEEK_END)
            if f.read(len(MCAP_MAGIC)) != MCAP_MAGIC:
                return None

            records_end = size - len(MCAP_MAGIC) - MCAP_FOOTER_SIZE
            f.seek(records_end)
            op, length = struct.unpack("<BQ", f.read(9))
            if op != MCAP_OP_FOOTER or length != 20:
                return None
            summary_start = struct.unpack("<Q", f.read(8))[0]
            if not len(MCAP_MAGIC) <= summary_start < records_end:
                return None

            stats = None
            chunks = []
            f.seek(summary_start)
            while f.tell() < records_end:
                header = f.read(9)
                if len(header) < 9:
                    return None
                op, length = struct.unpack("<BQ", header)
                if op == MCAP_OP_STATISTICS:
                    if length < 42:
                        return None
                    # uint64 message_count, uint16 schema_count, 4x uint32 counts,
                    # then uint64 message_start_time, uint64 message_end_time
                    stats = struct.unpack("<QQ", f.read(42)[26:42])
                    f.seek(length - 42, os.SEEK_CUR)
                elif op == MCAP_OP_CHUNK_INDEX:
                    if length < 36:
                        return None
                    payload = f.read(length)
                    start, end = struct.unpack("<QQ", payload[0:16])
                    # skip chunk_start_offset and chunk_length, then the
                    # uint32-byte-length-prefixed map of channel_id -> message index offset
                    (map_bytes,) = struct.unpack("<I", payload[32:36])
                    index_offsets = [struct.unpack("<HQ", payload[i:i + 10])[1]
                                     for i in range(36, min(36 + map_bytes, len(payload) - 9), 10)]
                    chunks.append((start, end, index_offsets))
                else:
                    f.seek(length, os.SEEK_CUR)

            if stats is None and not chunks:
                return None

            ends = [end for _, end, _ in chunks]
            if stats is not None:
                ends.append(stats[1])
            end = max(ends)

            # Only distrust small stamps when the file is clearly in the epoch domain;
            # a recording stamped entirely from a monotonic clock is self-consistent.
            floor = MCAP_CLOCK_FLOOR_NS if end >= MCAP_CLOCK_FLOOR_NS else 0

            starts = []
            if stats is not None and stats[0] >= floor:
                starts.append(stats[0])
            for start, _, index_offsets in chunks:
                if start >= floor:
                    starts.append(start)
                    continue
                # This chunk holds the bad stamp. Its own message indexes still carry
                # every real log_time, so recover the true start without decompressing.
                recovered = [m for m in (mcap_message_index_min(f, o, floor) for o in index_offsets)
                             if m is not None]
                if recovered:
                    starts.append(min(recovered))

            if not starts:
                return None
            start = min(starts)
            return (start, end) if end > start else None
    except (OSError, struct.error):
        return None

def mcap_duration(session_dir):
    """Return session duration in seconds spanning every MCAP file in the directory, or None."""
    spans = [s for s in (mcap_span(p) for p in sorted(glob.glob(os.path.join(session_dir, "*.mcap")))) if s]
    if not spans:
        return None
    return (max(e for _, e in spans) - min(s for s, _ in spans)) / 1e9

_realsense_cache = {}  # log path -> ((mtime_ns, size), duration)


def realsense_duration(session_dir):
    """Return session duration in seconds from realsense_log.csv timestamps, or None."""
    log_path = os.path.join(session_dir, "realsense_log.csv")
    try:
        st = os.stat(log_path)
    except (OSError, ValueError):
        return None
    # A board left open re-scans every few seconds, and a finished session's log never
    # changes, so a reading holds until the file's size or mtime does.
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _realsense_cache.get(log_path)
    if cached and cached[0] == stamp:
        return cached[1]
    duration = None
    try:
        with open(log_path) as f:
            text = f.read()
            # Reading this file is most of a scan. Splitting on commas takes under half
            # the time of the csv module and yields the same fields unless one is quoted.
            if '"' in text:
                f.seek(0)
                rows = csv.reader(f)
            else:
                rows = (line.split(",") for line in text.split("\n"))
            # The last column of that name, which is the one a dict of the row would keep.
            col = max((i for i, name in enumerate(next(rows, [])) if name == "monotonic_ns"), default=None)
            ns_values = [int(row[col]) for row in rows if col is not None and len(row) > col and row[col]]
        if len(ns_values) >= 2:
            duration = (max(ns_values) - min(ns_values)) / 1e9
    except OSError:
        return None  # possibly passing, so not remembered
    except (KeyError, ValueError):
        pass
    # shortcut: nothing is ever evicted, the lot is dropped past 50k logs; upgrade to an
    # LRU if a board ever runs long enough over enough sessions to notice the re-read.
    if len(_realsense_cache) > 50000:
        _realsense_cache.clear()
    _realsense_cache[log_path] = (stamp, duration)
    return duration


def session_duration(session_dir):
    """Return session duration in seconds, preferring MCAP, then realsense_log.csv, then head image count."""
    for duration in (mcap_duration(session_dir), realsense_duration(session_dir)):
        if duration is not None:
            return duration
    return head_duration(session_dir)

def head_duration(session_dir):
    """Return session duration in seconds from head image count / FPS."""
    count = len(glob.glob(os.path.join(session_dir, "images", "head", "*")))
    return count / FPS if count > 0 else None

def session_score(session_dir):
    """Return the session's numeric score from session_score.json, or None if absent/unreadable."""
    try:
        with open(os.path.join(session_dir, "session_score.json")) as f:
            score = json.load(f).get("score")
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    return float(score)

def largest_inference_dir(parent):
    """Return the inference* dir with the largest trailing number under parent, or None."""
    largest = None
    for d in glob.glob(os.path.join(parent, "inference*")):
        m = re.search(r"(\d+)$", os.path.basename(d))
        if m:
            num = int(m.group(1))
            if largest is None or num > largest[0]:
                largest = (num, d)
    return largest[1] if largest is not None else None

def all_teleop_dirs(parent):
    """Return every teleop* dir under parent, sorted."""
    return sorted(glob.glob(os.path.join(parent, "teleop*")))

def inference_duration(session_dir):
    """Return inference duration in seconds, summing the inference session and its
    sibling teleop* dirs. Each dir prefers MCAP, falling back to head image count."""
    dirs = [session_dir] + all_teleop_dirs(os.path.dirname(session_dir))

    total = None
    for d in dirs:
        duration = mcap_duration(d)
        if duration is None:
            duration = head_duration(d)
        if duration is not None:
            total = duration if total is None else total + duration
    return total

def fmt_seconds(seconds):
    return f"{seconds:.2f}s"

def fmt_minutes(seconds):
    return f"{seconds / 60:.2f}m"

def fmt_clock(seconds):
    """A duration as m:ss, or h:mm:ss past an hour -- to read at a glance off a board."""
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"

def fmt_span(seconds):
    """A total as 12m 05s, or 2h 05m past an hour."""
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02}m" if hours else f"{minutes}m {secs:02}s"

def classify_session(parent):
    """Return [(session_meta.json path, duration function)] for one top-level session dir.

    The function takes the dir that session_meta.json sits in. Reading a duration is
    the slow part of a scan, so it is left to the caller to do once a session is known
    to be wanted.

    Auto-detects which of four shapes `parent` is, from its own contents:
      - normal: a session_meta.json directly under it.
      - inference: inference* dirs alongside teleop* dirs -- only the latest
        (highest-numbered) inference* run is counted, its duration summed
        with the teleop* siblings (a demo + a graded test of it).
      - correction: inference* dirs with no teleop* siblings -- every
        inference* dir counts as its own session, own duration only.
      - teleop-only: a lone teleop* dir with no inference* siblings -- a plain
        demo, counted as its own session. A teleop-only parent holding more
        than one teleop* dir is ambiguous and is skipped.
    """
    direct_meta = os.path.join(parent, "session_meta.json")
    if os.path.exists(direct_meta):
        return [(direct_meta, session_duration)]

    inference_dirs = sorted(glob.glob(os.path.join(parent, "inference*")))
    teleop_dirs = all_teleop_dirs(parent)

    if not inference_dirs:
        if len(teleop_dirs) != 1:
            return []
        meta = os.path.join(teleop_dirs[0], "session_meta.json")
        return [(meta, session_duration)] if os.path.exists(meta) else []

    if teleop_dirs:
        inf_dir = largest_inference_dir(parent)
        meta = os.path.join(inf_dir, "session_meta.json")
        return [(meta, inference_duration)] if os.path.exists(meta) else []

    return [(os.path.join(d, "session_meta.json"), session_duration)
            for d in inference_dirs if os.path.exists(os.path.join(d, "session_meta.json"))]


def event_label(data):
    """Return session_meta.json's event_object as a display label, or None if absent.

    event_object is normally a list of part/task ids (e.g. ["E10"]), sometimes null.
    """
    ev = data.get("event_object")
    if isinstance(ev, list):
        ev = [str(x) for x in ev if x not in (None, "")]
        return "+".join(ev) if ev else None
    if isinstance(ev, str) and ev:
        return ev
    return None


def meta_value(data, field):
    """One session_meta.json field as a row label, or None if absent/empty.

    A dotted field (camera_fps.head) reads inside nested objects. Lists of plain
    values join with "+" like event_object does; a nested object itself
    (layout, camera_fps, ...) can't label a row, so it counts as absent."""
    value = data.get(field)
    if value is None and "." in field:
        value = data
        for part in field.split("."):
            value = value.get(part) if isinstance(value, dict) else None
    if isinstance(value, list):
        value = [str(x) for x in value if x not in (None, "") and not isinstance(x, (dict, list))]
        return "+".join(value) or None
    if value is None or value == "" or isinstance(value, dict):
        return None
    return str(value)


def meta_paths(data, prefix=""):
    """Every field in a session's metadata, with those inside nested objects as a.b."""
    for key, value in data.items():
        if isinstance(value, dict):
            yield from meta_paths(value, f"{prefix}{key}.")
        else:
            yield prefix + key


def scan_meta_fields(dirs, target_date):
    """Return ([(field, sessions_with_it)], session_count) over every session the report
    would count. Fields keep the order they first appear in; sessions from different
    recorders (GELLO, MCAP, ...) carry different fields, so a count below the session
    count marks a field only some sessions have."""
    counts = {}
    total = 0
    for *_, data in iter_sessions(dirs, target_date, durations=False):
        total += 1
        for field in meta_paths(data):
            if meta_value(data, field) is not None:
                counts[field] = counts.get(field, 0) + 1
    return list(counts.items()), total


def iter_sessions(dirs, target_date, durations=True):
    """Yield (session, operator, task_type_or_None, event_label_or_None, duration, score_or_None,
    mtime, meta) for every matching session. session is its folder under the dir it was found
    in, the same wherever a session is moved or copied. score is None unless the session has a session_score.json;
    mtime is session_meta.json's, the same stamp the date filter goes by; meta is the parsed
    session_meta.json. durations=False leaves duration as None, for a caller that only
    reads the metadata."""
    for d in dirs:
        for parent in sorted(glob.glob(os.path.join(d, "*"))):
            for path, duration_of in classify_session(parent):
                session_dir = os.path.dirname(path)
                if os.path.basename(session_dir).endswith("_mpeg"):
                    continue
                try:
                    mtime = os.path.getmtime(path)
                except OSError as e:
                    print(f"Skipping {path}: {e}")
                    continue
                if target_date is not None:
                    # One day, or a (first, last) pair of days to span.
                    first, last = target_date if isinstance(target_date, tuple) else (target_date,) * 2
                    if not first <= date.fromtimestamp(mtime) <= last:
                        continue
                try:
                    with open(path) as f:
                        data = json.load(f)
                except (json.JSONDecodeError, OSError) as e:
                    print(f"Skipping {path}: {e}")
                    continue

                yield (os.path.relpath(session_dir, d),
                       data.get("operator_name", "UNKNOWN"), data.get("task_type") or None,
                       event_label(data), duration_of(session_dir) if durations else None,
                       session_score(session_dir), mtime, data)


RECORDS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "records")


def export_path(name, day):
    """A day's JSON file: records/ beside this script, named for the station and the day."""
    return os.path.join(RECORDS_DIR, "rf-stats-%s-%s.json" % (re.sub(r"[^\w.-]+", "_", name), day))


EXPORT_KEY = ("datetime", "task_type", "operator", "robot_id")


def export_json(dirs, target_date, name):
    """Add the sessions to the JSON files in records/, one file per day they were recorded
    on, and return (added, already there). A file only ever gains sessions: one already
    in it is skipped, and one no longer on disk stays.

    A file is a list with one object per session: its folder, when it was recorded, its
    task_type, operator, robot_id and duration in seconds, then the whole
    session_meta.json. A session is known by its folder, so one sitting in two of the
    dirs is saved once.

    The operator is layout.operator where a session has one, as a UMI take does: the
    name typed for that take, where its operator_name is whoever set the rig up."""
    found = {}
    for session, *_, duration, _, mtime, data in iter_sessions(dirs, target_date):
        # Of a session found twice, the earlier is the original and the later a copy.
        if session not in found or mtime < found[session][0]:
            found[session] = mtime, duration, data
    by_day = defaultdict(list)
    for session, (mtime, duration, data) in found.items():
        moment = datetime.fromtimestamp(mtime)  # the day the date filter files it under
        by_day[moment.date()].append({
            "session": session,
            "datetime": f"{moment:%Y-%m-%d %H:%M:%S}",
            "task_type": meta_value(data, "task_type") or "",
            "operator": meta_value(data, "layout.operator") or meta_value(data, "operator_name") or "",
            "robot_id": meta_value(data, "robot_id") or "",
            "duration_s": None if duration is None else round(duration, 2),
            "metadata": data})
    os.makedirs(RECORDS_DIR, exist_ok=True)

    # shortcut: a copy stamped on a later day than its original is saved again once the
    # original has left the disk; check the other days' files if copies lose their stamps.
    # A row saved before rows carried their folder is known by when, task, who and robot.
    def key(row):
        return tuple(row[k] for k in EXPORT_KEY)

    added = already = 0
    for day, rows in by_day.items():
        path = export_path(name, day)
        try:
            with open(path) as f:
                kept = json.load(f)
        except FileNotFoundError:
            kept = []
        seen = {row["session"] for row in kept if row.get("session")}
        old = {key(row) for row in kept if not row.get("session")}
        new = 0
        for row in sorted(rows, key=key):
            if row["session"] in seen or key(row) in old:
                already += 1
            else:
                seen.add(row["session"])
                kept.append(row)
                new += 1
        if new:
            # Written beside the file and swapped in, so a crash mid-write cannot
            # leave a day's records cut short.
            with open(path + ".tmp", "w") as f:
                json.dump(kept, f, ensure_ascii=False, indent=2)
            os.replace(path + ".tmp", path)
        added += new
    return added, already


def gather_stats(dirs, target_date, level=0, fields=None):
    """Tally session stats at one of four breakdown levels:

      0 -- by operator
      1 -- by operator + task type
      2 -- by operator + task type + event object
      3 -- grouped as level 2; the report adds each row's last session duration

    "-" stands in for a task type or event object a session doesn't carry. Rows group
    case-insensitively, so "Jonathan" and "jonathan" -- or "Tool_Box" and "tool_box" --
    land in the same row; the first spelling seen becomes that row's display label.

    fields, when given, overrides level: rows group by those session_meta.json fields, in
    that order, with "-" for a field a session doesn't carry.

    Only sessions that actually have a score contribute to "scores" -- an unscored session
    is left out of the list entirely rather than counted as a zero."""
    stats = defaultdict(lambda: {"total": 0, "durations": [], "scores": [], "label": None,
                                 "last": None, "last_duration": None})

    for _, operator, task_type, event, duration, score, mtime, data in iter_sessions(dirs, target_date):
        if fields:
            label = tuple(meta_value(data, f) or "-" for f in fields)
        else:
            label = (operator,)
            if level >= 1:
                label += (task_type or "-",)
            if level >= 2:
                label += (event or "-",)

        s = stats[tuple(p.lower() for p in label)]
        if s["label"] is None:
            s["label"] = label
        s["total"] += 1
        if duration is not None:
            s["durations"].append(duration)
        if score is not None:
            s["scores"].append(score)
        if s["last"] is None or mtime > s["last"]:
            s["last"] = mtime
            s["last_duration"] = duration

    return stats


def fmt_score(scores):
    """Average of the scores that exist. Sessions with no score never reach this list,
    so they are excluded from the average rather than pulling it toward zero."""
    return f"{sum(scores) / len(scores):.2f}" if scores else "-"


# Row orders a report can take, as sort keys over (grouping key, row) pairs. The
# grouping key breaks ties, so an order never depends on the order sessions were read in.
SORTS = {
    "name": lambda item: item[0],
    "sessions": lambda item: (-item[1]["total"], item[0]),
    "time": lambda item: (-sum(item[1]["durations"]), item[0]),
}


def format_report(stats, filter_desc=None, level=0, fields=None, score=None, last=None,
                  sort="name", human=False):
    """Render a stats report as a list of lines, for printing or for curses.

    level mirrors gather_stats: 0 shows operators only, 1 adds a Task column, 2 adds
    Event as well. Score rides along from level 1 up, and level 3 adds Last,
    the duration of the newest session in each row. fields, as in gather_stats,
    replaces those key columns with one per field and always shows Score and
    Last. score/last, when given, force those two columns on or off. Rows sort by
    their grouping key (already lowercased), so ordering ignores case too; sort names
    another of SORTS to order them by instead. human writes durations as 0:33 and
    12m 05s rather than 33.30s and 12.08m.
    """
    lines = [f"Report generated: {datetime.now():%Y-%m-%d %H:%M:%S}"]
    if filter_desc:
        lines.append(f"Filtered to: {filter_desc}")
    lines.append("")

    if not stats:
        lines.append("No session_meta.json files found.")
        return lines

    if fields:
        keys = list(fields)
    else:
        keys = ["Operator", "Task", "Event"][:min(level, 2) + 1]
    show_score = (bool(fields) or level >= 1) if score is None else score
    show_last = (bool(fields) or level >= 3) if last is None else last

    labels = [s["label"] for s in stats.values()]
    key_ws = [max(len(k), *(len(l[i]) for l in labels)) for i, k in enumerate(keys)]
    key_ws[0] = max(key_ws[0], len("TOTAL"))

    avg_w, data_w, score_w, last_w = 10, 10, 6, 10
    fmt_each, fmt_sum = (fmt_clock, fmt_span) if human else (fmt_seconds, fmt_minutes)

    def row(key, total, avg, data, score, last=""):
        cols = "  ".join(f"{k:<{w}}" for k, w in zip(key, key_ws))
        cols += f"  {total:>6}  {avg:>{avg_w}}  {data:>{data_w}}"
        if show_score:
            cols += f"  {score:>{score_w}}"
        if show_last:
            cols += f"  {last:>{last_w}}"
        return cols

    def duration_cols(durations):
        if not durations:
            return "-", "-"
        return fmt_each(sum(durations) / len(durations)), fmt_sum(sum(durations))

    def last_col(duration):
        return fmt_each(duration) if duration is not None else "-"

    header = row(keys, "#", "Avg", "Total", "Score", "Last")
    lines.append(header)
    lines.append("-" * len(header))

    for _, s in sorted(stats.items(), key=SORTS[sort]):
        lines.append(row(s["label"], s["total"], *duration_cols(s["durations"]),
                         fmt_score(s["scores"]), last_col(s["last_duration"])))

    total_avg_str, total_data_str = duration_cols([d for s in stats.values() for d in s["durations"]])
    all_scores = [x for s in stats.values() for x in s["scores"]]

    lines.append("-" * len(header))
    lines.append(row(["TOTAL"] + [""] * (len(keys) - 1), sum(s["total"] for s in stats.values()),
                     total_avg_str, total_data_str, fmt_score(all_scores),
                     last_col(max(stats.values(), key=lambda s: s["last"])["last_duration"])))
    return lines


# ---- Shift Report interchange code ----
#
# The Shift Report tracker (rf-admin) takes a station's numbers as one pasteable
# line instead of hand-typed cells. The code screen (c) shows that line; the tracker's
# "Paste stats code" box decodes it and fills the station in.

# The station type a code lands on in the tracker. Only GELLO runs are emitted for
# now; the field stays in the payload because the tracker routes on it.
CODE_MODE = "gello"

# A station's name is typed once and remembered here, so later runs -- and the
# people running them -- never have to know it.
STATION_FILE = os.path.expanduser("~/.rf-station")


def read_station_name():
    """The station name saved on this machine, or None if never set."""
    try:
        with open(STATION_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


def save_station_name(name):
    """Remember a station name for later runs. Returns the path written, or None.

    A read-only home or full disk is not worth failing a report over -- the name
    still applies to the run in hand, it just will not be there next time.
    """
    name = (name or "").strip()
    if not name:
        return None
    try:
        with open(STATION_FILE, "w") as f:
            f.write(name + "\n")
    except OSError:
        return None
    return STATION_FILE


def station_name():
    """Resolve the station name, most explicit source first.

    RF_STATION beats the saved file, which beats the hostname.
    The hostname is only ever a last resort: it is stable but rarely the label the
    Shift Report knows the station by.
    """
    for candidate in (os.environ.get("RF_STATION"), read_station_name()):
        if candidate and candidate.strip():
            return candidate.strip()
    return socket.gethostname()


def code_ops(stats):
    """Per-operator rows for a code payload, from level-0 stats.

    Durations are optional: an operator whose sessions all lack a readable
    duration gets a session count and empty time fields rather than a zero,
    matching how the report renders "-" for them.
    """
    ops = []
    for key in sorted(stats):
        s = stats[key]
        durations = s["durations"]
        op = {"n": s["label"][0], "sessions": s["total"]}
        if durations:
            op["avgSec"] = round(sum(durations) / len(durations), 2)
            op["totalMin"] = round(sum(durations) / 60, 2)
        ops.append(op)
    return ops


def build_code_payload(stats, target_date, host):
    """The tracker's import envelope, carrying this one station's run.

    Shaped as a list of stations even though a run only ever produces one, so a
    single code and a combined multi-station code decode through the same path.
    """
    return {
        "v": 1,
        "type": "shift-import",
        "date": (target_date or date.today()).isoformat(),
        "stations": [{"mode": CODE_MODE, "host": host, "ops": code_ops(stats)}],
    }


# A code goes on screen as a QR for phones to scan, and RF1's JSON is far too long to
# make a scannable one -- a busy day runs past 1000 characters. RF2 carries the same
# payload packed as binary, about five times shorter, because a JSON code is mostly
# field names repeated once per operator and numbers spelled out as text.
CODE_PREFIX_V2 = "RF2:"
RF2_VERSION = 2

# Dates pack into 16 bits as (year - 2020, month, day). Years run to 2147.
RF2_EPOCH_YEAR = 2020

# Station modes in the order the mode byte numbers them. The tracker routes on this,
# so the order is part of the format -- append to it, never reorder.
CODE_MODES = ["gello", "inference"]


def pack_varint(n):
    """LEB128: seven bits per byte, high bit set while more bytes follow."""
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def pack_text(s):
    """A UTF-8 string behind a one-byte length.

    Operator and station names are short, but the length is one byte, so an
    absurd name is truncated rather than corrupting every field after it. The cut
    backs off a byte at a time so it never lands mid-character.
    """
    raw = s.encode("utf-8")[:255]
    while raw:
        try:
            raw.decode("utf-8")
            break
        except UnicodeDecodeError:
            raw = raw[:-1]
    return bytes([len(raw)]) + raw


def encode_code_rf2(payload):
    """Encode a payload as RF2: + unpadded base64url over a packed binary body.

    Takes the payload build_code_payload returns. Nothing is dropped or rounded away:
    avgSec and totalMin are both carried, in hundredths, so the tracker shows the
    same numbers the table does.
    """
    year, month, day = (int(part) for part in payload["date"].split("-"))
    out = bytearray([RF2_VERSION])
    out += ((max(year - RF2_EPOCH_YEAR, 0) << 9) | (month << 5) | day).to_bytes(2, "big")
    out.append(len(payload["stations"]))
    for station in payload["stations"]:
        mode = station.get("mode", CODE_MODE)
        out.append(CODE_MODES.index(mode) if mode in CODE_MODES else 0)
        out += pack_text(str(station.get("host", "")))
        ops = station["ops"]
        out += pack_varint(len(ops))
        for op in ops:
            out += pack_text(str(op["n"]))
            out += pack_varint(op["sessions"])
            # A zero avgSec marks an operator whose sessions had no readable duration.
            # A session that has one can never average zero, so no flag byte is needed.
            if "avgSec" in op:
                out += pack_varint(round(op["avgSec"] * 100))
                out += pack_varint(round(op["totalMin"] * 100))
            else:
                out += pack_varint(0)
    return CODE_PREFIX_V2 + base64.urlsafe_b64encode(bytes(out)).decode("ascii").rstrip("=")


def code_summary(payload):
    """One-line human check of what a code holds, so it can be confirmed before pasting."""
    station = payload["stations"][0]
    return f"{station['host']}  {payload['date']}  {len(station['ops'])} operator(s)"


CLIPBOARD_COMMANDS = [
    ["pbcopy"],
    ["wl-copy"],
    ["xclip", "-selection", "clipboard"],
    ["xsel", "--clipboard", "--input"],
]


def copy_to_clipboard(text):
    """Put text on the system clipboard, returning the tool that took it or None.

    Station PCs vary (Wayland, X11, macOS) and may have none of these installed,
    so every failure is soft -- the code is always shown on screen as well.
    """
    for cmd in CLIPBOARD_COMMANDS:
        try:
            proc = subprocess.run(cmd, input=text.encode("utf-8"),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, ValueError):
            continue
        if proc.returncode == 0:
            return cmd[0]
    return None


# ---- QR codes (byte mode, error correction level M) ----
#
# Enough of ISO/IEC 18004 to put a code on screen for a phone to scan, and no more:
# byte mode only, one correction level, versions 1-15. That holds 412 characters,
# well past the longest day an RF2 code describes. Stdlib only, so a station PC
# needs nothing installed.

QR_MAX_VERSION = 15
QR_ECC_FORMAT_BITS = 0b00  # level M, as the format information spells it

# Per version: error correction codewords per block, then (block count, data
# codewords per block) for each group.
QR_BLOCKS = {
    1: (10, [(1, 16)]),
    2: (16, [(1, 28)]),
    3: (26, [(1, 44)]),
    4: (18, [(2, 32)]),
    5: (24, [(2, 43)]),
    6: (16, [(4, 27)]),
    7: (18, [(4, 31)]),
    8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]),
    10: (26, [(4, 43), (1, 44)]),
    11: (30, [(1, 50), (4, 51)]),
    12: (22, [(6, 36), (2, 37)]),
    13: (22, [(8, 37), (1, 38)]),
    14: (24, [(4, 40), (5, 41)]),
    15: (24, [(5, 41), (5, 42)]),
}

# Row/column centres of the alignment patterns. Every pairing is used except the
# three that would sit on a finder pattern.
QR_ALIGNMENT = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
    7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50],
    11: [6, 30, 54], 12: [6, 32, 58], 13: [6, 34, 62], 14: [6, 26, 46, 66],
    15: [6, 26, 48, 70],
}

# log/antilog tables for GF(256) with primitive polynomial 0x11D, which is what
# Reed-Solomon coding over QR codewords is defined on.
QR_EXP = [0] * 512
QR_LOG = [0] * 256


def _qr_build_tables():
    x = 1
    for i in range(255):
        QR_EXP[i] = x
        QR_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        QR_EXP[i] = QR_EXP[i - 255]


_qr_build_tables()


def qr_mul(a, b):
    """Multiply two GF(256) elements."""
    if a == 0 or b == 0:
        return 0
    return QR_EXP[QR_LOG[a] + QR_LOG[b]]


def qr_generator_poly(degree):
    """The Reed-Solomon generator polynomial, highest power first."""
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= qr_mul(coef, QR_EXP[i])
        poly = nxt
    return poly


def qr_ec_codewords(data, degree):
    """The error correction codewords for one block: polynomial division remainder."""
    gen = qr_generator_poly(degree)
    rem = list(data) + [0] * degree
    for i in range(len(data)):
        coef = rem[i]
        if coef:
            for j, g in enumerate(gen):
                rem[i + j] ^= qr_mul(g, coef)
    return rem[len(data):]


def qr_count_bits(version):
    """Width of the character count field. Byte mode widens it past version 9."""
    return 8 if version < 10 else 16


def qr_data_codewords(version):
    return sum(count * size for count, size in QR_BLOCKS[version][1])


def qr_capacity(version):
    """How many bytes a version holds in byte mode, after mode and count fields."""
    return (qr_data_codewords(version) * 8 - 4 - qr_count_bits(version)) // 8


def qr_smallest_version(length):
    """The smallest version that fits length bytes, or None if nothing does."""
    for version in range(1, QR_MAX_VERSION + 1):
        if length <= qr_capacity(version):
            return version
    return None


def qr_payload_codewords(raw, version):
    """Mode, length, data, terminator and padding, as data codewords."""
    bits = []

    def put(value, width):
        for i in range(width - 1, -1, -1):
            bits.append((value >> i) & 1)

    put(0b0100, 4)  # byte mode
    put(len(raw), qr_count_bits(version))
    for byte in raw:
        put(byte, 8)

    total = qr_data_codewords(version)
    put(0, min(4, total * 8 - len(bits)))  # terminator, truncated if it will not fit
    while len(bits) % 8:
        bits.append(0)

    codewords = [int("".join(str(b) for b in bits[i:i + 8]), 2)
                 for i in range(0, len(bits), 8)]
    # The spec's fixed filler, alternating until the version is full.
    pad = (0xEC, 0x11)
    return codewords + [pad[i % 2] for i in range(total - len(codewords))]


def qr_final_codewords(raw, version):
    """Data and error correction codewords, interleaved the way the spec orders them."""
    ec_per_block, groups = QR_BLOCKS[version]
    data = qr_payload_codewords(raw, version)

    blocks, pos = [], 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(data[pos:pos + size])
            pos += size
    ec_blocks = [qr_ec_codewords(block, ec_per_block) for block in blocks]

    out = []
    for i in range(max(len(b) for b in blocks)):
        out += [b[i] for b in blocks if i < len(b)]
    for i in range(ec_per_block):
        out += [b[i] for b in ec_blocks]
    return out


# The eight mask patterns, by number. A mask is XORed over the data modules only;
# whichever scores best under qr_penalty wins, and its number goes in the format bits.
QR_MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


def qr_function_patterns(version):
    """The fixed patterns for a version: (modules, reserved), both size x size.

    reserved marks every module the data must skip -- finders, timing, alignment,
    the dark module, and the areas format and version information land in later.
    """
    size = version * 4 + 17
    modules = [[0] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def block(top, left, height, width, fill=None):
        for r in range(top, top + height):
            for c in range(left, left + width):
                if 0 <= r < size and 0 <= c < size:
                    reserved[r][c] = True
                    if fill is not None:
                        modules[r][c] = fill(r - top, c - left)

    def finder(top, left):
        ring = lambda r, c: int(r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4))
        block(top, left, 7, 7, ring)
        # Separators: the one-module light border around each finder.
        for r in range(top - 1, top + 8):
            for c in range(left - 1, left + 8):
                if 0 <= r < size and 0 <= c < size and not reserved[r][c]:
                    reserved[r][c] = True
                    modules[r][c] = 0

    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)

    # Timing patterns, running between the finders on row 6 and column 6.
    for i in range(8, size - 8):
        modules[6][i] = modules[i][6] = int(i % 2 == 0)
        reserved[6][i] = reserved[i][6] = True

    # Alignment patterns, at every pairing of centres that clears the finders.
    centres = QR_ALIGNMENT[version]
    for r in centres:
        for c in centres:
            if (r, c) in ((6, 6), (6, size - 7), (size - 7, 6)):
                continue
            block(r - 2, c - 2, 5, 5,
                  lambda dr, dc: int(dr in (0, 4) or dc in (0, 4) or (dr == 2 and dc == 2)))

    # The dark module, always set, always in the same place.
    modules[size - 8][8] = 1
    reserved[size - 8][8] = True

    # Format information, in two copies. Reserved now, written once a mask is chosen.
    for i in range(9):
        for r, c in ((8, i), (i, 8)):
            if 0 <= r < size and 0 <= c < size:
                reserved[r][c] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    # Version information, from version 7 up: two 6x3 blocks by the top-right and
    # bottom-left finders.
    if version >= 7:
        bits = qr_version_bits(version)
        for i in range(18):
            bit = (bits >> i) & 1
            r, c = i // 3, size - 11 + i % 3
            modules[r][c] = bit
            reserved[r][c] = True
            modules[c][r] = bit
            reserved[c][r] = True

    return modules, reserved


def qr_version_bits(version):
    """18-bit version information: the version number plus its BCH(18,6) remainder."""
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ (0x1F25 * ((rem >> 11) & 1))
    return (version << 12) | rem


def qr_format_bits(mask):
    """15-bit format information: level and mask, BCH(15,5) coded, then masked."""
    data = (QR_ECC_FORMAT_BITS << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ (0x537 * ((rem >> 9) & 1))
    return ((data << 10) | rem) ^ 0x5412


def qr_place_data(modules, reserved, codewords):
    """Walk the codeword bits into the matrix: column pairs, right to left, zigzagging."""
    size = len(modules)
    bits = [(cw >> i) & 1 for cw in codewords for i in range(7, -1, -1)]
    idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:  # the vertical timing pattern is not a data column
            col -= 1
        for row in (range(size - 1, -1, -1) if upward else range(size)):
            for c in (col, col - 1):
                if not reserved[row][c]:
                    modules[row][c] = bits[idx] if idx < len(bits) else 0
                    idx += 1
        upward = not upward
        col -= 2


def qr_place_format(modules, mask):
    """Write both copies of the format information for a chosen mask."""
    size = len(modules)
    bits = qr_format_bits(mask)
    for i in range(15):
        # Format information reads most significant bit first, unlike the version
        # information below it, which reads least significant bit first.
        bit = (bits >> (14 - i)) & 1
        if i < 6:
            modules[8][i] = bit
        elif i < 8:
            modules[8][i + 1] = bit
        elif i == 8:
            modules[7][8] = bit
        else:
            modules[14 - i][8] = bit
        if i < 7:
            modules[size - 1 - i][8] = bit
        else:
            modules[8][size - 15 + i] = bit


def qr_penalty(modules):
    """Score a masked matrix by the spec's four rules. Lower is better."""
    size = len(modules)
    score = 0

    # Rule 1: runs of five or more same-coloured modules in a row or column.
    for line in list(modules) + [list(col) for col in zip(*modules)]:
        run = 1
        for i in range(1, size):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2

    # Rule 2: every 2x2 block of one colour.
    for r in range(size - 1):
        for c in range(size - 1):
            if modules[r][c] == modules[r][c + 1] == modules[r + 1][c] == modules[r + 1][c + 1]:
                score += 3

    # Rule 3: the finder-like 1:1:3:1:1 pattern with four light modules beside it,
    # which a scanner could mistake for a real finder.
    a = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    b = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for line in list(modules) + [list(col) for col in zip(*modules)]:
        for i in range(size - 10):
            if line[i:i + 11] in (a, b):
                score += 40

    # Rule 4: how far the dark proportion strays from half.
    dark = sum(sum(row) for row in modules)
    score += 10 * int(abs(dark * 100 / (size * size) - 50) / 5)
    return score


def qr_matrix(text):
    """Build the finished module matrix for text, as rows of 0/1. 1 is dark.

    Raises ValueError when the text is longer than version 15 holds.
    """
    raw = text.encode("utf-8")
    version = qr_smallest_version(len(raw))
    if version is None:
        raise ValueError(f"{len(raw)} bytes is too long for a version {QR_MAX_VERSION} QR code "
                         f"(limit {qr_capacity(QR_MAX_VERSION)})")
    codewords = qr_final_codewords(raw, version)

    best = None
    for mask in range(8):
        modules, reserved = qr_function_patterns(version)
        qr_place_data(modules, reserved, codewords)
        for r in range(len(modules)):
            for c in range(len(modules)):
                if not reserved[r][c] and QR_MASKS[mask](r, c):
                    modules[r][c] ^= 1
        qr_place_format(modules, mask)
        penalty = qr_penalty(modules)
        if best is None or penalty < best[0]:
            best = (penalty, modules)
    return best[1]


# Two module rows per text row, so modules come out square instead of twice as tall
# as they are wide. Index is (top dark, bottom dark).
QR_HALF_BLOCKS = {(0, 0): " ", (1, 0): "▀", (0, 1): "▄", (1, 1): "█"}

QR_QUIET_ZONE = 4


def qr_cells(text):
    """The QR code, quiet zone included, as rows of (top, bottom) module pairs -- one
    terminal cell holds two module rows, since a cell is about twice as tall as wide."""
    matrix = qr_matrix(text)
    size = len(matrix)
    width = size + 2 * QR_QUIET_ZONE
    blank = [0] * width
    rows = ([blank] * QR_QUIET_ZONE
            + [[0] * QR_QUIET_ZONE + row + [0] * QR_QUIET_ZONE for row in matrix]
            + [blank] * QR_QUIET_ZONE)
    if len(rows) % 2:
        rows.append(blank)
    return [[(rows[i][c], rows[i + 1][c]) for c in range(width)] for i in range(0, len(rows), 2)]


# Where a scanned QR code addresses its draft.
CODE_EMAIL = "jonathan.g@roboforce.ai"


def code_subject(payload):
    """A subject line for the QR code's draft, so the mail is identifiable in a list."""
    station = payload["stations"][0]
    return f"{station['host']} {payload['date']} station stats"


def mailto_uri(code, address=CODE_EMAIL, subject=""):
    """A mail-composing link, for a QR code a phone camera will actually act on.

    A bare code scans as plain text, which iOS decodes and then discards -- the camera
    says "no usable data" and there is nothing left to copy. Wrapped like this it opens
    the mail app with the code already in the body instead.

    The subject is optional, and so is the address -- passing an empty one leaves the
    draft for a recipient to be chosen on the phone.
    """
    fields = ""
    if subject:
        fields += f"subject={urllib.parse.quote(subject, safe='')}&"
    fields += f"body={urllib.parse.quote(code, safe='')}"
    return f"mailto:{urllib.parse.quote(address, safe='@')}?{fields}"


def capture_dirs(root):
    """Every captures* dir under root -- captures, captures2, captures_old, ..."""
    return sorted(d for d in glob.glob(os.path.join(root, "captures*")) if os.path.isdir(d))


def upload_dirs(root):
    return [os.path.join(root, "upload"), os.path.join(root, "successfully_uploaded")]


def all_dirs(root):
    return capture_dirs(root) + upload_dirs(root)


def dirs_for(scope):
    """Resolve a Location setting to a list of root dirs to scan.

    None (the default) scans everything under CORE_APPS; "captures" or "upload"
    select one part of it; "local" scans everything under the dev-machine copy at
    LOCAL_CORE_APPS; anything else is treated as a custom folder path. Roots that
    don't exist are harmless -- they simply contribute no sessions.
    """
    if scope is None:
        return all_dirs(CORE_APPS)
    if scope == "captures":
        return capture_dirs(CORE_APPS)
    if scope == "upload":
        return upload_dirs(CORE_APPS)
    if scope == "local":
        return all_dirs(LOCAL_CORE_APPS)
    # A parent folder (one holding captures*/upload/successfully_uploaded) reads those.
    found = [d for d in all_dirs(scope) if os.path.isdir(d)]
    return found or [scope]


def location_desc(dirs):
    """The folders a scan reads, as one line: parent (names) when they share a parent."""
    found = [d for d in dirs if os.path.isdir(d)] or dirs
    parents = {os.path.dirname(d) for d in found}
    if len(found) > 1 and len(parents) == 1:
        return f"{parents.pop()} ({', '.join(os.path.basename(d) for d in found)})"
    return ", ".join(found)


# ---- interactive TUI (stdlib curses, no install required) ----

def _addstr(stdscr, y, x, s, attr=curses.A_NORMAL):
    try:
        stdscr.addstr(y, x, s, attr)
    except curses.error:
        pass  # window too small for this line; skip rather than crash


# Colour pairs, set up by init_colors. The QR code keeps its own black-on-white pair;
# the rest draw on the terminal's own background, so dark and light themes both work.
QR_COLOR_PAIR = 1      # black on white
QR_INVERSE_PAIR = 5    # white on black
ACCENT_PAIR = 2  # keys, titles, values, the selected row
GOOD_PAIR = 3    # ticked boxes and fields, totals, the code summary
WARN_PAIR = 4    # nothing found, window too small


def init_colors():
    if not curses.has_colors():
        return
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    # Bright white where the terminal has it: plain white is often a light grey.
    white = 15 if curses.COLORS >= 16 else curses.COLOR_WHITE
    curses.init_pair(QR_COLOR_PAIR, curses.COLOR_BLACK, white)
    curses.init_pair(QR_INVERSE_PAIR, white, curses.COLOR_BLACK)
    curses.init_pair(ACCENT_PAIR, curses.COLOR_CYAN, bg)
    curses.init_pair(GOOD_PAIR, curses.COLOR_GREEN, bg)
    curses.init_pair(WARN_PAIR, curses.COLOR_YELLOW, bg)


def color(pair, extra=curses.A_NORMAL):
    """A colour pair's attribute plus extra, or just extra on a terminal without colour."""
    return (curses.color_pair(pair) if curses.has_colors() else curses.A_NORMAL) | extra


def draw_segments(stdscr, y, x, segments, width):
    """Draw [(text, attr)] left to right from x, trimmed to width columns in all."""
    end = x + width
    for text, attr in segments:
        text = text[:max(end - x, 0)]
        if text:
            _addstr(stdscr, y, x, text, attr)
            x += len(text)


def draw_guide(stdscr, y, guide):
    """Draw a key guide like "c copy   q back": each key in the accent colour, what
    it does dimmed."""
    segments = []
    for i, part in enumerate(guide.split("   ")):
        key, _, action = part.partition(" ")
        if i:
            segments.append(("   ", curses.A_NORMAL))
        segments.append((key, color(ACCENT_PAIR, curses.A_BOLD)))
        if action:
            segments.append((" " + action, curses.A_DIM))
    draw_segments(stdscr, y, 2, segments, max(stdscr.getmaxyx()[1] - 4, 0))


def key_char(key):
    """Lowercased character for a keypress, or "" for keys that aren't characters.
    Lets V/Q/S/J/K work the same as v/q/s/j/k, e.g. with caps lock on."""
    try:
        return chr(key).lower()
    except ValueError:
        return ""


def curses_menu(stdscr, title, options, subtitle=None, default_index=0,
                footer="up/down move   enter select   q cancel"):
    """Arrow-key menu. Returns the selected index, or None if the user quit (q/Esc).
    An option is a string, or a list of (text, attr) segments to colour parts of it."""
    curses.curs_set(0)
    idx = default_index if 0 <= default_index < len(options) else 0
    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        draw_guide(stdscr, 0, footer)
        _addstr(stdscr, 1, 2, title, color(ACCENT_PAIR, curses.A_BOLD))
        base_row = 3
        if subtitle:
            max_w = max(w - 4, 0)
            # Long subtitles (e.g. a deep folder path) are trimmed from the left so the
            # most relevant part -- the tail -- stays visible instead of the root.
            sub = "..." + subtitle[-(max_w - 3):] if len(subtitle) > max_w > 3 else subtitle
            _addstr(stdscr, 2, 2, sub[:max_w], curses.A_DIM)
            base_row = 4
        for i, opt in enumerate(options):
            row = base_row + i
            if row >= h:
                break
            segments = [(opt, curses.A_NORMAL)] if isinstance(opt, str) else opt
            if i == idx:
                text = "> " + "".join(t for t, _ in segments)
                segments = [(text, color(ACCENT_PAIR, curses.A_BOLD | curses.A_REVERSE))]
            else:
                segments = [("  ", curses.A_NORMAL)] + segments
            draw_segments(stdscr, row, 2, segments, max(w - 4, 0))
        stdscr.refresh()

        key = stdscr.getch()
        ch = key_char(key)
        if key == curses.KEY_UP or ch == "k":
            idx = (idx - 1) % len(options)
        elif key == curses.KEY_DOWN or ch == "j":
            idx = (idx + 1) % len(options)
        elif key in (curses.KEY_ENTER, 10, 13):
            return idx
        elif key == 27 or ch == "q":
            return None
        elif "1" <= ch <= "9" and int(ch) - 1 < len(options):
            return int(ch) - 1


def curses_prompt_str(stdscr, prompt, default="", width=200):
    """Ask for a line of text. Returns default on empty input."""
    curses.echo()
    curses.curs_set(1)
    stdscr.erase()
    _addstr(stdscr, 2, 2, prompt, color(ACCENT_PAIR, curses.A_BOLD))
    _addstr(stdscr, 4, 2, "> ", color(ACCENT_PAIR))
    stdscr.refresh()
    try:
        raw = stdscr.getstr(4, 4, width).decode().strip()
    except (curses.error, UnicodeDecodeError):
        raw = ""
    curses.noecho()
    curses.curs_set(0)
    return raw or default


def curses_prompt_int(stdscr, prompt, default=0):
    """Ask for a whole number. Returns default on empty/invalid input."""
    raw = curses_prompt_str(stdscr, prompt)
    try:
        return int(raw)
    except ValueError:
        return default


def curses_browse_dir(stdscr, start):
    """Arrow-key folder browser rooted at `start`. Returns the chosen absolute
    path, or None if the user cancelled (q/Esc) at any point."""
    current = os.path.abspath(start) if os.path.isdir(start) else os.path.abspath(os.sep)
    while True:
        try:
            subdirs = sorted(e.name for e in os.scandir(current)
                              if e.is_dir(follow_symlinks=True) and not e.name.startswith("."))
        except OSError:
            subdirs = []

        options = ["[ use this folder ]"]
        if os.path.dirname(current) != current:
            options.append("..")
        options.extend(subdirs)
        options.append("Type a path manually...")

        choice = curses_menu(stdscr, "robo-stats", options, subtitle=f"Folder: {current}")
        if choice is None:
            return None
        picked = options[choice]

        if picked == "[ use this folder ]":
            return current
        if picked == "Type a path manually...":
            typed = curses_prompt_str(stdscr, "Folder path:", default=current)
            if os.path.isdir(typed):
                current = os.path.abspath(typed)
            # invalid path: redisplay the browser at the same spot
        elif picked == "..":
            current = os.path.dirname(current)
        else:
            current = os.path.join(current, picked)


def curses_pick_fields(stdscr, fields, total, chosen):
    """Checklist of session_meta.json fields to group the report by.

    fields is [(name, sessions_with_it)] from scan_meta_fields. Enter ticks a field and
    numbers it in tick order -- the order rows group by; unticking renumbers the rest.
    Enter on the "[ apply ]" row at the top returns the ordered field list ([] for the
    preset breakdowns); q/Esc returns None.
    """
    curses.curs_set(0)
    picked = list(chosen)
    # A field ticked earlier but absent from this scan stays listed so it can be unticked.
    fields = list(fields) + [(f, 0) for f in picked if f not in dict(fields)]
    if not fields:
        fields = [("operator_name", 0)]
    rows = [None] + fields  # None is the apply row
    idx, top = 1, 0
    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        width = max(w - 4, 0)
        draw_guide(stdscr, 0, "enter tick (or apply)   x clear   q cancel")
        _addstr(stdscr, 1, 2, "robo-stats", color(ACCENT_PAIR, curses.A_BOLD))
        _addstr(stdscr, 2, 2, f"Group by which fields? ({total} sessions scanned; "
                              "numbers are grouping order)"[:width], curses.A_DIM)
        visible = max(h - 4, 1)
        top = min(max(top, idx - visible + 1), idx)
        for i in range(top, min(top + visible, len(rows))):
            if rows[i] is None:
                line = f"[ apply ({len(picked)} ticked) ]"
                attr = color(ACCENT_PAIR, curses.A_BOLD)
            else:
                name, count = rows[i]
                mark = f"[{picked.index(name) + 1:>2}]" if name in picked else "[  ]"
                line = f"{mark} {name}  ({count}/{total})"
                if name in picked:
                    attr = color(GOOD_PAIR, curses.A_BOLD)
                elif count < total:
                    attr = curses.A_DIM
                else:
                    attr = curses.A_NORMAL
            if i == idx:
                attr = color(ACCENT_PAIR, curses.A_BOLD | curses.A_REVERSE)
            _addstr(stdscr, 4 + i - top, 2, line[:width], attr)
        stdscr.refresh()

        key = stdscr.getch()
        ch = key_char(key)
        if key == curses.KEY_UP or ch == "k":
            idx = (idx - 1) % len(rows)
        elif key == curses.KEY_DOWN or ch == "j":
            idx = (idx + 1) % len(rows)
        elif key in (curses.KEY_ENTER, 10, 13, ord(" ")):
            if rows[idx] is None:
                return picked
            name = rows[idx][0]
            if name in picked:
                picked.remove(name)
            else:
                picked.append(name)
        elif ch == "x":
            picked = []
        elif key == 27 or ch == "q":
            return None


def default_browse_start():
    """Where the folder browser opens: ~/Workspace, else home."""
    workspace = os.path.expanduser("~/Workspace")
    return workspace if os.path.isdir(workspace) else os.path.expanduser("~")


# Stands in for "the user backed out" where None is itself a valid answer (all time,
# everything).
CANCELLED = object()

# The When? presets, as (days_ago, days): the day a filter ends on -- None for all time --
# and how many days it reaches back from there.
WHEN_LABELS = {(0, 1): "Today", (1, 1): "Yesterday", (0, 7): "Last 7 days", (None, 1): "All time"}
SCOPE_LABELS = {None: "Everything (captures + uploads)", "captures": "Captures only",
                "upload": "Uploads only", "local": f"Everything from local ({LOCAL_CORE_APPS})"}


def when_label(days_ago, days=1):
    if days_ago is None:
        days = 1
    return WHEN_LABELS.get((days_ago, days), f"{days_ago} days ago" if days == 1 else
                           f"{days} days ending {days_ago} days ago")


def scope_label(scope):
    return SCOPE_LABELS.get(scope, scope)


def date_for(days_ago, days=1):
    """The day a filter names, its (first, last) days when it spans several, or None
    for all time."""
    if days_ago is None:
        return None
    last = date.today() - timedelta(days=days_ago)
    return last if days <= 1 else (last - timedelta(days=days - 1), last)


def describe_filter(days_ago, days=1):
    """A report's "Filtered to:" text for a date filter, or None for all time."""
    target = date_for(days_ago, days)
    if target is None:
        return None
    if isinstance(target, tuple):
        return f"{target[0]} to {target[1]} ({days} days)"
    return f"{target} ({days_ago} day(s) ago)"


def next_sort(sort):
    names = list(SORTS)
    return names[(names.index(sort) + 1) % len(names)]


def scan_quietly(scan, *args):
    """Run a scan with its "Skipping ..." lines kept off the screen, where a stray print
    smears over whatever curses has drawn. Returns (result, sessions skipped)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = scan(*args)
    return result, len(out.getvalue().splitlines())


def tui_pick_when(stdscr, initial=(0, 1)):
    """Ask When? and return (days_ago, days) as WHEN_LABELS spells them, or CANCELLED."""
    presets = list(WHEN_LABELS)
    if initial[0] is None:
        initial = (None, 1)
    index = presets.index(initial) if initial in presets else len(presets)
    choice = curses_menu(
        stdscr, "robo-stats", subtitle="When?",
        options=list(WHEN_LABELS.values()) + ["Enter a specific number of days ago..."],
        default_index=index)
    if choice is None:
        return CANCELLED
    if choice == len(presets):
        default_days = initial[0] if index == len(presets) else 0
        return curses_prompt_int(stdscr, "How many days ago? (0 = today)", default=default_days), 1
    return presets[choice]


def tui_pick_scope(stdscr, initial=None):
    """Ask Location? and return the scope (None = everything), or CANCELLED."""
    presets = [None, "captures", "upload", "local"]
    scope_index = presets.index(initial) if initial in presets else len(presets)
    choice = curses_menu(
        stdscr, "robo-stats", subtitle="Location?",
        options=[SCOPE_LABELS[p] for p in presets] + ["Choose a specific folder..."],
        default_index=scope_index)
    if choice is None:
        return CANCELLED
    if choice == len(presets):
        browse_start = initial if scope_index == len(presets) else default_browse_start()
        scope = curses_browse_dir(stdscr, browse_start)
        return CANCELLED if scope is None else scope
    return presets[choice]


# The TUI's settings, kept between runs so a station board comes back the way it was
# left. The station name lives in STATION_FILE instead.
SETTINGS_FILE = os.path.expanduser("~/.rf-stats.json")

SETTINGS_VALID = {
    "days_ago": lambda v: v is None or (isinstance(v, int) and not isinstance(v, bool)),
    "scope": lambda v: v is None or isinstance(v, str),
    "fields": lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
    "score": lambda v: isinstance(v, bool),
    "last": lambda v: isinstance(v, bool),
    "days": lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 1,
    "sort": lambda v: isinstance(v, str) and v in SORTS,
}


def load_settings():
    """Saved TUI settings over the defaults; a missing, garbled or stale value just
    falls back to its default."""
    settings = {"days_ago": 0, "scope": None, "fields": ["operator_name"],
                "score": True, "last": True, "days": 1, "sort": "name"}
    try:
        with open(SETTINGS_FILE) as f:
            saved = json.load(f)
    except (OSError, json.JSONDecodeError):
        saved = {}
    if isinstance(saved, dict):
        for key, valid in SETTINGS_VALID.items():
            if key in saved and valid(saved[key]):
                settings[key] = saved[key]
    settings["name"] = station_name()
    return settings


def save_settings(settings):
    """Write the TUI settings for the next run. A failed write only costs that memory."""
    try:
        with open(SETTINGS_FILE, "w") as f:
            json.dump({k: settings[k] for k in SETTINGS_VALID}, f, indent=2)
    except OSError:
        pass


NAME_PROMPT = "Station name (as labelled in the Shift Report)"


def tui_settings(stdscr, settings):
    """Every report setting on one page; Enter on a row changes it. Changes take
    effect, and are saved, on leaving the page (the back row, q or Esc)."""
    idx = 0
    old_name = settings["name"]

    def value(label, text):
        return [(f"{label:<15}", curses.A_NORMAL), (text, color(ACCENT_PAIR))]

    def box(on, label):
        return [("[x]" if on else "[ ]", color(GOOD_PAIR, curses.A_BOLD) if on else curses.A_DIM),
                (" " + label, curses.A_NORMAL)]

    while True:
        when = settings["days_ago"], settings["days"]
        rows = [
            ("back", [("[ back to report ]", color(ACCENT_PAIR, curses.A_BOLD))]),
            ("when", value("When:", when_label(*when))),
            ("scope", value("Location:", scope_label(settings["scope"]))),
            ("fields", value("Group by:", " > ".join(settings["fields"]) or "operator")),
            ("sort", value("Sort by:", settings["sort"])),
            ("score", box(settings["score"], "Score")),
            ("last", box(settings["last"], "Last")),
            ("name", value("Station name:", settings["name"])),
        ]
        choice = curses_menu(stdscr, "robo-stats", [label for _, label in rows],
                             subtitle="Settings", default_index=idx,
                             footer="up/down move   enter change   q back to report")
        if choice is None or rows[choice][0] == "back":
            break
        idx = choice
        key = rows[choice][0]
        if key == "when":
            picked = tui_pick_when(stdscr, when)
            if picked is not CANCELLED:
                settings["days_ago"], settings["days"] = picked
        elif key == "scope":
            scope = tui_pick_scope(stdscr, settings["scope"])
            if scope is not CANCELLED:
                settings["scope"] = scope
        elif key == "fields":
            stdscr.erase()
            _addstr(stdscr, 0, 2, "Scanning metadata...", curses.A_DIM)
            stdscr.refresh()
            (found, total), _ = scan_quietly(scan_meta_fields, dirs_for(settings["scope"]),
                                             date_for(*when))
            start = settings["fields"] or [f for f, _ in found if f == "operator_name"]
            picked = curses_pick_fields(stdscr, found, total, start)
            if picked is not None:
                settings["fields"] = picked
        elif key == "sort":
            settings["sort"] = next_sort(settings["sort"])
        elif key in ("score", "last"):
            settings[key] = not settings[key]
        elif key == "name":
            settings["name"] = curses_prompt_str(stdscr, NAME_PROMPT, default=settings["name"])
    save_settings(settings)
    if settings["name"] != old_name:
        save_station_name(settings["name"])


# How long the results screen sits before re-scanning on its own.
REFRESH_SECONDS = 10


def split_report(lines):
    """Split report lines into (intro, head, rows, foot, outro): the header and its
    rule, the rows, the closing rule and TOTAL, and whatever sits before and after the
    table. A report with no table is all intro."""
    rules = [i for i, line in enumerate(lines) if line and set(line) == {"-"}]
    if len(rules) < 2 or rules[0] == 0:
        return lines, [], [], [], []
    first, last = rules[0], rules[-1]
    return (lines[:first - 1], lines[first - 1:first + 1], lines[first + 1:last],
            lines[last:last + 2], lines[last + 2:])


def render_report(stdscr, lines, top=0, left=0):
    """Draw the report with its header and TOTAL held in place: the rows between them
    scroll to `top`, and the table pans to `left` when it is wider than the window.
    Returns (top, left, rows shown), the offsets held to what there is to show."""
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    width = max(w - 4, 0)
    intro, head, rows, foot, outro = split_report(lines)
    # Besides the report there is the key guide and the blank under it.
    room = max(h - 2 - len(intro) - len(head) - len(foot) - len(outro), 1)
    top = max(0, min(top, len(rows) - room))
    table_width = max(map(len, head + rows + foot), default=0)
    left = max(0, min(left, table_width - width))
    hints = []
    if len(rows) > room:
        hints.append(f"rows {top + 1}-{top + room} of {len(rows)}: up/down, pgup/pgdn")
    if table_width > width:
        hints.append("left/right to see the rest")
    if hints:
        # In place of the blank under TOTAL, so a short window loses it last.
        outro = ["   ".join(hints)] + outro[1:]

    def info(line):
        warn = line.startswith(("No session", "Skipped ", "Could not save"))
        return color(WARN_PAIR, curses.A_BOLD) if warn else curses.A_DIM

    styled = ([(line, info(line), 0) for line in intro]
              + list(zip(head, (color(ACCENT_PAIR, curses.A_BOLD), curses.A_DIM), (left, left)))
              + [(line, curses.A_NORMAL, left) for line in rows[top:top + room]]
              + list(zip(foot, (curses.A_DIM, color(GOOD_PAIR, curses.A_BOLD)), (left, left)))
              + [(line, info(line), 0) for line in outro])
    draw_guide(stdscr, 0, "enter refresh   s settings   c code   o sort   w save   q quit")
    for y, (line, attr, pan) in enumerate(styled, 2):
        _addstr(stdscr, y, 2, line[pan:pan + width], attr)
    stdscr.refresh()
    return top, left, room


def draw_qr_row(stdscr, y, x, cells):
    """Draw one row of qr_cells. In colour each cell is an upper half block, top module
    as foreground and bottom as background, so line spacing takes the bottom module's
    colour rather than showing as a stripe; without colour, plain glyphs reversed."""
    if not curses.has_colors():
        _addstr(stdscr, y, x, "".join(QR_HALF_BLOCKS[c] for c in cells), curses.A_REVERSE)
        return
    # (top, bottom) -> glyph and pair; solid cells are spaces in the background colour.
    looks = {(0, 0): (" ", QR_COLOR_PAIR), (1, 0): ("\u2580", QR_COLOR_PAIR),
             (0, 1): ("\u2580", QR_INVERSE_PAIR), (1, 1): (" ", QR_INVERSE_PAIR)}
    run, run_pair = "", None
    for cell in cells:
        glyph, pair = looks[cell]
        if pair != run_pair and run:
            _addstr(stdscr, y, x, run, curses.color_pair(run_pair))
            x += len(run)
            run = ""
        run_pair = pair
        run += glyph
    if run:
        _addstr(stdscr, y, x, run, curses.color_pair(run_pair))


def tui_code(stdscr, settings):
    """Show the Shift Report code for the current filters as a QR code for a phone to
    scan, with the code itself printed underneath to copy instead.

    The QR code is drawn in its own black-on-white pair rather than the terminal's
    colours, since an inverted QR code is one most phones will not read. A window too
    small for the whole QR code says so and shows just the text: a clipped one scans
    as nothing. The scan runs at level 0 -- one row per operator, matching what a
    station block holds. A filter spanning several days gives the code for its last
    day, since a code stands for one day's report.
    """
    if not (os.environ.get("RF_STATION", "").strip() or read_station_name()):
        # Never named: the hostname is rarely the label the Shift Report knows this
        # station by, so ask once and remember the answer.
        settings["name"] = curses_prompt_str(stdscr, NAME_PROMPT, default=settings["name"])
        save_station_name(settings["name"])

    stdscr.erase()
    _addstr(stdscr, 0, 2, "Building code...", curses.A_DIM)
    stdscr.refresh()

    target_date = date_for(settings["days_ago"])
    stats, _ = scan_quietly(gather_stats, dirs_for(settings["scope"]), target_date, 0)
    payload = build_code_payload(stats, target_date, settings["name"])
    code = encode_code_rf2(payload)
    try:
        qr = qr_cells(mailto_uri(code, subject=code_subject(payload)))
    except ValueError:
        qr = None
    status = ""

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        width = max(w - 4, 20)
        code_rows = [code[i:i + width] for i in range(0, len(code), width)]
        draw_guide(stdscr, 0, "c copy   q back")
        draw_segments(stdscr, 1, 2, [("Shift Report code: ", color(ACCENT_PAIR, curses.A_BOLD)),
                                     (code_summary(payload), color(GOOD_PAIR, curses.A_BOLD))], width)
        row = 2
        # Guide, summary, QR code, code text, status line.
        if qr is None:
            _addstr(stdscr, row, 2, "Too many operators to fit a QR code -- copy the code "
                                    "below instead."[:width], color(WARN_PAIR))
            row += 2
        elif 2 + len(qr) + len(code_rows) + 1 > h or len(qr[0]) > w:
            _addstr(stdscr, row, 2, f"Window too small for the QR code (needs {len(qr[0])} x "
                                    f"{2 + len(qr) + len(code_rows) + 1}, this is {w} x {h}) -- "
                                    "enlarge it, or copy the code below."[:width], color(WARN_PAIR))
            row += 2
        else:
            left = (w - len(qr[0])) // 2
            for cells in qr:
                draw_qr_row(stdscr, row, left, cells)
                row += 1
        for line in code_rows:
            if row >= h - 1:
                break
            _addstr(stdscr, row, 2, line, color(ACCENT_PAIR, curses.A_BOLD))
            row += 1
        if status:
            _addstr(stdscr, h - 1, 2, status[:width], color(GOOD_PAIR))
        stdscr.refresh()

        key = stdscr.getch()
        if key == curses.KEY_RESIZE:
            continue
        if key_char(key) == "c":
            tool = copy_to_clipboard(code)
            status = (f"Copied to the clipboard with {tool}." if tool else
                      "No clipboard tool found -- select the code above to copy it.")
        else:
            return


def tui_results(stdscr, settings):
    """Show the report and keep the TUI open, re-scanning every REFRESH_SECONDS and
    every time Enter is pressed -- so an operator can leave it up while a session
    records and check progress live.
    Up/down and pgup/pgdn scroll the rows under a fixed header and TOTAL; left/right
    pan a table wider than the window. Press o to change the row order.
    Press s for the settings page: time, data, fields to group by (in the order
    ticked), the row order, the Score and Last columns, and the station name.
    Press c for the Shift Report code covering the same filters, as a QR code.
    Every scan adds the sessions behind the report to records/, a JSON file per day;
    w scans, and so saves, at once."""
    top = left = 0
    quiet = False  # an auto refresh, which scans without touching the screen
    blank = True   # nothing of the report is up to leave on screen while scanning
    while True:
        # The old report stays up while a new one is read, so a board left on a wall
        # does not blank out every few seconds.
        if not quiet:
            if blank:
                stdscr.erase()
            _addstr(stdscr, 1, 2, "Refreshing...", curses.A_DIM)
            stdscr.refresh()
        quiet = blank = False

        when = settings["days_ago"], settings["days"]
        dirs = dirs_for(settings["scope"])
        stats, skipped = scan_quietly(gather_stats, dirs, date_for(*when), 0, settings["fields"])
        checked = datetime.now()
        try:
            (added, already), _ = scan_quietly(export_json, dirs, date_for(*when),
                                               settings["name"])
            saved = (f"Saved {added} new session(s) to {RECORDS_DIR} "
                     f"({already} already there)")
        except (OSError, ValueError, TypeError, KeyError) as e:  # ...or a file that is not ours
            saved = f"Could not save: {e!r}"

        def report():
            lines = format_report(stats, describe_filter(*when), 0, settings["fields"],
                                  score=settings["score"], last=settings["last"],
                                  sort=settings["sort"], human=True)
            # Stamped with the scan, not with each redraw a sort change asks for.
            lines[0] = f"Report generated: {checked:%Y-%m-%d %H:%M:%S}"
            if not stats:
                lines[-1] = (f"No sessions found for {when_label(*when)}. "
                             "Press s to change the time or location.")
            lines.insert(1, f"Location: {location_desc(dirs)}")
            lines += ["", f"Last checked: {checked:%H:%M:%S} (every {REFRESH_SECONDS}s)   "
                          f"sorted by {settings['sort']}"]
            if skipped:
                lines.append(f"Skipped {skipped} session(s) with an unreadable session_meta.json")
            lines.append(saved)
            return lines

        lines = report()
        # Counted from the scan, not from the last keypress, so a resize or a stray
        # key does not push the next refresh back.
        deadline = time.monotonic() + REFRESH_SECONDS
        while True:
            top, left, page = render_report(stdscr, lines, top, left)
            # Wait for a key only until the refresh is due, then go back to blocking:
            # the screens opened from here wait on a key for as long as it takes.
            stdscr.timeout(max(0, int((deadline - time.monotonic()) * 1000)))
            key = stdscr.getch()
            stdscr.timeout(-1)
            if key == -1:
                quiet = True
                break  # refresh on its own
            ch = key_char(key)
            if key in (curses.KEY_ENTER, 10, 13) or ch == "w":
                break  # refresh, which saves
            if ch == "s":
                tui_settings(stdscr, settings)
                blank = True
                break  # re-gather with the (possibly updated) settings
            if key == 27 or ch == "q":
                return  # quit
            if ch == "c":
                tui_code(stdscr, settings)  # then refreshing at once if it came due meanwhile
            elif ch == "o":
                settings["sort"] = next_sort(settings["sort"])
                save_settings(settings)
                lines, top = report(), 0
            elif key == curses.KEY_UP or ch == "k":
                top -= 1
            elif key == curses.KEY_DOWN or ch == "j":
                top += 1
            elif key == curses.KEY_PPAGE:
                top -= page
            elif key == curses.KEY_NPAGE or ch == " ":
                top += page
            elif key == curses.KEY_LEFT or ch == "h":
                left -= 8
            elif key == curses.KEY_RIGHT or ch == "l":
                left += 8


def tui_app(stdscr):
    curses.curs_set(0)
    init_colors()
    # Straight to the report, as it was last left: a board comes back on its own.
    tui_results(stdscr, load_settings())


def tui_main():
    # curses needs the terminal's own encoding to draw the QR code's block characters.
    locale.setlocale(locale.LC_ALL, "")
    # ncurses holds Esc for a full second by default, in case it is the start of an
    # arrow key's sequence. A local terminal delivers those within a millisecond or two.
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(tui_app)
    except KeyboardInterrupt:
        print("Cancelled.")


EXPORT_DAYS = 7  # a station that was off or unreachable for a long weekend still catches up


def export_main():
    """`stats.py --export`: what a refresh of the board saves to records/, without the
    board, for cron or ssh. Covers the last EXPORT_DAYS days of the saved Location, and,
    whatever the Location, of the dev-machine copy at LOCAL_CORE_APPS and of a UMI
    laptop's takes at UMI_CAPTURE."""
    settings = load_settings()
    dirs = dirs_for(settings["scope"])
    dirs = dirs + [d for d in all_dirs(LOCAL_CORE_APPS) + [UMI_CAPTURE] if d not in dirs]
    added, already = export_json(dirs, date_for(0, EXPORT_DAYS), settings["name"])
    print(f"Saved {added} new session(s) to {RECORDS_DIR} ({already} already there)")


if __name__ == "__main__":
    if sys.argv[1:] == ["--export"]:
        export_main()
    elif len(sys.argv) > 1 or not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("stats.py is interactive: run `python3 stats.py` in a terminal, "
                 "or `python3 stats.py --export` to only save records/.")
    else:
        tui_main()
