"""Versioned local ledger, read-only source adapters and report generation."""
import csv
import hashlib
import os
import io
import json
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean

from .planning import moment, schedule, stamp, summarize, validate


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def initialize(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > 2:
        raise ValueError("unsupported database version")
    if version == 0:
        db.execute("CREATE TABLE history(kind TEXT, name TEXT, revision INTEGER PRIMARY KEY, recorded TEXT, value TEXT)")
        db.execute("CREATE INDEX lookup ON history(kind,name,revision)")
    if version < 2:
        db.execute("CREATE TABLE outbox(revision INTEGER PRIMARY KEY, signal TEXT NOT NULL)")
        db.execute("PRAGMA user_version=2")


def latest(db, kind):
    rows = db.execute("SELECT name,value,max(revision) FROM history WHERE kind=? GROUP BY name", (kind,))
    return {name: json.loads(value) for name, value, _ in rows}


def events_at(db, now):
    """Choose the last applicable revision per ID, then replay in effective order."""
    applicable = {}
    for name, revision, raw in db.execute(
            "SELECT name,revision,value FROM history WHERE kind='event' ORDER BY revision"):
        event = json.loads(raw)
        at = moment(event["at"])
        if at <= now:
            applicable[name] = (at, revision, event)
    return [event for _, _, event in sorted(applicable.values())]


def put(db, kind, name, value):
    body = encode(value)
    current = db.execute("SELECT value FROM history WHERE kind=? AND name=? ORDER BY revision DESC LIMIT 1",
                         (kind, name)).fetchone()
    if current and current[0] == body:
        return False
    db.execute("INSERT INTO history(kind,name,recorded,value) VALUES (?,?,?,?)",
               (kind, name, datetime.now(timezone.utc).isoformat(), body))
    return True


def version(db):
    return db.execute("SELECT coalesce(max(revision),0) FROM history WHERE kind IN ('data','event','approved')").fetchone()[0]


def queue_run(db, result, signal):
    pending = db.execute("SELECT signal FROM outbox ORDER BY revision DESC LIMIT 1").fetchone()
    previous = json.loads(pending[0]) if pending else latest(db, "notification").get("state")
    result["notify"] = signal != previous
    put(db, "run", result["id"], result)
    if result["notify"]:
        db.execute("INSERT INTO outbox VALUES(last_insert_rowid(),?)", (encode(signal),))


def deliver(db, result, notify_only, output):
    # Serialize dispatch after committing the observations. Never acknowledge a
    # failed flush. A crash after flush can repeat a delivery with the same ID.
    with db:
        db.execute("BEGIN IMMEDIATE")
        pending = db.execute(
            "SELECT o.revision,o.signal,h.value FROM outbox o JOIN history h USING(revision) "
            "WHERE o.revision <= (SELECT revision FROM history WHERE kind='run' AND name=?) "
            "ORDER BY o.revision", (result["id"],)
        ).fetchall()
        if not pending and notify_only:
            return
        payload = dict(result, notify=bool(pending))
        if pending:
            retries = [json.loads(row[2]) for row in pending]
            if retries[-1]["id"] == result["id"]:
                retries.pop()
            if retries:
                # A stored report can contain references permitted only when it was generated.
                for retry in retries:
                    if "report" in retry:
                        retry.pop("report")
                        retry["report_withheld"] = True
                payload["replayed"] = retries
        # Do not join a retry to a partial JSON line left by a short write.
        regular = hasattr(output, "fileno") and not isinstance(output, io.StringIO) and stat.S_ISREG(os.fstat(output.fileno()).st_mode)
        separator = "\n" if regular and "replayed" in payload and os.fstat(output.fileno()).st_size else ""
        print(separator + encode(payload), file=output, flush=True)
        if regular:
            os.fsync(output.fileno())
        if pending:
            put(db, "notification", "state", json.loads(pending[-1][1]))
            db.execute("DELETE FROM outbox WHERE revision <= ?", (pending[-1][0],))


def observe(db, source, rows, data, *, validate_only=False):
    tasks = {t["id"]: t for t in data["tasks"]}
    if not isinstance(rows, list):
        raise ValueError("event array required")
    changes = 0
    for row in rows:
        task = tasks[row["task"]]
        moment(row["at"])
        for key in ("id", "ref", "text"):
            if not isinstance(row[key], str) or not row[key].strip():
                raise ValueError("missing event field " + key)
        for key in ("actual", "estimate"):
            if row.get(key) is not None and (type(row[key]) != int or row[key] < 0):
                raise ValueError("invalid work minutes")
        for field in ("met", "reopened"):
            values = row.get(field, [])
            if not isinstance(values, list) or not set(values) <= set(task["criteria"]):
                raise ValueError("unknown completion criterion")
        if set(row.get("met", [])) & set(row.get("reopened", [])):
            raise ValueError("same criterion in met and reopened")
        if "report_text" in row and not isinstance(row["report_text"], str):
            raise ValueError("report_text must be a string")
        if row.get("check"):
            moment(row["check"])
        if "waiting" in row and not isinstance(row["waiting"], str):
            raise ValueError("waiting requires a string")
        if not isinstance(row.get("category", ""), str):
            raise ValueError("invalid category")
        name = encode([source, row["id"]])
        if not validate_only:
            changes += put(db, "event", name, dict(row, source=source))
    return changes


def read_source(spec, previous, data, roots):
    path = Path(spec["path"]).expanduser().resolve(strict=True)
    if not any(path.is_relative_to(root) for root in roots):
        raise PermissionError("source outside approved directories")
    if spec["type"] == "json":
        if not (path.is_file() or stat.S_ISFIFO(path.stat().st_mode)):
            raise ValueError("JSON source must be a file or named pipe")
        return json.loads(path.read_text(encoding="utf-8")), None
    if spec["type"] != "git":
        raise ValueError("source type must be json or git")

    def git(*args):
        return subprocess.run(["git", "-C", str(path), "--no-pager", *args], check=True,
                              timeout=30, capture_output=True, encoding="utf-8").stdout

    if Path(git("rev-parse", "--show-toplevel").rstrip("\n")).resolve() != path:
        raise ValueError("use the repository root for a Git source")
    head = git("rev-parse", "--verify", "HEAD").strip()
    cursor = previous.get("cursor")
    revision = f"{cursor}..{head}" if cursor else head
    log = git("log", "--reverse", "--format=%H%x09%cI%x09%s", revision, "--")
    rows = []
    for line in log.splitlines():
        sha, date, title = line.split("\t", 2)
        keys = [t["id"] for t in data["tasks"] if f'[{t["id"]}]' in title]
        if not keys:
            continue
        names = git("diff-tree", "--root", "-m", "--no-commit-id", "--name-only",
                    "-r", "-z", sha, "--")
        paths = sorted(set(names.rstrip("\0").split("\0"))) if names else []
        at = datetime.fromisoformat(date).replace(second=0)
        for key in keys:
            rows.append(dict(id=sha + "/" + key, at=stamp(at), task=key, text=title, ref=sha, paths=paths))
    return rows, head


def sync(db, sources, data, now, roots):
    prior = latest(db, "sync")
    statuses = {}
    for source, spec in sources.items():
        if source == "manual":
            raise ValueError("manual is reserved")
        old = prior.get(source, {})
        db.execute("SAVEPOINT adapter")
        try:
            rows, cursor = read_source(spec, old, data, roots)
            if spec["type"] == "json":
                digest = hashlib.sha256(encode(rows).encode()).hexdigest()
                unchanged = latest(db, "snapshot").get(source) == digest
                count = observe(db, source, rows, data, validate_only=unchanged)
                if not unchanged:
                    put(db, "snapshot", source, digest)
            else:
                count = observe(db, source, rows, data)
            status = dict(ok=True, last_success=stamp(now), cursor=cursor, changed=count)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
            db.execute("ROLLBACK TO adapter")
            status = dict(ok=False, last_success=old.get("last_success"), cursor=old.get("cursor"),
                          error=type(exc).__name__, changed=0)
        db.execute("RELEASE adapter")
        statuses[source] = status
        put(db, "sync", source, status)
    put(db, "sources", "active", sorted(sources))
    return statuses


def active_sources(db):
    statuses = latest(db, "sync")
    active = latest(db, "sources").get("active", statuses)
    return {key: statuses[key] for key in active}


def apply_observations(data, events):
    tasks = {task["id"]: dict(task) for task in data["tasks"]}
    for event in events:
        task = tasks.get(event["task"])
        if task is None:
            continue
        if "waiting" in event:
            task["waiting"] = event["waiting"]
            task.pop("check", None)
        if event.get("check"):
            task["check"] = event["check"]
    return dict(data, tasks=list(tasks.values()))


def projection(data, events, now, use_reserve=False):
    normal = schedule(data, events, now, use_reserve=use_reserve)
    upper = schedule(data, events, now, upper=True, use_reserve=use_reserve)
    normal["upper_missed"] = upper["missed"]
    normal["upper_end"] = {k: v["end"] for k, v in upper["placed"].items()}
    normal["upper_work"] = upper["work"]
    normal["suggested_reserve"] = normal["interrupt_day_median"]
    normal["actions"] = []
    normal["waits"] = {task["id"]: dict(reason=task["waiting"], check=task.get("check"))
                       for task in data["tasks"] if task.get("waiting") and task["id"] not in normal["completed"]}
    for task in data["tasks"]:
        key = task["id"]
        if key in normal["completed"]:
            continue
        if key in normal["missed"]:
            normal["actions"].append(dict(id=key, action="確認" if task.get("waiting") else "日程・範囲調整",
                                          check=task.get("check"), reason=normal["missed"][key]))
        elif key in upper["missed"] or normal["placed"][key]["target_late"]:
            normal["actions"].append(dict(id=key, action="予備枠・目標日の再確認"))
    return normal


def report_description(event, include_notes):
    if include_notes:
        return event["text"]
    if event["source"] == "manual" and event.get("report_text"):
        return event["report_text"]
    parts = []
    if event.get("met"):
        parts.append("確認済み " + "、".join(event["met"]))
    if event.get("reopened"):
        parts.append("再確認 " + "、".join(event["reopened"]))
    if "waiting" in event:
        parts.append("回答待ち" if event["waiting"] else "待機解除")
    if event.get("actual") is not None:
        parts.append(f'実働 {event["actual"]}分')
    return " / ".join(parts) or "活動記録あり"


def csv_cell(value):
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def report(data, events, plan, now, config, days, include_notes=False):
    start = now.replace(hour=0, minute=0) - timedelta(days=days - 1)
    if not include_notes:
        def shareable(e):
            allowed = config.get("public_refs", {}).get(e.get("source"), [])
            return e.get("source") == "manual" or (isinstance(allowed, list) and e["ref"] in allowed)

        events = [e if shareable(e) else dict(
            e, ref="obs-" + hashlib.sha256(encode([e.get("source"), e["id"]]).encode()).hexdigest()[:20])
            for e in events]
    proof, _, _, completed_at = summarize(data["tasks"], events)
    current = [dict(e, description=report_description(e, include_notes))
               for e in events if moment(e["at"]) >= start]
    prior = [e for e in events if start - timedelta(days=days) <= moment(e["at"]) < start]
    rows = []
    for task in data["tasks"]:
        key = task["id"]
        observed = [e for e in current if e["task"] == key]
        refs = [e["ref"] for e in observed]
        missing = sorted(set(task["criteria"]) - proof[key].keys())
        slot = plan["placed"].get(key, {})
        forecast = slot.get("end", "未定") if missing else "完了条件確認済み"
        baseline = task.get("baseline")
        difference = ""
        end = completed_at.get(key) or slot.get("end")
        if baseline and end:
            difference = str(int((moment(end) - moment(baseline)).total_seconds() / 60)) + "分"
        rows.append(dict(id=key, title=task["title"], baseline=baseline or "不明",
                         due=task.get("due") or "未設定", forecast=forecast, delta=difference,
                         completed_at=completed_at.get(key, ""),
                         actual=" / ".join(e["description"] for e in observed) or "期間内の記録なし",
                         remaining="、".join(missing), reason=plan["missed"].get(key, task.get("reason", "")),
                         next=task.get("next", ""), check=task.get("check", ""),
                         refs=", ".join(dict.fromkeys(refs + list(proof[key].values())))))
    columns = config.get("columns", {key: key for key in rows[0]}) if rows else {}
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([csv_cell(label) for label in columns.values()])
    for row in rows:
        writer.writerow([csv_cell(row[key]) for key in columns])
    def summary(items):
        known = [e["actual"] for e in items if e.get("actual") is not None]
        errors = [abs(e["actual"] - e["estimate"]) for e in items
                  if e.get("actual") is not None and e.get("estimate") is not None]
        return dict(events=len(items), known_minutes=sum(known) if known else None,
                    unknown=len(items) - len(known), mean_absolute_error=mean(errors) if errors else None)
    this_period, previous = summary(current), summary(prior)
    def minutes(stats):
        value = stats["known_minutes"]
        return f"{value}分" if value is not None else "未記録"

    comparison = (f'記録済み実働　当期 {minutes(this_period)}（時間不明 {this_period["unknown"]}件）'
                  f'／前期 {minutes(previous)}（時間不明 {previous["unknown"]}件）')
    evidence = [f'- {e["task"]} {e["at"]} {e["description"]} [{e["source"]} / {e["ref"]}]'
                for e in current]
    sections = dict(period=f"{stamp(start)} 〜 {stamp(now)}",
                    comparison=comparison,
                    evidence="\n".join(evidence) or "期間内の記録なし",
                    issues="\n".join(f'- {r["id"]} {r["reason"]} {r["check"]}' for r in rows if r["reason"]) or "記録なし",
                    next="\n".join(f'- {r["id"]} 未達条件「{r["remaining"]}」 {r["next"]}（見込み {r["forecast"]}）'
                                   for r in rows if r["remaining"]) or "残項目なし")
    template = config.get("template", "# 週報案 {period}\n## 実績・根拠\n{evidence}\n## 調整事項\n{issues}\n## 残課題・次の作業\n{next}")
    markdown = template.format(**sections)
    if comparison not in markdown:
        markdown += "\n\n" + comparison
    return dict(markdown=markdown, csv=output.getvalue(),
                current=this_period, previous=previous, rows=rows)
