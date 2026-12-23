import base64
import contextlib
import curses
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, time as dtime, timedelta
from unittest import mock

import stats

NOON = datetime.combine(date.today(), dtime(12)).timestamp()
T0 = 1_700_000_000_000_000_000  # a real epoch-ns stamp, above MCAP_CLOCK_FLOOR_NS


def build_mcap(path, summary_stats=None, chunks=()):
    """Smallest file mcap_span accepts: magic, a MessageIndex record per chunk that has
    log times (data section), then the summary (Statistics, one ChunkIndex per chunk), then
    a footer pointing at the summary start, then magic. chunks: (start, end, [log_times])."""
    def rec(op, payload):
        return struct.pack("<BQ", op, len(payload)) + payload

    body = bytearray(stats.MCAP_MAGIC)
    chunk_payloads = []
    for start, end, times in chunks:
        offsets = b""
        if times:
            offsets = struct.pack("<HQ", 1, len(body))
            entries = b"".join(struct.pack("<QQ", t, 0) for t in times)
            body += rec(0x07, struct.pack("<HI", 1, len(entries)) + entries)
        chunk_payloads.append(struct.pack("<QQQQ", start, end, 0, 0) + struct.pack("<I", len(offsets))
                              + offsets + struct.pack("<QIQQ", 0, 0, 0, 0))
    summary_start = len(body)
    if summary_stats:
        body += rec(0x0B, struct.pack("<QHIIII", 0, 0, 0, 0, 0, 0) + struct.pack("<QQ", *summary_stats)
                    + struct.pack("<I", 0))
    for payload in chunk_payloads:
        body += rec(0x08, payload)
    body += rec(0x02, struct.pack("<QQI", summary_start, 0, 0)) + stats.MCAP_MAGIC
    with open(path, "wb") as f:
        f.write(body)


def rf2_decode(code):
    assert code.startswith("RF2:")
    raw = base64.urlsafe_b64decode(code[4:] + "=" * (-len(code[4:]) % 4))
    pos = [0]

    def take(n):
        pos[0] += n
        return raw[pos[0] - n:pos[0]]

    def varint():
        n = shift = 0
        while True:
            b = take(1)[0]
            n |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return n

    def text():
        return take(take(1)[0]).decode("utf-8")

    assert take(1) == b"\x02"
    packed = int.from_bytes(take(2), "big")
    out = {"date": date(2020 + (packed >> 9), (packed >> 5) & 15, packed & 31).isoformat(), "stations": []}
    for _ in range(take(1)[0]):
        station = {"mode": stats.CODE_MODES[take(1)[0]], "host": text(), "ops": []}
        for _ in range(varint()):
            name, sessions, avg = text(), varint(), varint()
            station["ops"].append({"n": name, "sessions": sessions, "avgSec": avg / 100,
                                   "totalMin": varint() / 100 if avg else None})
        out["stations"].append(station)
    assert pos[0] == len(raw)
    return out


def srow(label, total, durations=(), scores=(), last=0.0, last_duration=None):
    return {"label": tuple(label), "total": total, "durations": list(durations), "scores": list(scores),
            "last": last, "last_duration": last_duration}


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = td.name
        self.seq = 0
        for p in (mock.patch.multiple(stats, STATION_FILE=os.path.join(self.tmp, "station"),
                                      SETTINGS_FILE=os.path.join(self.tmp, "settings.json"),
                                      RECORDS_DIR=os.path.join(self.tmp, "records"),
                                      CORE_APPS=os.path.join(self.tmp, "core"),
                                      LOCAL_CORE_APPS=os.path.join(self.tmp, "local"),
                                      UMI_CAPTURE=os.path.join(self.tmp, "capture")),
                  mock.patch.dict(os.environ, {"HOME": self.tmp})):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("RF_STATION", None)
        stats._realsense_cache.clear()

    def path(self, rel):
        return os.path.join(self.tmp, rel)

    def write(self, rel, text=""):
        p = self.path(rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def session(self, rel, meta=None, head=0, score=None, csv=None, days=0, raw=None):
        os.makedirs(self.path(rel), exist_ok=True)
        for i in range(head):
            self.write("%s/images/head/%03d.jpg" % (rel, i))
        if score is not None:
            self.write(rel + "/session_score.json", json.dumps({"score": score}))
        if csv is not None:
            self.write(rel + "/realsense_log.csv", csv)
        if meta is not None or raw is not None:
            p = self.write(rel + "/session_meta.json", raw if raw is not None else json.dumps(meta))
            self.seq += 1
            t = NOON - days * 86400 + self.seq
            os.utime(p, (t, t))
        return self.path(rel)


class DurationTests(Base):
    def test_realsense_cases(self):
        cases = [
            ("normal", "monotonic_ns\n1000000000\n3500000000\n", 2.5),
            ("one value", "monotonic_ns\n5\n", None),
            ("no column", "a,b\n1,2\n3,4\n", None),
            ("bad int", "monotonic_ns\n1\nabc\n", None),
            ("quoted", 'x,monotonic_ns\n"a,b",5\n"c",9\n', 4e-9),
            ("last duplicate column", "monotonic_ns,x,monotonic_ns\n0,1,1000000000\n5000000000,1,4000000000\n", 3.0),
            ("equal stamps", "monotonic_ns\n7\n7\n", 0.0),
            ("empty file", "", None),
        ]
        for i, (name, text, expected) in enumerate(cases):
            with self.subTest(name):
                self.write("c%d/realsense_log.csv" % i, text)
                self.assertEqual(stats.realsense_duration(self.path("c%d" % i)), expected)

    def test_realsense_missing_file(self):
        self.assertIsNone(stats.realsense_duration(self.path("nowhere")))

    def test_realsense_cache_follows_rewrites(self):
        self.write("s/realsense_log.csv", "monotonic_ns\n0\n1000000000\n")
        self.assertEqual(stats.realsense_duration(self.path("s")), 1.0)
        self.write("s/realsense_log.csv", "monotonic_ns\n0\n10000000000\n")
        self.assertEqual(stats.realsense_duration(self.path("s")), 10.0)

    def test_head_duration(self):
        self.assertIsNone(stats.head_duration(self.session("none")))
        self.assertEqual(stats.head_duration(self.session("h", head=45)), 1.5)

    def test_session_duration_prefers_mcap_then_csv_then_head(self):
        csv = "monotonic_ns\n0\n9000000000\n"
        full = self.session("a", head=3, csv=csv)
        build_mcap(os.path.join(full, "x.mcap"), (T0, T0 + 2 * 10**9))
        self.assertEqual(stats.session_duration(full), 2.0)
        self.assertEqual(stats.session_duration(self.session("b", head=3, csv=csv)), 9.0)
        self.assertEqual(stats.session_duration(self.session("c", head=60)), 2.0)
        self.assertIsNone(stats.session_duration(self.session("d")))

    def test_score_values(self):
        d = self.session("s")
        for name, text, expected in [("int", '{"score": 3}', 3.0), ("float", '{"score": 4.5}', 4.5),
                                     ("bool", '{"score": true}', None), ("text", '{"score": "9"}', None),
                                     ("null", '{"score": null}', None), ("no key", "{}", None),
                                     ("garbage", "not json", None)]:
            with self.subTest(name):
                self.write("s/session_score.json", text)
                got = stats.session_score(d)
                self.assertEqual(got, expected)
                self.assertIsInstance(got, type(expected))
        os.remove(self.path("s/session_score.json"))
        self.assertIsNone(stats.session_score(d))


class McapTests(Base):
    def span(self, **kw):
        build_mcap(self.path("f.mcap"), **kw)
        return stats.mcap_span(self.path("f.mcap"))

    def test_statistics_span(self):
        self.assertEqual(self.span(summary_stats=(T0, T0 + 5 * 10**9)), (T0, T0 + 5 * 10**9))

    def test_chunks_only_and_mixed(self):
        chunks = [(T0 + 10, T0 + 100, []), (T0 + 5, T0 + 50, [])]
        self.assertEqual(self.span(chunks=chunks), (T0 + 5, T0 + 100))
        self.assertEqual(self.span(summary_stats=(T0, T0 + 200), chunks=chunks), (T0, T0 + 200))

    def test_clock_floor_recovers_real_start(self):
        tiny = 5 * 10**15
        got = self.span(summary_stats=(tiny, T0 + 9 * 10**9),
                        chunks=[(tiny, T0 + 9 * 10**9, [tiny, T0 + 2 * 10**9, T0 + 10**9])])
        self.assertEqual(got, (T0 + 10**9, T0 + 9 * 10**9))

    def test_stamps_all_below_floor_are_trusted(self):
        tiny = 5 * 10**15
        self.assertEqual(self.span(summary_stats=(tiny, tiny + 3 * 10**9)), (tiny, tiny + 3 * 10**9))

    def test_unusable_files(self):
        build_mcap(self.path("ok.mcap"), (T0, T0 + 10))
        with open(self.path("ok.mcap"), "rb") as f:
            good = f.read()
        cases = [("empty", b""), ("garbage", b"garbage" * 20), ("truncated", good[:len(good) // 2]),
                 ("no footer magic", good[:-1] + b"x"), ("zero length", None), ("no summary", None)]
        for name, data in cases:
            with self.subTest(name):
                if name == "zero length":
                    build_mcap(self.path("x.mcap"), (T0, T0))
                elif name == "no summary":
                    build_mcap(self.path("x.mcap"))
                else:
                    with open(self.path("x.mcap"), "wb") as f:
                        f.write(data)
                self.assertIsNone(stats.mcap_span(self.path("x.mcap")))
        self.assertIsNone(stats.mcap_span(self.path("missing.mcap")))

    def test_mcap_duration_spans_all_files(self):
        d = self.session("s")
        self.assertIsNone(stats.mcap_duration(d))
        build_mcap(os.path.join(d, "a.mcap"), (T0, T0 + 2 * 10**9))
        build_mcap(os.path.join(d, "b.mcap"), (T0 + 10**9, T0 + 5 * 10**9))
        self.assertEqual(stats.mcap_duration(d), 5.0)


class SessionShapeTests(Base):
    def entries(self, parent):
        return [(os.path.relpath(p, self.tmp), fn(os.path.dirname(p)))
                for p, fn in stats.classify_session(self.path(parent))]

    def test_normal(self):
        self.session("p", {}, head=30)
        self.assertEqual(self.entries("p"), [("p/session_meta.json", 1.0)])

    def test_inference_counts_latest_with_all_teleops(self):
        self.session("p/inference_2", {}, head=30)
        self.session("p/inference_10", {}, head=60)
        self.session("p/teleop_1", {}, head=90)
        self.session("p/teleop_2", head=30)
        self.assertEqual(self.entries("p"), [("p/inference_10/session_meta.json", 6.0)])

    def test_correction_counts_each_inference_alone(self):
        self.session("p/inference_1", {}, head=30)
        self.session("p/inference_2", {}, head=60)
        self.assertEqual(self.entries("p"), [("p/inference_1/session_meta.json", 1.0),
                                             ("p/inference_2/session_meta.json", 2.0)])

    def test_teleop_only(self):
        self.session("p/teleop_1", {}, head=30)
        self.assertEqual(self.entries("p"), [("p/teleop_1/session_meta.json", 1.0)])

    def test_two_teleops_without_inference_is_skipped(self):
        self.session("p/teleop_1", {})
        self.session("p/teleop_2", {})
        self.assertEqual(stats.classify_session(self.path("p")), [])


class ScanTests(Base):
    def fixture(self):
        self.session("d/a", {"operator_name": "Jonathan", "task_type": "pick", "event_object": ["E10"]},
                     head=30, score=4)
        self.session("d/b", {"operator_name": "jonathan"}, head=60)
        self.session("d/c", {"operator_name": "Bob", "task_type": "place", "event_object": "E2", "k": "v"},
                     head=90, score=2)
        return [self.path("d")]

    def test_export_json_adds_to_a_file_per_day_and_never_repeats_or_removes(self):
        dirs = self.fixture()
        zed = {"operator_name": "Zed", "robot_id": "UR3", "item_number": 4, "layout": {"x": 1}}
        self.session("d/z", zed, head=30, days=1)

        def rows(days_ago=0):
            day = date.today() - timedelta(days=days_ago)
            with open(self.path("records/rf-stats-st_1-%s.json" % day)) as f:
                return json.load(f)

        def brief(row):
            return [row[k] for k in ("task_type", "operator", "robot_id", "duration_s")]

        self.assertEqual(stats.export_json(dirs, None, "st 1"), (4, 0))
        self.assertEqual([brief(r) for r in rows()], [
            ["pick", "Jonathan", "", 1.0],
            ["", "jonathan", "", 2.0],
            ["place", "Bob", "", 3.0]])
        self.assertEqual(list(rows(1)[0]), ["session"] + list(stats.EXPORT_KEY) + ["duration_s", "metadata"])
        self.assertEqual(brief(rows(1)[0]), ["", "Zed", "UR3", 1.0])
        self.assertEqual(rows(1)[0]["metadata"], zed)

        before = rows(), rows(1)
        self.assertEqual(stats.export_json(dirs, None, "st 1"), (0, 4))
        self.assertEqual((rows(), rows(1)), before)

        os.remove(self.path("d/a/session_meta.json"))  # gone from disk, kept in the file
        self.session("d/n", {"operator_name": "New"}, head=30)
        self.assertEqual(stats.export_json(dirs, None, "st 1"), (1, 3))
        self.assertEqual([r["operator"] for r in rows()], ["Jonathan", "jonathan", "Bob", "New"])
        self.assertEqual(rows(1), before[1])
        self.assertEqual([n for n in os.listdir(self.path("records")) if n.endswith(".tmp")], [])

    def test_export_json_knows_a_session_by_its_folder(self):
        dirs = self.fixture()
        self.assertEqual(stats.export_json(dirs, None, "st"), (3, 0))
        path = stats.export_path("st", date.today())
        with open(path) as f:
            saved = json.load(f)
        self.assertEqual([r["session"] for r in saved], ["a", "b", "c"])

        # The same folder copied to a second location, stamped later: still one session,
        # and the original's row whichever location is read first.
        self.session("e/a", {"operator_name": "Copy"}, head=30)
        both = [self.path("e")] + dirs
        self.assertEqual(stats.export_json(both, None, "st"), (0, 3))
        self.assertEqual(stats.export_json(both, None, "fresh"), (3, 0))
        with open(stats.export_path("fresh", date.today())) as f:
            self.assertEqual([r["operator"] for r in json.load(f)], ["Jonathan", "jonathan", "Bob"])

        # Rows saved before rows carried their folder still count as saved.
        with open(path, "w") as f:
            json.dump([{k: v for k, v in r.items() if k != "session"} for r in saved], f)
        self.assertEqual(stats.export_json(dirs, None, "st"), (0, 3))

    def test_export_main_saves_the_last_week_of_the_saved_location_the_local_copy_and_umi_takes(self):
        self.fixture()
        self.session("local/captures/l", {"operator_name": "Local"}, head=30)
        # A UMI take: operator_name is the rig's, the take's operator is in its layout.
        self.session("capture/20261223_153156_284262",
                     {"operator_name": "rig", "layout": {"operator": "ALEX", "mode": "easy"}}, head=30)
        self.session("d/old", {"operator_name": "Old"}, head=30, days=stats.EXPORT_DAYS)
        with open(stats.SETTINGS_FILE, "w") as f:
            json.dump({"scope": self.path("d")}, f)
        self.write("station", "UR 1")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            stats.export_main()
        self.assertIn("Saved 5 new session(s)", out.getvalue())
        self.assertEqual(os.listdir(self.path("records")),
                         ["rf-stats-UR_1-%s.json" % date.today()])
        with open(stats.export_path("UR 1", date.today())) as f:
            self.assertEqual([r["operator"] for r in json.load(f)],
                             ["Jonathan", "jonathan", "Bob", "Local", "ALEX"])

    def test_grouping_levels_and_fields(self):
        dirs = self.fixture()
        cases = [
            ({"level": 0}, {("jonathan",), ("bob",)}),
            ({"level": 1}, {("jonathan", "pick"), ("jonathan", "-"), ("bob", "place")}),
            ({"level": 2}, {("jonathan", "pick", "e10"), ("jonathan", "-", "-"), ("bob", "place", "e2")}),
            ({"fields": ["task_type", "event_object"]}, {("pick", "e10"), ("-", "-"), ("place", "e2")}),
            ({"fields": ["k"], "level": 2}, {("-",), ("v",)}),
        ]
        for kw, keys in cases:
            with self.subTest(kw):
                self.assertEqual(set(stats.gather_stats(dirs, None, **kw)), keys)

    def test_row_values(self):
        got = stats.gather_stats(self.fixture(), None)
        jon = got[("jonathan",)]
        self.assertEqual((jon["label"], jon["total"], jon["durations"]), (("Jonathan",), 2, [1.0, 2.0]))
        self.assertEqual((jon["scores"], jon["last_duration"]), ([4.0], 2.0))
        self.assertEqual((got[("bob",)]["durations"], got[("bob",)]["scores"]), ([3.0], [2.0]))
        self.assertEqual(stats.gather_stats(self.fixture(), None, 2)[("jonathan", "pick", "e10")]["label"],
                         ("Jonathan", "pick", "E10"))

    def test_mpeg_and_broken_sessions(self):
        self.session("d/ok", {"operator_name": "A"})
        self.session("d/x_mpeg", {"operator_name": "M"})
        bad = self.session("d/bad", raw="{nope")
        os.utime(os.path.join(bad, "session_meta.json"), (NOON, NOON))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            got = stats.gather_stats([self.path("d")], None)
        self.assertEqual(list(got), [("a",)])
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("Skipping %s" % os.path.join(bad, "session_meta.json")))

    def test_date_filter(self):
        for name, days in (("new", 0), ("yest", 1), ("old", 3)):
            self.session("d/" + name, {"operator_name": name}, days=days)
        today = date.today()
        cases = [("none", None, {"new", "yest", "old"}), ("one day", today, {"new"}),
                 ("both ends inclusive", (today - timedelta(3), today - timedelta(1)), {"yest", "old"}),
                 ("one-day span", (today - timedelta(1),) * 2, {"yest"}),
                 ("miss", (today - timedelta(2),) * 2, set())]
        for name, target, expected in cases:
            with self.subTest(name):
                got = stats.gather_stats([self.path("d")], target)
                self.assertEqual({k[0] for k in got}, expected)

    def test_durations_are_lazy(self):
        self.session("d/new", {"operator_name": "a"})
        self.session("d/old", {"operator_name": "b"}, days=3)
        with mock.patch.object(stats, "session_duration", return_value=1.0) as m:
            stats.gather_stats([self.path("d")], date.today())
            self.assertEqual(m.call_count, 1)
            m.reset_mock()
            fields, total = stats.scan_meta_fields([self.path("d")], None)
            self.assertEqual(m.call_count, 0)
        self.assertEqual((fields, total), ([("operator_name", 2)], 2))


    def test_nested_fields(self):
        self.session("d/a", {"operator_name": "a", "camera_fps": {"head": 30, "wrist": {"left": 60}}})
        self.session("d/b", {"operator_name": "b", "camera_fps": {"head": 15}, "a.b": "flat"})
        fields, _ = stats.scan_meta_fields([self.path("d")], None)
        self.assertEqual(dict(fields), {"operator_name": 2, "camera_fps.head": 2,
                                        "camera_fps.wrist.left": 1, "a.b": 1})
        got = stats.gather_stats([self.path("d")], None, fields=["camera_fps.head", "camera_fps.wrist.left"])
        self.assertEqual(set(got), {("30", "60"), ("15", "-")})


class ReportTests(Base):
    def stats0(self):
        return {("alice",): srow(["Alice"], 2, [30.0, 36.0], [4.0, 3.0], 100.0, 36.0),
                ("bob",): srow(["Bob"], 1, last=200.0)}

    def test_level0_exact(self):
        lines = stats.format_report(self.stats0())[1:]
        rule = "-" * 40
        self.assertEqual(lines, [
            "",
            "Operator       #         Avg       Total",
            rule,
            "Alice          2      33.00s       1.10m",
            "Bob            1           -           -",
            rule,
            "TOTAL          3      33.00s       1.10m",
        ])

    def test_level1_exact_with_filter(self):
        data = {("alice", "pick"): srow(["Alice", "pick"], 2, [30.0, 36.0], [4.0, 3.0], 100.0, 36.0),
                ("bob", "-"): srow(["Bob", "-"], 1, last=200.0)}
        lines = stats.format_report(data, "today", level=1)[1:]
        rule = "-" * 54
        self.assertEqual(lines, [
            "Filtered to: today",
            "",
            "Operator  Task       #         Avg       Total   Score",
            rule,
            "Alice     pick       2      33.00s       1.10m    3.50",
            "Bob       -          1           -           -       -",
            rule,
            "TOTAL                3      33.00s       1.10m    3.50",
        ])

    def test_empty(self):
        self.assertEqual(stats.format_report({})[1:], ["", "No session_meta.json files found."])

    def test_sort_orders(self):
        data = {(k,): srow([k], t, d) for k, t, d in [("a", 1, [100.0]), ("b", 3, [10.0]), ("c", 3, [20.0]),
                                                      ("d", 2, []), ("e", 1, [20.0])]}
        for sort, expected in [("name", "abcde"), ("sessions", "bcdae"), ("time", "acebd")]:
            with self.subTest(sort):
                lines = stats.format_report(data, sort=sort)
                self.assertEqual("".join(l[0] for l in lines[4:-2]), expected)

    def test_human_durations(self):
        row = stats.format_report(self.stats0(), human=True)[4].split()
        self.assertEqual(row, ["Alice", "2", "0:33", "1m", "06s"])

    def test_fmt_clock_and_span(self):
        for secs, clock, span in [(0, "0:00", "0m 00s"), (33, "0:33", "0m 33s"), (725, "12:05", "12m 05s"),
                                  (3725, "1:02:05", "1h 02m"), (7500, "2:05:00", "2h 05m")]:
            with self.subTest(secs):
                self.assertEqual((stats.fmt_clock(secs), stats.fmt_span(secs)), (clock, span))

    def test_score_and_last_columns_forced(self):
        two = {("a", "t"): srow(["A", "t"], 1, [1.0])}
        head = lambda **kw: stats.format_report(two if kw.get("level") else self.stats0(), **kw)[2]
        self.assertNotIn("Score", head())
        self.assertIn("Score", head(score=True))
        self.assertIn("Last", head(last=True))
        self.assertNotIn("Score", head(level=1, score=False))
        self.assertNotIn("Last", head(level=1))
        self.assertTrue(head(last=True).endswith("Last"))


class DateTests(Base):
    def test_date_for(self):
        today = date.today()
        self.assertIsNone(stats.date_for(None))
        self.assertIsNone(stats.date_for(None, 7))
        self.assertEqual(stats.date_for(0), today)
        self.assertEqual(stats.date_for(2, 1), today - timedelta(2))
        self.assertEqual(stats.date_for(0, 7), (today - timedelta(6), today))
        self.assertEqual(stats.date_for(1, 7), (today - timedelta(7), today - timedelta(1)))

    def test_describe_filter(self):
        today = date.today()
        self.assertIsNone(stats.describe_filter(None))
        self.assertEqual(stats.describe_filter(2), "%s (2 day(s) ago)" % (today - timedelta(2)))
        self.assertEqual(stats.describe_filter(0, 7), "%s to %s (7 days)" % (today - timedelta(6), today))

    def test_when_label(self):
        for args, expected in [((0, 1), "Today"), ((1, 1), "Yesterday"), ((0, 7), "Last 7 days"),
                               ((None, 1), "All time"), ((None, 7), "All time"), ((9, 1), "9 days ago"),
                               ((3, 5), "5 days ending 3 days ago")]:
            with self.subTest(args):
                self.assertEqual(stats.when_label(*args), expected)


class CodeTests(Base):
    def test_round_trip(self):
        data = {("alice",): srow(["Alice"], 2, [30.0, 36.0]), ("zoë",): srow(["Zoë"], 300),
                ("日本語",): srow(["日本語"], 1, [12.5])}
        payload = stats.build_code_payload(data, date(2026, 3, 9), "UR1")
        got = rf2_decode(stats.encode_code_rf2(payload))
        self.assertEqual(got, {"date": "2026-03-09", "stations": [{"mode": "gello", "host": "UR1", "ops": [
            {"n": "Alice", "sessions": 2, "avgSec": 33.0, "totalMin": 1.1},
            {"n": "Zoë", "sessions": 300, "avgSec": 0.0, "totalMin": None},
            {"n": "日本語", "sessions": 1, "avgSec": 12.5, "totalMin": 0.21}]}]})

    def test_inference_mode_and_no_ops(self):
        payload = {"date": "2030-12-31", "stations": [{"mode": "inference", "host": "H", "ops": []}]}
        self.assertEqual(rf2_decode(stats.encode_code_rf2(payload)),
                         {"date": "2030-12-31", "stations": [{"mode": "inference", "host": "H", "ops": []}]})

    def test_pack_varint(self):
        for n, raw in [(0, b"\x00"), (127, b"\x7f"), (128, b"\x80\x01"), (300, b"\xac\x02"),
                       (16384, b"\x80\x80\x01")]:
            with self.subTest(n):
                self.assertEqual(stats.pack_varint(n), raw)

    def test_pack_text(self):
        self.assertEqual(stats.pack_text(""), b"\x00")
        self.assertEqual(stats.pack_text("abc"), b"\x03abc")
        self.assertEqual(stats.pack_text("a" * 300), b"\xff" + b"a" * 255)
        cut = stats.pack_text("é" * 200)
        self.assertEqual((cut[0], cut[1:].decode("utf-8")), (254, "é" * 127))

    def test_mailto_uri(self):
        self.assertEqual(stats.mailto_uri("RF2:ab+/=", "a@b.c", "x y"),
                         "mailto:a@b.c?subject=x%20y&body=RF2%3Aab%2B%2F%3D")
        self.assertEqual(stats.mailto_uri("c", ""), "mailto:?body=c")
        self.assertEqual(stats.mailto_uri("c"), "mailto:jonathan.g@roboforce.ai?body=c")


class QrTests(unittest.TestCase):
    FINDER = ["1111111", "1000001", "1011101", "1011101", "1011101", "1000001", "1111111"]

    def test_sizes(self):
        for n, side in [(2, 21), (14, 21), (15, 25), (100, 41), (412, 17 + 4 * 15)]:
            with self.subTest(n):
                self.assertEqual(len(stats.qr_matrix("x" * n)), side)

    def test_too_long(self):
        with self.assertRaises(ValueError):
            stats.qr_matrix("x" * 413)

    def test_finders_and_timing(self):
        for text in ("hi", "y" * 100):
            m = stats.qr_matrix(text)
            n = len(m)
            for r0, c0 in [(0, 0), (0, n - 7), (n - 7, 0)]:
                block = ["".join(str(m[r0 + r][c0 + c]) for c in range(7)) for r in range(7)]
                self.assertEqual(block, self.FINDER)
            self.assertEqual([m[6][c] for c in range(8, n - 8)], [1 - c % 2 for c in range(8, n - 8)])

    def test_snapshots(self):
        # Snapshots of the current output, not independent truth: a change means the encoder changed.
        digests = {
            "hello": "19cb2fb2c34525521105cbbf11589ad454b7aa7e34ca5c0cd725ccae41f364cc",
            "RF2:AgAAAQNVUjE": "8472614a310ea3a4987af9f28d66ac735660c1cd0721401f64c731eaa4387c88",
            "mailto:a@b.c?body=" + "z" * 100: "23d81cc4aa81d20866e4eefa3638914971266bc14e06831585a997aed3be77f3",
        }
        for text, digest in digests.items():
            with self.subTest(text[:12]):
                flat = bytes(v for row in stats.qr_matrix(text) for v in row)
                self.assertEqual(hashlib.sha256(flat).hexdigest(), digest)


class EntryPointTests(Base):
    def test_refuses_options_and_pipes(self):
        for args in ([], ["-t", "0"], ["--code"], ["--help"]):
            with self.subTest(args):
                p = subprocess.run([sys.executable, stats.__file__] + args, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                                   env=dict(os.environ, HOME=self.tmp))
                self.assertEqual(p.returncode, 1)
                self.assertEqual(p.stdout, "")
                self.assertIn("in a terminal", p.stderr)


class Done(Exception):
    pass


class Screen:
    """Fake curses window that keeps a text grid. Script items: a str or int key, bytes for
    getstr, or ("snap", name) to record the grid as it is at that moment."""

    def __init__(self, h, w, script):
        self.h, self.w, self.script = h, w, list(script)
        self.snaps, self.asked, self.finished = {}, 0, False
        self.erase()

    def getmaxyx(self):
        return self.h, self.w

    def erase(self):
        self.grid = [[" "] * self.w for _ in range(self.h)]

    def refresh(self):
        pass

    def timeout(self, ms):
        pass

    def addstr(self, y, x, s, attr=0):
        if not (0 <= y < self.h and 0 <= x < self.w):
            raise curses.error("outside")
        for i, ch in enumerate(s):
            if x + i < self.w:
                self.grid[y][x + i] = ch

    def _drain(self):
        while self.script and isinstance(self.script[0], tuple):
            self.snaps[self.script.pop(0)[1]] = "\n".join("".join(r).rstrip() for r in self.grid)

    def getch(self):
        self._drain()
        if not self.script:
            raise Done()
        key = self.script.pop(0)
        return ord(key) if isinstance(key, str) else key

    def getstr(self, y, x, n):
        self._drain()
        assert self.script and isinstance(self.script[0], bytes), "unexpected prompt"
        self.asked += 1
        return self.script.pop(0)


class TuiTests(Base):
    def setUp(self):
        super().setUp()
        for name, kw in (("has_colors", {"return_value": False}), ("curs_set", {}), ("echo", {}),
                         ("noecho", {})):
            p = mock.patch.object(curses, name, **kw)
            p.start()
            self.addCleanup(p.stop)

    def save(self, **kw):
        with open(stats.SETTINGS_FILE, "w") as f:
            json.dump(dict({"scope": self.path("data"), "days_ago": None}, **kw), f)

    def saved(self):
        with open(stats.SETTINGS_FILE) as f:
            return json.load(f)

    def ops(self, n, **kw):
        for i in range(n):
            self.session("data/s%02d" % i, {"operator_name": "op%02d" % i}, head=30, **kw)

    def drive(self, script, h=30, w=100):
        screen = Screen(h, w, script)
        try:
            stats.tui_app(screen)
            screen.finished = True
        except Done:
            pass
        self.assertTrue(screen.finished, "script ran out before the app quit")
        return screen

    def test_opens_on_report_without_questions(self):
        self.save()
        self.ops(2)
        s = self.drive([("snap", "a"), "q"])
        snap = s.snaps["a"]
        self.assertEqual(s.asked, 0)
        for text in ("operator_name", "op00", "op01", "TOTAL", "Location: " + self.path("data")):
            self.assertIn(text, snap)
        self.assertNotIn("When?", snap)

    def test_every_refresh_saves_a_json_per_day_to_records(self):
        self.save()
        self.ops(2)
        self.session("data/old", {"operator_name": "old"}, head=30, days=1)
        s = self.drive([("snap", "a"), 10, ("snap", "b"), "w", ("snap", "c"), "q"], w=300)
        where = " new session(s) to %s " % self.path("records")
        self.assertIn("Saved 3" + where + "(0 already there)", s.snaps["a"])
        for snap in "bc":
            self.assertIn("Saved 0" + where + "(3 already there)", s.snaps[snap])
        self.assertEqual(sorted(os.listdir(self.path("records"))),
                         ["rf-stats-%s-%s.json" % (stats.station_name(), date.today() - timedelta(days=d))
                          for d in (1, 0)])

    def test_a_records_file_that_cannot_be_read_is_reported_and_left_alone(self):
        self.save()
        self.ops(1)
        os.makedirs(self.path("records"))
        path = stats.export_path(stats.station_name(), date.today())
        with open(path, "w") as f:
            f.write("{not json")
        s = self.drive([("snap", "a"), "q"], w=300)
        self.assertIn("Could not save: ", s.snaps["a"])
        with open(path) as f:
            self.assertEqual(f.read(), "{not json")

    def test_scrolling_keeps_header_and_total(self):
        self.save()
        self.ops(30)
        keys = [("snap", "top"), "j", ("snap", "j"), curses.KEY_NPAGE, ("snap", "pgdn"), "q"]
        snaps = self.drive(keys, h=15).snaps
        for name, hint, shown, hidden in [("top", "rows 1-3 of 30", "op00", "op03"),
                                          ("j", "rows 2-4 of 30", "op01", "op00"),
                                          ("pgdn", "rows 5-7 of 30", "op04", "op03")]:
            with self.subTest(name):
                snap = snaps[name]
                for text in (hint, shown, "operator_name", "TOTAL"):
                    self.assertIn(text, snap)
                self.assertNotIn(hidden, snap)

    def test_sort_key_cycles_and_saves(self):
        self.save()
        self.ops(1)
        snaps = self.drive(["o", ("snap", "1"), "o", ("snap", "2"), "o", ("snap", "3"), "q"]).snaps
        self.assertIn("sorted by sessions", snaps["1"])
        self.assertIn("sorted by time", snaps["2"])
        self.assertIn("sorted by name", snaps["3"])
        self.assertEqual(self.saved()["sort"], "name")

    def test_sort_choice_written_after_first_press(self):
        self.save()
        self.ops(1)
        self.drive(["o", "q"])
        self.assertEqual(self.saved()["sort"], "sessions")

    def test_broken_session_is_counted_not_printed(self):
        self.save()
        self.ops(1)
        self.session("data/bad", raw="{nope")
        snap = self.drive([("snap", "a"), "q"]).snaps["a"]
        self.assertIn("Skipped 1 session(s)", snap)
        self.assertNotIn("Skipping", snap)
        self.assertIn("op00", snap)

    def test_no_sessions_message(self):
        self.save()
        os.makedirs(self.path("data"))
        snap = self.drive([("snap", "a"), "q"]).snaps["a"]
        self.assertIn("No sessions found for All time", snap)

    def test_table_pans_right(self):
        self.save()
        self.ops(2)
        snaps = self.drive([("snap", "a"), curses.KEY_RIGHT, ("snap", "b"), curses.KEY_LEFT,
                            ("snap", "c"), "q"], h=20, w=40).snaps
        self.assertIn("operator_name", snaps["a"])
        self.assertIn("left/right to see the rest", snaps["a"])
        self.assertNotIn("operator_name", snaps["b"])
        self.assertIn("ame", snaps["b"])
        self.assertEqual(snaps["c"], snaps["a"])

    def test_code_asks_for_name_once(self):
        self.save()
        self.ops(1)
        with mock.patch.object(stats, "copy_to_clipboard", return_value="pbcopy") as clip:
            s = self.drive(["c", ("snap", "prompt"), b"UR9", ("snap", "code"), "c", ("snap", "copied"), "x",
                            "c", ("snap", "again"), "x", "q"], h=60, w=120)
        self.assertIn(stats.NAME_PROMPT, s.snaps["prompt"])
        self.assertIn("UR9", s.snaps["code"])
        self.assertIn("Shift Report code", s.snaps["again"])
        self.assertEqual(s.asked, 1)
        with open(stats.STATION_FILE) as f:
            self.assertEqual(f.read(), "UR9\n")
        clip.assert_called_once()
        self.assertTrue(clip.call_args[0][0].startswith("RF2:"))
        self.assertIn("Copied to the clipboard with pbcopy.", s.snaps["copied"])
        self.assertIn(clip.call_args[0][0][:40], s.snaps["code"])

    def test_settings_when_last_7_days(self):
        self.save()
        self.ops(1)
        snap = self.drive(["s", "2", "3", "q", ("snap", "a"), "q"]).snaps["a"]
        self.assertEqual((self.saved()["days_ago"], self.saved()["days"]), (0, 7))
        self.assertIn("(7 days)", snap)

    def test_load_settings_ignores_invalid_values(self):
        bad = {"days": 0, "sort": "bogus", "days_ago": True, "score": "yes", "fields": [1], "scope": 5,
               "last": 1}
        self.save(**bad)
        got = stats.load_settings()
        self.assertEqual({k: got[k] for k in bad}, {"days": 1, "sort": "name", "days_ago": 0, "score": True,
                                                    "fields": ["operator_name"], "scope": None, "last": True})

    def test_load_settings_keeps_valid_values_and_survives_garbage(self):
        self.write("station", "UR7\n")
        self.save(days=7, sort="time", scope="captures", last=False, fields=["task_type"])
        got = stats.load_settings()
        self.assertEqual((got["days"], got["sort"], got["scope"], got["last"], got["fields"], got["days_ago"],
                          got["name"]), (7, "time", "captures", False, ["task_type"], None, "UR7"))
        for text in ("not json", "[1, 2]"):
            with self.subTest(text):
                self.write("settings.json", text)
                self.assertEqual(stats.load_settings()["days"], 1)


if __name__ == "__main__":
    unittest.main()
