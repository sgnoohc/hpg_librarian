#!/bin/env python3
"""How busy our GPUs are: GPU utilization and GPU memory of the GPU jobs in our QoSes.

Slurm samples each job's GPU use through NVML (TRES gres/gpuutil in %, gres/gpumem).
Two different things can be read back:

  1. Finished jobs, every user (sacct): the PEAK of each step, not an average. Slurm
     stores the same number in TRESUsageInAve and TRESUsageInMax: a test job that was
     100% busy for 2 min and idle for the next 2 is on record as 100. A low peak means
     the GPU was never busy; a high one does not mean it was busy all the time.
     -> gpu_util/jobs_<YYYY-MM>.csv (month of the job's end; permanent, since Slurm
        purges its records after ~6 months; gres/gpuutil is recorded since ~2026-10-10).
  2. Running jobs of the user running this script (sstat): the utilization right now.
     Slurm refuses sstat on other users' jobs ("Invalid user id"). Sampled every run
     (10 min), so these jobs also get a true average.
     -> gpu_util/samples_<YYYY-MM>.csv

A job on several GPUs reports the sum over them (4 busy GPUs = 400), so every number
here is divided by the job's GPU count. gpu_util/gpu_util.json is for the dashboard.

Usage: gpu_util.py                 one collection run (from run.sh, every 10 min)
       gpu_util.py --backfill 75   first load the finished jobs of the last 75 days
"""

import argparse
import csv
import datetime as dt
import fcntl
import getpass
import json
import os
import re
import subprocess
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "gpu_util")
SACCT, SQUEUE, SSTAT = "/opt/slurm/bin/sacct", "/opt/slurm/bin/squeue", "/opt/slurm/bin/sstat"
QOS = ["avery", "avery-b", "cms.users", "cms.users-b", "p.chang", "p.chang-b"]
PARTITIONS = {"hpg-b200": "B200", "hpg-rtx6000": "RTX Pro 6000", "hpg-turin": "L4", "hwgui": "L4"}
GRES_TYPES = {"b200": "B200", "rtx_pro_6000": "RTX Pro 6000", "l4": "L4"}
DONE = "CD,F,TO,CA,OOM,NF,PR,DL,BF"
JOB_COLS = ["jobid", "user", "qos", "type", "gpus", "start", "end", "state", "peak_util", "peak_mem_gb"]
SAMPLE_COLS = ["time", "jobid", "user", "qos", "type", "gpus", "util", "mem_gb"]
WINDOW_DAYS = 30
MIN_RUN_S = 120       # shorter jobs stay out of the dashboard: too short to say anything
MIN_SAMPLES = 3       # samples needed before a job gets an average
OVERLAP = dt.timedelta(minutes=30)

now = dt.datetime.now().replace(microsecond=0)
ts = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S")
epoch = lambda s: int(dt.datetime.fromisoformat(s).timestamp())


def log(msg):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def run(cmd, timeout, check=True):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        sys.exit(f"gpu_util.py: {cmd[0]} failed (exit {r.returncode}): {r.stderr.strip()[-300:]}")
    return r.stdout


def write_atomic(path, text):
    with open(path + ".tmp", "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def gpus_and_type(tres, partition):
    m = re.search(r"gres/gpu=(\d+)", tres)
    if not m:
        return 0, ""
    t = re.search(r"gres/gpu:([a-z0-9_]+)=", tres)
    return int(m.group(1)), GRES_TYPES.get(t.group(1) if t else "", PARTITIONS.get(partition, "Other"))


def util_and_mem(tres):
    """(GPU utilization in %, GPU memory in GB) summed over a step's GPUs; None if absent."""
    u = re.search(r"gres/gpuutil=(\d+)", tres)
    m = re.search(r"gres/gpumem=([\d.]+)([KMGT]?)", tres)
    scale = {"": 1 / 1024 ** 3, "K": 1 / 1024 ** 2, "M": 1 / 1024, "G": 1, "T": 1024}
    return int(u.group(1)) if u else None, float(m.group(1)) * scale[m.group(2)] if m else None


def per_gpu(u, m, gpus):
    # Slurm's sampling can read 101-102 for one GPU.
    return ("" if u is None else min(100, round(u / gpus)), "" if m is None else round(m / gpus, 1))


def month_rows(kind, months):
    for month in months:
        path = os.path.join(OUT, f"{kind}_{month}.csv")
        if os.path.exists(path):
            with open(path, newline="") as f:
                yield from csv.DictReader(f)


def append(kind, cols, rows, time_col):
    by_month = defaultdict(list)
    for r in rows:
        by_month[r[time_col][:7]].append(r)
    for month, rs in by_month.items():
        path = os.path.join(OUT, f"{kind}_{month}.csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, cols)
            if new:
                w.writeheader()
            w.writerows(rs)


# ---------------------------------------------------------------- 1. finished jobs, all users
def finished_jobs(start, end):
    out = run([SACCT, "-a", "-n", "-P", "-q", ",".join(QOS), "-r", ",".join(PARTITIONS), "-S", start, "-E", end,
               "-s", DONE, "--format=JobID,User,QOS,Partition,Start,End,State,AllocTRES,TRESUsageInTot"], timeout=600)
    jobs, steps = {}, defaultdict(list)
    for line in out.splitlines():
        f = line.split("|")
        if len(f) != 9:
            continue
        if "." in f[0]:
            steps[f[0].split(".")[0]].append(util_and_mem(f[8]))
        else:
            jobs[f[0]] = f
    rows = []
    for jobid, (_, user, qos, part, start_, end_, state, tres, _) in jobs.items():
        n, typ = gpus_and_type(tres, part)
        if not n or start_[:2] != "20" or end_[:2] != "20":
            continue
        best = lambda i: max((s[i] for s in steps[jobid] if s[i] is not None), default=None)
        u, m = per_gpu(best(0), best(1), n)
        rows.append(dict(zip(JOB_COLS, [jobid, user, qos, typ, n, start_, end_, state.split()[0], u, m])))
    return rows


_seen = {}
def add_finished(rows):
    new = []
    for r in rows:
        month = r["end"][:7]
        if month not in _seen:
            _seen[month] = {x["jobid"] for x in month_rows("jobs", [month])}
        if r["jobid"] not in _seen[month]:
            _seen[month].add(r["jobid"])
            new.append(r)
    append("jobs", JOB_COLS, sorted(new, key=lambda r: r["end"]), "end")
    return len(new)


# ---------------------------------------------------------------- 2. my running jobs, right now
def sample_running():
    me = getpass.getuser()
    jobs = {}       # raw job id and array id -> job (sstat may answer with either)
    for line in run([SQUEUE, "-h", "-r", "-t", "R", "-u", me, "-q", ",".join(QOS), "-O",
                     "JobID:|,JobArrayID:|,QOS:|,Partition:|,tres-alloc:|"], timeout=120).splitlines():
        raw, arr, qos, part, tres = line.split("|")[:5]
        n, typ = gpus_and_type(tres, part)
        if n:
            jobs[raw] = jobs[arr] = {"time": ts(now), "jobid": arr, "user": me, "qos": qos, "type": typ, "gpus": n}
    if not jobs:
        return []
    use = {}
    # Not checked: sstat fails as a whole when one of the jobs has just ended, but prints the rest.
    raws = sorted(k for k in jobs if "_" not in k)
    for line in run([SSTAT, "-a", "-n", "-P", "-j", ",".join(raws), "-o", "JobID,TRESUsageInAve,NTasks"],
                    timeout=180, check=False).splitlines():
        f = line.split("|")
        job = jobs.get(f[0].split(".")[0])
        if len(f) != 3 or not job:
            continue
        u, m = util_and_mem(f[1])
        tasks = int(f[2]) if f[2].isdigit() else 1
        t = use.setdefault(job["jobid"], [None, None])      # steps running side by side add up
        for i, v in enumerate((u, m)):
            if v is not None:
                t[i] = (t[i] or 0) + v * tasks
    rows = []
    for job in {j["jobid"]: j for j in jobs.values()}.values():
        u, m = per_gpu(*use.get(job["jobid"], (None, None)), job["gpus"])
        if u != "":
            rows.append({**job, "util": u, "mem_gb": m})
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", type=int, default=0, metavar="DAYS")
    args = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    lock = open(os.path.join(OUT, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another gpu_util.py run is in progress; skipping")
        return

    # Sample first: it is the only part that can't be read again later.
    samples = sample_running()
    append("samples", SAMPLE_COLS, samples, "time")

    for d in range(args.backfill, 0, -5):
        a, b = now - dt.timedelta(days=d), now - dt.timedelta(days=max(0, d - 5))
        log(f"backfill {a:%Y-%m-%d} to {b:%Y-%m-%d}: {add_finished(finished_jobs(ts(a), ts(b)))} jobs added")
    state_path = os.path.join(OUT, "state.json")
    try:
        with open(state_path) as f:
            since = dt.datetime.fromisoformat(json.load(f)["last_query"]) - OVERLAP
    except (OSError, ValueError, KeyError):
        since = now - dt.timedelta(days=1)
    added = add_finished(finished_jobs(ts(since), ts(now)))
    write_atomic(state_path, json.dumps({"last_query": ts(now)}))

    # ------------------------------------------------------------ dashboard JSON
    first = now - dt.timedelta(days=WINDOW_DAYS)
    months = sorted({(first + dt.timedelta(days=i)).strftime("%Y-%m") for i in range(WINDOW_DAYS + 1)})
    by_job, by_time, since_sample = defaultdict(list), defaultdict(lambda: [0, 0.0]), None
    for r in month_rows("samples", months):
        by_job[r["jobid"]].append(int(r["util"]))
        since_sample = since_sample or r["time"]
        if r["time"] >= ts(first):
            t = by_time[r["time"]]
            t[0] += int(r["gpus"])
            t[1] += int(r["gpus"]) * int(r["util"])
    names = {"users": [], "qos": [], "types": []}
    def idx(kind, v):
        if v not in names[kind]:
            names[kind].append(v)
        return names[kind].index(v)
    cols = {k: [] for k in ("id", "user", "qos", "type", "gpus", "end", "run_s", "peak", "mem_gb", "avg")}
    for r in month_rows("jobs", months):
        run_s = epoch(r["end"]) - epoch(r["start"])
        if r["end"] < ts(first) or run_s < MIN_RUN_S or r["peak_util"] == "":
            continue
        s = by_job.get(r["jobid"], [])
        for k, v in zip(cols, (r["jobid"], idx("users", r["user"]), idx("qos", r["qos"]), idx("types", r["type"]),
                               int(r["gpus"]), epoch(r["end"]), run_s, int(r["peak_util"]),
                               float(r["peak_mem_gb"]) if r["peak_mem_gb"] else None,
                               round(sum(s) / len(s)) if len(s) >= MIN_SAMPLES else None)):
            cols[k].append(v)
    times = sorted(by_time)
    data = {
        "metadata": {"last_updated": now.astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"), "window_days": WINDOW_DAYS,
                     "min_run_s": MIN_RUN_S, "live_user": getpass.getuser(),
                     "samples_since": epoch(since_sample) if since_sample else None},
        **names,
        "jobs": cols,
        "live": {"t": [epoch(t) for t in times], "gpus": [by_time[t][0] for t in times],
                 "util": [round(by_time[t][1] / by_time[t][0], 1) for t in times]},
        "now": [{k: r[k] for k in ("jobid", "user", "qos", "type", "gpus", "util", "mem_gb")} for r in samples],
    }
    write_atomic(os.path.join(OUT, "gpu_util.json"), json.dumps(data, separators=(",", ":")))
    log(f"{len(samples)} running jobs sampled, {added} finished jobs added, {len(cols['id'])} in the {WINDOW_DAYS}-day window")


if __name__ == "__main__":
    main()
