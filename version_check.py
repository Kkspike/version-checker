#!/usr/bin/env python3
"""
version_check.py

Checks installed versions of self-hosted apps against their latest GitHub
release, writes an HTML report, and emails a summary ONLY if updates are
available. Designed to be run once per invocation via cron/systemd timer
(e.g. daily), not as a long-running service.

Usage:
    python3 version_check.py --config config.yaml
"""

import argparse
import json
import logging
import re
import smtplib
import subprocess
import sys
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
import yaml
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("version_check")

REQUEST_TIMEOUT = 10


# --------------------------------------------------------------------------
# Version fetchers - one function per app "type". Each returns a version
# string, or None (with a logged reason) if it couldn't be determined.
# --------------------------------------------------------------------------

def get_version_arr(app: dict) -> str | None:
    """Sonarr / Radarr / Lidarr / Bazarr / Prowlarr all share this shape."""
    url = app["base_url"].rstrip("/") + app["status_path"]
    try:
        r = requests.get(
            url,
            headers={"X-Api-Key": app["api_key"]},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        return r.json().get("version")
    except Exception as e:
        log.warning(f"{app['name']}: failed to get current version ({e})")
        return None


def get_version_bazarr(app: dict) -> str | None:
    """Bazarr wants apikey as a query param, not a header, and its status
    response doesn't use a flat 'version' key - try the known variants."""
    url = app["base_url"].rstrip("/") + app["status_path"]
    try:
        r = requests.get(
            url,
            params={"apikey": app["api_key"]},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()

        # Try flat keys first
        for key in ("bazarr_version", "version"):
            if data.get(key):
                return data[key]

        # Actual shape: {"data": {"bazarr_version": "1.6.0", ...}}
        nested = data.get("data")
        if isinstance(nested, dict) and nested.get("bazarr_version"):
            return nested["bazarr_version"]

        # Older/alternate shape: {"data": [{"name": ..., "value": ...}]}
        if isinstance(nested, list):
            for item in nested:
                if isinstance(item, dict) and "bazarr" in str(item.get("name", "")).lower():
                    return item.get("value")

        log.warning(f"{app['name']}: got a response but couldn't find version field. Raw keys: {list(data.keys())}")
        return None
    except Exception as e:
        log.warning(f"{app['name']}: failed to get current version ({e})")
        return None


def get_version_overseerr(app: dict) -> dict | None:
    """Overseerr's /status endpoint already computes updateAvailable itself
    (comparing against GitHub internally), so return that directly instead
    of re-deriving it from a separate GitHub tag comparison."""
    url = app["base_url"].rstrip("/") + app["status_path"]
    try:
        r = requests.get(
            url,
            headers={"X-Api-Key": app["api_key"]},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        return {
            "current": data.get("version"),
            "update_available": data.get("updateAvailable", False),
        }
    except Exception as e:
        log.warning(f"{app['name']}: failed to get current version ({e})")
        return None


def get_version_maintainerr(app: dict) -> dict | None:
    """Maintainerr's /api/app/status already computes updateAvailable itself,
    same shortcut as Overseerr - trust it instead of a separate GitHub diff."""
    url = app["base_url"].rstrip("/") + app["status_path"]
    try:
        headers = {"X-Api-Key": app["api_key"]} if app.get("api_key") else {}
        r = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        data = r.json()
        return {
            "current": data.get("version"),
            "update_available": data.get("updateAvailable", False),
        }
    except Exception as e:
        log.warning(f"{app['name']}: failed to get current version ({e})")
        return None


def get_version_sabnzbd(app: dict) -> str | None:
    url = app["base_url"].rstrip("/") + "/api"
    try:
        r = requests.get(
            url,
            params={"mode": "version", "apikey": app["api_key"], "output": "json"},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        return r.json().get("version")
    except Exception as e:
        log.warning(f"{app['name']}: failed to get current version ({e})")
        return None


def get_version_qbittorrent(app: dict) -> str | None:
    base = app["base_url"].rstrip("/")
    try:
        session = requests.Session()
        # qBittorrent's WebUI rejects logins without a Referer matching the
        # target origin (CSRF protection) - without it, login silently
        # returns "Fails." instead of an error.
        login = session.post(
            f"{base}/api/v2/auth/login",
            data={"username": app["username"], "password": app["password"]},
            headers={"Referer": base},
            timeout=REQUEST_TIMEOUT,
        )
        login.raise_for_status()
        # Some qBittorrent versions return 200 + "Ok." on success (per docs),
        # others return 204 with an empty body - check for the session
        # cookie instead of relying on exact body text.
        if not session.cookies.get_dict():
            log.warning(f"{app['name']}: login failed - check username/password")
            return None
        r = session.get(f"{base}/api/v2/app/version", headers={"Referer": base}, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        return r.text.strip().lstrip("v")
    except Exception as e:
        log.warning(f"{app['name']}: failed to get current version ({e})")
        return None


def get_version_opnsense(app: dict) -> dict | None:
    """OPNsense's firmware/status endpoint doesn't give a clean 'latest
    version' string, just its own status flag - trust that, same pattern
    as Overseerr/Maintainerr. Auth is HTTP Basic using the API key/secret
    pair (not a header like the other apps)."""
    url = app["base_url"].rstrip("/") + "/api/core/firmware/status"
    try:
        r = requests.get(
            url,
            auth=(app["api_key"], app["api_secret"]),
            verify=app.get("verify_ssl", False),
            timeout=30,  # firmware checks can be slow to respond
        )
        r.raise_for_status()
        data = r.json()

        current = data.get("product_version")
        if not current and isinstance(data.get("product"), dict):
            current = data["product"].get("product_version")

        if not current:
            log.warning(f"{app['name']}: got a response but couldn't find product_version. Raw keys: {list(data.keys())}")

        return {
            "current": current,
            "update_available": data.get("status") == "ok",
        }
    except Exception as e:
        log.warning(f"{app['name']}: failed to get current version ({e})")
        return None


def get_version_tautulli(app: dict) -> str | None:
    url = app["base_url"].rstrip("/") + "/api/v2"
    try:
        r = requests.get(
            url,
            params={"apikey": app["api_key"], "cmd": "get_server_info"},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        # Tautulli's own version isn't in get_server_info; use get_tautulli_info.
        r2 = requests.get(
            url,
            params={"apikey": app["api_key"], "cmd": "get_tautulli_info"},
            timeout=REQUEST_TIMEOUT,
        )
        r2.raise_for_status()
        return r2.json()["response"]["data"].get("tautulli_version")
    except Exception as e:
        log.warning(f"{app['name']}: failed to get current version ({e})")
        return None


def _registry_digest(image: str) -> str | None:
    """Fetch the remote manifest digest (full 'sha256:...') for image 'repo:tag'.

    Uses the standard registry auth dance: try anonymous, on 401 parse the
    WWW-Authenticate header, fetch a bearer token from the advertised realm,
    retry. Handles docker.io (implicit), ghcr.io, lscr.io and friends.
    Multi-arch index digests are compared (they match the RepoDigest recorded
    locally by docker pull)."""
    tag = "latest"
    last = image.rsplit("/", 1)[-1]
    if ":" in last:
        image, tag = image.rsplit(":", 1)

    parts = image.split("/")
    if len(parts) == 1:
        registry, repo = "docker.io", "library/" + parts[0]
    elif "." not in parts[0] and ":" not in parts[0] and parts[0] != "localhost":
        registry, repo = "docker.io", image
    else:
        registry, repo = parts[0], "/".join(parts[1:])

    host = "registry-1.docker.io" if registry == "docker.io" else registry
    headers = {
        "Accept": ", ".join([
            "application/vnd.docker.distribution.manifest.v2+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.oci.image.index.v1+json",
        ])
    }
    url = f"https://{host}/v2/{repo}/manifests/{tag}"
    try:
        r = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        if r.status_code == 401:
            # Parse WWW-Authenticate: Bearer realm="...",service="...",scope="..."
            www = r.headers.get("WWW-Authenticate", "")
            realm = service = scope = ""
            for part in www.replace("Bearer ", "").split(","):
                part = part.strip()
                if part.startswith("realm="):
                    realm = part.split("=", 1)[1].strip('"')
                elif part.startswith("service="):
                    service = part.split("=", 1)[1].strip('"')
                elif part.startswith("scope="):
                    scope = part.split("=", 1)[1].strip('"')
            if realm:
                token_url = realm + "?" + "&".join(
                    f"{k}={v}" for k, v in [("service", service), ("scope", scope)] if v
                )
                tr = requests.get(token_url, timeout=REQUEST_TIMEOUT)
                tr.raise_for_status()
                token = tr.json().get("token", "")
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                    r = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        return r.headers.get("Docker-Content-Digest") or None
    except Exception as e:
        log.warning(f"registry digest failed for {image}: {e}")
        return None


def _read_current_version(app: dict) -> str | None:
    """Read the running app's software version, based on config:
      current_version:
        kind: label         # OCI label via SSH docker inspect
        label: "org.opencontainers.image.version"
      current_version:
        kind: http_json     # HTTP endpoint returning JSON
        url: "http://..."
        path: "Version"     # dot-separated key path
      current_version:
        kind: http_xml_attr # HTTP endpoint returning XML with an attribute
        url: "http://..."
        attr: "version"
    Returns None when not configured or unreadable (caller falls back to digest)."""
    src = app.get("current_version")
    if not src:
        return None
    kind = src.get("kind")
    try:
        if kind == "label":
            ssh_target = app["ssh_target"]
            container = app["container"]
            label = src.get("label", "org.opencontainers.image.version")
            cmd = [
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR",
                ssh_target,
                f"docker inspect {container} --format '{{{{index .Config.Labels \"{label}\"}}}}'",
            ]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if p.returncode == 0:
                v = (p.stdout or "").strip()
                return v or None
            return None
        elif kind == "http_json":
            r = requests.get(src["url"], timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            data = r.json()
            for key in (src.get("path") or "").split("."):
                if not key:
                    return None
                if isinstance(data, dict) and key in data:
                    data = data[key]
                else:
                    return None
            return str(data).strip() or None
        elif kind == "http_xml_attr":
            r = requests.get(src["url"], timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            # Strip the <?xml ...?> prolog: its version="1.0" would match first.
            text = re.sub(r"^\s*<\?xml[^>]*\?>", "", r.text, flags=re.S)
            m = re.search(rf'\b{re.escape(src.get("attr", "version"))}="([^"]*)"', text)
            return m.group(1) if m else None
    except Exception as e:
        log.warning(f"{app['name']}: current version source failed ({e})")
        return None
    return None


def _read_latest_version(app: dict) -> str | None:
    """Read the latest software version from a configured HTTP source:
      latest_version:
        kind: http_json
        url: "https://plex.tv/api/downloads/5.json"
        path: "computer.Linux.version"
    Returns None when not configured (caller falls back to GitHub / digest)."""
    src = app.get("latest_version")
    if not src:
        return None
    try:
        if src.get("kind") == "http_json":
            r = requests.get(src["url"], timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            data = r.json()
            for key in (src.get("path") or "").split("."):
                if not key:
                    return None
                if isinstance(data, dict) and key in data:
                    data = data[key]
                else:
                    return None
            return str(data).strip() or None
    except Exception as e:
        log.warning(f"{app['name']}: latest version source failed ({e})")
        return None
    return None


def get_version_docker(app: dict) -> dict | None:
    """Check a docker container on a remote host by comparing image digests.

    Config keys:
      ssh_target: user@host used by the checker's SSH key (e.g. hermes@192.168.1.107)
      container:  container name on the remote host (e.g. plex)
      image:      full image ref (e.g. lscr.io/linuxserver/plex:latest)

    Returns {"current": short-digest, "update_available": bool,
             "_remote": short-digest or None} or None when the local digest
    could not be read.
    """
    ssh_target = app["ssh_target"]
    container = app["container"]
    image = app["image"]

    local = None
    ssh_cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR",
        ssh_target,
        f"docker inspect {container} --format '{{{{.Image}}}}' | "
        f"xargs -r docker image inspect --format '{{{{index .RepoDigests 0}}}}'",
    ]
    try:
        p = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=30)
        if p.returncode == 0:
            line = (p.stdout or "").strip()
            if "@sha256:" in line:
                local = line.split("@sha256:")[1]
        else:
            log.warning(f"{app['name']}: docker ssh rc={p.returncode}: {(p.stderr or '').strip()[:200]}")
    except Exception as e:
        log.warning(f"{app['name']}: docker ssh failed ({e})")

    if not local:
        return None

    remote = _registry_digest(image)
    remote_hex = None
    if remote and ":" in remote:
        remote_hex = remote.split(":", 1)[1]

    # Software version when we can read it (fall back to digests for display).
    cur_ver = _read_current_version(app)
    latest_ver = _read_latest_version(app)

    current_display = cur_ver or ("sha256:" + local[:12])
    return {
        "current": current_display,
        "current_detail": "sha256:" + local[:12],
        "update_available": bool(remote_hex) and local != remote_hex,
        "_remote": ("sha256:" + remote_hex[:12]) if remote_hex else None,
        "latest": latest_ver,  # None when no latest_version source -> fallback chain in check_all_apps
        "latest_detail": ("sha256:" + remote_hex[:12]) if remote_hex else None,
    }


VERSION_FETCHERS = {
    "arr": get_version_arr,
    "bazarr": get_version_bazarr,
    "overseerr": get_version_overseerr,
    "maintainerr": get_version_maintainerr,
    "sabnzbd": get_version_sabnzbd,
    "qbittorrent": get_version_qbittorrent,
    "tautulli": get_version_tautulli,
    "opnsense": get_version_opnsense,
    "docker": get_version_docker,
}


# --------------------------------------------------------------------------
# GitHub latest-release lookup (shared by all apps)
# --------------------------------------------------------------------------

def get_latest_github_release(repo: str, token: str = "") -> str | None:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        r = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        tag = r.json().get("tag_name", "")
        return tag.lstrip("v")
    except Exception as e:
        log.warning(f"GitHub lookup failed for {repo}: {e}")
        return None


# --------------------------------------------------------------------------
# Comparison helpers
# --------------------------------------------------------------------------

def normalize(v: str) -> tuple:
    """Turn '4.0.9.2244' into (4,0,9,2244) for comparison; non-numeric parts
    are dropped. Good enough for these apps' versioning schemes."""
    parts = []
    for p in v.replace("-", ".").split("."):
        digits = "".join(c for c in p if c.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts)


def is_outdated(current: str, latest: str) -> bool:
    if not current or not latest:
        return False
    try:
        return normalize(current) < normalize(latest)
    except Exception:
        return current != latest  # fallback: any string mismatch flags it


# --------------------------------------------------------------------------
# Main check loop
# --------------------------------------------------------------------------

def check_all_apps(config: dict) -> list[dict]:
    results = []
    token = config.get("github_token", "")

    for app in config["apps"]:
        name = app["name"]
        fetcher = VERSION_FETCHERS.get(app["type"])
        if not fetcher:
            log.error(f"{name}: unknown type '{app['type']}', skipping")
            continue

        raw = fetcher(app)

        if app["type"] in ("overseerr", "maintainerr", "opnsense"):
            # These apps compute their own update-available status - trust
            # that instead of re-deriving it from a separate GitHub tag
            # comparison. We still fetch the GitHub tag purely for display
            # where a github_repo is configured (OPNsense has none, so it's
            # just skipped for that app).
            github_latest = get_latest_github_release(app["github_repo"], token) if app.get("github_repo") else None
            if raw is None:
                current, status = None, "unknown"
                latest = None
            else:
                current = raw["current"]
                status = "outdated" if raw["update_available"] else "current"
                if raw["update_available"]:
                    latest = github_latest or "newer version available"
                else:
                    latest = current
        elif app["type"] == "docker":
            # Docker images are compared by digest (local vs registry). The
            # GitHub tag is only used for display/changelog when present.
            github_latest = get_latest_github_release(app["github_repo"], token) if app.get("github_repo") else None
            if raw is None:
                current, status = None, "unknown"
                latest = None
            else:
                current = raw["current"]
                status = "outdated" if raw["update_available"] else "current"
                latest = raw.get("latest") or github_latest or raw.get("_remote") or current
        else:
            current = raw
            latest = get_latest_github_release(app["github_repo"], token) if app.get("github_repo") else None
            status = "unknown"
            if current and latest:
                status = "outdated" if is_outdated(current, latest) else "current"
            elif current and not latest:
                status = "current"  # couldn't verify latest; don't false-alarm

        if app.get("github_repo"):
            changelog_url = f"https://github.com/{app['github_repo']}/releases/latest"
        elif app["type"] == "opnsense":
            changelog_url = "https://docs.opnsense.org/manual/changelog.html"
        else:
            changelog_url = None

        results.append({
            "name": name,
            "category": app.get("category", ""),
            "current": current or "unreachable",
            "current_detail": raw.get("current_detail") if isinstance(raw, dict) else None,
            "latest": latest or "unknown",
            "latest_detail": raw.get("latest_detail") if isinstance(raw, dict) else None,
            "status": status,
            "email_on_outdated": app.get("email_on_outdated", True),
            "changelog_url": changelog_url,
        })

        log.info(f"{name}: current={current} latest={latest} status={status}")

    return results


# --------------------------------------------------------------------------
# HTML report
# --------------------------------------------------------------------------

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>App Version Report</title>
<style>
  body { font-family: -apple-system, Segoe UI, Arial, sans-serif; background: #1e1e2e; color: #cdd6f4; padding: 2rem; }
  h1 { font-size: 1.4rem; margin-bottom: 0.2rem; }
  .timestamp { color: #6c7086; font-size: 0.85rem; margin-bottom: 1.5rem; }
  .timestamp.stale { color: #f38ba8; font-weight: 600; }
  table { border-collapse: collapse; width: 100%; max-width: 780px; }
  th, td { padding: 0.6rem 1rem; text-align: left; border-bottom: 1px solid #313244; }
  th { color: #89b4fa; font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; }
  tr:hover { background: #313244; }
  .badge { display: inline-block; padding: 0.15rem 0.6rem; border-radius: 999px; font-size: 0.8rem; font-weight: 600; }
  .current { background: #40a02b33; color: #a6e3a1; }
  .outdated { background: #d2062733; color: #f38ba8; }
  .unknown { background: #6c708633; color: #a6adc8; }
  .changelog-link { color: #89b4fa; text-decoration: none; font-size: 0.85rem; }
  .changelog-link:hover { text-decoration: underline; }
  .no-changelog { color: #45475a; font-size: 0.85rem; }
  .refresh-btn { background: none; border: none; padding: 0; margin-left: 0.6rem; cursor: pointer; color: #6c7086; vertical-align: middle; display: inline-flex; align-items: center; }
  .refresh-btn:hover:not(:disabled) { color: #89b4fa; }
  .refresh-btn:disabled { cursor: not-allowed; color: #45475a; }
  .refresh-btn svg { width: 13px; height: 13px; }
  .refresh-btn.spinning svg { animation: spin 0.8s linear infinite; }
  @keyframes spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
  .refresh-status { color: #6c7086; font-size: 0.85rem; margin-left: 0.5rem; }
  .category { font-size: 1rem; color: #a6e3a1; margin: 1.5rem 0 0.4rem; padding-bottom: 0.3rem; border-bottom: 1px solid #313244; }
  .category:first-of-type { margin-top: 0.5rem; }
  .detail { font-size: 0.72rem; color: #6c7086; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
</style>
</head>
<body>
  <h1>Application Version Report</h1>
  <div class="timestamp" id="timestamp" data-checked="__CHECKED_AT_ISO__">
    <span id="timestampText">Last checked: __TIMESTAMP_DISPLAY__</span>
    <button class="refresh-btn" id="refreshBtn" onclick="refreshNow()" title="Refresh now" aria-label="Refresh now">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M23 4v6h-6"></path>
        <path d="M1 20v-6h6"></path>
        <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"></path>
      </svg>
    </button>
    <span class="refresh-status" id="refreshStatus"></span>
  </div>
  __SECTIONS__
  <script>
    async function refreshNow() {
      var btn = document.getElementById('refreshBtn');
      var status = document.getElementById('refreshStatus');
      btn.disabled = true;
      btn.classList.add('spinning');
      status.textContent = 'Running checks\u2026';
      try {
        var res = await fetch('/cgi-bin/refresh.cgi');
        var data = await res.json();
        if (data.status === 'ok') {
          status.textContent = 'Done \u2014 reloading\u2026';
          location.reload();
        } else if (data.status === 'already_running') {
          status.textContent = 'Already running, try again shortly.';
          btn.disabled = false;
          btn.classList.remove('spinning');
        } else {
          status.textContent = 'Failed (code ' + data.code + ') \u2014 see log.';
          btn.disabled = false;
          btn.classList.remove('spinning');
        }
      } catch (e) {
        status.textContent = 'Could not reach refresh endpoint.';
        btn.disabled = false;
        btn.classList.remove('spinning');
      }
    }
  </script>
  <script>
    // Computed client-side so the page always reflects "how stale is this"
    // relative to whenever you're actually looking at it, not just the
    // moment it was generated.
    (function () {
      var el = document.getElementById('timestamp');
      var textEl = document.getElementById('timestampText');
      var checkedAt = new Date(el.getAttribute('data-checked'));
      var hoursAgo = (Date.now() - checkedAt.getTime()) / 1000 / 3600;
      var label;
      if (hoursAgo < 1) {
        label = 'less than an hour ago';
      } else if (hoursAgo < 48) {
        label = Math.round(hoursAgo) + ' hour' + (Math.round(hoursAgo) === 1 ? '' : 's') + ' ago';
      } else {
        label = Math.round(hoursAgo / 24) + ' days ago';
      }
      textEl.textContent = 'Last checked: ' + label;
      // Daily cron - if it's been more than ~26 hours, the last run likely failed.
      if (hoursAgo > 26) {
        el.classList.add('stale');
        textEl.textContent += ' \u2014 expected a run by now, check cron/logs';
      }
    })();
  </script>
</body>
</html>
"""

ROW_TEMPLATE = """<tr>
  <td>{name}</td>
  <td>{current}{current_detail_cell}</td>
  <td>{latest}{latest_detail_cell}</td>
  <td><span class="badge {status}">{status_label}</span></td>
  <td>{changelog_cell}</td>
</tr>"""

STATUS_LABELS = {"current": "Up to date", "outdated": "Update available", "unknown": "Unknown"}


def render_html(results: list[dict]) -> str:
    def row_html(r: dict) -> str:
        def detail_cell(detail: str | None) -> str:
            return f'<div class="detail">{detail}</div>' if detail else ""

        return ROW_TEMPLATE.format(
            name=r["name"],
            current=r["current"],
            current_detail_cell=detail_cell(r.get("current_detail")),
            latest=r["latest"],
            latest_detail_cell=detail_cell(r.get("latest_detail")),
            status=r["status"],
            status_label=STATUS_LABELS.get(r["status"], r["status"]),
            changelog_cell=(
                f'<a class="changelog-link" href="{r["changelog_url"]}" target="_blank" rel="noopener">View</a>'
                if r.get("changelog_url")
                else '<span class="no-changelog">\u2014</span>'
            ),
        )

    # Group by category, preserving config order; uncategorized -> "Other".
    sections: list[tuple[str, list[dict]]] = []
    index: dict[str, int] = {}
    for r in results:
        cat = (r.get("category") or "").strip() or "Other"
        if cat not in index:
            index[cat] = len(sections)
            sections.append((cat, []))
        sections[index[cat]][1].append(r)

    blocks = []
    for cat, apps in sections:
        rows = "\n".join(row_html(r) for r in apps)
        blocks.append(
            f'<h2 class="category">{cat}</h2>\n'
            f'<table>\n'
            f'  <tr><th>App</th><th>Current</th><th>Latest</th><th>Status</th><th>Changelog</th></tr>\n'
            f'{rows}\n'
            f'</table>'
        )
    sections_html = "\n".join(blocks)

    now = datetime.now(timezone.utc)
    html = HTML_TEMPLATE.replace("__SECTIONS__", sections_html)
    html = html.replace("__CHECKED_AT_ISO__", now.isoformat())
    html = html.replace("__TIMESTAMP_DISPLAY__", now.strftime("%Y-%m-%d %H:%M UTC"))
    return html


# --------------------------------------------------------------------------
# Email (only called when updates are available)
# --------------------------------------------------------------------------

def send_email(config: dict, results: list[dict], outdated: list[dict]) -> None:
    smtp_cfg = config["smtp"]
    names = ", ".join(r["name"] for r in outdated)
    subject = f"⚠️ {len(outdated)} update(s) available: {names}"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_cfg["from_addr"]
    msg["To"] = smtp_cfg["to_addr"]
    msg.attach(MIMEText(render_html(results), "html"))

    use_starttls = smtp_cfg.get("starttls", False)
    username = smtp_cfg.get("username")
    password = smtp_cfg.get("password")

    try:
        with smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"], timeout=REQUEST_TIMEOUT) as s:
            if use_starttls:
                s.starttls()
            if username and password:
                s.login(username, password)
            s.send_message(msg)
        log.info(f"Email sent to {smtp_cfg['to_addr']}")
    except Exception as e:
        log.error(f"Failed to send email: {e}")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--noemail", action="store_true",
                        help="suppress the outdated-apps email (used by automation after applying updates)")
    args = parser.parse_args()

    if not Path(args.config).exists():
        log.error(f"Config file not found: {args.config} (copy config.yaml.example first)")
        sys.exit(1)

    config = load_config(args.config)
    results = check_all_apps(config)

    html = render_html(results)
    out_path = Path(config["output"]["html_report"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html)
    log.info(f"HTML report written to {out_path}")

    state_path = Path(config["output"]["state_file"])
    state_path.write_text(json.dumps({
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }, indent=2))

    summary = {
        "total": len(results),
        "up_to_date": sum(1 for r in results if r["status"] == "current"),
        "needs_update": sum(1 for r in results if r["status"] == "outdated"),
        "unknown": sum(1 for r in results if r["status"] == "unknown"),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    summary_path = out_path.parent / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2))
    log.info(f"Summary written to {summary_path}: {summary}")

    outdated = [r for r in results if r["status"] == "outdated"]
    emailable = [r for r in outdated if r["email_on_outdated"]]

    if emailable:
        if args.noemail:
            log.info(f"{len(emailable)} app(s) outdated but --noemail set - email suppressed")
        else:
            log.info(f"{len(emailable)} app(s) outdated (email-eligible) - sending email")
            send_email(config, results, emailable)
    elif outdated:
        skipped = ", ".join(r["name"] for r in outdated)
        log.info(f"{len(outdated)} app(s) outdated but marked email_on_outdated: false - no email sent ({skipped})")
    else:
        log.info("All apps up to date - no email sent")


if __name__ == "__main__":
    main()
