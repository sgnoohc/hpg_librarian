#!/bin/env python3
"""GPU "weather" on HiPerGator: how long GPU jobs wait to start, and how busy each GPU type is.

Every run (from run.sh, every 10 min):
  1. sinfo + squeue: one snapshot row per GPU type in gpu_weather/snapshots.csv: GPUs
     total / offline / in use / free, and the pending queue split by why jobs wait:
       gpu   = Resources/Priority (waiting for GPUs to free up: the weather),
       group = QOS*/Assoc* limits (the job's own group is at its cap),
       other = dependencies, holds, array throttles, begin times, maintenance, ...
     Each pending job's time in each class is added up in pending_reasons.json, since
     Slurm keeps no record of why a job waited.
  2. sacct: every GPU job (any user) in the GPU partitions that ran since the last run.
     Finished jobs are appended to gpu_weather/jobs_<YYYY-MM>.csv (month of their end;
     permanent, since Slurm purges job records after ~6 months; months before last
     month are gzipped); running ones are kept in gpu_weather/running.csv. Each row:
     submit, eligible, start, end, GPU type, GPUs, and the hours spent pending for
     each reason (wait_gpu_h, wait_group_h, wait_other_h; to ~10 min, and blank for
     jobs that became eligible before this tracking started).
  3. gpu_weather/gpu_weather.json for the dashboard: aggregates only (no other groups'
     users or QoS names), plus our own QoS's GPU jobs (submit -> start -> end).

Wait = Start - Eligible (Eligible excludes dependency and --begin waits). It still
includes time a job sat behind its own group's QoS limit; wait_gpu_h is the part
spent waiting for GPUs. All of an array's tasks share one eligible time, so later
tasks of a big throttled array "wait" for days while GPUs sit free: the wait
statistics count each array once, by its first task to start.

Usage: gpu_weather.py                 one collection run
       gpu_weather.py --backfill 30   first load the finished jobs of the last 30 days
"""

import argparse
import datetime as dt
import fcntl
import gzip
import json
import os
import re
import shutil
import subprocess
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "gpu_weather")
SACCT, SQUEUE, SINFO = "/opt/slurm/bin/sacct", "/opt/slurm/bin/squeue", "/opt/slurm/bin/sinfo"
PARTITIONS = {"hpg-b200": "B200", "hpg-rtx6000": "RTX Pro 6000", "hpg-turin": "L4", "hwgui": "L4"}
GRES_TYPES = {"b200": "B200", "rtx_pro_6000": "RTX Pro 6000", "l4": "L4"}
TYPES = ["L4", "B200", "RTX Pro 6000"]
ANY = "Any GPU"          # pending jobs that accept several GPU types
OUR_QOS = {"avery", "avery-b", "cms.users", "cms.users-b", "p.chang", "p.chang-b", "cmsdata", "cmsdata-b"}
STATES = "R,CD,F,TO,CA,OOM,NF,PR,DL,BF"   # every state a job that started can be in
WAIT_COLS = ["wait_gpu_h", "wait_group_h", "wait_other_h"]
CLASSES = ["gpu", "group", "other"]       # same order as WAIT_COLS
JOB_COLS = ["jobid", "type", "gpus", "partition", "qos", "user", "submit", "eligible", "start", "end", "state"] + WAIT_COLS
SNAP_COLS = ["time", "scope", "type", "total", "offline", "used", "free"] + \
    [f"pend_{c}_{x}" for c in CLASSES for x in ("jobs", "gpus")] + ["pend_gpu_age_p50_h", "pend_gpu_age_max_h"]
WINDOW_DAYS = 30
OVERLAP = dt.timedelta(minutes=20)
SMOOTH_H = 3        # wait percentiles: jobs started in the last 3 h ...
MIN_JOBS = 5        # ... and only if at least this many
STEP_MAX_H = 0.5    # longest gap between snapshots credited to a pending job's reason

ap = argparse.ArgumentParser()
ap.add_argument("--backfill", type=int, default=0, metavar="DAYS")
args = ap.parse_args()
os.makedirs(OUT, exist_ok=True)
now = dt.datetime.now().replace(microsecond=0)
OFFSET = now.astimezone().strftime("%z")
ts = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S")


def log(msg):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def run(cmd, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        sys.exit(f"gpu_weather.py: {cmd[0]} failed (exit {r.returncode}): {r.stderr.strip()[-300:]}")
    return r.stdout


def write_atomic(path, text):
    with open(path + ".tmp", "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def fixed(line, widths):
    out, i = [], 0
    for w in widths:
        out.append(line[i:i + w].strip())
        i += w
    return out


def gpus_and_type(tres, partitions):
    """GPU count and type from a TRES string (gres/gpu=2,gres/gpu:b200=2); untyped
    requests take the partition's type, or ANY if they list several types."""
    m = re.search(r"gres/gpu=(\d+)", tres)
    if not m:
        return 0, None
    t = re.search(r"gres/gpu:([a-z0-9_]+)=", tres)
    if t and t.group(1) in GRES_TYPES:
        return int(m.group(1)), GRES_TYPES[t.group(1)]
    types = {PARTITIONS.get(p) for p in partitions.split(",")} - {None}
    return int(m.group(1)), (types.pop() if len(types) == 1 else ANY)


# One run at a time (a --backfill can overlap the 10-min cron run).
_lock = open(os.path.join(OUT, ".lock"), "w")
try:
    fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    log("another gpu_weather.py run is in progress; skipping")
    sys.exit(0)

state_path = os.path.join(OUT, "state.json")
state = load_json(state_path, {})
reasons_path = os.path.join(OUT, "pending_reasons.json")
reasons = load_json(reasons_path, {})   # job id -> [gpu_h, group_h, other_h, last seen (epoch)]
state.setdefault("reasons_since", ts(now))


# ---------------------------------------------------------------- 1. snapshot (sinfo + squeue)
UNUSABLE = re.compile(r"^(down|drain|drng|fail|failg|maint|unk|boot|inval|npc|futr|resv)")
per = {t: {"total": 0, "offline": 0, "used": 0, "free": 0} for t in TYPES}
seen_nodes = set()
for line in run([SINFO, "-h", "-N", "-p", ",".join(PARTITIONS),
                 "-O", "NodeHost:40,Gres:80,GresUsed:100,StateCompact:20"]).splitlines():
    host, gres, used, st = fixed(line, [40, 80, 100, 20])
    m = re.match(r"gpu:([a-z0-9_]+):(\d+)", gres)
    if host in seen_nodes or not m or m.group(1) not in GRES_TYPES:
        continue
    seen_nodes.add(host)
    t, n = GRES_TYPES[m.group(1)], int(m.group(2))
    u = re.match(r"gpu:[a-z0-9_]+:(\d+)", used)
    u = int(u.group(1)) if u else 0
    per[t]["total"] += n
    per[t]["used"] += u
    # Offline: down/drained/maintenance, not responding (*), powered off (~), or in a
    # maintenance reservation ($): no new job can start there.
    if UNUSABLE.match(st) or any(c in st for c in "*~$"):
        per[t]["offline"] += n
    else:
        per[t]["free"] += max(0, n - u)


def reason_class(r):
    if r.startswith(("Resources", "Priority")):
        return "gpu"
    if r.startswith(("QOS", "Assoc", "MaxGRES", "MaxCpu", "MaxMem", "MaxNode")):
        return "group"
    return "other"


prev = state.get("last_snapshot")
step_h = min((now - dt.datetime.fromisoformat(prev)).total_seconds() / 3600, STEP_MAX_H) if prev else 1 / 6
pending = []
for line in run([SQUEUE, "-h", "-r", "-t", "PD", "-p", ",".join(PARTITIONS),
                 "-O", "JobArrayID:30,Partition:120,QOS:30,UserName:30,SubmitTime:25,tres-alloc:250,Reason:100"]).splitlines():
    jobid, parts, qos, user, submit, tres, reason = fixed(line, [30, 120, 30, 30, 25, 250, 100])
    n, typ = gpus_and_type(tres, parts)
    if not n:
        continue
    try:
        age = max(0.0, (now - dt.datetime.fromisoformat(submit)).total_seconds() / 3600)
    except ValueError:
        age = step_h
    cls = reason_class(reason)
    e = reasons.setdefault(jobid, [0.0, 0.0, 0.0, 0])
    e[CLASSES.index(cls)] = round(e[CLASSES.index(cls)] + min(step_h, age), 3)
    e[3] = int(now.timestamp())
    ours = qos in OUR_QOS
    pending.append({"type": typ, "gpus": n, "cls": cls, "age_h": age, "ours": ours, "jobid": jobid,
                    "user": user if ours else "", "submit": submit, "reason": reason if ours else ""})
state["last_snapshot"] = ts(now)



# ---------------------------------------------------------------- 2. jobs (sacct)
tracked_from = dt.datetime.fromisoformat(state["reasons_since"]) - dt.timedelta(minutes=10)

def sacct_jobs(start, end):
    out = run([SACCT, "-a", "-X", "-n", "-P", "-S", start, "-E", end, "-s", STATES,
               "-r", ",".join(PARTITIONS), "--noconvert",
               "--format=JobID,Partition,QOS,User,Submit,Eligible,Start,End,State,AllocTRES"], timeout=900)
    rows = []
    for line in out.splitlines():
        f = line.split("|")
        if len(f) != 10:
            continue
        jobid, part, qos, user, submit, elig, start_, end_, state_, tres = f
        n, typ = gpus_and_type(tres, part)
        if not n or start_[:2] != "20":     # not a GPU job, or never started
            continue
        ours = qos in OUR_QOS
        elig = elig if elig[:2] == "20" else submit
        r = {"jobid": jobid, "type": typ, "gpus": n, "partition": part,
             "qos": qos if ours else "", "user": user if ours else "",
             "submit": submit, "eligible": elig, "start": start_,
             "end": end_ if end_[:2] == "20" else "", "state": state_.split()[0]}
        # Time pending for each reason: known only if we saw the job's whole wait.
        tracked = dt.datetime.fromisoformat(elig) >= tracked_from
        waits = reasons.get(jobid, [0.0, 0.0, 0.0])[:3]
        r.update({c: (round(w, 2) if tracked else "") for c, w in zip(WAIT_COLS, waits)})
        rows.append(r)
    return rows


def month_file(month):
    return os.path.join(OUT, f"jobs_{month}.csv")


_seen = {}
def append_finished(rows):
    """Append finished jobs to their end month's file, skipping ones already there."""
    by_month = {}
    for r in rows:
        if r["end"]:
            by_month.setdefault(r["end"][:7], []).append(r)
    added = 0
    for month, rs in by_month.items():
        path = month_file(month)
        if month not in _seen:
            _seen[month] = set(pd.read_csv(path, usecols=["jobid"], dtype=str)["jobid"]) if os.path.exists(path) else set()
        new = [r for r in rs if r["jobid"] not in _seen[month]]
        if not new:
            continue
        pd.DataFrame(new, columns=JOB_COLS).to_csv(path, mode="a", header=not os.path.exists(path), index=False)
        _seen[month].update(r["jobid"] for r in new)
        for r in new:
            reasons.pop(r["jobid"], None)
        added += len(new)
    return added


if args.backfill:
    for d in range(args.backfill, 0, -1):
        a, b = ts(now - dt.timedelta(days=d)), ts(now - dt.timedelta(days=d - 1))
        log(f"backfill {a[:10]}: {append_finished(sacct_jobs(a, b))} finished GPU jobs added")

since = state.get("last_query")
since = max(dt.datetime.fromisoformat(since) - OVERLAP, now - dt.timedelta(days=2)) if since \
    else now - dt.timedelta(hours=2)
rows = sacct_jobs(ts(since), ts(now))
added = append_finished(rows)
running = [r for r in rows if not r["end"]]
pd.DataFrame(running, columns=JOB_COLS).to_csv(os.path.join(OUT, "running.csv.tmp"), index=False)
os.replace(os.path.join(OUT, "running.csv.tmp"), os.path.join(OUT, "running.csv"))

# Snapshot rows, one per view and GPU type. "ours" = our QoS: its GPUs in use (from
# its running jobs) and its pending jobs; total / offline / free stay the cluster's.
our_used = {t: sum(r["gpus"] for r in running if r["qos"] and r["type"] == t) for t in TYPES}
snap_rows = []
for scope in ("all", "ours"):
    pend = pending if scope == "all" else [p for p in pending if p["ours"]]
    for t in TYPES + [ANY]:
        row = {"time": ts(now), "scope": scope, "type": t, **per.get(t, {"total": 0, "offline": 0, "used": 0, "free": 0})}
        if scope == "ours":
            row["used"] = our_used.get(t, 0)
        for cls in CLASSES:
            mine = [p for p in pend if p["type"] == t and p["cls"] == cls]
            row[f"pend_{cls}_jobs"] = len(mine)
            row[f"pend_{cls}_gpus"] = sum(p["gpus"] for p in mine)
        ages = [p["age_h"] for p in pend if p["type"] == t and p["cls"] == "gpu"]
        row["pend_gpu_age_p50_h"] = round(float(np.median(ages)), 2) if ages else ""
        row["pend_gpu_age_max_h"] = round(float(max(ages)), 2) if ages else ""
        snap_rows.append(row)
snap_path = os.path.join(OUT, "snapshots.csv")
if os.path.exists(snap_path) and "scope" not in open(snap_path).readline().strip().split(","):
    old = pd.read_csv(snap_path)       # rows from before the scope column: all of HiPerGator
    old.insert(1, "scope", "all")
    old.to_csv(snap_path + ".tmp", index=False)
    os.replace(snap_path + ".tmp", snap_path)
pd.DataFrame(snap_rows, columns=SNAP_COLS).to_csv(snap_path, mode="a", header=not os.path.exists(snap_path), index=False)

# Forget jobs no longer pending or running (finished ones were dropped above;
# this catches jobs cancelled while pending).
keep = {r["jobid"] for r in running}
cutoff = now.timestamp() - 2 * 86400
reasons = {k: v for k, v in reasons.items() if v[3] >= cutoff or k in keep}
write_atomic(reasons_path, json.dumps(reasons, separators=(",", ":")))
state["last_query"] = ts(now)
write_atomic(state_path, json.dumps(state))

# Months before last month aren't in the 30-day window any more: gzip them
# (~45 MB/month as CSV, ~10x smaller compressed; pandas reads .csv.gz directly).
recent = {now.strftime("%Y-%m"), (now.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")}
for f in sorted(os.listdir(OUT)):
    m = re.fullmatch(r"jobs_(\d{4}-\d{2})\.csv", f)
    if m and m.group(1) not in recent:
        with open(os.path.join(OUT, f), "rb") as src, gzip.open(os.path.join(OUT, f + ".gz.tmp"), "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.replace(os.path.join(OUT, f + ".gz.tmp"), os.path.join(OUT, f + ".gz"))
        os.remove(os.path.join(OUT, f))
        log(f"compressed {f}")


# ---------------------------------------------------------------- 3. dashboard JSON
t0 = now - dt.timedelta(days=WINDOW_DAYS)
months = sorted({(t0 + dt.timedelta(days=d)).strftime("%Y-%m") for d in range(WINDOW_DAYS + 2)})
read = lambda p: pd.read_csv(p, dtype={"jobid": str, "qos": str, "user": str})
frames = [read(month_file(m)) for m in months if os.path.exists(month_file(m))]
frames.append(read(os.path.join(OUT, "running.csv")))
alljobs = pd.concat(frames, ignore_index=True).drop_duplicates("jobid", keep="first")
for c in ("submit", "eligible", "start", "end"):
    alljobs[c] = pd.to_datetime(alljobs[c], errors="coerce")
alljobs = alljobs[alljobs["end"].isna() | (alljobs["end"] >= t0)]
jobs = alljobs[alljobs["start"] >= t0].copy()          # started in the window
jobs["wait_h"] = ((jobs["start"] - jobs["eligible"]).dt.total_seconds() / 3600).clip(lower=0)
jobs["run_h"] = (jobs["end"] - jobs["start"]).dt.total_seconds() / 3600
alljobs["ours"] = alljobs["qos"].fillna("") != ""
jobs["ours"] = jobs["qos"].fillna("") != ""
jobs = jobs.sort_values("start")
# Wait statistics: single jobs, plus each array's first task to start (arrays
# submitted before the window are left out: their first task may be older).
alljobs["array"] = alljobs["jobid"].str.extract(r"^(\d+)_", expand=False)
first = alljobs[alljobs["array"].notna()].sort_values("start").drop_duplicates("array")
first = first[first["eligible"] >= t0]
waits = jobs[~jobs["jobid"].str.contains("_") | jobs["jobid"].isin(first["jobid"])]

hours = pd.date_range(pd.Timestamp(t0).floor("h"), pd.Timestamp(now).floor("h"), freq="h")
iso = lambda t: ts(t) + OFFSET
r2 = lambda v: None if v is None or pd.isna(v) else round(float(v), 2)


WAIT_QS = {"p50": 0.5, "p75": 0.75, "p90": 0.9}
r4 = lambda v: None if v is None or pd.isna(v) else round(float(v), 4)   # waits: ~1 s resolution


def rolling_waits(d):
    """Median, 75th and 90th percentile and mean of wait_h for the jobs started in the
    SMOOTH_H hours up to the end of each hour (None with fewer than MIN_JOBS jobs)."""
    st, w = d["start"].values, d["wait_h"].values
    lo = np.searchsorted(st, (hours - pd.Timedelta(hours=SMOOTH_H - 1)).values, "left")
    hi = np.searchsorted(st, (hours + pd.Timedelta(hours=1)).values, "left")
    out = {k: [] for k in list(WAIT_QS) + ["mean"]}
    for a, b in zip(lo, hi):
        if b - a >= MIN_JOBS:
            x = w[a:b]
            for k, v in zip(WAIT_QS, np.quantile(x, list(WAIT_QS.values()))):
                out[k].append(r4(v))
            out["mean"].append(r4(x.mean()))
        else:
            for k in out:
                out[k].append(None)
    return out


def in_use(d):
    """GPUs in use, hourly mean of 10-min samples, from the jobs' start/end times."""
    grid = pd.date_range(hours[0], pd.Timestamp(now), freq="10min").values
    st = np.sort(d["start"].values)
    cs = np.concatenate([[0], np.cumsum(d.sort_values("start")["gpus"].values)])
    en = d["end"].fillna(pd.Timestamp.max)
    order = np.argsort(en.values)
    ce = np.concatenate([[0], np.cumsum(d["gpus"].values[order])])
    use = cs[np.searchsorted(st, grid, "right")] - ce[np.searchsorted(en.values[order], grid, "right")]
    s = pd.Series(use, index=grid).resample("h").mean().reindex(hours)
    return [r2(v) for v in s]


snaps = pd.read_csv(snap_path)
snaps["time"] = pd.to_datetime(snaps["time"])
snaps = snaps[snaps["time"] >= t0]


def stats(d):
    return {"n": int(len(d)), "p50_h": r2(d["wait_h"].median()) if len(d) else None,
            "p90_h": r2(d["wait_h"].quantile(0.9)) if len(d) else None,
            "mean_h": r2(d["wait_h"].mean()) if len(d) else None}


def queued(d, pend):
    """GPUs requested by jobs waiting to start (eligible -> start), hourly mean of 10-min
    samples, from the started jobs' records plus the jobs pending now. Jobs cancelled
    while waiting never started, so they aren't in it."""
    grid = pd.date_range(hours[0], pd.Timestamp(now), freq="10min").values
    el = np.concatenate([d["eligible"].values, np.array([np.datetime64(p["submit"]) for p in pend], dtype="datetime64[ns]")])
    st = np.concatenate([d["start"].values, np.full(len(pend), np.datetime64("2262-01-01"), dtype="datetime64[ns]")])
    g = np.concatenate([d["gpus"].values, np.array([p["gpus"] for p in pend], dtype=int)])
    oe, os_ = np.argsort(el), np.argsort(st)
    ce = np.concatenate([[0], np.cumsum(g[oe])])
    cs = np.concatenate([[0], np.cumsum(g[os_])])
    q = ce[np.searchsorted(el[oe], grid, "right")] - cs[np.searchsorted(st[os_], grid, "right")]
    return [r2(v) for v in pd.Series(q, index=grid).resample("h").mean().reindex(hours)]


def view(scope):
    """Dashboard data for one view: "all" (every user) or "ours" (our QoS)."""
    pick = (lambda d: d) if scope == "all" else (lambda d: d[d["ours"]])
    other = (lambda d: d[d["ours"]]) if scope == "all" else (lambda d: d)
    J, W, A, C = pick(jobs), pick(waits), pick(alljobs), other(waits)
    series = {}
    for t in TYPES:
        d = J[J["type"] == t]
        series[t] = {
            "started": [int(v) for v in d.groupby(d["start"].dt.floor("h")).size().reindex(hours, fill_value=0)],
            "wait_h": rolling_waits(W[W["type"] == t]),
            "in_use": in_use(A[A["type"] == t]),
            "total": per[t]["total"],
        }
        if scope == "ours":   # our queue over the whole window (the live checks only started 2026-12-09)
            series[t]["queued"] = queued(A[A["type"] == t], [p for p in pending if p["ours"] and p["type"] == t])
    snap_hourly = {}
    S = snaps[snaps["scope"] == scope]
    for t in TYPES + [ANY]:
        s = S[S["type"] == t].set_index("time").resample("h").mean(numeric_only=True).reindex(hours)
        snap_hourly[t] = {k: [r2(v) for v in s[k]] for k in ("pend_gpu_gpus", "pend_gpu_jobs", "pend_group_gpus")}
    now_rows = {}
    for r in (r for r in snap_rows if r["scope"] == scope):
        t = r["type"]
        d, c = W[W["type"] == t], C[C["type"] == t]
        ago = lambda x, **kw: x["start"] >= now - dt.timedelta(**kw)
        now_rows[t] = {k: (r[k] if r[k] != "" else None) for k in SNAP_COLS if k not in ("time", "scope", "type")}
        now_rows[t].update({
            "started_1h": stats(d[ago(d, hours=1)]),
            "started_24h": stats(d[ago(d, hours=24)]),
            "compare_24h": stats(c[ago(c, hours=24)]),     # the other view, for comparison
            # by job size, last 7 days: a whole 8-GPU node waits very differently from 1 GPU
            "by_size_7d": {label: stats(d[ago(d, days=7) & d["gpus"].between(lo, hi)])
                           for label, lo, hi in (("1", 1, 1), ("2-7", 2, 7), ("8+", 8, 10**6))},
        })
    return {"now": now_rows, "jobs": series, "snapshots": snap_hourly}


# Our QoS group caps (GPU / CPU / memory, shared by all GPU types), for the "ours" note.
our_caps = {}
r = subprocess.run(["/opt/slurm/bin/sacctmgr", "-n", "-P", "show", "qos", ",".join(sorted(OUR_QOS)), "format=Name,GrpTRES"],
                   capture_output=True, text=True, timeout=60)
for line in r.stdout.splitlines():
    name, _, tres = line.partition("|")
    lim = dict(kv.split("=", 1) for kv in tres.split(",") if "=" in kv)
    if int(lim.get("gres/gpu", 0) or 0) > 0:
        mem = lim.get("mem", "")
        mem = f"{int(mem[:-1]) / 1024:.0f} TB" if mem.endswith("M") and int(mem[:-1]) >= 10**6 else \
              (f"{int(mem[:-1]) // 1024} GB" if mem.endswith("M") else mem.replace("G", " GB").replace("T", " TB"))
        our_caps[name] = {"gpus": int(lim["gres/gpu"]), "cpus": int(lim.get("cpu", 0) or 0), "mem": mem}

# Our own GPU jobs: pending ones (from squeue), then the most recently submitted.
fmt = lambda t: None if pd.isna(t) else iso(t)
txt = lambda v: v if isinstance(v, str) else ""
ours = jobs[jobs["ours"]].sort_values("submit", ascending=False).head(60)
our_jobs = [{"jobid": x.jobid, "user": txt(x.user), "qos": txt(x.qos), "type": x.type, "gpus": int(x.gpus),
             "submit": fmt(x.submit), "start": fmt(x.start), "end": fmt(x.end), "wait_h": r2(x.wait_h),
             "wait_gpu_h": r2(x.wait_gpu_h), "wait_group_h": r2(x.wait_group_h), "wait_other_h": r2(x.wait_other_h),
             "run_h": r2(x.run_h), "state": x.state} for x in ours.itertuples()]
our_pending = []
for p in sorted((p for p in pending if p["ours"]), key=lambda p: p["submit"]):
    w = reasons.get(p["jobid"], [None] * 3)
    our_pending.append({"jobid": p["jobid"], "user": p["user"], "type": p["type"], "gpus": p["gpus"],
                        "submit": p["submit"] + OFFSET, "wait_h": r2(p["age_h"]), "reason": p["reason"],
                        "wait_gpu_h": r2(w[0]), "wait_group_h": r2(w[1]), "wait_other_h": r2(w[2])})

data = {
    "metadata": {"last_updated": now.astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "window_days": WINDOW_DAYS, "smooth_hours": SMOOTH_H, "min_jobs": MIN_JOBS,
                 "jobs_since": fmt(jobs["start"].min()),
                 "snapshots_since": iso(snaps["time"].min()) if len(snaps) else None,
                 "reasons_since": state["reasons_since"] + OFFSET,
                 "partitions": PARTITIONS, "our_qos": sorted(OUR_QOS), "our_caps": our_caps},
    "types": TYPES,
    "hours": [iso(h) for h in hours],
    "scopes": {"all": view("all"), "ours": view("ours")},
    "our_pending": our_pending,
    "our_jobs": our_jobs,
}
write_atomic(os.path.join(OUT, "gpu_weather.json"), json.dumps(data, separators=(",", ":")))
log(f"{len(rows)} GPU jobs seen since {since:%H:%M}, {added} finished added, {len(running)} running, "
    f"{len(pending)} pending ({len(reasons)} tracked); "
    + ", ".join(f"{t}: {per[t]['used']}/{per[t]['total']} in use" for t in TYPES))
