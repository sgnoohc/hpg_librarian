#!/bin/env python3
"""Slurm QoS group limits (GrpTRES: CPUs, GPUs, memory), now and over time.

Current values come from `sacctmgr show qos`. Their history comes from Slurm's
change log (`sacctmgr list transactions`, action "Modify QOS"), which records each
new GrpTRES as TRES ids (cpu, mem in MB, gres/gpu; ids from `sacctmgr show tres`).
So when an admin changes a limit (avery: 430 CPUs / 34 GPUs -> 240 / 16 on
2026-12-08), the dashboard's limit line steps down on that date instead of
redrawing the whole 30 days at the new value. The last good answer is cached in
.qos_limits.json, so a sacctmgr failure keeps the previous limits.

    import qos_limits
    lim = qos_limits.get("avery")
    lim["now"]                          -> {"cpu": 240, "gpu": 16, "mem_gb": 1875}
    lim["steps"]["gpu"]                 -> [(epoch, value from then on), ...]
    qos_limits.value_at(lim, "gpu", t)  -> limit in force at t (None if unknown)

Run it to print every QoS of ours with its limit history.
"""
import json
import os
import re
import subprocess
import sys
import time

SACCTMGR = "/opt/slurm/bin/sacctmgr"
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".qos_limits.json")
HISTORY_FROM = "2020-01-01"
TRES_KEYS = {"cpu": "cpu", "mem": "mem_gb", "gres/gpu": "gpu"}
EMPTY = {"cpu": 0, "gpu": 0, "mem_gb": 0}
_data = None


def _sacctmgr(*args):
    r = subprocess.run([SACCTMGR, "-n", "-P", *args], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"sacctmgr {' '.join(args)}: {r.stderr.strip()[-200:]}")
    return r.stdout


def _mem_gb(v):
    """'1875G', '54192000M', '117187.50G', '2T' -> GB (int)."""
    m = re.fullmatch(r"([\d.]+)([KMGTP]?)", v.strip())
    if not m:
        return 0
    scale = {"K": 1 / 1024 ** 2, "M": 1 / 1024, "": 1 / 1024, "G": 1, "T": 1024, "P": 1024 ** 2}[m.group(2)]
    return round(float(m.group(1)) * scale)


def _fetch():
    ids = {}
    for line in _sacctmgr("show", "tres", "format=ID,Type,Name").splitlines():
        i, typ, name = (line.split("|") + ["", ""])[:3]
        key = f"{typ}/{name}" if name else typ
        if key in TRES_KEYS:
            ids[i] = TRES_KEYS[key]
    now = {}
    for line in _sacctmgr("show", "qos", "format=Name,GrpTRES").splitlines():
        name, _, tres = line.partition("|")
        lim = dict(EMPTY)
        for kv in tres.split(","):
            k, _, v = kv.partition("=")
            if k in TRES_KEYS and v:
                lim[TRES_KEYS[k]] = _mem_gb(v) if k == "mem" else int(float(v))
        now[name] = lim
    steps = {}
    log = _sacctmgr("list", "transactions", "where", "action=Modify QOS", f"start={HISTORY_FROM}",
                    "format=Time,Where,Info")
    for line in log.splitlines():
        t, where, info = (line.split("|", 2) + ["", ""])[:3]
        name = re.search(r"name='([^']+)'", where)
        grp = re.search(r"grp_tres = if \(id=\d+, '([^']*)'", info)
        if not (name and grp):
            continue
        when = int(time.mktime(time.strptime(t, "%Y-%m-%dT%H:%M:%S")))
        for kv in grp.group(1).split(","):
            k, _, v = kv.partition("=")
            if k not in ids:
                continue
            v = float(v) if v not in ("", "-1") else 0      # -1: limit removed
            key = ids[k]
            steps.setdefault(name.group(1), {}).setdefault(key, []).append(
                (when, round(v / 1024) if key == "mem_gb" else int(v)))   # mem: MB -> GB
    for per in steps.values():
        for key in per:
            per[key].sort(key=lambda s: s[0])   # stable: same-second changes keep log order
    return {"fetched": int(time.time()), "now": now, "steps": steps}


def _load():
    global _data
    if _data is None:
        try:
            _data = _fetch()
            with open(CACHE + ".tmp", "w") as f:
                json.dump(_data, f)
            os.replace(CACHE + ".tmp", CACHE)
        except Exception as e:  # keep drawing the last known limits
            print(f"qos_limits: {e}; using cached limits", file=sys.stderr)
            try:
                with open(CACHE) as f:
                    _data = json.load(f)
            except (OSError, ValueError):
                _data = {"fetched": 0, "now": {}, "steps": {}}
    return _data


def get(qos):
    d = _load()
    return {"now": d["now"].get(qos, dict(EMPTY)),
            "steps": {k: [tuple(s) for s in v] for k, v in d["steps"].get(qos, {}).items()}}


def value_at(lim, key, t):
    """Limit `key` in force at epoch t. After the last recorded change it's the
    current value; before the first one it's unknown (None), unless no change was
    ever recorded, in which case the current value has always applied."""
    steps = lim["steps"].get(key, [])
    if not steps or t >= steps[-1][0]:
        return lim["now"][key]
    before = [v for when, v in steps if when <= t]
    return before[-1] if before else None


if __name__ == "__main__":
    for q in sys.argv[1:] or ["avery", "avery-b", "cms.users", "cms.users-b", "p.chang", "p.chang-b", "cmsdata", "cmsdata-b"]:
        lim = get(q)
        print(f"{q}: now {lim['now']}")
        for key, st in lim["steps"].items():
            print(f"   {key:6s} " + "  ".join(f"{time.strftime('%Y-%m-%d', time.localtime(t))}={v}" for t, v in st))
