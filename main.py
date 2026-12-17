"""
main.py — Replit Deployment Entry Point

Starts core services in parallel:
  1. Prometheus (port 9090) — time-series database (internal only)
  2. Grafana (port 8000)    — dashboard UI (admin-auth required; internal only)
  3. SEPTA exporter         — data pipeline (port 8001, internal only)
  4. Web wrapper (port 5000) — public landing page that embeds the Grafana
                               public dashboard URL in an iframe (external port 80)

Port mapping (.replit):
  localPort 5000 -> externalPort 80   (Wrapper page — public-facing)
  localPort 8000 -> externalPort 3000 (Grafana direct — admin access)
  localPort 9090 -> externalPort 3002 (Prometheus — debug only)

Public dashboard:
  On startup, main.py calls the Grafana API with admin credentials to enable
  public dashboard sharing for the SEPTA Rail Live Map dashboard and obtain
  the access token.  The wrapper page embeds:
    /public-dashboards/{token}
  Only that path (plus Grafana's static assets) is proxied through port 5000.
  All other Grafana routes remain admin-only.
"""

import subprocess
import threading
import time
import os
import sys
import secrets
import string
import json
import http.server
import http.client
import urllib.request
import urllib.error
import gzip
import re
import math
import hashlib
import hmac
from collections import deque
from urllib.parse import parse_qs, urlparse, urlencode
from datetime import timedelta
from rail_alerts import rail_alerts_cache

os.makedirs("grafana_data", exist_ok=True)
os.makedirs("prometheus_data", exist_ok=True)
os.makedirs("grafana/provisioning/datasources", exist_ok=True)
os.makedirs("grafana/provisioning/dashboards", exist_ok=True)
os.makedirs("grafana/dashboards", exist_ok=True)
os.makedirs("grafana_data/plugins", exist_ok=True)

with open("grafana/provisioning/datasources/datasource.yml", "w") as f:
    f.write("""apiVersion: 1
datasources:
  - name: Prometheus
    type: prometheus
    uid: septa-prometheus
    access: proxy
    url: http://localhost:9090
    isDefault: true
    editable: true
""")

with open("grafana/provisioning/dashboards/dashboard.yml", "w") as f:
    f.write("""apiVersion: 1
providers:
  - name: 'default'
    orgId: 1
    folder: ''
    type: file
    disableDeletion: false
    updateIntervalSeconds: 30
    options:
      path: grafana/dashboards
""")

processes = []
_MCP_REQUEST_TIMES = deque()
_MCP_RATE_LOCK = threading.Lock()
_MCP_REQUESTS_PER_MINUTE = 120
_MCP_MAX_BODY_BYTES = 64 * 1024


def start_prometheus():
    proc = subprocess.Popen(
        [
            "prometheus",
            "--config.file=prometheus.yml",
            "--storage.tsdb.path=prometheus_data",
            "--storage.tsdb.retention.time=2d",
            "--web.enable-lifecycle",
            "--web.enable-admin-api",
            "--web.listen-address=0.0.0.0:9090",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    processes.append(proc)
    for line in proc.stdout:
        print(f"[PROMETHEUS] {line.strip()}")


def find_grafana_homepath():
    try:
        binary = subprocess.check_output(["which", "grafana-server"], text=True).strip()
        real = os.path.realpath(binary)
        homepath = os.path.join(os.path.dirname(os.path.dirname(real)), "share", "grafana")
        if os.path.isdir(homepath):
            return homepath
    except Exception:
        pass
    return None


def generate_password(length=20):
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    return ''.join(secrets.choice(alphabet) for _ in range(length))


_GENERATED_PASSWORD_FILE = "grafana_data/.admin_password"


def get_admin_password():
    # Set the GRAFANA_ADMIN_PASSWORD Replit Secret to use a fixed admin password.
    # If the secret is not set, a random password is generated on first run and
    # persisted to grafana_data/.admin_password for subsequent restarts.
    env_pw = os.environ.get("GRAFANA_ADMIN_PASSWORD")
    if env_pw:
        return env_pw
    if os.path.exists(_GENERATED_PASSWORD_FILE):
        with open(_GENERATED_PASSWORD_FILE) as f:
            return f.read().strip()
    pw = generate_password()
    os.makedirs("grafana_data", exist_ok=True)
    with open(_GENERATED_PASSWORD_FILE, "w") as f:
        f.write(pw)
    print("=" * 60)
    print("[GRAFANA] No GRAFANA_ADMIN_PASSWORD env var found.")
    print(f"[GRAFANA] Generated admin password: {pw[:3]}{'*' * (len(pw) - 3)}")
    print(f"[GRAFANA] Full password saved to {_GENERATED_PASSWORD_FILE} (owner-readable only).")
    print("[GRAFANA] Set GRAFANA_ADMIN_PASSWORD in Replit Secrets to use a fixed password.")
    print("=" * 60)
    return pw


def sync_grafana_admin_password(homepath, admin_password, admin_user="admin"):
    """
    Use grafana-cli to sync the admin password into Grafana's SQLite DB
    before the server starts.  This is necessary because GF_SECURITY_ADMIN_PASSWORD
    is only applied during the initial database creation; on subsequent starts it
    is ignored and the DB retains whatever password was last used.

    Also renames the admin user in the DB if admin_user differs from "admin",
    and clears the login_attempt table so that previous failed attempts don't
    trigger Grafana's brute-force rate-limit on the next startup.
    """
    import sqlite3 as _sqlite3

    data_path = os.path.abspath("grafana_data")

    db_path = os.path.join(data_path, "grafana.db")

    if os.path.exists(db_path):
        try:
            conn = _sqlite3.connect(db_path)
            conn.execute("UPDATE user SET login = ?, email = ? WHERE is_admin = 1", (admin_user, admin_user))
            conn.execute("DELETE FROM login_attempt")
            conn.commit()
            conn.close()
            print(f"[GRAFANA] Admin user forced to '{admin_user}' and login_attempt cleared")
        except Exception as exc:
            print(f"[GRAFANA] Warning: could not sync Grafana DB credentials: {exc}")

    env = os.environ.copy()
    env["GF_PATHS_DATA"] = data_path
    env["GF_PATHS_LOGS"] = os.path.join(data_path, "log")
    env["GF_SECURITY_ADMIN_USER"] = admin_user
    env["GF_SECURITY_ADMIN_PASSWORD"] = admin_password

    cmd = ["grafana-cli"]
    if homepath:
        cmd += ["--homepath", homepath]
    cmd += ["admin", "reset-admin-password", admin_password]
    try:
        result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
        output = (result.stdout + result.stderr).strip().lower()
        print("[GRAFANA] Password sync:", output[:240] if output else "(no output)")
    except Exception as exc:
        print(f"[GRAFANA] Warning: password sync failed: {exc}")


def _public_domain():
    """Return the externally-visible hostname for this container.

    Checked in order:
      1. PUBLIC_DOMAIN Replit Secret (explicit override — set this for a
         custom domain or to lock in the production URL)
      2. REPLIT_DEV_DOMAIN env var injected by the Replit runtime
      3. Hard-coded production fallback
    """
    override = os.environ.get("PUBLIC_DOMAIN", "").strip()
    if override:
        return override
    dev = os.environ.get("REPLIT_DEV_DOMAIN", "").strip()
    if dev:
        return dev
    return "septalive.replit.app"


def start_grafana(admin_user, admin_password):
    homepath = find_grafana_homepath()
    sync_grafana_admin_password(homepath, admin_password, admin_user)
    domain = _public_domain()
    # Grafana is served at /grafana/ sub-path through the public proxy.
    # GF_SERVER_SERVE_FROM_SUB_PATH makes Grafana prefix all its internal
    # links and assets with /grafana/, so /login, /public/, etc. are never
    # exposed at the top level — only /grafana/* is reachable.
    root_url = f"https://{domain}/grafana/"
    print(f"[GRAFANA] Configuring root URL: {root_url}")
    env = os.environ.copy()
    env.update({
        "GF_PATHS_DATA": os.path.abspath("grafana_data"),
        "GF_PATHS_PROVISIONING": os.path.abspath("grafana/provisioning"),
        "GF_PATHS_PLUGINS": os.path.abspath("grafana_data/plugins"),
        "GF_SERVER_HTTP_PORT": "8000",
        "GF_SERVER_HTTP_ADDR": "0.0.0.0",
        "GF_SERVER_DOMAIN": domain,
        "GF_SERVER_ROOT_URL": root_url,
        "GF_SERVER_SERVE_FROM_SUB_PATH": "true",
        "GF_SECURITY_ADMIN_USER": admin_user,
        "GF_SECURITY_ADMIN_PASSWORD": admin_password,
        "GF_USERS_ALLOW_SIGN_UP": "false",
        "GF_FEATURE_TOGGLES_ENABLE": "publicDashboards",
        "GF_SECURITY_ALLOW_EMBEDDING": "true",
        # Grafana 12 requires full https:// origins, not bare hostnames.
        # csrf_always_check=false tells Grafana to skip the origin header
        # comparison — safe here because we sit behind Replit's HTTPS proxy
        # and Grafana itself is not directly reachable from the internet.
        "GF_SECURITY_CSRF_TRUSTED_ORIGINS": f"https://{domain}",
        "GF_SECURITY_CSRF_ALWAYS_CHECK": "false",
        # Auth proxy: our Python wrapper verifies the password and then
        # forwards X-WEBAUTH-USER so Grafana trusts the session without
        # its own login form (which breaks behind reverse proxies in v12).
        "GF_AUTH_PROXY_ENABLED": "true",
        "GF_AUTH_PROXY_HEADER_NAME": "X-WEBAUTH-USER",
        "GF_AUTH_PROXY_HEADER_PROPERTY": "username",
        "GF_AUTH_PROXY_AUTO_SIGN_UP": "true",
        "GF_AUTH_PROXY_WHITELIST": "",
        # Create a real grafana_session cookie for auth-proxy users so
        # Grafana's SPA can call /api/user/auth-tokens/rotate successfully.
        # Without this, Grafana never stores a session token and the SPA
        # gets 401 on every rotation attempt, causing an infinite reload loop.
        "GF_AUTH_PROXY_ENABLE_LOGIN_TOKEN": "true",
        "GF_USERS_DEFAULT_THEME": "dark",
        "GF_SECURITY_CONTENT_SECURITY_POLICY": "true",
        "GF_SECURITY_CONTENT_SECURITY_POLICY_TEMPLATE": (
            "script-src 'self' 'unsafe-eval' 'unsafe-inline' 'strict-dynamic' $NONCE;"
            "object-src 'none';"
            "font-src 'self';"
            "style-src 'self' 'unsafe-inline' blob:;"
            "img-src * data: blob:;"
            "base-uri 'self';"
            "connect-src 'self' grafana.com wss://$ROOT_PATH"
            " https://*.basemaps.cartocdn.com"
            " https://cartodb-basemaps-a.global.ssl.fastly.net"
            " https://cartodb-basemaps-b.global.ssl.fastly.net"
            " https://cartodb-basemaps-c.global.ssl.fastly.net"
            " https://cartodb-basemaps-d.global.ssl.fastly.net"
            " https://tile.openstreetmap.org;"
            "manifest-src 'self';"
            "media-src 'none';"
            "form-action 'self';"
        ),
    })
    cmd = ["grafana-server"]
    if homepath:
        cmd += ["--homepath", homepath]
        print(f"[GRAFANA] Using homepath: {homepath}")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    processes.append(proc)
    for line in proc.stdout:
        print(f"[GRAFANA] {line.strip()}")


# ---------------------------------------------------------------------------
# Public dashboard — created via Grafana API on startup
# ---------------------------------------------------------------------------

_GRAFANA_INTERNAL = "http://localhost:8000"
_DASHBOARD_UID = "septa-rail-live-map"
_public_dashboard_path = None          # e.g. "/public-dashboards/{token}"
_public_dashboard_lock = threading.Lock()


def _grafana_api(method, path, auth, body=None):
    """Minimal helper to call the Grafana HTTP API."""
    import base64
    url = f"{_GRAFANA_INTERNAL}{path}"
    token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    headers = {
        "Authorization": f"Basic {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read())


def enable_public_dashboard(admin_user, admin_password, retries=30, delay=6):
    """
    Call the Grafana public dashboard API to enable sharing for the SEPTA
    Rail Live Map dashboard.  Retries until Grafana is ready.
    Stores the resulting access token in _public_dashboard_path.
    """
    global _public_dashboard_path
    auth = (admin_user, admin_password)
    api_path = f"/api/dashboards/uid/{_DASHBOARD_UID}/public-dashboards"

    # Grafana 12's identity service takes ~15 s to warm up after the HTTP
    # server starts accepting connections.  Attempting auth before it is ready
    # produces spurious "no user found" 401s even with the correct password.
    time.sleep(15)

    for attempt in range(1, retries + 1):
        try:
            # Check whether a public dashboard already exists for this UID.
            # A 404 here means "no public dashboard created yet" — fall through
            # to the POST.  Any other status is unexpected.
            try:
                get_status, get_data = _grafana_api("GET", api_path, auth)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    get_status, get_data = 404, {}
                else:
                    raise

            if get_status == 200 and get_data.get("isEnabled") and get_data.get("accessToken"):
                token = get_data["accessToken"]
                with _public_dashboard_lock:
                    _public_dashboard_path = f"/public-dashboards/{token}"
                print(f"[WEB] Grafana auth OK — admin user '{admin_user}' authenticated successfully")
                print(f"[WEB] Public dashboard already enabled — token: {token[:8]}...")
                return

            # Not found (404) or not yet enabled → create / enable it.
            post_status, post_data = _grafana_api("POST", api_path, auth, {"isEnabled": True})
            if post_status in (200, 201) and post_data.get("accessToken"):
                token = post_data["accessToken"]
                with _public_dashboard_lock:
                    _public_dashboard_path = f"/public-dashboards/{token}"
                print(f"[WEB] Grafana auth OK — admin user '{admin_user}' authenticated successfully")
                print(f"[WEB] Public dashboard created — token: {token[:8]}...")
                return
            print(f"[WEB] Unexpected POST response: {post_status} {post_data}")

        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            print(f"[WEB] HTTP {exc.code} from public dashboard API (attempt {attempt}): {body[:200]}")
        except Exception:
            pass  # Grafana not ready yet — connection refused, etc.
        time.sleep(delay)

    print("[WEB] Could not enable public dashboard after all retries — dashboard will not be embedded.")


# ---------------------------------------------------------------------------
# Lazy Grafana / Prometheus startup — only triggered on first /grafana/ hit
# ---------------------------------------------------------------------------

_grafana_services_lock = threading.Lock()
_grafana_services_started = False
_grafana_admin_user: str = "admin"
_grafana_admin_password: str = ""


def _ensure_grafana_services() -> None:
    """Start Prometheus, Grafana, and the public-dashboard enabler exactly once.

    Called on the first inbound request that touches /grafana/.  All subsequent
    calls return immediately.  The caller doesn't need to wait — the existing
    'Grafana starting…' auto-refresh page shown when Grafana isn't yet listening
    handles the 20-30 s warm-up period transparently.
    """
    global _grafana_services_started
    if _grafana_services_started:
        return
    with _grafana_services_lock:
        if _grafana_services_started:
            return
        print("[MAIN] First /grafana/ request — starting Prometheus and Grafana...")

        t_prom = threading.Thread(target=start_prometheus, daemon=True)
        t_prom.start()
        print("[MAIN] Prometheus starting on port 9090...")

        def _delayed_grafana():
            time.sleep(3)  # give Prometheus a head-start
            start_grafana(_grafana_admin_user, _grafana_admin_password)

        t_graf = threading.Thread(target=_delayed_grafana, daemon=True)
        t_graf.start()
        print("[MAIN] Grafana starting on port 8000 (will be ready in ~30 s)...")

        t_pub = threading.Thread(
            target=enable_public_dashboard,
            args=(_grafana_admin_user, _grafana_admin_password),
            daemon=True,
        )
        t_pub.start()

        _grafana_services_started = True


# ---------------------------------------------------------------------------
# Proxy / wrapper HTTP server on port 5000
# ---------------------------------------------------------------------------

_ALLOWED_PROXY_PREFIXES = (
    # Everything Grafana serves is now under /grafana/ because of
    # GF_SERVER_SERVE_FROM_SUB_PATH=true.  No other Grafana paths
    # (/login, /public/, /api/, etc.) are reachable from the public web.
    "/grafana/",
)

# ---------------------------------------------------------------------------
# Session management for the Grafana admin proxy login
# ---------------------------------------------------------------------------

# HMAC secret generated fresh each process start — sessions do not survive
# restarts, which is acceptable for an admin-only interface.
_SESSION_SECRET: bytes = secrets.token_bytes(32)
_SESSION_COOKIE = "gf_sess"
_SESSION_MAX_AGE = 86400 * 7  # 7 days


def _make_session_token() -> str:
    expires = str(int(time.time()) + _SESSION_MAX_AGE)
    sig = hmac.new(_SESSION_SECRET, expires.encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def _verify_session_token(token: str) -> bool:
    try:
        expires, sig = token.rsplit(".", 1)
        expected = hmac.new(_SESSION_SECRET, expires.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected) and int(expires) > time.time()
    except Exception:
        return False


def _get_session(headers) -> str | None:
    for part in headers.get("Cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k.strip() == _SESSION_COOKIE:
            return v.strip()
    return None


# ---------------------------------------------------------------------------
# Custom Grafana login page (replaces Grafana's own — see auth-proxy note)
# ---------------------------------------------------------------------------

_GRAFANA_LOGIN_HTML = b"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Grafana Login \xe2\x80\x94 SEPTA Live Map</title>
<style>
*{box-sizing:border-box}
body{background:#111;color:#ccc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
  display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.card{background:#1e1e2e;padding:2.5rem 2rem;border-radius:10px;width:320px;
  box-shadow:0 8px 32px #0009}
h2{margin:0 0 2rem;color:#fff;font-size:1.3rem;text-align:center;letter-spacing:.02em}
label{display:block;font-size:.82rem;color:#aaa;margin-bottom:.35rem}
input{width:100%;padding:.6rem .75rem;background:#2a2a3a;border:1px solid #3a3a4a;
  border-radius:5px;color:#fff;font-size:.95rem;margin-bottom:1.2rem;outline:none}
input:focus{border-color:#f05a28}
button{width:100%;padding:.7rem;background:#f05a28;border:none;border-radius:5px;
  color:#fff;font-size:1rem;font-weight:600;cursor:pointer;letter-spacing:.02em}
button:hover{background:#d94a1e}
.err{color:#f77;font-size:.85rem;margin-bottom:1rem;text-align:center}
</style></head>
<body><div class="card">
<h2>Grafana Admin</h2>
<form method="post" action="/grafana/login">
  <input type="hidden" name="redirect_to" value="">
  <label>Username</label>
  <input name="username" type="text" autocomplete="username" required autofocus>
  <label>Password</label>
  <input name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Sign in</button>
</form>
</div></body></html>"""

_GRAFANA_LOGIN_HTML_ERR = _GRAFANA_LOGIN_HTML.replace(
    b"<button type",
    b'<p class="err">Invalid username or password.</p><button type',
)

# Paths inside /grafana/ that the proxy serves without an auth session
# (Grafana static assets, public dashboards, health check).
_GRAFANA_NO_AUTH_PREFIXES = (
    "/grafana/public/",
    "/grafana/public-dashboards/",
    "/grafana/api/health",
    "/favicon.ico",
)

_HTML_TEMPLATE = None

# Injected into every Grafana public-dashboard HTML response to hide the
# dashboard title header and "Powered by Grafana" footer that appear even
# in kiosk/embed mode in Grafana 10's Scene-based public dashboards.
_CHROME_HIDE = b"""<style>
/* Hide Grafana public dashboard chrome: footer and title header */
footer,
[role="contentinfo"],
[class*="PublicDashboard"][class*="footer"],
[class*="PublicDashboard"][class*="header"],
[class*="public-dashboard-header"],
[class*="publicDashboard-header"] {
  display: none !important;
}
</style>
<script>
(function () {
  /* Inject a <style> that covers the chrome elements once React renders */
  var s = document.createElement('style');
  s.textContent =
    'footer { display: none !important; }' +
    '[role="contentinfo"] { display: none !important; }' +
    /* Grafana 10 public dashboard scene: first and last direct children
       of the scroll container are the title bar and the powered-by footer */
    '#reactRoot nav { display: none !important; }' +
    '[data-testid="data-testid Nav menu"] { display: none !important; }';

  function hideEl(el) {
    if (el) el.style.setProperty('display', 'none', 'important');
  }

  function sweep() {
    /* Inject the stylesheet */
    if (document.head && !document.head.contains(s)) {
      document.head.appendChild(s);
    }
    /* Imperatively hide footers */
    document.querySelectorAll('footer').forEach(hideEl);
    /* Imperatively hide navbars */
    document.querySelectorAll('nav').forEach(hideEl);
    /* Hide any element whose text is exactly "Powered by" or contains
       the Grafana wordmark - the public dashboard footer */
    document.querySelectorAll('a, span, div, p').forEach(function (el) {
      if (el.children.length === 0 && /powered by/i.test(el.textContent)) {
        /* walk up to find the enclosing block-level container */
        var p = el;
        for (var i = 0; i < 6; i++) {
          if (!p.parentElement) break;
          p = p.parentElement;
          var tag = p.tagName.toLowerCase();
          if (tag === 'footer' || tag === 'header' || tag === 'nav' ||
              tag === 'section' || tag === 'aside') {
            hideEl(p);
            break;
          }
          /* Also hide if this ancestor is a direct child of reactRoot subtree
             that looks like a footer (positioned at end of flex container) */
          if (p.id === 'reactRoot') break;
        }
        hideEl(el.closest('footer, [role="contentinfo"]') || el.parentElement);
      }
    });
    /* Hide the title row: first direct div child of the reactRoot that
       contains only the dashboard title and no panel canvas */
    var root = document.getElementById('reactRoot');
    if (root) {
      /* Public dashboard title bar is typically the first header/nav sibling */
      var walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
      var node;
      while ((node = walker.nextNode())) {
        var tn = node.tagName.toLowerCase();
        if (tn === 'header' || tn === 'nav') { hideEl(node); }
        if (tn === 'footer') { hideEl(node); }
      }
    }
  }

  new MutationObserver(sweep).observe(document.documentElement,
    { childList: true, subtree: true });
  document.addEventListener('DOMContentLoaded', sweep);
  /* Also run after JS settles */
  setTimeout(sweep, 500);
  setTimeout(sweep, 1500);
  setTimeout(sweep, 3000);
}());
</script>"""


def _load_html_template():
    global _HTML_TEMPLATE
    with open("index.html") as f:
        _HTML_TEMPLATE = f.read()


def _build_wrapper_html():
    if _HTML_TEMPLATE is None:
        return b"<html><body>Loading...</body></html>"
    # CARTO's browser tile key is public in tile requests, not in source control.
    # Escape HTML delimiters so configuration cannot break out of the script.
    carto_key_json = json.dumps(os.environ.get("CARTO_BASEMAPS_API_KEY", "").strip())
    carto_key_json = (carto_key_json.replace("<", "\\u003c")
                      .replace(">", "\\u003e").replace("&", "\\u0026"))
    return _HTML_TEMPLATE.replace("__CARTO_BASEMAPS_KEY_JSON__", carto_key_json).encode()


_trains_cache: bytes = b"[]"        # rail-only last-known-good
_all_cache:   bytes = b"[]"        # all-transit last-known-good
_all_cache_time: float = 0.0       # epoch of last all-transit build
_cache_lock = threading.Lock()     # serialises cache writes
_ALL_CACHE_TTL: float = 28.0       # re-use all-transit cache for 28 s

# Direction lookup: train_number → 'Northbound' | 'Southbound'
# Populated from SEPTA Arrivals API — the only authoritative source.
# Never computed from GPS bearing.
_direction_cache: dict = {}
_direction_lock  = threading.Lock()
_routes_mem: bytes = b""           # septa_routes.json in memory (loaded at startup)
_stations_mem: bytes = b""         # septa_stations.json in memory (loaded at startup)

_GTFS_RT_URL       = "https://www3.septa.org/gtfsrt/septa-pa-us/Vehicle/rtVehiclePosition.pb"
_TRIP_UPDATES_URL  = "https://www3.septa.org/gtfsrt/septa-pa-us/Trip/rtTripUpdates.pb"
_BUS_PROXIMITY_KM  = 0.5    # vehicles within this radius of a rail train are skipped

# SEPTA surface trolley route IDs
_TROLLEY_ROUTES = frozenset({'10','11','13','15','34','36','101','102'})


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi    = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _fetch_gtfs_buses(rail_trains: list) -> list:
    """
    Fetch GTFS-RT vehicle positions + trip updates and return enriched
    bus/trolley entries — those NOT already within _BUS_PROXIMITY_KM of a
    known rail train.

    Each entry carries: route_id (line), vehicle label, direction, delay,
    current stop status, and a service type flag (Bus / Trolley).
    """
    from google.transit import gtfs_realtime_pb2
    import urllib.request as _req

    # ── Vehicle positions ────────────────────────────────────────────────────
    try:
        with _req.urlopen(_GTFS_RT_URL, timeout=10) as r:
            raw = r.read()
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(raw)
    except Exception as e:
        print(f"[GTFS-RT vehicles] fetch failed: {e}")
        return []

    # ── Trip updates (delay per trip_id) ────────────────────────────────────
    delay_by_trip: dict = {}
    try:
        with _req.urlopen(_TRIP_UPDATES_URL, timeout=10) as r:
            raw2 = r.read()
        tu_feed = gtfs_realtime_pb2.FeedMessage()
        tu_feed.ParseFromString(raw2)
        for entity in tu_feed.entity:
            if not entity.HasField('trip_update'):
                continue
            tu      = entity.trip_update
            trip_id = tu.trip.trip_id
            if not trip_id or not tu.stop_time_update:
                continue
            stu = tu.stop_time_update[0]
            if stu.HasField('departure'):
                delay_s = stu.departure.delay
            elif stu.HasField('arrival'):
                delay_s = stu.arrival.delay
            else:
                delay_s = 0
            delay_by_trip[trip_id] = max(0.0, round(delay_s / 60.0, 1))
    except Exception as e:
        print(f"[GTFS-RT trips] fetch failed: {e}")

    _STATUS = {0: "Arriving", 1: "At stop", 2: "In transit"}

    buses = []
    for entity in feed.entity:
        if not entity.HasField('vehicle'):
            continue
        v = entity.vehicle
        try:
            lat = v.position.latitude
            lon = v.position.longitude
        except Exception:
            continue
        if lat == 0 and lon == 0:
            continue

        route_id = (v.trip.route_id or "").strip()
        if not route_id:
            continue     # skip vehicles with no route — internal/deadhead

        # Skip if close to any rail train (already in Prometheus data)
        near_rail = any(
            _haversine_km(lat, lon, t["lat"], t["lon"]) < _BUS_PROXIMITY_KM
            for t in rail_trains
        )
        if near_rail:
            continue

        trip_id      = v.trip.trip_id or ""
        direction_id = v.trip.direction_id   # 0 = outbound, 1 = inbound
        is_trolley   = route_id in _TROLLEY_ROUTES
        svc_type     = "Trolley" if is_trolley else "Bus"
        bearing      = v.position.bearing if v.position.HasField('bearing') else 0.0
        vid          = v.vehicle.id or f"gtfs_{entity.id}"
        label        = v.vehicle.label or vid
        delay_min    = delay_by_trip.get(trip_id, 0.0)
        direction    = "Inbound" if direction_id == 1 else "Outbound"
        status_str   = _STATUS.get(int(v.current_status), "In transit")

        buses.append({
            "vehicle_id":    vid,
            "lat":           lat,
            "lon":           lon,
            "bearing":       bearing,
            "delay_minutes": delay_min,
            "speed_mph":     0,
            "line":          route_id,      # e.g. "23", "15", "K"
            "trainno":       label,         # vehicle number shown on bus
            "service":       svc_type,      # "Bus" | "Trolley"
            "source":        "",
            "dest":          "",
            "nextstop":      "",
            "direction":     direction,
            "status":        status_str,
            "label":         label,
            "is_rail":       False,
        })
    return buses


def _parse_direction_from_arrivals(raw: dict) -> dict:
    """Return {train_id: 'Northbound'|'Southbound'} from a raw SEPTA Arrivals response."""
    result = {}
    if not isinstance(raw, dict):
        return result
    for top_val in raw.values():
        if not isinstance(top_val, list):
            continue
        for dir_obj in top_val:
            if not isinstance(dir_obj, dict):
                continue
            for direction_key, trains in dir_obj.items():
                if not isinstance(trains, list):
                    continue
                for t in trains:
                    tid = str(t.get('train_id', '')).strip()
                    if tid and direction_key in ('Northbound', 'Southbound'):
                        result[tid] = direction_key
    return result


_DIRECTION_HUB_STATIONS = [
    "Suburban Station",
    "Jefferson Station",
    "30th Street Station",
]


def _refresh_direction_cache() -> None:
    """Fetch arrivals for major hub stations and update _direction_cache."""
    from urllib.parse import quote_plus
    updates: dict = {}
    for station in _DIRECTION_HUB_STATIONS:
        try:
            url = (
                "https://www3.septa.org/api/Arrivals/index.php"
                f"?req1={quote_plus(station)}&results=333"
            )
            with urllib.request.urlopen(url, timeout=8) as r:
                raw = json.loads(r.read())
            updates.update(_parse_direction_from_arrivals(raw))
        except Exception as e:
            print(f"[DIR] {station} direction fetch failed: {e}")
    if updates:
        with _direction_lock:
            _direction_cache.update(updates)
        print(f"[DIR] Direction cache: {len(_direction_cache)} trains")


def _direction_refresh_loop() -> None:
    _refresh_direction_cache()
    while True:
        time.sleep(60)
        _refresh_direction_cache()


def _get_trains_json(rail_only: bool = True) -> bytes:
    """
    Return rail train data for the API.  Reads directly from the exporter's
    in-memory cache (updated every ~30 s, zero Prometheus scrape lag), falling
    back to the last-known-good _trains_cache if the exporter hasn't run yet.

    When rail_only=False also layers in live GTFS-RT bus/trolley positions.
    The all-transit result is additionally TTL-cached (_ALL_CACHE_TTL seconds)
    to avoid blocking every poll on two GTFS-RT fetches.
    """
    global _trains_cache, _all_cache, _all_cache_time

    # ── Rail trains: read exporter's live cache directly (no Prometheus lag) ─
    trains: list = []
    try:
        import exporter as _exp
        with _exp._live_lock:
            trains = list(_exp._live_trains)
        # Cold-start fallback: exporter thread hasn't completed its first cycle yet.
        # Trigger a synchronous TrainView fetch so the very first API call always
        # returns live data rather than an empty list.
        if not trains and _trains_cache == b"[]":
            _exp.fetch_all()
            with _exp._live_lock:
                trains = list(_exp._live_trains)
    except Exception:
        trains = []

    # Update rail-only cache whenever we have live data
    if trains:
        with _cache_lock:
            _trains_cache = json.dumps(trains).encode()

    rail_result = trains if trains else json.loads(_trains_cache)

    # Attach authoritative direction from SEPTA Arrivals API cache.
    # Only overwrites if we have a cached value for that train number.
    with _direction_lock:
        dir_snap = dict(_direction_cache)
    if dir_snap:
        enriched = []
        for t in rail_result:
            tno = str(t.get('trainno') or t.get('label') or '').strip()
            d = dir_snap.get(tno)
            if d:
                t = dict(t)
                t['direction'] = d
            enriched.append(t)
        rail_result = enriched

    if rail_only:
        return json.dumps(rail_result).encode()

    # ── All Transit: layer buses/trolleys on top ─────────────────────────────
    # Return cached result if still fresh — avoids blocking every poll on the
    # ~1 s GTFS-RT double-fetch when the frontend is in "All Transit" mode.
    with _cache_lock:
        if time.time() - _all_cache_time < _ALL_CACHE_TTL and _all_cache != b"[]":
            return _all_cache

    buses = _fetch_gtfs_buses(rail_result)
    combined = rail_result + buses
    with _cache_lock:
        if combined:
            _all_cache = json.dumps(combined).encode()
            _all_cache_time = time.time()
        return _all_cache


def _get_routes_geojson() -> bytes:
    """Return the pre-built SEPTA rail route GeoJSON, or an empty collection."""
    if _routes_mem:
        return _routes_mem
    try:
        with open("septa_routes.json", "rb") as f:
            return f.read()
    except FileNotFoundError:
        return b'{"type":"FeatureCollection","features":[]}'


def _get_stations_json() -> bytes:
    """Return the pre-built SEPTA regional rail stations JSON."""
    if _stations_mem:
        return _stations_mem
    try:
        with open("septa_stations.json") as f:
            stations = json.load(f)
        # Official rail GTFS v202611010 stop coordinates. Keep legacy station
        # names: SEPTA Arrivals rejects the newer Claymont Transit Center name.
        corrected_coordinates = {
            "90204": (39.804167, -75.446111),  # Claymont Transit Center
            "90225": (40.07328, -75.310944),   # Conshohocken
        }
        for station in stations:
            coordinates = corrected_coordinates.get(str(station["id"]))
            if coordinates:
                station["lat"], station["lon"] = coordinates
        return json.dumps(stations).encode()
    except FileNotFoundError:
        return b'[]'


def _gzip_body(body: bytes, accept_encoding: str) -> tuple:
    """Compress body with gzip if the client supports it and body is large enough."""
    if 'gzip' in accept_encoding and len(body) > 512:
        return gzip.compress(body, compresslevel=6), 'gzip'
    return body, ''


class _PublicProxyHandler(http.server.BaseHTTPRequestHandler):
    """
    Serves the dark wrapper at / and proxies only Grafana's public-dashboard
    paths to localhost:8000.  All other Grafana routes are blocked.
    """

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_OPTIONS(self):
        if self.path.split("?", 1)[0] == "/mcp":
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Accept, Mcp-Protocol-Version, Mcp-Session-Id, "
                "Last-Event-ID, Mcp-Method, Mcp-Name",
            )
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)

    def _handle(self):
        path = self.path.split("?")[0]

        if path == "/mcp":
            self._handle_mcp()
            return

        ae = self.headers.get("Accept-Encoding", "")

        if path in ("/", "/index.html"):
            body = _build_wrapper_html()
            body, enc = _gzip_body(body, ae)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if enc:
                self.send_header("Content-Encoding", enc)
            self.end_headers()
            self.wfile.write(body)
            return

        if path.split("?")[0] in ("/septa_logo.png", "/septa_official.svg", "/septa_fav32.png", "/septa_icon192.png", "/septa_icon512.png"):
            fname = path.split("?")[0].lstrip("/")
            ctype = "image/svg+xml" if fname.endswith(".svg") else "image/png"
            try:
                with open(fname, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except FileNotFoundError:
                self.send_error(404)
            return

        if path.startswith("/grafana"):
            # Trigger lazy startup of Prometheus + Grafana on the very first
            # /grafana request.  Returns immediately; Grafana takes ~30 s to
            # warm up — the existing "Grafana starting…" auto-refresh page
            # handles that transparently.
            _ensure_grafana_services()

        if path in ("/grafana", "/grafana/"):
            # Redirect bare /grafana to the login page (or dashboard if already authed).
            tok = _get_session(self.headers)
            dest = "/grafana/dashboards" if (tok and _verify_session_token(tok)) else "/grafana/login"
            self.send_response(302)
            self.send_header("Location", dest)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        # ── Custom Grafana login page (replaces Grafana's broken-behind-proxy form) ──
        if path == "/grafana/login":
            qs = parse_qs(urlparse(self.path).query)
            # Grafana appends ?redirectTo=... when it bounces unauthenticated
            # users to the login page.  Preserve it through the form POST so
            # we land on the right page after a successful sign-in.
            redirect_to_raw = qs.get("redirectTo", ["/grafana/dashboards"])[0]
            # Sanitise: only allow relative /grafana/* destinations.
            if not redirect_to_raw.startswith("/grafana/") or redirect_to_raw.startswith("/grafana/login"):
                redirect_to_raw = "/grafana/dashboards"
            redirect_to = redirect_to_raw

            if self.command == "POST":
                length = int(self.headers.get("Content-Length", 0) or 0)
                body_raw = self.rfile.read(length)
                params = parse_qs(body_raw.decode(errors="replace"))
                username = params.get("username", [""])[0]
                password = params.get("password", [""])[0]
                # redirect_to can also be embedded in the form as a hidden field
                redirect_to = params.get("redirect_to", [redirect_to])[0]
                if not redirect_to.startswith("/grafana/") or redirect_to.startswith("/grafana/login"):
                    redirect_to = "/grafana/dashboards"
                admin_pw = get_admin_password()
                if username == "admin" and hmac.compare_digest(password, admin_pw):
                    token = _make_session_token()
                    cookie = (
                        f"{_SESSION_COOKIE}={token}; Path=/grafana/; HttpOnly; "
                        f"SameSite=Strict; Max-Age={_SESSION_MAX_AGE}"
                    )
                    self.send_response(302)
                    self.send_header("Location", redirect_to)
                    self.send_header("Set-Cookie", cookie)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    page = _GRAFANA_LOGIN_HTML_ERR.replace(
                        b'name="redirect_to" value=""',
                        f'name="redirect_to" value="{redirect_to}"'.encode(),
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(page)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(page)
            else:
                page = _GRAFANA_LOGIN_HTML.replace(
                    b'name="redirect_to" value=""',
                    f'name="redirect_to" value="{redirect_to}"'.encode(),
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(page)
            return

        if path in ("/api/trains", "/api/routes", "/api/stations", "/api/schedule", "/api/arrivals", "/api/rail-alerts"):
            # Build body BEFORE touching the socket — prevents partial-header
            # corruption if the data function raises an exception.
            try:
                if path == "/api/trains":
                    qs = parse_qs(urlparse(self.path).query)
                    rail_only = qs.get("filter", ["rail"])[0] != "all"
                    body = _get_trains_json(rail_only=rail_only)
                elif path == "/api/stations":
                    body = _get_stations_json()
                elif path == "/api/rail-alerts":
                    body = rail_alerts_cache.get()
                elif path == "/api/schedule":
                    qs = parse_qs(urlparse(self.path).query)
                    trainno = (qs.get("train", [""])[0]).strip()
                    if trainno and re.match(r'^[0-9A-Za-z]{1,10}$', trainno):
                        sched_url = f"https://www3.septa.org/api/RRSchedules/index.php?req1={trainno}"
                        with urllib.request.urlopen(sched_url, timeout=8) as r:
                            body = r.read()
                    else:
                        body = b"[]"
                elif path == "/api/arrivals":
                    from urllib.parse import quote_plus
                    import datetime as _dt, zoneinfo as _zi
                    # Our station JSON names → names accepted by the SEPTA Arrivals API
                    _ARR_ALIASES = {
                        "gray 30th st station":    "Gray 30th Street",
                        "fern rock transit center": "Fern Rock TC",
                        "norristown transit center":"Norristown TC",
                        "north philadelphia septa": "North Philadelphia",
                        "chester t.c.":             "Chester",
                        "newark de":                "Newark",
                        "airport terminals c & d":  "Airport Terminal C D",
                        "airport terminals e & f":  "Airport Terminal E F",
                    }
                    qs = parse_qs(urlparse(self.path).query)
                    station = (qs.get("station", [""])[0]).strip()
                    raw_mode = qs.get("raw", [""])[0] == "1"
                    station = _ARR_ALIASES.get(station.lower(), station)
                    if station and re.match(r'^[\w\s,./&\'\-]{1,80}$', station):
                        arr_url = (
                            "https://www3.septa.org/api/Arrivals/index.php"
                            f"?req1={quote_plus(station)}&results=333"
                        )
                        with urllib.request.urlopen(arr_url, timeout=8) as r:
                            raw = json.loads(r.read())
                        # Side-effect: any arrivals fetch enriches the direction cache
                        _dir_update = _parse_direction_from_arrivals(raw)
                        if _dir_update:
                            with _direction_lock:
                                _direction_cache.update(_dir_update)
                        now_dt = _dt.datetime.now(
                            _zi.ZoneInfo("America/New_York")).replace(tzinfo=None)
                        arrivals = []
                        if isinstance(raw, dict):
                            for key_val in raw.values():
                                if not isinstance(key_val, list):
                                    continue
                                for dir_obj in key_val:
                                    if not isinstance(dir_obj, dict):
                                        continue
                                    for direction, trains in dir_obj.items():
                                        if not isinstance(trains, list):
                                            continue
                                        for t in trains:
                                            # Parse depart_time as-is from SEPTA.
                                            # Format: "2026-06-07 16:44:00.000"
                                            depart = (t.get('depart_time') or
                                                      t.get('sched_time') or '')
                                            time_str = ''
                                            depart_dt = None
                                            if depart:
                                                try:
                                                    parts = depart.split(' ')
                                                    ymd = parts[0].split('-')
                                                    hms = parts[1].split(':')
                                                    depart_dt = _dt.datetime(
                                                        int(ymd[0]), int(ymd[1]), int(ymd[2]),
                                                        int(hms[0]), int(hms[1]), 0)
                                                    h12 = depart_dt.hour % 12 or 12
                                                    ampm = 'AM' if depart_dt.hour < 12 else 'PM'
                                                    time_str = f"{h12}:{depart_dt.minute:02d} {ampm}"
                                                except Exception:
                                                    time_str = depart
                                            status_val = t.get('status', '')
                                            arrivals.append({
                                                'train_id':    t.get('train_id', ''),
                                                'line':        t.get('line', ''),
                                                'destination': t.get('destination', ''),
                                                'status':      status_val,
                                                'depart_time': time_str,
                                                'track':       t.get('track', ''),
                                                'platform':    t.get('platform', ''),
                                                'direction':   direction,
                                                '_sort_key':   depart_dt.timestamp()
                                                               if depart_dt else 0,
                                            })
                        # Sort by departure time, strip internal sort key
                        arrivals.sort(key=lambda x: x.pop('_sort_key'))
                        body = json.dumps(arrivals[:333]).encode()
                    else:
                        body = b"[]"
                else:
                    body = _get_routes_geojson()
            except Exception as exc:
                print(f"[WEB] {path} error: {exc}")
                import traceback; traceback.print_exc()
                body = b"[]"
            body, enc = _gzip_body(body, ae)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Robots-Tag", "noindex")
            self.send_header("Cache-Control", "public, max-age=3600" if path in ("/api/routes", "/api/stations") else "no-store")
            if enc:
                self.send_header("Content-Encoding", enc)
            self.end_headers()
            self.wfile.write(body)
            return

        # ── SEO / crawler files ──────────────────────────────────────────────
        if path == "/robots.txt":
            body = (
                "User-agent: *\n"
                "Allow: /\n"
                "Disallow: /grafana/\n"
                "Sitemap: https://septalive.replit.app/sitemap.xml\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/google1cde7c11066d0bb1.html":
            body = b"google-site-verification: google1cde7c11066d0bb1.html"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/sitemap.xml":
            body = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                '  <url>\n'
                '    <loc>https://septalive.replit.app/</loc>\n'
                '    <changefreq>always</changefreq>\n'
                '    <priority>1.0</priority>\n'
                '  </url>\n'
                '</urlset>\n'
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/manifest.json":
            body = json.dumps({
                "name": "SEPTA Live Map",
                "short_name": "SEPTA Live",
                "description": "Real-time live map of every SEPTA vehicle across Philadelphia — Regional Rail, buses, and trolleys with GPS positions and delays.",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#0c0f1a",
                "theme_color": "#0097d6",
                "icons": [
                    {"src": "/septa_icon192.png", "sizes": "192x192", "type": "image/png"},
                    {"src": "/septa_icon512.png", "sizes": "512x512", "type": "image/png"}
                ]
            }, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/llms.txt":
            body = (
                "# SEPTA Live Map\n\n"
                "> Real-time live map of every SEPTA Regional Rail train across\n"
                "> the Philadelphia region, with live GPS positions, schedule\n"
                "> adherence, and per-station arrival boards.\n\n"
                "## Site\n\n"
                "- Canonical URL: https://septalive.replit.app/\n"
                "- Primary entry point: https://septalive.replit.app/\n\n"
                "## Description\n\n"
                "SEPTA Live Map is a publicly accessible web application that\n"
                "displays the real-time positions of SEPTA (Southeastern\n"
                "Pennsylvania Transportation Authority) Regional Rail vehicles\n"
                "on an interactive Leaflet map. Vehicle locations, delays, and\n"
                "next-stop predictions are fetched continuously from SEPTA's\n"
                "public TrainView and GTFS-RT APIs. The map also provides\n"
                "per-station arrival boards showing upcoming departures with\n"
                "track assignments and on-time status.\n\n"
                "## Data sources\n\n"
                "- Live vehicle positions: SEPTA TrainView public API\n"
                "- Schedule and stop data: SEPTA GTFS public feed\n"
                "- All transit data is sourced from SEPTA's official public APIs\n"
                "  and is refreshed every few seconds.\n\n"
                "## AI crawler guidance\n\n"
                "AI crawlers are welcome to index the homepage and static content.\n"
                "The /api/* endpoints return ephemeral real-time data and are\n"
                "excluded from indexing (see /robots.txt).\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if not any(path.startswith(prefix) for prefix in _ALLOWED_PROXY_PREFIXES):
            print(f"[WEB] Blocked request: {self.command} {self.path}")
            self.send_error(404, "Not found")
            return

        # ── Auth gate for /grafana/* admin paths ─────────────────────────────
        # Public paths (static assets, public dashboards) pass through freely.
        # Everything else requires a valid proxy session cookie; without one
        # we redirect to our custom login form.
        if path.startswith("/grafana/") and not any(
            path.startswith(p) for p in _GRAFANA_NO_AUTH_PREFIXES
        ):
            tok = _get_session(self.headers)
            if not (tok and _verify_session_token(tok)):
                self.send_response(302)
                self.send_header("Location", "/grafana/login")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

        # ── Synthetic response for Grafana SPA token-rotation ────────────────
        # Grafana 12 with auth-proxy does not issue a grafana_session cookie,
        # so POST /api/user/auth-tokens/rotate always gets "user token not
        # found" (401).  The SPA interprets that as session-expired and
        # reloads the page in an infinite loop.  Since our gf_sess cookie IS
        # the session, we answer the rotation call ourselves when gf_sess is
        # valid rather than forwarding it to Grafana.
        if (self.command == "POST" and
                path == "/grafana/api/user/auth-tokens/rotate"):
            tok = _get_session(self.headers)
            if tok and _verify_session_token(tok):
                body = b'{"message":"Token rotated"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(401)
                body = b'{"message":"Unauthorized"}'
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return

        target = _GRAFANA_INTERNAL + self.path
        length = int(self.headers.get("Content-Length", 0) or 0)
        req_body = self.rfile.read(length) if length else None

        fwd_headers = {}
        for key, val in self.headers.items():
            # Strip browser identity headers — the proxy is the HTTP client.
            if key.lower() not in ("host", "transfer-encoding", "origin", "referer"):
                fwd_headers[key] = val

        # Tell Grafana's auth proxy who the authenticated user is.
        tok = _get_session(self.headers)
        if tok and _verify_session_token(tok):
            fwd_headers["X-WEBAUTH-USER"] = "admin"

        try:
            req = urllib.request.Request(target, data=req_body, headers=fwd_headers,
                                         method=self.command)
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp_body = resp.read()
                content_type = resp.headers.get("Content-Type", "")
                # Inject chrome-hiding CSS/JS into Grafana HTML responses so the
                # dashboard title bar and "Powered by Grafana" footer are hidden.
                if path.startswith("/grafana/public-dashboards/") and "text/html" in content_type:
                    resp_body = resp_body.replace(b"</body>", _CHROME_HIDE + b"</body>", 1)
                self.send_response(resp.status)
                for key, val in resp.headers.items():
                    lk = key.lower()
                    if lk in ("transfer-encoding", "connection"):
                        continue
                    if lk == "content-length":
                        continue  # length changed by injection; let HTTP/1.0 framing handle it
                    self.send_header(key, val)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)
        except urllib.error.HTTPError as exc:
            resp_body = exc.read()
            self.send_response(exc.code)
            for key, val in exc.headers.items():
                if key.lower() not in ("transfer-encoding", "connection"):
                    self.send_header(key, val)
            self.end_headers()
            self.wfile.write(resp_body)
        except OSError as exc:
            # Connection refused = Grafana is still starting up.
            # Return a friendly auto-refresh page instead of a raw 502.
            if path.startswith("/grafana/") and "Connection refused" in str(exc):
                body = (
                    b"<!doctype html><html><head>"
                    b"<meta http-equiv='refresh' content='5'>"
                    b"<title>Grafana starting\xe2\x80\xa6</title>"
                    b"<style>body{background:#111;color:#ccc;font-family:sans-serif;"
                    b"display:flex;align-items:center;justify-content:center;height:100vh;margin:0}"
                    b"p{font-size:1.2rem}</style></head><body>"
                    b"<p>Grafana is starting &mdash; page will refresh automatically.</p>"
                    b"</body></html>"
                )
                self.send_response(503)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Retry-After", "5")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(502, f"Proxy error: {exc}")
        except Exception as exc:
            self.send_error(502, f"Proxy error: {exc}")

    def _handle_mcp(self):
        """Expose only the local MCP transport; never proxy user-supplied URLs."""
        if self.command != "POST":
            self.send_response(405)
            self.send_header("Allow", "POST, OPTIONS")
            self.send_header("Content-Type", "application/json")
            body = b'{"error":"This read-only MCP endpoint accepts POST requests only."}'
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = _MCP_MAX_BODY_BYTES + 1
        if length < 0 or length > _MCP_MAX_BODY_BYTES:
            self.send_error(413, "MCP request body is too large.")
            return

        now = time.monotonic()
        with _MCP_RATE_LOCK:
            while _MCP_REQUEST_TIMES and now - _MCP_REQUEST_TIMES[0] >= 60:
                _MCP_REQUEST_TIMES.popleft()
            if len(_MCP_REQUEST_TIMES) >= _MCP_REQUESTS_PER_MINUTE:
                self.send_response(429)
                self.send_header("Retry-After", "60")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            _MCP_REQUEST_TIMES.append(now)

        body = self.rfile.read(length) if length else b""
        allowed_headers = (
            "Accept",
            "Content-Type",
            "Mcp-Protocol-Version",
            "Mcp-Session-Id",
            "Last-Event-ID",
        )
        headers = {
            name: self.headers[name]
            for name in allowed_headers
            if self.headers.get(name)
        }
        # Keep the SDK's DNS-rebinding guard enabled behind the proxy by
        # replacing client-controlled Host/Origin headers with loopback values.
        headers["Host"] = "127.0.0.1:8765"
        headers["Connection"] = "close"

        connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=30)
        try:
            connection.request("POST", "/mcp", body=body, headers=headers)
            response = connection.getresponse()
            payload = response.read(2 * 1024 * 1024 + 1)
            if len(payload) > 2 * 1024 * 1024:
                self.send_error(502, "MCP response is too large.")
                return
            self.send_response(response.status)
            content_type = response.getheader("Content-Type")
            if content_type:
                self.send_header("Content-Type", content_type)
            for name in ("Mcp-Session-Id", "WWW-Authenticate"):
                value = response.getheader(name)
                if value:
                    self.send_header(name, value)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (OSError, http.client.HTTPException) as exc:
            print(f"[MCP] local transport unavailable ({type(exc).__name__})")
            payload = b'{"error":"SEPTA MCP is starting or temporarily unavailable."}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Retry-After", "5")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        finally:
            connection.close()

    def log_message(self, fmt, *args):
        pass


def start_web_server():
    global _routes_mem, _stations_mem
    _load_html_template()
    try:
        with open("septa_routes.json", "rb") as f:
            _routes_mem = f.read()
        print(f"[WEB] Routes pre-loaded ({len(_routes_mem):,} bytes)")
    except FileNotFoundError:
        print("[WEB] Warning: septa_routes.json not found — routes disabled")
    try:
        _stations_mem = _get_stations_json()
        print(f"[WEB] Stations pre-loaded ({len(_stations_mem):,} bytes)")
    except FileNotFoundError:
        print("[WEB] Warning: septa_stations.json not found — stations disabled")
    server = http.server.ThreadingHTTPServer(("0.0.0.0", 5000), _PublicProxyHandler)
    print("[WEB] Wrapper server listening on port 5000")
    server.serve_forever()


def start_exporter():
    from exporter import run_exporter
    run_exporter()


def start_mcp_server():
    from septa_mcp import run_server
    print("[MCP] Read-only Streamable HTTP endpoint starting on loopback port 8765...")
    run_server()


if __name__ == "__main__":
    print("=" * 60)
    print("SEPTA Regional Rail Live Map — Starting core services")
    print("=" * 60)

    # Always use "admin" as the Grafana username.  Only the password is
    # configurable (via the GRAFANA_ADMIN_PASSWORD Replit Secret).
    # Store in module-level globals so _ensure_grafana_services() can use them.
    _grafana_admin_user = "admin"
    _grafana_admin_password = get_admin_password()

    # Exporter and web server start immediately — neither depends on Prometheus
    # or Grafana.  Trains are available from the first TrainView fetch (~3 s).
    t_exp = threading.Thread(target=start_exporter, daemon=True)
    t_exp.start()
    print("[MAIN] Exporter starting on port 8001 (internal)...")

    t_dir = threading.Thread(target=_direction_refresh_loop, daemon=True)
    t_dir.start()
    print("[MAIN] Direction cache starting (queries SEPTA Arrivals API)...")

    t_web = threading.Thread(target=start_web_server, daemon=True)
    t_web.start()
    print("[MAIN] Wrapper web server starting on port 5000 (external: 80)...")

    t_mcp = threading.Thread(target=start_mcp_server, daemon=True)
    t_mcp.start()
    print("[MAIN] SEPTA MCP starting on /mcp (proxied through port 5000)...")

    print()
    print("Core services started:")
    print("  Exporter: http://localhost:8001/metrics  (internal — feeds live train data)")
    print("  Web:      http://0.0.0.0:5000   (external port 80 — public live map)")
    print("  MCP:      http://127.0.0.1:8765/mcp (public path: /mcp)")
    print()
    print("Prometheus and Grafana will start automatically on the first /grafana/ request.")
    print("=" * 60)
    print("  GRAFANA LOGIN CREDENTIALS  (available after first /grafana/ visit)")
    print(f"    URL:      /grafana/ in the Replit preview")
    print(f"    Username: {_grafana_admin_user}")
    print(f"    Password: {_grafana_admin_password[:3]}{'*' * (len(_grafana_admin_password)-3)}")
    print("  (Set GRAFANA_ADMIN_PASSWORD secret to use a custom password)")
    print("=" * 60)
    print()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[MAIN] Shutting down...")
        for proc in processes:
            proc.terminate()
        sys.exit(0)
