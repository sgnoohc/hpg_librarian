# HiPerGator Librarian

Automated Slurm resource monitoring for HiPerGator QoS groups.
Generates interactive dashboards showing CPU, GPU, memory, and job usage per user over time.

**Live dashboard:** [https://sgnoohc.github.io/hpg_librarian/](https://sgnoohc.github.io/hpg_librarian/)

## What It Does

- Queries `sacct` every 10 minutes for resource usage across all users in a QoS
- Bins usage into 1-hour intervals over a 30-day rolling window
- Generates static PNG/PDF plots and JSON data files
- Deploys an interactive Plotly.js dashboard to GitHub Pages and/or a web server
- Includes a watchdog that auto-recovers stuck scrontab jobs and emails when any QoS's data stops updating

## Dashboard Features

- Stacked area charts: NCPUS, NGPUS, Memory, Jobs in a 2x2 grid
- Hover for per-user values at any timestamp
- Click legend entries to toggle users on/off
- Zoom/pan with built-in Plotly toolbar
- Tabs to switch between QoS groups: avery, avery-b, cms.users, cms.users-b, p.chang, p.chang-b, cmsdata, cmsdata-b
- Time range presets (6h, 12h, 24h, 3d, 7d, 14d, 30d) and custom date picker
- Averaged (hourly bins, 30 days) or Snapshot (instantaneous) mode. Snapshot is sampled
  every 10 min over 30 days by default (part of `data_<qos>.json`, so the first view is
  fast); "every 5 min" (30 days) and "every 1 min" (7 days) are in `snap/<qos>_<res>.json`
  and only downloaded when picked. Finer sampling = slower redraws (avery: 10 min ≈ 0.6 s,
  5 min ≈ 1.4 s, 1 min ≈ 1.2 s for 7 days; 1 min over 30 days would be ~7 s, hence 7 days).
  Tiers are `SNAPSHOT_TIERS` in `parse.py`; the resolution choice isn't remembered across
  page loads
- Current usage table (last time bin) and total usage table (CPU-hours, GPU-hours, etc.)
- Running / Pending toggle: pending charts show resources requested by queued jobs
  (from `Eligible` to `Start`, so dependency and `--begin` waits are excluded; job arrays
  are counted per task), hourly-averaged over 30 days or sampled like the Snapshot view
- "Pending Jobs Now" table (live `squeue`) with each user's pending reasons
  (`QOSGrp*` = blocked by the QoS group limit; `Priority`/`Resources` = waiting on the cluster)
- GPUs by User / Type toggle: GPU chart and monthly GPU-hours stacked by GPU model
  (L4, B200, Other). Type = allocated GPU, else requested type, else the partition's GPU
  (from `sinfo`), so pending "any GPU" jobs are typed too. The totals table always shows
  L4 / B200 / Other GPU-hours per user plus a Total row
- "GPUs by Type" charts: one chart per GPU model (L4, B200, Other), stacked by user,
  following the same time range / Running-Pending / Averaged-Snapshot settings; types
  with no use in the current view are hidden
- Stable per-user colors: each QoS's 8 most significant users (largest share of any
  running/pending total, or of all-time GPU-hours) get one of 8 colorblind-validated
  slots and keep it in every chart, table swatch, view and refresh; everyone else is
  "Other" grey. Slots persist in `user_colors.json` and only change hands when a new user
  enters the top 8 with no slot free; a user keeps the same slot across QoS tabs when it's
  free. Delete `user_colors.json` to reassign from scratch
- Stale-data warning: a tab whose data is over 45 min old gets a ⚠ mark and a banner with the
  last update time, so a failing collector never passes for current data
- Storage section (avery and avery-b tabs): `/blue/avery` used vs quota (with a warning
  at 95%), daily per-user stacked bars since tracking began, and a users table (name,
  size, TB untouched for a year, newest file, last Slurm job, 1-/7-day change, and
  "partial" / "inactive?" tags) plus who owns the space the scan can't read. See
  "Daily Storage Scan" below
- "All GPUs" tab: every QoS with a GPU limit (avery, cms.users, p.chang) on one page. A headline
  (in use / free / waiting over all of them), then a card per QoS with one square per GPU of its
  limit colored by user, "Full" or how many are free, the GPUs waiting and why (held by the QoS's own
  limit, waiting for a free GPU on HiPerGator, or not ready to run), who holds and wants what, and
  CPU/memory use against the limits. Below: free GPUs on HiPerGator by type, and GPUs in use and
  waiting over 24 h to 30 days for each QoS. QoSes are picked by their Slurm GPU limit, so a new one
  shows up once it is in `DATA_FILES`. Users keep their QoS-tab color unless two QoSes gave the same
  color to different people. "Busy now" and "How busy the GPUs are" show GPU utilization: GPU-hours
  by the peak utilization the job reached, a live line for the collecting user's running jobs, and a
  per-user table. See "GPU Utilization" below
- "GPU weather" tab: cluster-wide GPU conditions from every user's GPU jobs. Right now
  (GPUs in use / free / offline per type, jobs waiting for GPUs vs held by their own
  group's limit, wait to start in the last 24 h and 1 h), wait by job size, 30-day
  charts (wait to start for a chosen GPU type as median / 75% / 90% / mean on a log
  scale, % of GPUs in use, queued GPU requests, jobs started per hour), and our QoS's
  GPU jobs with submit → start → end. An "All of HiPerGator / Our QoS"
  toggle switches the tables and charts between every user's jobs and ours (our GPUs in
  use, jobs held by our own caps, our QoS caps in the note); the bottom jobs table is
  always ours. See "GPU Weather" below
- Dark mode, the time range and the selected tab are remembered in the browser across reloads
- Hidden presentation styles: the faint dot at the right end of the header cycles Standard → HUD
  (holographic cyan) → Terminal (green-phosphor CRT). Each adds, from data already on the page:
  - a ticker under the tabs with every QoS (CPU/GPU vs limit, change in 24 h, queue, "Near cap" /
    "At cap" tags) and each GPU type (in use, waiting jobs, median wait);
  - six KPI tiles that count up, with a sparkline and a bar towards the limit (QoS: CPUs, GPUs or
    running jobs, memory, jobs waiting, active users, CPU-hours in 24 h; GPU weather: GPUs in use,
    free, waiting for GPUs, held by group caps, jobs started in 24 h, B200 median wait);
  - twelve animated panels, numbered, each with a header readout that shows the value under the
    pointer: a globe linking HiPerGator to CERN and Fermilab (drag to spin), gauges vs the limits,
    a radar of running users, a slot grid, a 48/72 h oscilloscope, a telemetry feed, a 30-day ×
    24-hour load heat map, isometric towers of daily CPU-/GPU-hours, a ring of who holds the limit
    (GPU weather: why queued GPUs wait), a constellation sized by 7-day use with queued jobs as
    orbiting dots, a flow from users (GPU types) to running or each pending reason, and small
    multiples of the top users over 30 days (GPU weather: wait by job size, median to 90%).
  The charts are restyled on the way to Plotly (translucent fills with bright edges, dotted grids,
  the style's font) using one series palette for both styles, checked with the dataviz palette
  validator against both style surfaces; each user keeps their hue. One loop (~33 fps HUD, ~22 fps
  Terminal) runs only while a style is on and the tab is visible; slow panels redraw every 2nd or
  3rd frame and panels off screen not at all. Reduced-motion users get still frames. The fonts load
  from Google Fonts only when a style is switched on.
- Auto-refreshes data every 5 minutes

## Prerequisites

- HiPerGator account with access to `sacct` and `scrontab`
- `module load python3` (provides Python 3.10 with pandas, matplotlib, pytz)
- `module load git` (for GitHub Pages deployment)
- SSH key configured for your web server (if using SCP deployment)

No `pip install` required. All Python dependencies are included in the `python3` module.

## Setup Guide

### 1. Clone the repo

```bash
cd ~
git clone git@github.com:YOUR_USERNAME/hpg_librarian.git librarian
cd librarian
```

### 2. Configure your QoS

Edit `parse.py` and update the following to match your group's QoS:

```python
qos = "avery"  # line 14: default QoS name

if len(sys.argv) > 1:
    qos = "avery-b"  # line 17: secondary QoS name (burst)
```

Any other QoS is passed by name (`./parse.py cmsdata`). Its limits (the red
dashed lines) are read from Slurm on every run by `qos_limits.py`: the current
GrpTRES from `sacctmgr show qos`, and their history from Slurm's change log
(`sacctmgr list transactions`, action "Modify QOS"). When an admin changes a
limit, the line steps on that date instead of redrawing the whole window at the
new value (avery went from 430 CPUs / 34 GPUs to 240 / 16 on 2026-12-08). The
last good answer is cached in `.qos_limits.json`, so a sacctmgr failure keeps the
previous limits. Run `./qos_limits.py avery` to print a QoS's limits and history.

The monthly GPU log (`gpu_monthly.py`) also uses the limit in force at each
moment: `hours_at_limit` counts time at that moment's limit, `gpu_limit` is the
limit at the end of the month, and `gpu_limit_avg` is its time-weighted average,
used for the capacity tick and the % of limit when the limit changed mid-month.
Months already in `gpu_usage/` keep the values they were computed with; rerun
`./gpu_monthly.py 2026-04 2026-05 ...` to recompute them.

To add a QoS to the dashboard, also add a `./parse.py <qos>` line to `run.sh`,
its `data_<qos>.json` to the `scp` line in `run.sh` and the `cp` lines in
`deploy_pages.sh`, and a tab button plus a `DATA_FILES` entry in
`dashboard/index.html` (step 4). Each large QoS adds about 50 s to the run.
`scrontab.txt` gives the run a 20-minute limit.

### 3. Configure deployment targets

Edit `run.sh` and update the SCP destinations to your web server:

```bash
scp *_avery.{pdf,png} YOUR_SERVER:~/public_html/hpg/usage/
scp *_avery-b.{pdf,png} YOUR_SERVER:~/public_html/hpg/usage_burst/
scp data_avery.json data_avery-b.json YOUR_SERVER:~/public_html/hpg/usage/
scp dashboard/index.html YOUR_SERVER:~/public_html/hpg/usage/
```

If you only want GitHub Pages (no SCP), you can remove/comment out the SCP lines.

### 4. Configure GitHub Pages

Edit `dashboard/index.html` and update the `DATA_FILES` object if you changed the QoS names:

```javascript
const DATA_FILES = {
    'your-qos': 'data_your-qos.json',
    'your-qos-burst': 'data_your-qos-burst.json',
};
```

Also update the tab buttons in the HTML to match:

```html
<button class="tab active" data-tab="your-qos">your-qos</button>
<button class="tab" data-tab="your-qos-burst">your-qos-burst</button>
```

### 5. Set up the gh-pages branch

```bash
# Create orphan gh-pages branch
cd /tmp
mkdir gh-pages-init && cd gh-pages-init
git init
git checkout --orphan gh-pages
echo "init" > .gitkeep
git add . && git commit -m "Initialize gh-pages"
git remote add origin git@github.com:YOUR_USERNAME/hpg_librarian.git
git push origin gh-pages
cd ~ && rm -rf /tmp/gh-pages-init
```

Then go to your GitHub repo **Settings > Pages** and set:
- Source: **Deploy from a branch**
- Branch: **gh-pages** / **(root)**

Your dashboard will be available at `https://YOUR_USERNAME.github.io/hpg_librarian/`

### 6. Test manually

```bash
cd ~/librarian
source /etc/profile.d/modules.sh
module load python3

# Generate data for both QoS
./parse.py
./parse.py 2

# Verify JSON output
python3 -c "import json; json.load(open('data_avery.json')); print('avery OK')"
python3 -c "import json; json.load(open('data_avery-b.json')); print('avery-b OK')"

# Deploy to GitHub Pages
module load git
./deploy_pages.sh

# Deploy to web server (if configured)
bash run.sh
```

### 7. Set up scrontab

```bash
scrontab -e
```

Add the following:

```
#SCRON --export=NIL
#SCRON --account=<user> --qos=<user>
*/5 * * * * /home/<user>/librarian/scron_env.sh '~/librarian/watchdog.sh'
#SCRON --export=NIL
#SCRON --account=<user> --qos=<user>-b
*/10 * * * * /home/<user>/librarian/scron_env.sh '~/librarian/run.sh'
```

(or keep a canonical copy in `scrontab.txt` and install it with `./install_scrontab.sh`).

This runs:
- **watchdog.sh** every 5 minutes (and at the end of every `run.sh`): recovers stuck
  scrontab jobs, and emails when any `data_<qos>.json` is over 45 min old (once when it
  goes stale, with the cron job's recent states and error output, and once when it
  recovers). Put the recipient address on the first line of `~/scron/alert_email`
  (kept out of the repo); mail goes through `smtp.ufl.edu` (`ALERT_SMTP` to change).
  The email lists the dashboard jobs' states and, if one waits on a QoS limit, who is
  using that QoS. If no `run.sh` has finished for 25 min (`FALLBACK_MIN`) and none is
  running, it submits a one-off `run.sh` (job `librarian-fallback`) in the first QoS
  with a free CPU (`FALLBACK_QOS`: p.chang-b, p.chang, cmsdata-b); one pending over
  15 min is cancelled and retried in the next QoS. `run.sh` holds a lock, so a fallback
  and a cron run never overlap
- **run.sh** every 10 minutes: regenerates data and deploys

**Keep the cron jobs out of a small QoS that others can fill.** On 2026-12-11
another user's 16-CPU, 10-hour interactive job filled the p.chang QoS (16-CPU cap):
every cron job, the watchdog included, sat in `QOSGrpCpuLimit` and the dashboard froze.
All jobs except the watchdog now run in the burst QoS p.chang-b (144-CPU cap, never
above 32 used in 30 days; preemption is off cluster-wide, and test jobs started within
2 min). The watchdog stays in p.chang so the two can't be stopped by the same thing,
and every `run.sh` also runs the watchdog at the end.

**Do not use `--export=NONE`.** It makes Slurm load your login environment
on the compute node with a short timeout (an implicit `--get-user-env`). When that times out, the
job goes to `user env retrieval failed requeued held`. Slurm refuses
`scontrol release`/`requeue` on cron jobs, so the series stops until it is
cancelled and reinstalled. With `--export=NIL` the job starts with an empty environment
(no `HOME`/`PATH`, `~` does not expand), and `scron_env.sh` builds the login
environment inside the job instead. That's why the command path is absolute and the
wrapped command is quoted.

### 8. Verify scrontab is running

```bash
# Check jobs are queued
squeue --me

# Check logs after a cycle completes
tail ~/scron/logs/testlogs.txt
tail ~/scron/logs/watchdog.log
```

## Files

| File | Purpose |
|------|---------|
| `parse.py` | Queries sacct, bins resource usage, generates plots + JSON |
| `run.sh` | Main pipeline: runs parse, SCPs files, deploys to GitHub Pages |
| `deploy_pages.sh` | Pushes dashboard + JSON to gh-pages branch |
| `gpu_monthly.py` | Permanent monthly GPU log (total + per user) in `gpu_usage/`, refreshed every 6h by `run.sh` |
| `storage.py` | Nightly per-user scan of `/blue/avery`; daily history in `storage/` (own scrontab entry) |
| `qos_limits.py` | QoS limits (CPUs, GPUs, memory) and their change history from `sacctmgr`, used for the limit lines |
| `gpu_weather.py` | Every GPU job's submit/start/end (all users) and queue snapshots, run by `run.sh`; history in `gpu_weather/` |
| `watchdog.sh` | Recovers held scrontab jobs (scancel + `install_scrontab.sh --enable`; never touches non-cron jobs) and emails on stale data |
| `scron_env.sh` | Wraps scrontab commands: builds the login env inside the job (used with `--export=NIL`) |
| `scrontab.txt` / `install_scrontab.sh` | Canonical scrontab and its installer |
| `dashboard/index.html` | Self-contained interactive Plotly.js dashboard |

## Monthly GPU Usage Log

Slurm purges job records after ~6 months and the dashboard only shows 30 days, so
`gpu_monthly.py` keeps a permanent per-month record for arguing GPU allocation:

- `gpu_usage/gpu_monthly.csv`: per month: GPU limit, GPU-hours, average and peak
  GPUs in use, hours spent at the QoS GPU limit, GPU-hours jobs spent queued,
  job/user counts, and whether the month's data is `complete`.
- `gpu_usage/gpu_monthly_by_user.csv`: GPU-hours, queued GPU-hours and job count per
  user and GPU type.

`run.sh` recomputes the current and previous month for `avery` and `cms.users` every 6 hours; older rows are
never touched, and a complete month is never overwritten by purge-truncated data.
Both CSVs are also published to GitHub Pages under `gpu_usage/`.

```bash
./gpu_monthly.py                      # current + previous month
./gpu_monthly.py 2026-04 2026-05      # backfill specific months (only ~6 months exist in Slurm)
./gpu_monthly.py --qos avery,p.chang  # other QoS
```

## GPU Utilization

`gpu_util.py` (run by `run.sh` every 10 min) records how busy the GPUs of our QoSes are, from Slurm's own
NVML sampling (TRES `gres/gpuutil`, `gres/gpumem`):

- **Finished jobs, every user** (`sacct`): the job's **peak** utilization and GPU memory, in
  `gpu_util/jobs_<YYYY-MM>.csv` (permanent; Slurm has these since about 2026-10-10). Slurm keeps no average:
  `TRESUsageInAve` equals `TRESUsageInMax` after the job ends, and a job that was idle for half its life still
  reads 100. Use it to find GPUs that were never busy, not to measure efficiency.
- **Running jobs of the user running the script** (`sstat`): utilization at that moment, in
  `gpu_util/samples_<YYYY-MM>.csv`. Jobs with 3 or more samples get a true average. Slurm refuses `sstat` on
  other users' jobs, so theirs show up only once they finish.

Utilization of a multi-GPU job is a sum over its GPUs in Slurm; the files hold it per GPU.
`./gpu_util.py --backfill 75` loads the finished jobs of the last 75 days.

## GPU Weather

`gpu_weather.py` (run by `run.sh` every 10 min, ~6 s) answers "if I submit a GPU job
now, how long will it wait?" for all of HiPerGator's GPU partitions (`hpg-b200`,
`hpg-rtx6000`, `hpg-turin`, `hwgui`). It's not limited to our QoS. Each run:

1. `sinfo` + `squeue`: GPUs total / offline / in use / free per type, and the pending
   GPU jobs split by reason. *Waiting for GPUs* = `Resources`/`Priority`; *group
   limit* = `QOS*`/`Assoc*` (the job's own group is at its cap); *other* = dependencies,
   holds, array throttles, maintenance. One row per GPU type and view (`scope` = `all`
   or `ours`; for `ours`, `used` is our GPUs in use) goes to `gpu_weather/snapshots.csv`. Slurm keeps no record of why a job waited, so each
   pending job's time per reason is added up in `gpu_weather/pending_reasons.json`.
2. `sacct`: every GPU job that ran since the last run. Finished jobs are appended to
   `gpu_weather/jobs_<YYYY-MM>.csv` (by end month; permanent, since Slurm purges after
   ~6 months; months before last month are gzipped), running ones are in
   `gpu_weather/running.csv`. Columns: job id, GPU type, GPUs, partition, submit,
   eligible, start, end, state, and `wait_gpu_h` / `wait_group_h` / `wait_other_h`
   (hours pending for each reason, to ~10 min; blank for jobs that became eligible
   before tracking began on 2026-12-09). QoS and user are kept only for our QoS.
3. `gpu_weather/gpu_weather.json` for the dashboard: aggregates only, plus our QoS's
   jobs. The CSVs stay here.

**Wait** = start − eligible, so dependency and `--begin` time is excluded but time
held by the group's own limit is not. All of an array's tasks share one eligible time,
so the later tasks of a big array "wait" for days while GPUs sit free (on Dec 3, 1,654
of the 1,659 L4 jobs that waited over 40 h were tasks of 3 arrays). The wait
statistics therefore count each array once, by its first task to start. The
"GPUs in use" history is rebuilt from the jobs' start/end times, so it covers the
whole 30 days. The everyone-view queue chart (jobs waiting for GPUs) starts when
snapshots began; the our-QoS queue is rebuilt from our jobs' eligible → start times, so
it covers 30 days (jobs cancelled while waiting aren't in it).

```bash
./gpu_weather.py                # one run
./gpu_weather.py --backfill 30  # first load the finished jobs of the last 30 days (~3.5 min)
```

## Daily Storage Scan

Lustre won't show another user's quota, so `storage.py` measures per-user usage by
scanning the tree with GNU `find -printf "%U %k"`, 16 at a time, summed by file owner.
Work starts as ~17,000 pieces (directories 3 levels down); a piece that took over
5 minutes is split breadth-first into 16+ pieces on the next scan and stays split
(~106,000 pieces by the second scan; about 45-55 min for 47 M files). Each piece's time
is kept in `storage/.avery_unit_seconds.json` and the slowest pieces start first, so one
huge tree can't hold up the end. The group total is the directory's project quota (the same
number as `blue_quota`). The `scron-storage` cron job runs it nightly at 01:30; a run
that starts while another scan is going waits for it.

Why not `lfs find --lazy`: it opens every file, so it silently skips other users'
private files (mode 600), and it measured 2.4x slower (718 vs 1,694 files/s).

History, one row per day (rerunning on the same day replaces that day's rows):

- `storage/avery_users.csv`: date, user, kbytes, files, newest file's date, kbytes not
  modified in over a year
- `storage/avery_dirs.csv`: the same per top-level directory and owner
- `storage/avery_people.json` (latest only): each user's name (from the account's
  GECOS field; the e-mail addresses there are dropped) and last Slurm job submission
  (any account; searched back 7/30/90/180 days, Slurm keeps ~6 months)
- `storage/avery_total.csv`: date, used/quota/files from the quota, what the scan
  counted, the directories it could not enter (full paths), and the scan time

`storage/avery.json` (built from the CSVs) feeds the dashboard and is the only file
published. It names unreadable directories by top-level directory only.
"Not counted" on the dashboard is the quota total minus what the scan counted:
directories without read+execute for us (e.g. mode `drwx------`), and files written or
deleted during the scan. A table lists each user with such folders (whole folders, or
how many subfolders where), and the top-users table tags them "partial".

The users table (top 25, "Show all" for the rest) also shows each user's real name,
TB untouched for a year, newest file, and last Slurm job, and tags "inactive?" when
there's no job in ~6 months and no file modified in 6+ months: candidates for having
left the group. File dates are modification times (Lustre doesn't keep useful access
times). Sizes are allocated KiB (`%k`), shown in TB as
`blue_quota` does (1 TB = 1024⁴ bytes). Hard-linked files count once per name.

Memory: `find`'s `stat()` leaves ~1.4 KB of kernel inode cache per file, and Slurm
charges it to the job, so the job sits at its memory limit (32 GB) the whole scan
while the kernel reclaims. 4 GB was OOM-killed at ~19 M files. Each `find` runs
with `oom_score_adj=1000`, so if reclaim falls behind the kernel kills one `find`
(that piece is retried alone at the end) instead of the scanner holding all the
totals. The log's last lines report how often the limit was hit and any OOM kills.

The watchdog emails if a storage scan is over 30 hours old. The log is
`~/scron/logs/storage_avery.log`.

```bash
./storage.py                                  # full scan (run it as a Slurm job)
./storage.py --only jlow,ekoenig              # test: scan two top-level dirs, print, write nothing
./storage.py --json-only                      # rebuild storage/avery.json from the CSVs
```

## Tuning

| Parameter | Location | Default | Description |
|-----------|----------|---------|-------------|
| `time_res` | `parse.py:21` | `3600` (1 hour) | Bin size in seconds |
| `time_window` | `parse.py:22` | `3600 * 24 * 30` (30 days) | Rolling window |
| `REFRESH_MS` | `dashboard/index.html` | `5 * 60 * 1000` (5 min) | Dashboard auto-refresh interval |

Smaller `time_res` = more detail but spikier charts and larger JSON.
Larger `time_window` = more history but slower `sacct` queries.

## Troubleshooting

**One QoS's data stops updating (stale-data email / ⚠ tab):**
Check `grep FAILED ~/scron/logs/testlogs.txt` and the tail of `~/slurm-<jobid>.out`.
On 2026-12-02 avery froze because ~250k jobs/month pushed `sacct`'s memory past the
cron job's 4 GB, so it was OOM-killed every run. Fixed by querying allocations only
(`sacct -X`, 2.8 GB) and `#SCRON --mem=8G`. If it recurs, check the job's peak memory
with `sacct -j <jobid> --duplicates -o JobID,State,MaxRSS` and raise `--mem` in
`scrontab.txt`, then reinstall.

**Jobs stuck with "user env retrieval failed requeued held":**
This is a transient Slurm issue where compute nodes fail to source your shell environment (usually NFS hiccups). The watchdog handles this automatically by cancelling stuck jobs so scrontab can reschedule them.

**scrontab jobs not appearing in `squeue --me`:**
Check `scrontab -l` to verify your entries. Jobs only appear when their cron schedule triggers.

**Empty charts for a QoS:**
Normal if no jobs have run on that QoS in the past 30 days.

**`sacct` returns no data:**
Ensure you have the correct QoS name. Check with: `sacctmgr show qos format=name`
