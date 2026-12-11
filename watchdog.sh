#!/bin/bash
# watchdog.sh - Self-healing watchdog for scrontab jobs + stale-data alarm.
# Runs every 5 minutes via scrontab, and again at the end of every run.sh, so
# each of the two cron jobs can recover the other.
#
# 1. Stale data: if any data_<qos>.json hasn't been rewritten for STALE_MIN
#    minutes (parse.py failing, cron job OOM-killed / timing out / gone), or
#    gpu_weather/gpu_weather.json hasn't either, or a daily storage scan
#    (storage/<group>_total.csv) is over 30 h old, email
#    once with the diagnosis, and again when everything recovers.
#    Recipient: first line of ~/scron/alert_email (kept out of the repo).
#
# 1b. Fallback run: if no run.sh has finished for FALLBACK_MIN minutes (its log,
#    testlogs.txt, is written at the end of every run) and none is running,
#    submit a one-off run.sh (job librarian-fallback) in the first QoS of
#    FALLBACK_QOS with a free CPU. A fallback pending for over 15 min is
#    cancelled and retried in the next QoS. Covers a full QoS (2026-12-11:
#    another user's 16-CPU job filled p.chang for 10 h) or a starved cron job.
#
# 2. Held cron jobs: a scrontab job whose launch fails (e.g. "user env
#    retrieval failed requeued held") stays held forever: Slurm rejects
#    scontrol release/requeue for cron jobs. The only recovery is to scancel it
#    (Slurm then comments its line out as "#DISABLED:") and re-enable the
#    scrontab, which creates a fresh job. Only cron jobs (CronJob=Yes) are
#    touched; regular batch jobs are never cancelled.

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
LOGDIR="$HOME/scron/logs"
LOGFILE="$LOGDIR/watchdog.log"
STATE="$LOGDIR/.stale_qos"
STALE_MIN=${STALE_MIN:-45}
STORAGE_STALE_MIN=${STORAGE_STALE_MIN:-1800}   # daily storage scan: alarm after 30 h
FALLBACK_MIN=${FALLBACK_MIN:-25}               # no finished run.sh for this long -> fallback run
FALLBACK_QOS=${FALLBACK_QOS:-"p.chang-b:p.chang p.chang:p.chang cmsdata-b:cmsdata"}   # qos:account, in order
SQUEUE=/opt/slurm/bin/squeue
ALERT_TO=$(head -1 "$HOME/scron/alert_email" 2>/dev/null)
ALERT_SMTP=${ALERT_SMTP:-smtp.ufl.edu}
DASHBOARD=https://sgnoohc.github.io/hpg_librarian/
mkdir -p "$LOGDIR"

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') $1" >> "$LOGFILE"
}

# One watchdog at a time (scrontab and run.sh both call it).
exec 9>"$LOGDIR/.watchdog.lock"
flock -n 9 || exit 0

send_alert() {  # $1 = subject; body on stdin
    if [ -z "$ALERT_TO" ]; then
        log "no address in ~/scron/alert_email; alert not sent: $1"
        return
    fi
    /usr/bin/python3 -c '
import sys, smtplib
from email.message import EmailMessage
to, subject, host = sys.argv[1:4]
m = EmailMessage()
m["To"] = m["From"] = to
m["Subject"] = subject
m.set_content(sys.stdin.read())
with smtplib.SMTP(host, 25, timeout=30) as s:
    s.send_message(m)
' "$ALERT_TO" "$1" "$ALERT_SMTP" 2>>"$LOGFILE" && log "alert sent: $1" || log "alert FAILED to send: $1"
}

# ---- 1. stale data ----
STALE=()
for f in "$DIR"/data_*.json; do
    [ -e "$f" ] || continue
    [ -n "$(find "$f" -mmin +"$STALE_MIN" 2>/dev/null)" ] || continue
    q=$(basename "$f" .json); STALE+=("${q#data_}")
done
f="$DIR/gpu_weather/gpu_weather.json"
[ -e "$f" ] && [ -n "$(find "$f" -mmin +"$STALE_MIN" 2>/dev/null)" ] && STALE+=("gpu-weather")
for f in "$DIR"/storage/*_total.csv; do
    [ -e "$f" ] || continue
    [ -n "$(find "$f" -mmin +"$STORAGE_STALE_MIN" 2>/dev/null)" ] || continue
    STALE+=("storage:$(basename "$f" _total.csv)")
done
NOW_STALE="${STALE[*]}"
PREV_STALE=$(cat "$STATE" 2>/dev/null)
if [ "$NOW_STALE" != "$PREV_STALE" ]; then
    echo "$NOW_STALE" > "$STATE"
    if [ -n "$NOW_STALE" ]; then
        log "stale data: $NOW_STALE (was: ${PREV_STALE:-none})"
        JOB=$(/opt/slurm/bin/squeue --me -h -n scron-librarian -o %i 2>/dev/null | head -1)
        {
            echo "Dashboard data has not updated for over $STALE_MIN minutes: $NOW_STALE"
            echo "$DASHBOARD"
            echo
            echo "Dashboard jobs now (a QOSGrp* reason = that QoS is full):"
            $SQUEUE --me -h -n scron-librarian,scron-watchdog,librarian-fallback -o "  %i %j %T qos=%q %r" 2>/dev/null
            for q in $($SQUEUE --me -h -t PD -n scron-librarian,librarian-fallback -o "%q %r" 2>/dev/null | awk '$2 ~ /^QOS/ {print $1}' | sort -u); do
                echo "  Running in QoS $q:"
                $SQUEUE -h -t R -q "$q" -o "    %u %j %C CPUs, started %S, limit %l" 2>/dev/null
            done
            echo
            for q in "${STALE[@]}"; do
                case $q in
                storage:*) g=${q#storage:}
                    echo "  $q: last scan finished $(date -r "$DIR/storage/${g}_total.csv" '+%Y-%m-%d %H:%M')" \
                         "(nightly scron-storage job; log ~/scron/logs/storage_$g.log)"
                    tail -5 "$LOGDIR/storage_$g.log" 2>/dev/null | sed 's/^/      /' ;;
                gpu-weather)
                    echo "  $q: last written $(date -r "$DIR/gpu_weather/gpu_weather.json" '+%Y-%m-%d %H:%M')" \
                         "(gpu_weather.py in run.sh; log ~/scron/logs/gpu_weather.log)"
                    tail -5 "$LOGDIR/gpu_weather.log" 2>/dev/null | sed 's/^/      /' ;;
                *)  echo "  $q: last written $(date -r "$DIR/data_$q.json" '+%Y-%m-%d %H:%M')" ;;
                esac
            done
            echo
            echo "Recent runs of the scron-librarian cron job (OUT_OF_ME+ = out of memory):"
            [ -n "$JOB" ] && /opt/slurm/bin/sacct -j "$JOB" --duplicates -S now-1days \
                -o JobID%16,Start,Elapsed,State%16,MaxRSS,ReqMem 2>&1 | grep -v '\.extern' | tail -12
            [ -n "$JOB" ] || echo "  (no scron-librarian job in the queue: check scrontab -l)"
            echo
            echo "Recent failures logged by run.sh (~/scron/logs/testlogs.txt):"
            grep FAILED "$LOGDIR/testlogs.txt" 2>/dev/null | tail -6
            if [ -n "$JOB" ] && [ -f "$HOME/slurm-$JOB.out" ]; then
                echo
                echo "Tail of ~/slurm-$JOB.out:"
                tail -15 "$HOME/slurm-$JOB.out"
            fi
            echo
            echo "You'll get one more email when everything is updating again."
        } | send_alert "[librarian] dashboard data stale: $NOW_STALE"
    else
        log "stale data recovered (was: $PREV_STALE)"
        echo "All QoS data is updating again (was stale: $PREV_STALE). $DASHBOARD" \
            | send_alert "[librarian] dashboard data recovered: $PREV_STALE"
    fi
fi

# ---- 1b. fallback run ----
RUNLOG="$LOGDIR/testlogs.txt"
if [ -n "$(find "$RUNLOG" -mmin +"$FALLBACK_MIN" 2>/dev/null)" ] && \
   [ -z "$($SQUEUE --me -h -t R -n scron-librarian,librarian-fallback -o %i 2>/dev/null)" ]; then
    SKIP=""
    read -r FB_ID FB_QOS FB_SUBMIT <<<"$($SQUEUE --me -h -t PD -n librarian-fallback -o "%i %q %V" 2>/dev/null | head -1)"
    if [ -n "$FB_ID" ] && [ $(( $(date +%s) - $(date -d "$FB_SUBMIT" +%s) )) -gt 900 ]; then
        /opt/slurm/bin/scancel "$FB_ID"
        log "fallback $FB_ID pending over 15 min in $FB_QOS: cancelled, trying another QoS"
        SKIP=$FB_QOS; FB_ID=""
    fi
    if [ -z "$FB_ID" ]; then
        for qa in $FALLBACK_QOS; do
            q=${qa%%:*}; a=${qa##*:}
            [ "$q" = "$SKIP" ] && continue
            cap=$(/opt/slurm/bin/sacctmgr -n -P show qos "$q" format=GrpTRES 2>/dev/null | tr ',' '\n' | sed -n 's/^cpu=//p')
            used=$($SQUEUE -h -t R -q "$q" -o %C 2>/dev/null | awk '{s += $1} END {print s + 0}')
            if [ -n "$cap" ] && [ $((used + 1)) -gt "$cap" ]; then
                log "fallback: $q is full ($used/$cap CPUs)"
                continue
            fi
            jid=$(/opt/slurm/bin/sbatch --parsable --export=NIL -p hpg-default -A "$a" --qos="$q" -c 1 --mem=8G \
                  -t 00:20:00 -J librarian-fallback -o "$LOGDIR/librarian-fallback.log" --open-mode=append \
                  --wrap "/home/p.chang/librarian/scron_env.sh '~/librarian/run.sh'" 2>>"$LOGFILE")
            log "no run.sh finished in $FALLBACK_MIN min: submitted fallback run ${jid:-FAILED} in $q ($used/${cap:-?} CPUs in use)"
            break
        done
    fi
fi

# ---- 2. held cron jobs ----
HELD=()
while read -r JOBID REASON; do
    [ -n "$JOBID" ] || continue
    /opt/slurm/bin/scontrol show job "$JOBID" 2>/dev/null | grep -q 'CronJob=Yes' || continue
    log "held cron job $JOBID: $REASON"
    HELD+=("$JOBID")
done < <(/opt/slurm/bin/squeue --me --noheader --states=PD --format="%i %r" 2>/dev/null | \
         grep -iE "held|requeue|user env|launch failed")

[ ${#HELD[@]} -eq 0 ] && exit 0

log "cancelling ${HELD[*]} and re-enabling scrontab"
/opt/slurm/bin/scancel "${HELD[@]}" >>"$LOGFILE" 2>&1
sleep 5
"$DIR/install_scrontab.sh" --enable >>"$LOGFILE" 2>&1 || log "install_scrontab.sh --enable failed"

log "now queued: $(/opt/slurm/bin/squeue --me --noheader --format='%i:%r' 2>/dev/null | tr '\n' ' ')"
