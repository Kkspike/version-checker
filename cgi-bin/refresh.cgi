#!/bin/sh
# CGI endpoint for busybox httpd - triggered by the "Refresh now" button on
# report.html. Re-runs the version checker synchronously and returns a
# small JSON status. Must live under cgi-bin/ relative to httpd's -h dir
# and be executable (chmod +x) for busybox httpd to run it as CGI.
#
# ?noemail=1 suppresses the outdated-apps email (used by automation).

# CGI requires headers to be the first bytes written to stdout.
echo "Content-type: application/json"
echo "Access-Control-Allow-Origin: *"
echo ""

cd /opt/version-checker || exit 1

LOCKFILE=".refresh.lock"

if [ -f "$LOCKFILE" ]; then
    echo '{"status":"already_running"}'
    exit 0
fi

case "$QUERY_STRING" in
  *noemail=1*) EXTRA="--noemail" ;;
  *) EXTRA="" ;;
esac

touch "$LOCKFILE"
python3 version_check.py --config config.yaml $EXTRA >> /var/log/version-check.log 2>&1
RC=$?
rm -f "$LOCKFILE"

if [ $RC -eq 0 ]; then
    echo '{"status":"ok"}'
else
    echo "{\"status\":\"error\",\"code\":$RC}"
fi
