#!/bin/sh
# CGI endpoint for busybox httpd - machine-readable "what needs updating"
# API, intended for an automation agent that applies updates itself.
#
# Returns the apps flagged "outdated" by the most recent check, as JSON:
#   {
#     "checked_at": "2026-08-14T06:00:00+00:00",
#     "stale": false,
#     "count": 2,
#     "updates": [
#       {"name": "Sonarr", "current": "4.0.9.2244", "latest": "4.0.10.2544",
#        "changelog_url": "https://github.com/Sonarr/Sonarr/releases/latest"},
#       ...
#     ]
#   }
#
# By default it reads the cached state.json written by the daily cron run -
# fast, no side effects, no email. Pass ?refresh=1 to force a fresh check
# first (this re-runs the full checker and WILL send the outdated-apps email
# if any are email-eligible, same as clicking "Refresh now"). Add
# &noemail=1 to suppress that email (used by the automation after it applies
# updates: refresh + verify without spamming the inbox).
#
# Must live under cgi-bin/ relative to httpd's -h dir and be executable
# (chmod +x). Like refresh.cgi, this has NO authentication - LAN only.

# CGI requires headers to be the first bytes written to stdout.
echo "Content-type: application/json"
echo "Access-Control-Allow-Origin: *"
echo ""

cd /opt/version-checker || exit 1

# ?refresh=1 -> run a fresh check before answering. Reuses the same lock
# file as refresh.cgi so it won't overlap with a manual/cron run.
case "$QUERY_STRING" in
  *refresh=1*)
    LOCKFILE=".refresh.lock"
    if [ ! -f "$LOCKFILE" ]; then
      touch "$LOCKFILE"
      case "$QUERY_STRING" in
        *noemail=1*) EXTRA="--noemail" ;;
        *) EXTRA="" ;;
      esac
      python3 version_check.py --config config.yaml $EXTRA >> /var/log/version-check.log 2>&1
      rm -f "$LOCKFILE"
    fi
    ;;
esac

if [ ! -f state.json ]; then
  echo '{"error":"no state yet - run version_check.py once"}'
  exit 0
fi

python3 - <<'PY'
import json
from datetime import datetime, timezone

try:
    with open("state.json") as f:
        state = json.load(f)
except Exception as e:
    print(json.dumps({"error": f"could not read state: {e}"}))
    raise SystemExit(0)

checked_at = state.get("checked_at")

# Flag stale data so the agent can decide whether to trust it or force a
# refresh. Daily cron -> anything older than ~26h means the last run likely
# failed (same threshold the report page uses).
stale = False
if checked_at:
    try:
        age_h = (datetime.now(timezone.utc)
                 - datetime.fromisoformat(checked_at)).total_seconds() / 3600
        stale = age_h > 26
    except Exception:
        pass

updates = [
    {
        "name": r["name"],
        "category": r.get("category", ""),
        "current": r["current"],
        "latest": r["latest"],
        "changelog_url": r.get("changelog_url"),
    }
    for r in state.get("results", [])
    if r.get("status") == "outdated"
]

print(json.dumps({
    "checked_at": checked_at,
    "stale": stale,
    "count": len(updates),
    "updates": updates,
}, indent=2))
PY
