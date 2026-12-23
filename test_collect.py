import json
import os
import tempfile
import unittest

import collect


class CollectTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = td.name

    def write(self, rel, text):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def row(self, when, operator):
        return {"session": when.replace(" ", "_"), "datetime": when, "task_type": "pick", "operator": operator, "robot_id": "",
                "duration_s": 1.0, "metadata": {"operator_name": operator}}

    def test_read_stations_skips_comments_and_looks_under_home_unless_told_a_folder(self):
        p = self.write("stations.txt", "# lab\n\nrf@ur1  # by the door\nur2:/opt/rf-stats/\nur3:~/rf-stats\n")
        self.assertEqual(collect.read_stations(p), [("rf@ur1", "Workspace/operator-scripts/rf-stats"),
                                                    ("ur2", "/opt/rf-stats"), ("ur3", "rf-stats")])
        with self.assertRaises(ValueError):
            collect.read_stations(self.write("bad.txt", ":/opt/rf-stats\n"))

    def test_merge_writes_a_day_file_across_stations_and_keeps_a_day_it_cannot_read(self):
        a, b, c = (self.row("2026-12-21 09:00:00", "Ann"), self.row("2026-12-21 08:00:00", "Bob"),
                   self.row("2026-12-22 10:00:00", "Cy"))
        self.write("in/ur1/rf-stats-UR-1-2026-12-21.json", json.dumps([a]))
        self.write("in/ur1_again/rf-stats-UR-1-2026-12-21.json", json.dumps([a]))  # same station twice
        self.write("in/ur2/rf-stats-UR2-2026-12-21.json", json.dumps([b]))
        self.write("in/ur2/rf-stats-UR2-2026-12-22.json", json.dumps([c]))
        self.write("in/ur2/notes.json", "[]")
        out, summary = os.path.join(self.tmp, "out"), os.path.join(self.tmp, "summary")
        dirs = os.path.join(self.tmp, "in"), out, summary

        def day(d):
            with open(os.path.join(out, "rf-stats-all-%s.json" % d)) as f:
                return json.load(f)

        self.assertEqual(collect.merge(*dirs), (2, []))
        self.assertEqual(day("2026-12-21"), [{"station": "UR2", **b}, {"station": "UR-1", **a}])
        self.assertEqual(list(day("2026-12-22")[0])[0], "station")
        self.assertEqual(sorted(os.listdir(out)), ["rf-stats-all-2026-12-21.json", "rf-stats-all-2026-12-22.json"])
        self.assertEqual(sorted(os.listdir(summary)),
                         ["rf-stats-summary-2026-12-21.json", "rf-stats-summary-2026-12-22.json"])
        with open(os.path.join(summary, "rf-stats-summary-2026-12-21.json")) as f:
            self.assertEqual([(r["date"], r["operator"], r["total_sessions"]) for r in json.load(f)],
                             [("2026-12-21", "Ann", 1), ("2026-12-21", "Bob", 1)])

        bad = self.write("in/ur1/rf-stats-UR-1-2026-12-22.json", "{cut short")
        days, problems = collect.merge(*dirs)
        self.assertEqual((days, len(problems)), (1, 1))
        self.assertIn(bad, problems[0])
        self.assertEqual(day("2026-12-22"), [{"station": "UR2", **c}])

    def test_summarize_groups_by_robot_operator_task_and_status_and_averages_the_timed_sessions(self):
        def row(operator, status, duration, task="pick", robot="UR1"):
            return {"operator": operator, "task_type": task, "duration_s": duration, "robot_id": robot,
                    "metadata": {"status": status} if status else {}}

        rows = [row("Ann", "save_good", 10.0), row("ann", "save_good", 20.005), row("Ann", "save_good", None),
                row("Ann", "save_bad", 4.0), row("Ann", "save_good", 6.0, task="place"),
                row("Ann", "save_good", 8.0, robot="UR2"),
                row("Bob", None, None, robot=""), {"operator": "Bob", "task_type": "pick", "duration_s": 2.0}]
        day = {"date": "2026-12-21"}
        self.assertEqual(collect.summarize(rows, "2026-12-21"), [
            {**day, "robot_id": "UR1", "operator": "Ann", "task": "pick", "status": "bad", "total_sessions": 1, "avg_time_s": 4.0},
            {**day, "robot_id": "UR1", "operator": "Ann", "task": "pick", "status": "good", "total_sessions": 3, "avg_time_s": 15.0},
            {**day, "robot_id": "UR2", "operator": "Ann", "task": "pick", "status": "good", "total_sessions": 1, "avg_time_s": 8.0},
            {**day, "robot_id": "UR1", "operator": "Ann", "task": "place", "status": "good", "total_sessions": 1, "avg_time_s": 6.0},
            {**day, "robot_id": "", "operator": "Bob", "task": "pick", "status": "unknown", "total_sessions": 2, "avg_time_s": 2.0}])
        self.assertEqual(collect.summarize([], "2026-12-21"), [])


if __name__ == "__main__":
    unittest.main()
