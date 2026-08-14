#!/bin/sh
# install.sh - sets up version-checker on a clean Alpine Linux machine.
# Safe to re-run: won't overwrite an existing config.yaml, won't duplicate
# the cron entry, and only creates the httpd start script if missing.
#
# Run as root, from within the cloned repo directory:
#   ./install.sh

set -e

INSTALL_DIR="/opt/version-checker"
HTTP_PORT="8088"
CRON_SCHEDULE="0 6 * * *"
LOG_FILE="/var/log/version-check.log"

# --- sanity checks ------------------------------------------------------

if [ "$(id -u)" != "0" ]; then
    echo "This must be run as root (Alpine LXCs typically log in as root by default)." >&2
    exit 1
fi

for f in version_check.py config.yaml.example cgi-bin/refresh.cgi cgi-bin/updates.cgi; do
    if [ ! -f "$f" ]; then
        echo "Missing $f - run this script from inside the cloned repo directory." >&2
        exit 1
    fi
done

echo "==> Installing dependencies"
apk update
apk add python3 py3-pip py3-yaml py3-requests busybox-extras curl

echo "==> Copying project files to $INSTALL_DIR"
mkdir -p "$INSTALL_DIR/cgi-bin"
cp version_check.py "$INSTALL_DIR/"
cp config.yaml.example "$INSTALL_DIR/"
cp cgi-bin/refresh.cgi "$INSTALL_DIR/cgi-bin/"
cp cgi-bin/updates.cgi "$INSTALL_DIR/cgi-bin/"
chmod +x "$INSTALL_DIR/cgi-bin/refresh.cgi"
chmod +x "$INSTALL_DIR/cgi-bin/updates.cgi"

if [ -f "$INSTALL_DIR/config.yaml" ]; then
    echo "==> config.yaml already exists - leaving it untouched"
else
    echo "==> Creating config.yaml from the example (edit this before first run)"
    cp "$INSTALL_DIR/config.yaml.example" "$INSTALL_DIR/config.yaml"
fi

echo "==> Setting up cron"
CRON_LINE="$CRON_SCHEDULE cd $INSTALL_DIR && python3 version_check.py --config config.yaml >> $LOG_FILE 2>&1"
if crontab -l 2>/dev/null | grep -qF "version_check.py"; then
    echo "    cron entry already present - leaving it untouched"
else
    (crontab -l 2>/dev/null; echo "$CRON_LINE") | crontab -
    echo "    added: $CRON_LINE"
fi
rc-update add crond default >/dev/null 2>&1 || true
rc-service crond status >/dev/null 2>&1 || rc-service crond start

echo "==> Setting up the web server (busybox httpd, port $HTTP_PORT)"
HTTPD_SCRIPT="/etc/local.d/version-checker-http.start"
if [ -f "$HTTPD_SCRIPT" ]; then
    echo "    $HTTPD_SCRIPT already exists - leaving it untouched"
else
    cat <<EOF > "$HTTPD_SCRIPT"
#!/bin/sh
httpd -p $HTTP_PORT -h $INSTALL_DIR
EOF
    chmod +x "$HTTPD_SCRIPT"
fi
rc-update add local default >/dev/null 2>&1 || true
rc-service local start >/dev/null 2>&1 || rc-service local restart

echo ""
echo "==================================================================="
echo "Install complete."
echo ""
echo "Next steps:"
echo "  1. Edit $INSTALL_DIR/config.yaml with your real app details"
echo "  2. Test it manually:"
echo "       cd $INSTALL_DIR && python3 version_check.py --config config.yaml"
echo "  3. Once that runs clean, visit:"
echo "       http://<this-machine-ip>:$HTTP_PORT/report.html"
echo "==================================================================="
