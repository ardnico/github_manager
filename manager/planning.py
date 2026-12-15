"""Minute-resolution scheduling. All input timestamps carry explicit offsets."""
from datetime import datetime, timedelta
from statistics import median
from collections import defaultdict
from graphlib import TopologicalSorter

MIN = timedelta(minutes=1)


def moment(value):
    if not isinstance(value, str):
        raise ValueError("timestamp required")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.second or result.microsecond:
        raise ValueError("use ISO timestamps with offset at minute precision")
    return result


def stamp(value):
    return value.isoformat(timespec="minutes")


def intervals(rows):
    result = []
    for start, end in rows:
        a, b = moment(start), moment(end)
        if b <= a:
            raise ValueError("empty or reversed interval")
        result.append((a, b))
    result.sort()
    if any(a[1] > b[0] for a, b in zip(result, result[1:])):
        raise ValueError("overlapping windows")
    return result


def span(pair):
    return int((pair[1] - pair[0]) / MIN)


def covers(windows, pair):
    return any(a <= pair[0] and pair[1] <= b for a, b in windows)


def free(busy, pair):
    return all(end <= pair[0] or pair[1] <= start for start, end in busy)


def validate(data):
    windows = intervals(data["windows"])
    for pair in intervals(data.get("reserve", [])):
        if not covers(windows, pair):
            raise ValueError("reserve outside availability")
    for rows in data.get("resources", {}).values():
        intervals(rows)
    graph = {}
    for task in data["tasks"]:
        key = task["id"]
        if not isinstance(key, str) or not key.strip() or key in graph:
            raise ValueError("invalid or duplicate task ID")
        graph[key] = task.get("after", [])
        for flag in ("active", "goal", "unblocks", "urgent"):
            if flag in task and type(task[flag]) is not bool:
                raise ValueError(f"{key}: {flag} must be a boolean")
        if "priority" in task and (type(task["priority"]) is not int or task["priority"] < 1):
            raise ValueError(f"{key}: priority must be a positive integer")
        if not isinstance(task.get("priority_reason", ""), str):
            raise ValueError(f"{key}: priority_reason must be text")
        if not isinstance(graph[key], list) or not isinstance(task["title"], str):
            raise ValueError("invalid task")
        if "hands" in task and not task["hands"] and not task.get("resource"):
            raise ValueError("unattended task requires a resource")
        if not task["title"] or not task["criteria"]:
            raise ValueError("title and criteria required")
        if not isinstance(task["criteria"], list) or not all(isinstance(c, str) and c for c in task["criteria"]):
            raise ValueError("invalid criteria")
        for field in ("due", "target", "baseline", "start", "release", "check"):
            if task.get(field):
                moment(task[field])
        if not isinstance(task.get("category", ""), str):
            raise ValueError("invalid category")
        if task.get("resource") and task["resource"] not in data.get("resources", {}):
            raise ValueError("unknown resource")
        bounds = task["minutes"]
        if len(bounds) != 3 or sorted(bounds) != bounds or any(type(v) != int or v <= 0 for v in bounds):
            raise ValueError("invalid estimate")
        if "hands" in task:
            last = 0
            for begin, end in task["hands"]:
                if not (type(begin) == type(end) == int and last <= begin < end <= bounds[0]):
                    raise ValueError("invalid attendance")
                last = end
    if any(dep not in graph for deps in graph.values() for dep in deps):
        raise ValueError("missing dependency")
    return list(TopologicalSorter(graph).static_order())


def summarize(tasks, events):
    by_id = {t["id"]: t for t in tasks}
    proof = defaultdict(dict)
    completed_at = {}
    samples = defaultdict(list)
    interruptions = defaultdict(int)
    for event in sorted(events, key=lambda e: moment(e["at"])):
        key = event["task"]
        if key not in by_id:
            continue
        for criterion in event.get("met", []):
            proof[key][criterion] = event["ref"]
        for criterion in event.get("reopened", []):
            proof[key].pop(criterion, None)
        if set(by_id[key]["criteria"]) <= proof[key].keys():
            completed_at.setdefault(key, event["at"])
        else:
            completed_at.pop(key, None)
        if event.get("reason") == "interrupt":
            interruptions[event["at"][:10]] += event.get("actual") or 0
        category = event.get("category")
        if (category and event.get("estimate") and event.get("actual") is not None
                and event.get("reason") not in ("interrupt", "wait", "scope")):
            samples[category].append(event["actual"] / event["estimate"])
    return proof, samples, interruptions, completed_at


def schedule(data, events, now, upper=False, use_reserve=False):
    plan = _allocate(data, events, now, upper, use_reserve, False)
    # Try protecting immovable slots first only if it adds work without dropping a task.
    if any(t["id"] in plan["missed"] and not t.get("waiting")
           and (t.get("start") or t.get("due")) for t in data["tasks"]):
        alternative = _allocate(data, events, now, upper, use_reserve, True)
        if plan["placed"].keys() < alternative["placed"].keys():
            return alternative
    return plan


def _allocate(data, events, now, upper, use_reserve, protect_tight):
    order = validate(data)
    tasks = {t["id"]: t for t in data["tasks"]}
    _, samples, interrupts, completed_at = summarize(tasks.values(), events)
    windows = [(max(a, now), b) for a, b in intervals(data["windows"]) if b > now]
    reserve = [(max(a, now), b) for a, b in intervals(data.get("reserve", [])) if b > now]
    resources = {k: intervals(rows) for k, rows in data.get("resources", {}).items()}
    occupied = defaultdict(list)
    busy = []
    placed = {}
    missed = {}
    far = datetime.max.replace(tzinfo=now.tzinfo)
    ends = {}
    lengths = {}
    limits = {}
    estimates = {}
    for key, task in tasks.items():
        if key in completed_at:
            ends[key] = moment(completed_at[key])
        values = samples[task.get("category")]
        factor = median(values) if len(values) >= 3 and "hands" not in task else 1
        bounds = [max(1, round(n * factor)) for n in task["minutes"]]
        lengths[key] = bounds[2 if upper else 1]
        work = sum(b - a for a, b in task["hands"]) if "hands" in task else None
        estimates[key] = dict(minutes=bounds, person=[work] * 3 if work is not None else bounds,
                              samples=len(values), factor=factor, basis=task.get("estimate_basis"))
        limits[key] = moment(task["due"]) if task.get("due") else far
        if task.get("resource") and resources[task["resource"]]:
            limits[key] = min(limits[key], resources[task["resource"]][-1][1])
        if task.get("start"):
            limits[key] = min(limits[key], moment(task["start"]) + lengths[key] * MIN)
    # A running reservation is physical state, even if its deadline is missed.
    running_slots = {}
    for key, task in tasks.items():
        if key in ends or not (task.get("active") and task.get("start")):
            continue
        start = moment(task["start"])
        end = start + lengths[key] * MIN
        if start <= now < end:
            running_slots[key] = (start, end)

    running_hands = {
        k: [(a + x * MIN, a + y * MIN)
            for x, y in tasks[k].get("hands", [[0, lengths[k]]])]
        for k, (a, _) in running_slots.items()
    }
    # A successor's deadline affects ranking. Only this task's own constraints
    # can forbid its placement, particularly when a successor is blocked.
    ranking_limits = limits.copy()
    for key in reversed(order):
        if key not in ends and not tasks[key].get("waiting"):
            for dep in tasks[key].get("after", []):
                if ranking_limits[key] != far:
                    ranking_limits[dep] = min(ranking_limits[dep], ranking_limits[key] - lengths[key] * MIN)

    def latest_start(key):
        return far if ranking_limits[key] == far else ranking_limits[key] - lengths[key] * MIN

    def tight(key):
        task = tasks[key]
        earliest = max(now, moment(task["release"])) if task.get("release") else now
        return bool(task.get("start")) or latest_start(key) != far and latest_start(key) >= earliest

    def priority(key):
        task = tasks[key]
        target = moment(task["target"]) if task.get("target") else far
        slack = far - now
        if protect_tight and tight(key):
            earliest = max(now, moment(task["release"])) if task.get("release") else now
            slack = latest_start(key) - earliest
        return (key not in running_slots, not (protect_tight and task.get("start")), slack, not task.get("urgent"), not bool(task.get("start")),
                task.get("priority", float("inf")), latest_start(key),
                not task.get("unblocks"), not task.get("goal"), target,
                not task.get("active"), key)

    def rationale(key):
        task = tasks[key]
        reasons = []
        if protect_tight and tight(key):
            reasons.append("制約の厳しい時間枠を確保")
        if task.get("urgent"):
            reasons.append("緊急")
        if task.get("start"):
            reasons.append("開始固定")
        if "priority" in task:
            reasons.append(f'本人指定 {task["priority"]} {task.get("priority_reason", "")}'.strip())
        if latest_start(key) != far:
            reasons.append("期限・予約からの逆算 " + stamp(latest_start(key)))
        for name, label in (("unblocks", "後続解放"), ("goal", "週目標"), ("target", "目標日あり"), ("active", "進行中")):
            if task.get(name):
                reasons.append(label)
        return " / ".join(reasons) or "通常作業（同順位はID順）"

    pending = set(tasks) - ends.keys()
    while pending:
        ready = [k for k in pending if pending.isdisjoint(tasks[k].get("after", []))]
        key = min(ready, key=priority)
        pending.remove(key)
        task = tasks[key]
        deps = task.get("after", [])
        if task.get("waiting") or any(d in missed for d in deps):
            missed[key] = task.get("waiting") or "先行作業未配置"
            continue
        earliest = max([now, *(ends[d] for d in deps)])
        if task.get("release"):
            earliest = max(earliest, moment(task["release"]))
        duration = lengths[key]
        resource = task.get("resource")
        hands = task.get("hands", [[0, duration]])
        if task.get("start"):
            fixed = moment(task["start"])
            if task.get("release") and fixed < moment(task["release"]):
                missed[key] = "固定開始が着手可能時刻より前"
                continue
            running = task.get("active") and fixed < now < fixed + duration * MIN
            can_continue = running and all(ends[dep] <= fixed for dep in deps)
            candidates = [fixed] if fixed >= earliest or can_continue else []
        else:
            # Search possible starts within the first attended window or equipment window.
            offset = hands[0][0] if hands else 0
            slots = resources[resource] if resource else windows
            if resource:
                offset = 0
            candidates = (a + i * MIN - offset * MIN for a, b in slots
                          for i in range(max(0, int((earliest - a) / MIN) + offset), span((a, b))))
        for start in candidates:
            end = start + duration * MIN
            if end > limits[key]:
                break
            # Even a blocked or infeasible active task keeps its equipment and attendance.
            if any(other != key and resource and tasks[other].get("resource") == resource
                   and not free([slot], (start, end)) for other, slot in running_slots.items()):
                continue
            if resource and (not covers(resources[resource], (start, end))
                             or not free(occupied[resource], (start, end))):
                continue
            attendance = [(max(now, start + a * MIN), start + b * MIN)
                          for a, b in hands if start + b * MIN > now]
            if any(not free(held, part) for other, held in running_hands.items()
                   if other != key for part in attendance):
                continue
            if not all(covers(windows, pair) and free(busy, pair)
                       and (use_reserve or free(reserve, pair)) for pair in attendance):
                continue
            busy.extend(attendance)
            if resource:
                occupied[resource].append((start, end))
            placed[key] = dict(start=stamp(start), end=stamp(end), resource=resource, reason=rationale(key),
                               hands=[[stamp(a), stamp(b)] for a, b in attendance],
                               target_late=bool(task.get("target") and end > moment(task["target"])))
            ends[key] = end
            break
        else:
            missed[key] = "空き枠・設備・固定時刻の制約"
        if key not in placed:
            missed.setdefault(key, "期限または予約枠に間に合わない")
    used = sum(max(0, int((min(b, d) - max(a, c)) / MIN))
               for a, b in busy for c, d in reserve)
    return dict(placed=placed, missed=missed, estimates=estimates,
                available=sum(map(span, windows)), work=sum(map(span, busy)),
                reserve=sum(map(span, reserve)) - used,
                interrupt_day_median=median(interrupts.values()) if interrupts else None,
                completed=sorted(ends.keys() - placed.keys()))
