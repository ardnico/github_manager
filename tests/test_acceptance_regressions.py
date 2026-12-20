"""Regression cases with disposable databases, no external services."""
import io
import csv
import json
import sqlite3
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from manager.__main__ import difference
from manager.core import (apply_observations, deliver, events_at, initialize, latest,
                          observe, projection, queue_run, report, sync)
from manager.planning import moment, schedule, stamp, validate


NOW = moment("2026-12-07T09:00+09:00")


def at(minutes):
    return stamp(NOW + timedelta(minutes=minutes))


def task(name, duration=20, **fields):
    return dict(id=name, title=name, criteria=["ready"], minutes=[duration] * 3, **fields)


def ledger(*tasks):
    return dict(tasks=list(tasks), windows=[[at(0), at(60)]])


def event(name, minute=0, **fields):
    return dict(id=name, task="A", at=at(minute), ref="record-" + name, text="internal memo", **fields)


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.data = ledger(task("A"))

    def test_rejects_wrong_flag_types_and_priority(self):
        for field in ("urgent", "active", "goal", "unblocks", "priority"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate(ledger(task("A", **{field: "false"})))

    def test_manual_and_weekly_priority(self):
        entries = ledger(task("A", 30), task("B", 10, goal=True),
                         task("C", 10, priority=1, priority_reason="customer"))
        slots = schedule(entries, [], NOW)["placed"]
        self.assertEqual(list(slots), ["C", "B", "A"])
        self.assertIn("customer", slots["C"]["reason"])

    def test_zero_is_a_sample_but_none_is_unknown(self):
        entries = ledger(task("A", category="design"))
        events = [event(str(i), actual=value, estimate=20, category="design")
                  for i, value in enumerate([0, None, 10, 20])]
        estimate = schedule(entries, events, NOW)["estimates"]["A"]
        self.assertEqual((estimate["samples"], estimate["factor"]), (3, 0.5))

    def test_tight_slot_recovery_without_displacing_urgent_work(self):
        for length, expected in ((30, {"A", "B"}), (45, {"A"})):
            data = ledger(task("A", length, urgent=True), task("B", release=at(5), due=at(25)))
            plan = schedule(data, [], NOW)
            self.assertEqual(set(plan["placed"]), expected)

    def test_active_conflict_and_waiting_successor(self):
        data = ledger(task("A", active=True, start=at(-5), release=at(-1)),
                      task("B"), task("C", after=["B"], waiting="review", due=at(20)))
        self.assertEqual(set(schedule(data, [], NOW)["placed"]), {"B"})

    def test_wait_changes_preserve_placement_diff(self):
        data = ledger(task("A", waiting="review", check=at(5)))
        before = projection(data, [], NOW)
        data["tasks"][0]["check"] = at(40)
        after = projection(data, [], NOW)
        self.assertEqual(difference(before, after), {})
        self.assertEqual(difference(before, after, "waits")["A"]["after"]["check"], at(40))

    def test_corrected_event_at_earlier_time_and_tied_timestamps(self):
        observe(self.db, "manual", [event("Z", waiting="pending", met=["ready"]),
                                    event("A", waiting="")], self.data)
        observe(self.db, "manual", [event("Z", 10, reopened=["ready"])], self.data)
        rows = events_at(self.db, NOW)
        self.assertEqual(apply_observations(self.data, rows)["tasks"][0]["waiting"], "")
        self.assertEqual(schedule(self.data, rows, NOW)["completed"], ["A"])
        later = NOW + timedelta(minutes=11)
        self.assertEqual(schedule(self.data, events_at(self.db, later), later)["completed"], [])
        with self.assertRaises(ValueError):
            observe(self.db, "manual", [event("bad", met=["ready"], reopened=["ready"])], self.data)

    def test_failed_flush_retries_original_run_even_if_signal_reverts(self):
        class Full(io.StringIO):
            def flush(self):
                raise OSError("out of space")

        first = {"id": "one"}
        second = {"id": "two"}
        with self.db:
            queue_run(self.db, first, {"failed": True})
        with self.assertRaises(OSError):
            deliver(self.db, first, True, Full())
        self.assertEqual(latest(self.db, "notification"), {})
        with self.db:
            queue_run(self.db, second, {"failed": False})
        output = io.StringIO()
        deliver(self.db, second, True, output)
        self.assertEqual(json.loads(output.getvalue())["replayed"], [first])
        self.assertEqual(latest(self.db, "notification")["state"], {"failed": False})
        again = io.StringIO()
        deliver(self.db, second, True, again)
        self.assertEqual(again.getvalue(), "")

    def test_default_reports_and_reconfirmation(self):
        events = [event("a", -20, met=["ready"]), event("b", -10, reopened=["ready"]),
                  event("c", -5, met=["ready"]), event("d", -1, met=["ready"])]
        observe(self.db, "manual", events, self.data)
        events = events_at(self.db, NOW)
        config = dict(columns={"title": "=label"}, template="{evidence}")
        plan = projection(self.data, events, NOW)
        shared = report(self.data, events, plan, NOW, config, 5)
        self.assertEqual(shared["rows"][0]["completed_at"], at(-5))
        self.assertNotIn("internal memo", json.dumps(shared))
        self.assertIn("前期", shared["markdown"])
        self.assertEqual(next(csv.reader(io.StringIO(shared["csv"]))), ["'=label"])
        local = report(self.data, events, plan, NOW, config, 5, include_notes=True)
        self.assertIn("internal memo", local["markdown"])

    def test_read_source_resolves_links_before_loading(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            safe = root / "safe"
            safe.mkdir()
            source = root / "outside.json"
            source.write_text(json.dumps([event("e")]), encoding="utf-8")
            link = safe / "link"
            link.symlink_to(source)
            sources = {"external": {"type": "json", "path": str(link)}}
            status = sync(self.db, sources, self.data, NOW, [safe])
            self.assertEqual(status["external"]["error"], "PermissionError")
            self.assertEqual(events_at(self.db, NOW), [])
            self.assertTrue(sync(self.db, sources, self.data, NOW, [root])["external"]["ok"])

    def test_v1_upgrade_retains_old_state(self):
        self.db.execute("DROP TABLE outbox")
        self.db.execute("PRAGMA user_version=1")
        observe(self.db, "manual", [event("e")], self.data)
        before = events_at(self.db, NOW)
        initialize(self.db)
        self.assertEqual(events_at(self.db, NOW), before)
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], 2)


class Release051(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.data = ledger(task("A"))

    def test_active_equipment_survives_missed_deadline(self):
        for due in (at(40), at(60)):
            board = ledger(task("A", 50, start=at(0), resource="R", active=True, hands=[], due=due),
                           task("B", 15, urgent=True, resource="R"))
            board["resources"] = {"R": board["windows"]}
            plan = schedule(board, [], moment(at(10)))
            self.assertIn("B", plan["missed"])
            self.assertEqual("A" in plan["placed"], due == at(60))

    def test_positive_slack(self):
        for release in (0, 5, 10):
            for slack in (0, 1, 5):
                for duration in (15, 20):
                    data = ledger(task("A", 30, urgent=True), task("B", duration,
                                  release=at(release), due=at(release + duration + slack)))
                    self.assertEqual(schedule(data, [], NOW)["missed"], {})

    def test_private_reference_including_completion_proof(self):
        rows = [dict(event("secret", met=["ready"]), source="feed")]
        plan = projection(self.data, rows, NOW)
        private = report(self.data, rows, plan, NOW, {}, 1)
        self.assertNotIn("record-secret", json.dumps(private))
        self.assertIn("obs-", private["csv"])
        config = {"public_refs": {"feed": ["record-secret"]}}
        self.assertIn("record-secret", report(self.data, rows, plan, NOW, config, 1)["markdown"])

    def test_unchanged_revision_stream(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "events.json"
            path.write_text(json.dumps([event("x", actual=2), event("x", 2, actual=7)]))
            src = {"log": {"type": "json", "path": str(path)}}
            for expected in (2, 0):
                result = sync(self.db, src, self.data, NOW, [Path(root).resolve()])
                self.assertEqual(result["log"]["changed"], expected)
            self.assertEqual(events_at(self.db, NOW)[0]["actual"], 2)
            self.assertEqual(events_at(self.db, moment(at(3)))[0]["actual"], 7)

    def test_partial_line_and_legacy_report(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "out"
            path.write_bytes(b'{"partial":')
            with self.db:
                queue_run(self.db, {"id": "one", "report": {"csv": "old-private"}}, {})
                second = {"id": "two"}
                queue_run(self.db, second, {})
            with path.open("a") as stream:
                deliver(self.db, second, True, stream)
            retry = json.loads(path.read_bytes().splitlines()[-1])["replayed"][0]
            self.assertEqual(retry["id"], "one")
            self.assertNotIn("report", retry)

    def test_replay_withholds_reports_independent_of_planner_and_keeps_history(self):
        first = {"id": "legacy", "report": {"csv": "old-authorized-ref"}, "plan": {"work": 20}}
        second = {"id": "current-planner", "planner": "0.5.1",
                  "report": {"markdown": "revoked-ref"}, "plan": {"work": 30}}
        current = {"id": "retry", "planner": "0.5.1",
                   "report": {"rows": [{"refs": "obs-current"}]}, "plan": {"work": 30}}
        with self.db:
            queue_run(self.db, first, {"work": 20})
            queue_run(self.db, second, {"work": 30})
            queue_run(self.db, current, {"work": 30})

        original = latest(self.db, "run")
        output = io.StringIO()
        deliver(self.db, current, True, output)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["report"], current["report"])
        self.assertEqual(payload["replayed"], [
            {**{k: v for k, v in notice.items() if k != "report"}, "report_withheld": True}
            for notice in (first, second)
        ])
        self.assertEqual(latest(self.db, "run"), original)
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone(), (0,))

    def test_current_notification_keeps_report_while_replayed_report_is_withheld(self):
        with self.db:
            old = {"id": "old", "planner": "future-planner", "report": {"csv": "past-ref"}}
            queue_run(self.db, old, {"change": 1})
            current = {"id": "current", "report": {"csv": "current-ref"}}
            queue_run(self.db, current, {"change": 2})
        output = io.StringIO()
        deliver(self.db, current, False, output)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["report"], current["report"])
        self.assertEqual(payload["replayed"], [
            {"id": "old", "planner": "future-planner", "notify": True, "report_withheld": True}
        ])

    def test_legacy_and_changed_proposals(self):
        from argparse import Namespace
        from manager.__main__ import execute
        from manager.core import put, version
        put(self.db, "data", "tasks", self.data)
        args = Namespace(command="approve", config=None, id="saved")
        proposal = dict(revision=version(self.db), as_of=at(0), plan=projection(self.data, [], NOW))
        put(self.db, "proposal", args.id, proposal)
        with self.assertRaises(ValueError):
            execute(self.db, args, NOW)
        proposal.update(planner="0.5.1", use_reserve=False)
        proposal["plan"]["placed"]["A"]["end"] = at(1)
        put(self.db, "proposal", args.id, proposal)
        with self.assertRaises(ValueError):
            execute(self.db, args, NOW)
        self.assertFalse(latest(self.db, "approved"))

    def test_resource_and_attendance_trigger_notification(self):
        from argparse import Namespace
        from manager.__main__ import execute
        from manager.core import put
        self.data["resources"] = {k: self.data["windows"] for k in ("X", "Y")}
        args = Namespace(command="run", config=None, source_root=[], days=5,
                         use_reserve=False, include_notes=False)
        with TemporaryDirectory() as root:
            config = Path(root) / "config.json"
            config.write_text('{"sources": {}}')
            args.config = str(config)
            for rig, minutes, expected in (("X", 15, True), ("Y", 15, True),
                                           ("Y", 5, True), ("Y", 5, False)):
                self.data["tasks"][0].update(resource=rig, hands=[[0, minutes]])
                put(self.db, "data", "tasks", self.data)
                self.assertEqual(execute(self.db, args, NOW)["notify"], expected)
