"""Versioned local ledger, read-only source adapters and report generation."""
import csv
import io
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean

from .planning import moment, schedule, stamp, summarize, validate


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def initialize(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > 1:
        raise ValueError("unsupported database version")
    if version == 0:
        db.execute("CREATE TABLE history(kind TEXT, name TEXT, revision INTEGER PRIMARY KEY, recorded TEXT, value TEXT)")
        db.execute("CREATE INDEX lookup ON history(kind,name,revision)")
        db.execute("PRAGMA user_version=1")


def latest(db, kind):
    rows = db.execute("SELECT name,value,max(revision) FROM history WHERE kind=? GROUP BY name", (kind,))
    return {name: json.loads(value) for name, value, _ in rows}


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


def observe(db, source, rows, data):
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
        if row.get("check"):
            moment(row["check"])
        if "waiting" in row and not isinstance(row["waiting"], str):
            raise ValueError("waiting requires a string")
        if not isinstance(row.get("category", ""), str):
            raise ValueError("invalid category")
        name = encode([source, row["id"]])
        changes += put(db, "event", name, dict(row, source=source))
    return changes


def read_source(spec, previous, data):
    path = Path(spec["path"]).expanduser().resolve(strict=True)
    if spec["type"] == "json":
        return json.loads(path.read_text(encoding="utf-8")), None
    if spec["type"] != "git":
        raise ValueError("source type must be json or git")

    def git(*args):
        return subprocess.run(["git", "-C", str(path), "--no-pager", *args], check=True,
                              timeout=30, capture_output=True, encoding="utf-8").stdout.strip()

    head = git("rev-parse", "--verify", "HEAD")
    cursor = previous.get("cursor")
    revision = f"{cursor}..{head}" if cursor else head
    log = git("log", "--reverse", "--format=%H%x09%cI%x09%s", revision, "--")
    rows = []
    for line in log.splitlines():
        sha, date, title = line.split("\t", 2)
        for task in data["tasks"]:
            key = task["id"]
            if f"[{key}]" in title:
                at = datetime.fromisoformat(date).replace(second=0)
                rows.append(dict(id=sha + "/" + key, at=stamp(at), task=key, text=title, ref=sha))
    return rows, head


def sync(db, sources, data, now):
    prior = latest(db, "sync")
    statuses = {}
    for source, spec in sources.items():
        if source == "manual":
            raise ValueError("manual is reserved")
        old = prior.get(source, {})
        db.execute("SAVEPOINT adapter")
        try:
            rows, cursor = read_source(spec, old, data)
            count = observe(db, source, rows, data)
            status = dict(ok=True, last_success=stamp(now), cursor=cursor, changed=count)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
            db.execute("ROLLBACK TO adapter")
            status = dict(ok=False, last_success=old.get("last_success"), cursor=old.get("cursor"),
                          error=type(exc).__name__, changed=0)
        db.execute("RELEASE adapter")
        statuses[source] = status
        put(db, "sync", source, status)
    return statuses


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


def report(data, events, plan, now, config, days):
    start = now.replace(hour=0, minute=0) - timedelta(days=days - 1)
    proof, _, _ = summarize(data["tasks"], events)
    current = [e for e in events if moment(e["at"]) >= start]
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
        if baseline and slot:
            difference = str(int((moment(slot["end"]) - moment(baseline)).total_seconds() / 60)) + "分"
        rows.append(dict(id=key, title=task["title"], baseline=baseline or "不明",
                         due=task.get("due") or "未設定", forecast=forecast, delta=difference,
                         actual=" / ".join(e["text"] for e in observed) or "期間内の記録なし",
                         remaining="、".join(missing), reason=plan["missed"].get(key, task.get("reason", "")),
                         next=task.get("next", ""), check=task.get("check", ""),
                         refs=", ".join(dict.fromkeys(refs + list(proof[key].values())))))
    columns = config.get("columns", {key: key for key in rows[0]}) if rows else {}
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(columns.values())
    for row in rows:
        writer.writerow(["'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
                         for value in (str(row[key]) for key in columns)])
    def summary(items):
        known = [e["actual"] for e in items if e.get("actual") is not None]
        errors = [abs(e["actual"] - e["estimate"]) for e in items
                  if e.get("actual") is not None and e.get("estimate") is not None]
        return dict(events=len(items), known_minutes=sum(known) if known else None,
                    unknown=len(items) - len(known), mean_absolute_error=mean(errors) if errors else None)
    evidence = [f'- {e["task"]} {e["at"]} {e["text"]} [{e["source"]} / {e["ref"]}]'
                for e in current]
    sections = dict(period=f"{stamp(start)} 〜 {stamp(now)}",
                    evidence="\n".join(evidence) or "期間内の記録なし",
                    issues="\n".join(f'- {r["id"]} {r["reason"]} {r["check"]}' for r in rows if r["reason"]) or "記録なし",
                    next="\n".join(f'- {r["id"]} 未達条件「{r["remaining"]}」 {r["next"]}（見込み {r["forecast"]}）'
                                   for r in rows if r["remaining"]) or "残項目なし")
    template = config.get("template", "# 週報案 {period}\n## 実績・根拠\n{evidence}\n## 調整事項\n{issues}\n## 残課題・次の作業\n{next}")
    return dict(markdown=template.format(**sections), csv=output.getvalue(),
                current=summary(current), previous=summary(prior), rows=rows)
