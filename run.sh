#!/bin/bash

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
LOG=$HOME/scron/logs/testlogs.txt
QOS_LIST="avery avery-b cms.users cms.users-b p.chang p.chang-b cmsdata cmsdata-b"

# One run at a time: the watchdog's fallback run (librarian-fallback) and the
# cron run can overlap. A killed run releases the lock with its process.
exec 8>"$HOME/scron/logs/.run.lock"
flock -n 8 || { echo "$(date '+%Y-%m-%d %H:%M:%S') run.sh skipped: another run is still going" >> $LOG; exit 0; }

source /etc/profile.d/modules.sh

cd ${DIR}
module load python3
# A failing QoS keeps its previous data_<qos>.json and is logged here;
# watchdog.sh emails if any QoS stays stale.
for q in $QOS_LIST; do
    ./parse.py "$q" || { rc=$?; echo "$(date '+%Y-%m-%d %H:%M:%S') parse.py $q FAILED (exit $rc)" >> $LOG; }
done
# Permanent monthly GPU log (Slurm purges jobs after ~6 months); refresh every 6h.
if [ -z "$(find gpu_usage/gpu_monthly.csv -mmin -360 2>/dev/null)" ]; then
    ./gpu_monthly.py --qos avery,cms.users >> $HOME/scron/logs/gpu_monthly.log 2>&1
fi
# Cluster-wide GPU "weather": every GPU job's submit/start/end (all users) and
# the GPUs in use / queue right now -> gpu_weather/gpu_weather.json.
./gpu_weather.py >> $HOME/scron/logs/gpu_weather.log 2>&1 || \
    { rc=$?; echo "$(date '+%Y-%m-%d %H:%M:%S') gpu_weather.py FAILED (exit $rc)" >> $LOG; }
# How busy our GPUs are: peak utilization of every finished GPU job, live samples of
# our own running ones -> gpu_util/gpu_util.json.
./gpu_util.py >> $HOME/scron/logs/gpu_util.log 2>&1 || \
    { rc=$?; echo "$(date '+%Y-%m-%d %H:%M:%S') gpu_util.py FAILED (exit $rc)" >> $LOG; }
module reset

scp *_avery.{pdf,png} uaf-10:~/public_html/hpg/usage/
scp *_avery-b.{pdf,png} uaf-10:~/public_html/hpg/usage_burst/

scp $(for q in $QOS_LIST; do echo data_$q.json; done) uaf-10:~/public_html/hpg/usage/
scp -r snap uaf-10:~/public_html/hpg/usage/
scp dashboard/index.html uaf-10:~/public_html/hpg/usage/
scp -r gpu_usage uaf-10:~/public_html/hpg/usage/
# Daily storage scans (storage.py, own nightly cron job): dashboard JSON only;
# the history CSVs stay here.
STORAGE_JSON=$(ls storage/*.json 2>/dev/null | grep -vE '_(colors|people)\.json$')
[ -n "$STORAGE_JSON" ] && scp $STORAGE_JSON uaf-10:~/public_html/hpg/usage/storage/
# GPU weather: dashboard JSON only (the job CSVs stay here).
scp gpu_weather/gpu_weather.json gpu_util/gpu_util.json uaf-10:~/public_html/hpg/usage/

# Deploy to GitHub Pages
module load git
./deploy_pages.sh >> $LOG 2>&1 || true

echo "scrontab ran at timestamp: `date`" >> $LOG

# Cross-check: the watchdog cron job can't recover itself if it gets held.
"$DIR/watchdog.sh"
