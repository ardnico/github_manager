import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from manager.planning import moment, schedule

MORNING = "2026-12-08T08:50+09:00"
EVENING = "2026-12-08T16:30+09:00"


def example(name):
    return json.loads(Path(f"examples/{name}.json").read_text(encoding="utf-8"))


class TestManager(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "db"
        self.data = example("day")
        self.cli("import", "examples/day.json")

    def cli(self, *args, at=MORNING, code=0):
        result = subprocess.run([sys.executable, "-m", "manager", "--db", self.db, "--at", at, *args],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout) if result.stdout else None

    def file(self, value):
        path = self.root / "input.json"
        path.write_text(json.dumps(value))
        return path

    def plan(self, events=()):
        return schedule(self.data, events, moment(MORNING))

    def test_pilot(self):
        result = self.cli("plan")
        plan = result["plan"]
        self.assertEqual((plan["work"], plan["reserve"], plan["available"]), (150, 30, 180))
        self.assertEqual(plan["placed"]["DEV-1"]["start"], "2026-12-08T09:15+09:00")
        self.assertEqual(plan["estimates"]["OPS-1"]["person"], [30]*3)
        self.assertIn("DEV-3", plan["upper_missed"])
        self.cli("approve", result["id"])
        before = self.cli("status")
        impact = self.cli("interrupt", "examples/interrupt.json")
        self.assertIn("DEV-3", impact["protect"]["plan"]["missed"])
        self.assertEqual(impact["consume"]["plan"]["reserve"], 0)
        self.assertEqual(self.cli("status"), before)

    def test_estimate_stale(self):
        first = self.cli("plan")
        self.cli("--revision", str(first["revision"]), "estimate", "DEV-3", "20", "22", "25", "--basis", "trial")
        self.cli("approve", first["id"], code=1)
        self.assertEqual(self.plan()["estimates"]["DEV-3"]["minutes"][1], 30)
        self.assertEqual(self.cli("plan")["plan"]["estimates"]["DEV-3"]["minutes"][1], 22)

    def test_cycle(self):
        self.data["tasks"][1]["after"] = ["DEV-2"]
        with self.assertRaises(ValueError):
            self.plan()

    def test_resource_conflict(self):
        self.data["tasks"].append(dict(self.data["tasks"][0], id="OPS-2", hands=[]))
        self.assertEqual(len(self.plan()["missed"]), 1)

    def test_wait_and_deadline(self):
        self.data["tasks"][1]["waiting"] = "回答待ち"
        self.data["tasks"][3]["due"] = MORNING
        self.assertEqual(set(self.plan()["missed"]), {"DEV-1", "DEV-2", "DEV-3"})

    def test_rollback(self):
        rows = example("events")
        rows[-1]["met"] = ["invalid"]
        self.cli("observe", self.file(rows), code=1)
        self.assertEqual(self.cli("status", at=EVENING)["events"], [])

    def test_duplicate_revision_and_reopen(self):
        self.cli("observe", "examples/events.json")
        self.assertEqual(self.cli("observe", "examples/events.json")["changed"], 0)
        rows = example("events")
        rows[0].update(met=[], reopened=["準備済み"])
        self.assertEqual(self.cli("observe", self.file(rows))["changed"], 1)
        self.assertEqual(self.cli("plan", at=EVENING)["plan"]["completed"], ["OPS-1"])
        self.assertEqual(len(self.cli("status", at=EVENING)["events"]), 4)

    def test_run(self):
        args = ("--config", "examples/config.json", "--notify-only", "run")
        first = self.cli(*args, at=EVENING)
        self.assertEqual(first["report"]["current"]["known_minutes"], 150)
        self.assertIn("T-1", first["report"]["markdown"])
        self.assertIn("判定基準", first["plan"]["missed"]["DEV-2"])
        self.assertIn("2026-12-10T12:00", first["report"]["markdown"])
        self.assertIn("未達条件", first["report"]["csv"])
        self.assertEqual(first["report"]["rows"][2]["remaining"], "C")
        self.assertIsNone(self.cli(*args, at=EVENING))
        broken = example("config")
        broken["sources"]["demo"]["path"] = str(self.root / "missing")
        second = self.cli("--config", self.file(broken), "run", at=EVENING, code=2)
        self.assertEqual(second["sources"]["demo"]["last_success"], EVENING)
        self.assertTrue(second["notify"])
        self.assertEqual(second["report"]["current"]["known_minutes"], 150)

    def test_git(self):
        def git(*args):
            subprocess.run(["git", "-C", self.root, *args], capture_output=True, check=True)
        git("init")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "[DEV-1] draft")
        config = self.file({"sources": {"local": {"type": "git", "path": str(self.root)}}})
        args = ("--config", config, "run")
        self.assertEqual(self.cli(*args)["sources"]["local"]["changed"], 1)
        self.assertEqual(self.cli(*args)["sources"]["local"]["changed"], 0)

    def test_calibration(self):
        events = [dict(task="DEV-1", category="prep", at=MORNING, estimate=30, actual=36) for _ in range(3)]
        self.assertEqual(self.plan(events)["estimates"]["DEV-1"]["minutes"], [30, 36, 42])
        self.assertEqual(self.plan(events[:2])["estimates"]["DEV-1"]["factor"], 1)

    def test_no_future_evidence(self):
        self.cli("observe", "examples/events.json")
        self.assertEqual(self.cli("report")["report"]["current"]["events"], 0)


    def test_active(self):
        self.data["tasks"][0]["active"] = True
        plan = schedule(self.data, [], moment("2026-12-08T10:10+09:00"))
        self.assertEqual(plan["placed"]["OPS-1"]["hands"][0][0], "2026-12-08T10:15+09:00")

    def test_concurrent_approval(self):
        old = self.cli("plan")
        self.cli("observe", "examples/events.json")
        self.cli("approve", old["id"], code=1)

    def test_bad_inputs(self):
        self.data["tasks"][0]["minutes"] = [90, 30, 45]
        with self.assertRaises(ValueError):
            self.plan()
        with self.assertRaises(ValueError):
            moment("2026-12-08T09:00")

    def test_competing_jobs(self):
        args = [sys.executable, "-m", "manager", "--db", self.db, "--at", EVENING,
                "--config", "examples/config.json", "--notify-only", "run"]
        jobs = [subprocess.Popen(args, stdout=subprocess.PIPE) for _ in range(2)]
        outputs = [job.communicate()[0] for job in jobs]
        self.assertEqual(sum(bool(out) for out in outputs), 1)
        self.assertEqual([job.returncode for job in jobs], [0, 0])
