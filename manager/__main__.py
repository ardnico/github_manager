"""Run the personal manager locally. Standard output is one JSON document."""
import argparse
import json
import os
import sqlite3
import stat
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from .core import (active_sources, apply_observations, deliver, encode, events_at,
                   initialize, latest, observe, projection, put, queue_run, report, sync, version)
from .planning import moment, stamp, validate


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def difference(before, after, field="placed"):
    old = before.get(field, {})
    new = after[field]
    return {k: {"before": old.get(k), "after": new.get(k)}
            for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)}


def execute(db, args, now):
    command = args.command
    config = load(args.config) if args.config else {}
    revision = version(db)
    if command == "history":
        return [dict(revision=r, kind=k, name=n, recorded=t, value=json.loads(v))
                for r, k, n, t, v in db.execute("SELECT revision,kind,name,recorded,value FROM history ORDER BY revision")]
    if command == "import":
        data = load(args.file)
        validate(data)
        if revision and args.revision != revision:
            raise ValueError(f"refresh status and pass --revision {revision}")
        previous = latest(db, "data").get("tasks", {})
        original = {t["id"]: t for t in previous.get("tasks", [])}
        for task in data["tasks"]:
            old = original.get(task["id"], {})
            if old.get("baseline"):
                task["baseline"] = old["baseline"]
        if original.keys() - {t["id"] for t in data["tasks"]}:
            raise ValueError("missing existing task IDs in replacement")
        put(db, "data", "tasks", data)
        return dict(revision=version(db))
    data = latest(db, "data").get("tasks")
    if data is None:
        raise ValueError("import a task file first")
    approved = latest(db, "approved").get("plan", {})
    if command == "observe":
        count = observe(db, "manual", load(args.file), data)
        return dict(changed=count, revision=version(db))
    if command == "approve":
        proposal = latest(db, "proposal")[args.id]
        if proposal.get("planner") != "0.5.1" or revision != proposal["revision"]:
            raise ValueError("stale proposal, plan again")
        as_of = moment(proposal["as_of"])
        if now < as_of or any(moment(slot["end"]) <= now or as_of <= moment(slot["start"]) < now
                              for slot in proposal["plan"]["placed"].values()):
            raise ValueError("proposal outside its execution window, plan again")
        if now > as_of and events_at(db, now) != events_at(db, as_of):
            raise ValueError("new effective observations, plan again")
        events = events_at(db, now)
        live = apply_observations(data, events)
        rebuilt = projection(live, events, as_of, proposal["use_reserve"])
        if rebuilt != proposal["plan"]:
            raise ValueError("plan no longer reproducible, plan again")
        put(db, "approved", "plan", proposal)
        return dict(approved=args.id, revision=version(db))
    if command == "estimate":
        if args.revision != revision:
            raise ValueError("refresh revision")
        task = next((t for t in data["tasks"] if t["id"] == args.id), None)
        if task is None:
            raise ValueError("unknown task")
        task.update(minutes=args.minutes, estimate_basis=args.basis)
        validate(data)
        put(db, "data", "tasks", data)
        return dict(revision=version(db))
    if command == "run":
        roots = [Path(args.config).resolve().parent] if args.config else []
        roots.extend(Path(root).expanduser().resolve(strict=True) for root in args.source_root)
        if any(not root.is_dir() for root in roots):
            raise ValueError("source roots must be directories")
        sync(db, config["sources"], data, now, roots)
    statuses = active_sources(db)
    events = events_at(db, now)
    result = dict(revision=version(db), as_of=stamp(now), sources=statuses)
    if command == "status":
        return dict(result, data=data, approved=approved, events=events)
    data = apply_observations(data, events)
    if command == "interrupt":
        changed = load(args.file)
        validate(changed)
        changed = apply_observations(changed, events)
        base = approved.get("plan") or projection(data, events, now)
        for label, allowed in (("protect", False), ("consume", True)):
            plan = projection(changed, events, now, allowed)
            result[label] = dict(plan=plan, changes=difference(base, plan),
                                 wait_changes=difference(base, plan, "waits"))
        return result
    plan = projection(data, events, now, args.use_reserve)
    base = approved.get("plan", {})
    result.update(plan=plan, changes=difference(base, plan), wait_changes=difference(base, plan, "waits"))
    if command in ("plan", "run"):
        result.update(id=uuid4().hex, planner="0.5.1", use_reserve=args.use_reserve)
        put(db, "proposal", result["id"], result)
    if command in ("report", "run"):
        result["report"] = report(data, events, plan, now, config, args.days, args.include_notes)
        for name, state in statuses.items():
            if not state["ok"]:
                result["report"]["markdown"] += (
                    f'\n取得未確認 {name}（最終成功 {state["last_success"] or "不明"}）'
                )
        if command == "run":
            order = sorted(plan["placed"], key=lambda key: plan["placed"][key]["start"])
            signal = dict(order=order, actions=plan["actions"], missed=plan["missed"], upper=plan["upper_missed"],
                          constraints=[{k: v for k, v in t.items() if k in ("id", "minutes", "due", "start", "target", "release",
                              "resource", "hands", "after", "active", "priority", "urgent", "waiting", "check")}
                                       for t in data["tasks"]],
                          windows=data["windows"], reserve=data.get("reserve", []), resources=data.get("resources", {}),
                          completed=plan["completed"], failures=sorted(k for k, v in statuses.items() if not v["ok"]),
                          checks=[t["id"] for t in data["tasks"] if t.get("check") and moment(t["check"]) <= now
                                  and t["id"] not in plan["completed"]])
            queue_run(db, result, signal)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--at", type=moment)
    parser.add_argument("--config")
    parser.add_argument("--source-root", action="append", default=[])
    parser.add_argument("--include-notes", action="store_true")
    parser.add_argument("--format", choices=("json", "markdown", "csv"), default="json")
    parser.add_argument("--revision", type=int)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--use-reserve", action="store_true")
    parser.add_argument("--notify-only", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("import", "interrupt", "observe"):
        sub.add_parser(name).add_argument("file")
    for name in ("status", "history", "plan", "run", "report"):
        sub.add_parser(name)
    sub.add_parser("approve").add_argument("id")
    estimate = sub.add_parser("estimate")
    estimate.add_argument("id")
    estimate.add_argument("minutes", type=int, nargs=3)
    estimate.add_argument("--basis", required=True)
    args = parser.parse_args()
    if args.days < 1 or (args.notify_only and args.command != "run"):
        parser.error("invalid days or notify-only mode")
    if args.format != "json" and args.command != "report":
        parser.error("--format markdown/csv requires report")
    if args.include_notes and args.command != "report":
        parser.error("--include-notes is restricted to local reports")
    now = args.at or datetime.now().astimezone().replace(second=0, microsecond=0)
    os.umask(0o077)
    if os.name == "posix" and Path(args.db).exists():
        mode = stat.S_IMODE(Path(args.db).stat().st_mode)
        if mode & 0o077:
            print(f"warning: DB permissions {mode:04o} permit group/other access, use 0600", file=sys.stderr)
    db = sqlite3.connect(args.db, timeout=10)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            initialize(db)
            result = execute(db, args, now)
            if args.command != "run":
                body = encode(result) if args.format == "json" else result["report"][args.format]
        if args.command == "run":
            deliver(db, result, args.notify_only, sys.stdout)
        else:
            print(body, end="" if args.format == "csv" else "\n")
    finally:
        db.close()
    if args.command == "run" and any(not v["ok"] for v in result["sources"].values()):
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error, AttributeError, IndexError, OverflowError) as exc:
        print(f"manager: {exc}", file=sys.stderr)
        sys.exit(1)
