#!/bin/env python3
"""Daily per-user storage report for a group's /blue directory.

Lustre won't show other users' quotas, so usage per user comes from a scan:
GNU find over the tree, in parallel, summed by file owner. Not `lfs find`:
it opens every file, so it silently skips files we can't read (mode 600 etc.,
i.e. other users' private files), and it was 2.4x slower (1,694 vs 718
files/s on two conda package caches, 2026-12-08). The group total comes from the directory's
project quota (the number blue_quota reports). Directories we can't read are
listed, and their space shows up as "unreadable" = quota total - scanned.

Keeps a permanent daily history (one row per day per user; rerunning on the
same day replaces that day's rows):
  storage/<group>_users.csv   date,user,kbytes,files
  storage/<group>_dirs.csv    date,dir,user,kbytes,files   (top-level dir x owner)
  storage/<group>_total.csv   date,path,used_kbytes,quota_kbytes,files,
                              scanned_kbytes,scanned_files,unreadable_dirs,scan_minutes
and writes storage/<group>.json for the dashboard.

Usage: storage.py [--group avery] [--workers 16] [--only dirA,dirB] [--json-only]
  --only scans just those top-level directories (testing; writes nothing
  unless --out is given). --json-only rebuilds the dashboard JSON from the
  CSVs without scanning.
"""

import argparse
import concurrent.futures as cf
import csv
import datetime
import fcntl
import json
import os
import pwd
import re
import subprocess
import sys
import tempfile
import threading
import time

GROUPS = {"avery": "/blue/avery"}
SPLIT_DEPTH = 3    # directories at this depth are scanned as one unit each...
SLOW_SECONDS = 300 # ...unless that unit took longer than this last time: then it
                   # is split one level deeper (and stays split), so the scan's
                   # tail shrinks night by night instead of one find running for hours
MIN_PIECES = 16    # a directory being split deeper is split into at least this many pieces
TOP_N = 1000       # users listed in the dashboard table (it shows 25, the rest on request)
OLD_DAYS = 365     # "untouched": files not modified for this long
SACCT = "/opt/slurm/bin/sacct"
JOB_WINDOWS = (7, 30, 90, 180)   # days searched for a user's last job; Slurm keeps ~6 months
SERIES_N = 15      # users with their own series in the history chart
N_COLOR_SLOTS = 8  # same palette slots as parse.py
LFS = "/usr/bin/lfs"
FIND = "/usr/bin/find"

ap = argparse.ArgumentParser()
ap.add_argument("--group", default="avery")
ap.add_argument("--workers", type=int, default=16)
ap.add_argument("--only", default="")
ap.add_argument("--out", default=None, help="output dir (default: storage/ next to this script)")
ap.add_argument("--json-only", action="store_true", help="rebuild <group>.json from the CSVs, no scan")
ap.add_argument("--skip-if-done", action="store_true", help="exit if today's scan is already recorded (cron)")
args = ap.parse_args()

HERE = os.path.dirname(os.path.abspath(__file__))
group, root = args.group, GROUPS[args.group]
only = [x for x in args.only.split(",") if x]
outdir = args.out or (None if only else os.path.join(HERE, "storage"))

# One scan per group at a time: a nightly run that starts while an earlier
# (e.g. manual) scan is still going waits for it instead of doubling the
# metadata load. The date is taken after the wait.
if outdir and not args.json_only:
    os.makedirs(outdir, exist_ok=True)
    _lock = open(os.path.join(outdir, f".{group}.lock"), "w")
    try:
        fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"another {group} scan is running; waiting for it", flush=True)
        fcntl.flock(_lock, fcntl.LOCK_EX)
t_start = time.time()
today = datetime.date.today().isoformat()


def log(msg):
    print(f"{datetime.datetime.now():%H:%M:%S} {msg}", flush=True)


def read_csv(name):
    path = os.path.join(outdir, name)
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def write_csv(name, header, rows):
    """Replace this date's rows (rerunning the same day overwrites), keep the rest."""
    old = [r for r in read_csv(name) if r["date"] != today]
    path = os.path.join(outdir, name)
    with open(path + ".tmp", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        w.writerows(old + rows)
    os.replace(path + ".tmp", path)


def assign_colors(score):
    """Stable palette slots, same method as parse.py with their own map; a
    newcomer prefers the slot they have in the compute charts (the group's
    QoS first) when it is free here."""
    colors_path = os.path.join(outdir, f"{group}_colors.json")
    try:
        colors = json.load(open(colors_path))
    except (OSError, ValueError):
        colors = {}
    try:
        compute = json.load(open(os.path.join(HERE, "user_colors.json")))
    except (OSError, ValueError):
        compute = {}
    colors = {u: s for u, s in colors.items()
              if score.get(u, 0) > 0 and isinstance(s, int) and 0 <= s < N_COLOR_SLOTS}
    ranked = sorted((u for u in score if score[u] > 0), key=lambda u: (-score[u], u))
    newcomers = [u for u in ranked[:N_COLOR_SLOTS] if u not in colors]
    free_slots = lambda: sorted(set(range(N_COLOR_SLOTS)) - set(colors.values()))
    prefs = [compute.get(group, {})] + [m for q, m in sorted(compute.items()) if q != group]
    for u in newcomers:
        pref = [m[u] for m in prefs if m.get(u) in free_slots()]
        if pref:
            colors[u] = pref[0]
    for u in newcomers:
        if u in colors:
            continue
        free = free_slots()
        if free:
            colors[u] = free[0]
        else:
            weakest = min(colors, key=lambda x: (score.get(x, 0), x))
            colors[u] = colors.pop(weakest)
    with open(colors_path + ".tmp", "w") as f:
        json.dump(colors, f, indent=1, sort_keys=True)
    os.replace(colors_path + ".tmp", colors_path)
    return colors


def build_json():
    """storage/<group>.json for the dashboard, from the CSV history only."""
    TB = 1024 ** 3   # KiB -> TB as blue_quota reports it (binary)
    tb = lambda kb: round(int(kb) / TB, 3)
    totals = {r["date"]: r for r in read_csv(f"{group}_total.csv")}
    dates = sorted(totals)
    if not dates:
        return
    last = dates[-1]
    hist = {}   # user -> {date: (kb, files)}
    age = {}    # user -> (newest file date, kb untouched OLD_DAYS+), latest scan only
    for r in read_csv(f"{group}_users.csv"):
        hist.setdefault(r["user"], {})[r["date"]] = (int(r["kbytes"]), int(r["files"]))
        if r["date"] == last:
            age[r["user"]] = (r.get("newest") or None, int(r["old_kbytes"]) if r.get("old_kbytes") else None)
    try:   # names and last Slurm jobs, as of the latest scan
        people = json.load(open(os.path.join(outdir, f"{group}_people.json")))["people"]
    except (OSError, ValueError, KeyError):
        people = {}
    person = lambda u: people.get(u, {})
    latest = sorted(((u, h[last]) for u, h in hist.items() if last in h), key=lambda x: -x[1][0])
    series_users = [u for u, _ in latest[:SERIES_N]]
    total_kb = sum(kb for _, (kb, _) in latest) or 1
    colors = assign_colors({u: kb / total_kb for u, (kb, _) in latest})

    def change(user, days):
        then = (datetime.date.fromisoformat(last) - datetime.timedelta(days=days)).isoformat()
        past = [d for d in dates if d <= then]
        if not past:
            return None
        return tb(hist[user][last][0] - hist[user].get(past[-1], (0, 0))[0])

    t = totals[last]
    # By owner, for the dashboard's "not counted" list. The public JSON names
    # only top-level directories; full paths stay in the CSV.
    by_owner = {}
    for x in t["unreadable_dirs"].split(";"):
        if not x:
            continue
        d, o = x.rsplit(":", 1)
        rel = os.path.relpath(d, t["path"])
        top = rel.split(os.sep)[0]
        u = by_owner.setdefault(o, {"whole": set(), "partial": {}})
        if rel == top:
            u["whole"].add(top)
        else:
            u["partial"][top] = u["partial"].get(top, 0) + 1
    unreadable = sorted(
        ({"owner": o, "whole": sorted(u["whole"]),
          "partial": [{"dir": k, "subdirs": n} for k, n in sorted(u["partial"].items())],
          "counted_tb": tb(hist.get(o, {}).get(last, (0, 0))[0]),
          "name": person(o).get("name", ""), "last_job": person(o).get("last_job")}
         for o, u in by_owner.items()),
        key=lambda u: (not u["whole"], -u["counted_tb"], u["owner"]))
    data = {
        "group": group,
        "path": t["path"],
        "last_updated": datetime.datetime.fromtimestamp(
            os.path.getmtime(os.path.join(outdir, f"{group}_total.csv"))).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
        "unit": "TB (binary, as blue_quota reports)",
        "dates": dates,
        "used_tb": [tb(totals[d]["used_kbytes"]) for d in dates],
        "quota_tb": [tb(totals[d]["quota_kbytes"]) for d in dates],
        "files": [int(totals[d]["files"]) for d in dates],
        "series": {u: [tb(hist[u].get(d, (0, 0))[0]) for d in dates] for u in series_users},
        "other_tb": [tb(sum(h.get(d, (0, 0))[0] for u, h in hist.items() if u not in series_users)) for d in dates],
        "unreadable_tb": [tb(max(0, int(totals[d]["used_kbytes"]) - int(totals[d]["scanned_kbytes"])))
                          for d in dates],
        "latest": {
            "date": last,
            "used_tb": tb(t["used_kbytes"]), "quota_tb": tb(t["quota_kbytes"]), "files": int(t["files"]),
            "scanned_tb": tb(t["scanned_kbytes"]), "scan_minutes": float(t["scan_minutes"]),
            "n_users": len(latest),
            "old_days": OLD_DAYS,
            "users": [{"user": u, "name": person(u).get("name", ""), "tb": tb(kb), "files": n,
                       "newest": age.get(u, (None, None))[0],
                       "old_tb": None if age.get(u, (None, None))[1] is None else tb(age[u][1]),
                       "last_job": person(u).get("last_job"),
                       "change_1d": change(u, 1), "change_7d": change(u, 7)}
                      for u, (kb, n) in latest[:TOP_N]],
            "others": {"n": max(0, len(latest) - TOP_N), "tb": tb(sum(kb for _, (kb, _) in latest[TOP_N:])),
                       "files": sum(n for _, (_, n) in latest[TOP_N:])},
            "unreadable": unreadable,
        },
        "user_colors": colors,
    }
    path = os.path.join(outdir, f"{group}.json")
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)
    log(f"wrote {path}")


if args.json_only:
    build_json()
    sys.exit(0)
if args.skip_if_done and outdir and any(r["date"] == today for r in read_csv(f"{group}_total.csv")):
    log(f"{today} already scanned; skipping")
    sys.exit(0)


old_cutoff = t_start - OLD_DAYS * 86400

def day(ts):
    return datetime.date.fromtimestamp(ts).isoformat() if ts else ""


def real_name(user):
    """Name from the account's GECOS field ("Name,email,email" here): the name only."""
    try:
        return pwd.getpwnam(user).pw_gecos.split(",")[0].strip()
    except KeyError:
        return ""


def last_job(user):
    """Date of the user's most recent Slurm job submission (any account), searching
    back through JOB_WINDOWS; "" = none in ~6 months, None = sacct failed."""
    for days in JOB_WINDOWS:
        try:
            r = subprocess.run([SACCT, "-u", user, "-X", "-n", "-P", "-S", f"now-{days}days", "-E", "now",
                                "--format=Submit", "--noconvert"], capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            return None
        if r.returncode != 0:
            return None
        subs = [x for x in r.stdout.split() if x[:2] == "20"]
        if subs:
            return max(subs)[:10]
    return ""


def people_info(users):
    users = [u for u in users if not u.isdigit() and u != "?"]
    with cf.ThreadPoolExecutor(4) as ex:
        jobs = dict(zip(users, ex.map(last_job, users)))
    return {u: {"name": real_name(u), "last_job": jobs[u]} for u in users}


# ---- group total: the directory tree's project quota ----
def project_quota(path):
    pid = subprocess.run([LFS, "project", "-d", path], capture_output=True, text=True).stdout.split()[0]
    out = subprocess.run([LFS, "quota", "-p", pid, path], capture_output=True, text=True).stdout
    vals = out.strip().splitlines()[-1].split()   # path kbytes bquota blimit bgrace files ...
    return int(vals[1].rstrip("*")), int(vals[2]), int(vals[5].rstrip("*"))

used_kb, quota_kb, used_files = project_quota(root)
log(f"{root}: {used_kb / 1024**3:.1f} of {quota_kb / 1024**3:.1f} TB used, {used_files:,} files")


# ---- work units: list directories down to SPLIT_DEPTH, scan below that ----
# Last scan's time per unit ("<dir>/." = the files directly in <dir>): decides
# which directories to split deeper, and the order (longest first).
timings_path = os.path.join(outdir, f".{group}_unit_seconds.json") if outdir else None
try:
    prev_secs = json.load(open(timings_path))
except (OSError, ValueError, TypeError):
    prev_secs = {}

def split_deeper(path):
    return prev_secs.get(path, 0) > SLOW_SECONDS or path + "/." in prev_secs

# Unit (path, files_only): files_only scans just the files directly in path.
units, unreadable = [], {}

def owner(path):
    try:
        uid = os.lstat(path).st_uid
    except OSError:
        return "?"
    return uname(uid)

_names, _names_lock = {}, threading.Lock()
def uname(uid):
    uid = int(uid)
    with _names_lock:
        if uid not in _names:
            try:
                _names[uid] = pwd.getpwuid(uid).pw_name
            except KeyError:
                _names[uid] = str(uid)
        return _names[uid]

def expand(path):
    """Unit for the files directly in path; returns its subdirs (None if unreadable).
    Listing needs r, entering needs x: a dir with r but no x (e.g. drwxrwS---)
    lists names but every entry fails, so it counts as unreadable up front."""
    if not os.access(path, os.R_OK | os.X_OK):
        unreadable[path] = owner(path)
        return None
    try:
        with os.scandir(path) as it:
            subdirs = sorted(e.path for e in it if e.is_dir(follow_symlinks=False))
    except PermissionError:
        unreadable[path] = owner(path)
        return None
    units.append((path, True))
    return subdirs

def walk(path, depth):
    if depth >= SPLIT_DEPTH and not split_deeper(path):
        if os.access(path, os.R_OK | os.X_OK):
            units.append((path, False))
        else:
            unreadable[path] = owner(path)
        return
    frontier = expand(path) or []
    if depth >= SPLIT_DEPTH:   # slow last time: split breadth-first into MIN_PIECES+ pieces
        while frontier and len(frontier) < MIN_PIECES:
            frontier = [s for d in frontier for s in (expand(d) or [])]
    for d in frontier:
        walk(d, depth + 1)

if only:
    for name in only:
        walk(os.path.join(root, name), 1)
else:
    walk(root, 0)
log(f"{len(units)} scan units, {len(unreadable)} unreadable directories so far, {args.workers} workers")


# ---- scan ----
def top_of(path):
    rel = os.path.relpath(path, root)
    return "(top level)" if rel == "." else rel.split(os.sep)[0]

# find prints one "find: '<dir>': Permission denied" per directory it can't enter.
DENIED = re.compile(r"^find: '(/[^']+)': Permission denied")

def scan(unit):
    """Sum one unit by owner. agg is None if find was killed (e.g. by the OOM
    killer): its partial counts are dropped and the unit is retried."""
    path, files_only = unit
    t0 = time.time()
    # oom_score_adj 1000: if the job hits its memory limit, the kernel kills a
    # find (one unit, retried) rather than this process (the whole scan).
    cmd = ["/bin/sh", "-c", 'echo 1000 > /proc/self/oom_score_adj; exec "$@"', "sh", FIND, path] + \
          (["-maxdepth", "1"] if files_only else []) + ["-type", "f", "-printf", "%U %k %T@\n"]
    agg = {}   # uid -> [kb, files, newest mtime, kb untouched for OLD_DAYS]
    with tempfile.TemporaryFile(mode="w+") as err:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True, bufsize=1 << 20)
        for line in p.stdout:
            if not line.endswith("\n"):   # cut off mid-line: find was killed (rc says so)
                continue
            uid, kb, mtime = line.split(" ")
            kb, mtime = int(kb), float(mtime)
            a = agg.get(uid)
            if a is None:
                a = agg[uid] = [0, 0, 0.0, 0]
            a[0] += kb
            a[1] += 1
            if mtime > a[2]:
                a[2] = mtime
            if mtime < old_cutoff:
                a[3] += kb
        rc = p.wait()   # 1 = some dirs denied (normal); < 0 = killed by a signal
        err.seek(0)
        denied = {m.group(1) for m in map(DENIED.search, err) if m}
    return unit, (None if rc < 0 else agg), denied, time.time() - t0

# Longest units first (by last scan's time), so one big tree doesn't start
# last and hold up the end of the scan.
units.sort(key=lambda u: -prev_secs.get(u[0] + ("/." if u[1] else ""), 0))

by_dir_user = {}   # (top dir, user) -> [kb, files]
unit_secs = {}
done = scanned_files = 0
last_log = time.time()
killed, failed = [], []

def record(unit, agg, denied, secs):
    global done, scanned_files, last_log
    path, files_only = unit
    unit_secs[path + ("/." if files_only else "")] = round(secs, 1)
    top = top_of(path)
    for uid, (kb, n, newest, old_kb) in agg.items():
        a = by_dir_user.setdefault((top, uname(uid)), [0, 0, 0.0, 0])
        a[0] += kb
        a[1] += n
        a[2] = max(a[2], newest)
        a[3] += old_kb
        scanned_files += n
    for d in denied:
        unreadable.setdefault(d, owner(d))
    done += 1
    if time.time() - last_log > 300:
        last_log = time.time()
        log(f"  {done}/{len(units)} units, {scanned_files:,} files "
            f"({scanned_files / (time.time() - t_start):,.0f} files/s)")

def run_units(todo, workers):
    with cf.ThreadPoolExecutor(workers) as ex:
        for fut in cf.as_completed([ex.submit(scan, u) for u in todo]):
            unit, agg, denied, secs = fut.result()
            if agg is None:
                killed.append(unit)
            else:
                record(unit, agg, denied, secs)

run_units(units, args.workers)
if killed:   # retry one at a time: alone, a find has the whole memory limit to itself
    log(f"{len(killed)} units were killed (memory limit?); retrying one at a time: "
        + ", ".join(p for p, _ in killed[:5]) + (" ..." if len(killed) > 5 else ""))
    retry, killed = killed, []
    run_units(retry, 1)
    failed = killed
    for path, _ in failed:
        log(f"  FAILED twice, left uncounted: {path}")

# Keep only the topmost unreadable directories (one under another adds nothing).
unreadable = {d: o for d, o in unreadable.items()
              if not any(d != u and d.startswith(u + "/") for u in unreadable)}
scanned_kb = sum(v[0] for v in by_dir_user.values())
minutes = (time.time() - t_start) / 60
log(f"scanned {scanned_files:,} files, {scanned_kb / 1024**3:.1f} TB in {minutes:.0f} min; "
    f"{len(unreadable)} unreadable directories")

# GNU find's stat() leaves ~1.4 KB of kernel inode cache per file, charged to
# the job's memory limit. The kernel reclaims it, so usage sits at the limit
# whatever it is; the risk is the OOM killer when reclaim falls behind (4 GB
# was killed at ~19 M files on 2026-12-08). finds are the preferred victims and
# get retried (above); log how many OOM kills the job saw.
try:
    cg = "/sys/fs/cgroup" + open("/proc/self/cgroup").read().strip().split(":", 2)[2]
    while cg.count("/job_") and not os.path.basename(cg).startswith("job_"):
        cg = os.path.dirname(cg)
    ev = dict(l.split() for l in open(cg + "/memory.events"))
    log(f"job memory: limit {int(open(cg + '/memory.max').read()) / 1024**3:.0f} GB, "
        f"hit {ev.get('max', '?')} times, OOM kills {ev.get('oom_kill', '?')}")
except (OSError, ValueError, IndexError):
    pass

by_user = {}
for (top, user), (kb, n, newest, old_kb) in by_dir_user.items():
    a = by_user.setdefault(user, [0, 0, 0.0, 0])
    a[0] += kb
    a[1] += n
    a[2] = max(a[2], newest)
    a[3] += old_kb

for user, (kb, n, newest, old_kb) in sorted(by_user.items(), key=lambda x: -x[1][0])[:10]:
    log(f"  {user:20s} {kb / 1024**3:8.2f} TB {n:>12,} files, newest {day(newest)}, "
        f"{old_kb / 1024**3:.2f} TB untouched {OLD_DAYS}+ days")
if outdir is None:
    sys.exit(0)


# ---- history CSVs, then the dashboard JSON ----
os.makedirs(outdir, exist_ok=True)
with open(timings_path + ".tmp", "w") as f:
    json.dump(unit_secs, f)
os.replace(timings_path + ".tmp", timings_path)
write_csv(f"{group}_users.csv", ["date", "user", "kbytes", "files", "newest", "old_kbytes"],
          [{"date": today, "user": u, "kbytes": kb, "files": n, "newest": day(newest), "old_kbytes": old_kb}
           for u, (kb, n, newest, old_kb) in sorted(by_user.items(), key=lambda x: -x[1][0])])
write_csv(f"{group}_dirs.csv", ["date", "dir", "user", "kbytes", "files", "newest", "old_kbytes"],
          [{"date": today, "dir": d, "user": u, "kbytes": kb, "files": n, "newest": day(newest), "old_kbytes": old_kb}
           for (d, u), (kb, n, newest, old_kb) in sorted(by_dir_user.items(), key=lambda x: -x[1][0])])
people = people_info(sorted(set(by_user) | set(unreadable.values())))
with open(os.path.join(outdir, f"{group}_people.json.tmp"), "w") as f:
    json.dump({"date": today, "people": people}, f, indent=1, sort_keys=True)
os.replace(os.path.join(outdir, f"{group}_people.json.tmp"), os.path.join(outdir, f"{group}_people.json"))
write_csv(f"{group}_total.csv",
          ["date", "path", "used_kbytes", "quota_kbytes", "files", "scanned_kbytes", "scanned_files",
           "unreadable_dirs", "scan_minutes"],
          [{"date": today, "path": root, "used_kbytes": used_kb, "quota_kbytes": quota_kb, "files": used_files,
            "scanned_kbytes": scanned_kb, "scanned_files": scanned_files,
            "unreadable_dirs": ";".join(f"{d}:{o}" for d, o in sorted(unreadable.items())),
            "scan_minutes": round(minutes, 1)}])
build_json()
