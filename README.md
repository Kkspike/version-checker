# Version Checker

Checks installed versions of self-hosted apps against their latest release,
emails you only when something's actually outdated, and serves a live
HTML report with a one-click refresh button.

Built for a homelab running Proxmox LXCs, OpenMediaVault, OPNsense, and Plex,
but the app list is entirely config-driven - add or remove apps by editing
`config.yaml`, no code changes needed for anything already supported.

## What it does

- Checks the current version of each configured app via its own API
- Compares against the latest GitHub release (or the app's own
  update-available flag, for apps whose versioning doesn't map cleanly to
  GitHub tags - see "How version checking works" below)
- Writes an HTML report (`report.html`) with a status badge per app and a
  direct link to each app's changelog/release notes
- Emails a summary **only when something is actually outdated** - silent
  on days when everything's current
- Lets you exclude specific apps from email alerts (`email_on_outdated: false`)
  while still showing them in the report - useful for something like a
  router/firewall you deliberately delay updating
- Serves a small `summary.json` alongside the report, suitable for a
  [Homepage](https://gethomepage.dev) CustomAPI widget showing counts of
  apps that are current / outdated / unknown
- Has a "refresh now" button on the report page that re-runs the check
  on demand via a CGI script, no SSH needed

Runs as a daily cron job - not a long-running service.

## Currently supported apps

Sonarr, Radarr, Lidarr, Bazarr, Prowlarr, Overseerr, Maintainerr, SABnzbd,
qBittorrent, Tautulli, OPNsense.

Adding another app means writing one small fetcher function in
`version_check.py` (see the existing ones for the pattern) and registering
it in `VERSION_FETCHERS` - most of these apps follow one of a small number
of shapes (API-key-in-header, API-key-in-query-param, or
cookie-based-login), so a new one is often a copy of the closest existing
fetcher with the URL/field names adjusted.

## How version checking works

Most apps report a plain version string, which gets compared against the
latest GitHub release tag for that project.

A few apps (Overseerr, Maintainerr, OPNsense) compute their own
"update available" status internally, more reliably than a GitHub tag
comparison would (their version numbering doesn't always match release
tags cleanly). For these, the script trusts the app's own flag for status,
but still fetches the GitHub tag separately just to show a real version
number in the report where possible.

## Requirements

- An Alpine Linux machine (LXC, VM, whatever) - see install steps below
- Python 3
- Network access to each app's API and to `api.github.com`
- An SMTP relay reachable from the box (auth optional, STARTTLS optional)
- A GitHub personal access token is **strongly recommended** - unauthenticated
  requests are capped at 60/hour, shared across everything hitting GitHub's
  API from your network, which is easy to exhaust while testing. A classic
  token with no scopes bumps this to 5,000/hour. Create one at
  <https://github.com/settings/tokens>.

## Installation

### Option A: automated (`install.sh`)

```sh
git clone https://github.com/Kkspike/version-checker.git
cd version-checker
./install.sh
```

This installs everything into `/opt/version-checker`, sets up the cron job,
and starts the web server. See `install.sh` for exactly what it does - it's
a short, readable script, nothing hidden. After it finishes, edit
`/opt/version-checker/config.yaml` with your real app details (see
Configuration below), then run the script once manually to confirm it
works before letting cron take over.

### Option B: manual

1. **Install dependencies.** Alpine's musl libc means PyPI wheels built for
   glibc often fail to install without a compiler toolchain - installing
   these via `apk` sidesteps that entirely:

   ```sh
   apk update
   apk add python3 py3-pip py3-yaml py3-requests busybox-extras curl
   ```

   `busybox-extras` provides the `httpd` applet used to serve the report
   page (Alpine's minimal busybox build doesn't include it by default).
   `curl` isn't required by the script itself, but is genuinely useful for
   debugging API responses by hand.

2. **Copy the project files** to `/opt/version-checker`:

   ```sh
   mkdir -p /opt/version-checker/cgi-bin
   cp version_check.py config.yaml.example /opt/version-checker/
   cp cgi-bin/refresh.cgi cgi-bin/updates.cgi /opt/version-checker/cgi-bin/
   chmod +x /opt/version-checker/cgi-bin/refresh.cgi /opt/version-checker/cgi-bin/updates.cgi
   ```

3. **Create and edit your config:**

   ```sh
   cd /opt/version-checker
   cp config.yaml.example config.yaml
   vi config.yaml   # or: apk add nano && nano config.yaml
   ```

   See Configuration below for what each app needs.

4. **Test it manually** before automating anything:

   ```sh
   python3 version_check.py --config config.yaml
   ```

   Fix any per-app errors shown in the log output before moving on - it'll
   tell you which app failed and why (wrong key, wrong endpoint, etc).

5. **Set up cron** to run it daily:

   ```sh
   crontab -e
   ```

   Add:

   ```
   0 6 * * * cd /opt/version-checker && python3 version_check.py --config config.yaml >> /var/log/version-check.log 2>&1
   ```

   Then make sure `crond` starts on boot:

   ```sh
   rc-update add crond default
   ```

6. **Serve the report page** with busybox `httpd`, including CGI support
   for the refresh button (`cgi-bin/` is auto-detected by `httpd` at
   request time - no extra flag needed):

   ```sh
   cat <<'EOF' > /etc/local.d/version-checker-http.start
   #!/bin/sh
   httpd -p 8088 -h /opt/version-checker
   EOF
   chmod +x /etc/local.d/version-checker-http.start
   rc-update add local default
   rc-service local start
   ```

   Visit `http://<box-ip>:8088/report.html` to confirm it's working.

## Configuration

All configuration lives in `config.yaml` (never committed - see
`.gitignore`). Copy `config.yaml.example` as a starting point; it documents
every field inline, including the supported `type` values and what each
one expects (API key in header vs query param vs cookie login, etc).

A few things worth knowing:

- **Reverse-proxied apps**: if an app sits behind a path prefix (e.g.
  `yourdomain/bazarr`), bake that prefix into `base_url` rather than
  `status_path` - e.g. `base_url: "http://192.168.1.x:6767/bazarr"`.
- **`email_on_outdated: false`**: set this on any app you want visible in
  the report but never emailed about.
- **`category: "Name"`** (optional): any app can carry a category; the
  report page then groups apps into labelled sections (apps without a
  category land in an "Other" section). The field is also exposed in the
  update API JSON so automation agents can filter by category.
- **Docker software versions**: by default `type: docker` shows image
  digests. To display the real software version (with the digest shown
  underneath on the report page), configure `current_version` and/or
  `latest_version`:
  - `current_version.kind: label` reads an OCI label from the image via
    SSH (default `org.opencontainers.image.version` - set by many
    projects).
  - `current_version.kind: http_json` fetches JSON and walks
    `path` (dot-separated, e.g. `Version`).
  - `current_version.kind: http_xml_attr` fetches XML/HTML and reads an
    attribute (the `<?xml?>` prolog is ignored).
  - `latest_version.kind: http_json` works the same way for the "latest"
    side (e.g. a vendor release API); `github_repo` remains the fallback.
  - `email_on_outdated` defaults to `true` like everything else - set it
    to `false` if you don't want a mail every time an image moves.
- **OPNsense** needs an API key/secret pair, not your login
  username/password - generate one under System → Access → Users → your
  user → API keys in the OPNsense UI. Auth is HTTP Basic, handled
  automatically by the script.
- **Docker containers**: `type: docker` checks a container running on a
  remote host by comparing the **local image digest** (fetched over SSH
  using `ssh_target`) against the registry's `latest` manifest digest
  (standard WWW-Authenticate bearer-token flow - works with docker.io,
  ghcr.io and lscr.io). Config keys: `ssh_target`, `container`, `image`.
  The SSH key of the user running the checker must be authorized on the
  target host (user with docker access). `github_repo` is optional and
  only used for the changelog link. Digest-based, so `current`/`latest`
  are short `sha256:` digests, and `email_on_outdated` defaults to
  `true` like everything else - set it to `false` if you don't want a
  mail every time an image moves.

## The refresh button

The report page has a small circling-arrows icon next to the "last
checked" timestamp. Clicking it calls `/cgi-bin/refresh.cgi`, which
re-runs the exact same check the cron job does, then reloads the page. A
lock file prevents overlapping runs if you click it while a check (manual
or cron) is already in progress.

This endpoint has **no authentication** - anyone who can reach the report
page on your network can trigger a refresh. Fine for a LAN-only tool; not
something to expose beyond your LAN without adding auth in front of it.

## Update API (for automation agents)

`cgi-bin/updates.cgi` exposes a machine-readable list of exactly which apps
are currently outdated, intended for an agent that applies the updates
itself. It's served the same way as the refresh button - hit it at:

```
http://<box-ip>:8088/cgi-bin/updates.cgi
```

It returns the apps flagged `outdated` by the most recent check:

```json
{
  "checked_at": "2026-08-14T06:00:00+00:00",
  "stale": false,
  "count": 2,
  "updates": [
    {
      "name": "Sonarr",
      "current": "4.0.9.2244",
      "latest": "4.0.10.2544",
      "changelog_url": "https://github.com/Sonarr/Sonarr/releases/latest"
    },
    {
      "name": "Radarr",
      "current": "5.7.0.8895",
      "latest": "5.8.3.8933",
      "changelog_url": "https://github.com/Radarr/Radarr/releases/latest"
    }
  ]
}
```

- By default it reads the cached `state.json` written by the daily cron run
  - fast, no side effects, no email. `updates` is empty (`count: 0`) when
  everything's current.
- `stale` is `true` when the cached state is older than ~26 hours (i.e. the
  daily run likely failed), so your agent can choose to trust it or force a
  refresh.
- Add `?refresh=1` to run a fresh check *before* answering:
  `updates.cgi?refresh=1`. Note this re-runs the full checker and **will
  send the outdated-apps email** if any email-eligible app is outdated,
  exactly like the refresh button. For routine polling, prefer the plain
  (cached) endpoint and let cron drive the actual checks.
- Add `&noemail=1` alongside `refresh=1` (or call `refresh.cgi?noemail=1`)
  to suppress that email - use it when your automation has just applied the
  updates and is only refreshing to verify, so the human doesn't get spammed
  by the very update it already handled.
- Apps you've set `email_on_outdated: false` on still appear here if
  they're outdated - that flag only suppresses email, not the API. Filter
  them out agent-side if you don't want the agent touching them.

Like the refresh button, this endpoint has **no authentication** - keep it
LAN-only or put auth in front of it.

Remember to make it executable when deploying, alongside `refresh.cgi`:

```sh
chmod +x /opt/version-checker/cgi-bin/updates.cgi
```

## Homepage integration

If you use [Homepage](https://gethomepage.dev), you can show a live
summary tile using its built-in CustomAPI widget, pointed at
`summary.json` (served automatically alongside `report.html`):

```yaml
- VersionChecker:
    href: http://<box-ip>:8088/report.html
    widget:
      type: customapi
      url: http://<box-ip>:8088/summary.json
      refreshInterval: 3600000
      mappings:
        - field: total
          label: Total Apps
          format: number
        - field: up_to_date
          label: Up to Date
          format: number
        - field: needs_update
          label: Needs Update
          format: number
```

## Troubleshooting

- **A specific app shows `unreachable` or `unknown`** - run the script
  manually and read the warning line for that app; it names the actual
  problem (wrong port, wrong field name, auth failure, etc). Most issues
  during initial setup came down to reverse-proxy path prefixes, apps
  wanting the API key as a query param instead of a header, or (for
  qBittorrent specifically) a missing `Referer` header on login.
- **GitHub lookups failing with a rate-limit error** - add a
  `github_token` to `config.yaml` (see Requirements above).
- **The refresh button doesn't do anything** - confirm
  `cgi-bin/refresh.cgi` is executable (`chmod +x`) and that `httpd` was
  started with `-h` pointed at the directory containing `cgi-bin/`, not a
  subdirectory of it.
- **Report page unreachable from other machines but works via
  `localhost`/`curl`** - almost always a Proxmox firewall rule on the
  container blocking the port, not an issue with the script or `httpd`
  itself.
