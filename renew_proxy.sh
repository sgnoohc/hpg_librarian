#!/bin/bash
# renew_proxy.sh — keep the CMS VOMS proxy at ~/private/x509_proxy fresh (run daily from scrontab).
#
# Makes the same proxy as the gsetupgen alias (voms-proxy-init -voms cms -rfc, 7 days), unattended:
# the grid-key passphrase is read from ~/.globus/.proxy_pass (mode 600, created by hand, never
# committed anywhere). The new proxy is written to a temp file and moved into place only if it
# carries a valid CMS VOMS attribute, so a failed renewal never replaces a working proxy. Metis
# skim campaigns re-stage ~/private/x509_proxy on their own, so running jobs pick up each renewal.
#
# Emails you (through lori's mailer) when a renewal fails, and when the user certificate itself is
# within 30 days of expiry (CERN user certs last a year: renew at ca.cern.ch, then installgridcert).
#
# Usage: renew_proxy.sh            renew now
#        renew_proxy.sh --check    print remaining lifetimes, change nothing

set -u
PASS="$HOME/.globus/.proxy_pass"
OUT="$HOME/private/x509_proxy"
CERT="$HOME/.globus/usercert.pem"
HOURS=168
LOG="$HOME/scron/renew_proxy.log"
OSG=/cvmfs/oasis.opensciencegrid.org/osg-software/osg-wn-client/3.6/current/el9-x86_64/setup.sh
mkdir -p "$HOME/scron"

# Grid tools run in a subshell, so the OSG environment never leaks into python3 (lori's mailer).
V() { ( source "$OSG" > /dev/null 2>&1
        export X509_CERT_DIR=/cvmfs/cms.cern.ch/grid/etc/grid-security/certificates
        export X509_VOMS_DIR=/cvmfs/cms.cern.ch/grid/etc/grid-security/vomsdir
        export VOMS_USERCONF=/cvmfs/cms.cern.ch/grid/etc/vomses
        "$@" ); }
log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }
alert() {  # $1 subject, $2 body
  log "ALERT: $1 -- $2"
  python3 - "$1" "$2" <<'EOF' || log "alert email FAILED to send"
import sys, html
sys.path.insert(0, "/home/p.chang/monet/lori")
import lori
c = lori.load_config()
lori.send_email(c["email"]["to"], "[HPG] " + sys.argv[1], "<pre>" + html.escape(sys.argv[2]) + "</pre>", c)
EOF
}
hours_left() { local s; s=$(V voms-proxy-info -file "$1" "$2" 2>/dev/null) || s=0; echo $(( ${s:-0} / 3600 )); }

cert_days=$(( ( $(date -d "$(openssl x509 -in "$CERT" -noout -enddate | cut -d= -f2)" +%s) - $(date +%s) ) / 86400 ))

if [ "${1:-}" = "--check" ]; then
  echo "proxy $(hours_left "$OUT" -timeleft) h, VOMS AC $(hours_left "$OUT" -actimeleft) h, user cert $cert_days days"
  exit 0
fi

[ "$cert_days" -lt 30 ] && alert "Grid user certificate expires in $cert_days days" \
  "Renew it at ca.cern.ch, then run installgridcert. ($CERT)"

if [ ! -f "$PASS" ]; then alert "Grid proxy NOT renewed" "Missing $PASS"; exit 1; fi
mode=$(stat -c %a "$PASS")
case "$mode" in 600|400) ;; *) alert "Grid proxy NOT renewed" "$PASS is mode $mode; must be 600. Refusing to use it."; exit 1 ;; esac

tmp=$(mktemp "$HOME/private/.x509_proxy.XXXXXX")   # mktemp creates it 0600
msg=$(V voms-proxy-init -voms cms -rfc -valid "${HOURS}:00" -pwstdin -out "$tmp" < "$PASS" 2>&1)
rc=$?
ac=$(V voms-proxy-info -file "$tmp" -actimeleft 2>/dev/null) || ac=0
if [ "$rc" -ne 0 ] || [ "${ac:-0}" -le 0 ]; then
  rm -f "$tmp"
  alert "Grid proxy NOT renewed" "voms-proxy-init rc=$rc, VOMS AC seconds=${ac:-0}. Old proxy kept ($(hours_left "$OUT" -timeleft) h left).
$msg"
  exit 1
fi
mv -f "$tmp" "$OUT"
log "renewed: proxy $(hours_left "$OUT" -timeleft) h, VOMS AC $(hours_left "$OUT" -actimeleft) h; user cert $cert_days days"
