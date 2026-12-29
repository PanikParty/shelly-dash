# shelly-dash

Property climate dashboard for battery-powered **Shelly H&T** (Gen2/3)
sensors. The dashboard shows a live card grid, a maximized two-lane
time-series view (Temp / Humidity) with hover crosshair + data tooltips,
and a blueprint heatmap of the whole property.

**The hard problem this solves:** battery Shellies deep-sleep and only wake
for a few seconds to report. Polling on a fixed interval misses almost
every wake. Instead the collector runs a continuous **mDNS watch** — every
wake is announced on the LAN (`_shelly._tcp`) and the device is polled
*immediately while it is awake* — backed by a once-a-minute **Shelly Cloud
snapshot poll** so pushes that arrive while nobody is watching still land in
the database.

| File | Purpose |
|---|---|
| `collector.py` | mDNS wake-watch + awake-window polling + cloud snapshot loop → SQLite |
| `server.py` | FastAPI: overview/samples/stats/CSV API over the store, serves the UI |
| `explore.py` | Explore tab query logic: Open-Meteo observed / forecast / forecast-as-issued + bucketed sensors + error stats |
| `shelly_oauth.py` | Shelly Cloud OAuth: token exchange, auto-refresh from the stored authorization code, `/device/all_status` mapping |
| `requirements.txt` | fastapi, uvicorn, certifi |
| `web/index.html` | the dashboard — dependency-free canvas, no build step |
| `web/explore.html` | Explore tab (`/explore`) — any window, any weather dimension, forecasts vs actuals vs sensors |
| `web/map.html`, `web/heatmap.html`, `web/blueprint.svg` | property blueprint heatmap (`/map`; `heatmap.html` is a static duplicate of `map.html`) |
| `units/shelly-collector.service` | systemd unit for the collector |
| `units/shelly-dash.service` | systemd unit for the webapp |

## Architecture

Two services; both are required.

```
Shelly devices (battery + powered)
   │  wake announced via mDNS (_shelly._tcp)
   ▼
collector.py ── avahi-browse watch: poll device within its wake window
   │          ── awake-repoll loop: re-poll powered units every 60 s
   │          ── cloud loop: 1×/min Shelly Cloud snapshot poll
   ▼
SQLite  /opt/shelly-dash/data/shelly.db
   │        samples(device_id, ts minute-bucket, t_c, rh, bat_pct, rssi)
   │        devices(device_id, name, ip, hostname, app, model, gen, fw)
   ▼
server.py ── FastAPI :8088, reads only, never writes
   ▼
web/       ── dashboard + heatmap, plain canvas JS, no CDN/build
```

Key behaviors:

- **Storage is deduped by the minute**: one row per device per
  minute-bucket (`INSERT OR IGNORE`), because multiple mDNS events fire
  within a single wake window. The collector never overwrites history.
- **Cloud snapshots can't corrupt the series**: a cloud row is stored only
  when its `sys.unixtime` (the moment the *device* took the reading) is
  newer than the device's latest local row, and only when it carries at
  least one real measurement. A fresh timestamp with no sensor readings
  (non-H&T device, or components absent from the cached status) would
  otherwise store an all-NULL row and `INSERT OR IGNORE` would silently drop
  a genuine local mDNS reading from that same minute.
- **mDNS sighting alone registers the device** — if the poll loses the
  sleep race, the sensor still appears on the dashboard (as stale) instead
  of vanishing.
- **Battery H&T status blobs are range-checked** (`-40..85 °C`,
  `0..100 %RH`); garbage reads are stored as NULL, never plotted.
- **Live values are server-aligned**: the UI computes freshness from the
  server clock, not the browser clock.

## Dashboard

- Card grid: latest Temp/Humidity, 30-minute deltas, 6 h sparklines, badge
  (live / idle / stale) from last-report age, battery %, RSSI.
- **Maximize a card** (⤢): two full-size lanes (Temp °C, Humidity %RH) with
  range buttons 1H / 6H / 24H / 7D / ALL, min/max/avg stats, and
  **hover crosshair + tooltip** showing the nearest real sample for each
  metric (each metric resolves independently — a sensor that drops one
  reading doesn't blank the other lane).
- Double-click a sensor name to rename it (persisted to the DB, survives
  collector restarts).
- **Weather & forecast panel** (footer): Open-Meteo model for the property —
  observed hourly history (solid, filled) back to 14 days, dashed 16-day
  forecast, with the **Shed / any outdoor sensor measured trace overlaid** as
  dots so local reality is compared against the model on the same axis.
  Ranges 48H / 1W / 2W / 4W / ALL, °F ⇄ °C toggle, sensor dropdown (any
  device — indoor vs outdoor spread), hover crosshair + tooltip. Under each
  now-stat (model and measured sensor): trend arrow vs the previous reading
  (with the real sample interval) plus a delta vs the same time yesterday.
  The weather
  model is fetched by the server (`/api/weather`) and TTL-cached 15 min, so
  the page never hammers the upstream API.
- Pause/resume live refresh, refresh interval select (10 s – 5 m),
  blueprint link (`/map`).
- No auth — keep on a trusted LAN or bind to one interface.

## Explore tab (`/explore`)

Explore weather dimensions, forecasts and measured sensor data across any
window — from a few hours to ~3 years back, up to 16 days ahead.

- **Dimensions**: temperature, humidity, dew point, feels-like, precipitation,
  cloud cover, wind, gusts, pressure, solar radiation. Temperature, humidity
  and dew point (derived from T + RH) also overlay the Shelly sensors.
- **Weather series**, all from Open-Meteo for the property:
  - *Observed* — the forecast API's analysis hours for the last 60 days,
    the ERA5 archive for anything older (the archive lags ~5 days).
  - *Forecast (latest)* — the current run for hours after now.
  - *Forecast N d ahead* (N = 1..7) — the forecast as it was issued N days
    before each hour (previous-runs API), so you can see how forecast skill
    degrades with lead time.
- **Error stats** per lane: min / mean / max (total for precipitation), and
  bias / MAE / RMSE of each forecast lead and each sensor vs observed, scored
  on ≥1 h buckets.
- **Navigation**: presets, explicit from/to (property-local time), drag
  across a chart to zoom, double-click or ⊖ to zoom out, ◀ ▶ to pan. Buckets
  auto-scale (raw → 1 h → 3 h → 6 h → 1 day) or can be forced.
- °F/mph/in ↔ °C/km/h/mm toggle, CSV download of exactly what is plotted,
  and the full view state lives in the URL hash so any view is bookmarkable.
- Upstream responses are cached server-side (15 min for windows touching the
  last week, 24 h for settled history).

## Shelly Cloud token (OAuth shortcut)

The cloud fallback (snapshots from battery sensors between mDNS wakes) talks
to the Shelly Cloud Control API with an OAuth access token:

- The dashboard header has a **☁ Shelly cloud** button. It links to
  `/api/shelly/oauth/start`, which redirects to
  `my.shelly.cloud/oauth_login.html?client_id=shelly-diy&redirect_uri=<this host>/api/shelly/oauth/callback`.
  Sign in there — the password never touches this host.
- The button shows cloud health at a glance: green **☁ Shelly cloud ✓** when the
  last poll (every 60 s) succeeded, amber **☁ Shelly cloud !** when the last
  poll failed or no successful poll is more than 5 minutes old, red
  **☁ Reconnect Shelly cloud** when the authorization expired. The tooltip
  carries the detail — last poll age, devices seen, new snapshots stored,
  source mode, token lifetime, client + API host, authorization time, and the
  last error text when failing.
- The callback stores the authorization code and a first access token in
  `/root/shelly-temps/.shelly_creds.json` (under `oauth`, merged beside the
  legacy `auth_key`; file stays 0600).
- `shelly_oauth.py` re-exchanges that code whenever the short-lived access
  token is within 90 s of expiry, so the collector keeps working without
  another login. Only when the code itself expires (the button turns red,
  **☁ Reconnect Shelly cloud**) is a new sign-in needed.
- Collector cloud calls use `GET {user_api_url}/device/all_status?show_info=true&no_shared=true`
  with `Authorization: Bearer …`. The legacy `auth_key` path is still there as
  a fallback while no OAuth authorization is stored.
- No redirect back (e.g. blocked by the browser)? The callback page has a
  paste field: give it the `code=…` value or the whole address-bar URL, and it
  POSTs to `/api/shelly/oauth/code`.

Docs: <https://shelly-api-docs.shelly.cloud/cloud-control-api/real-time-events>

## Install (Debian/Fedora host)

```sh
# deps — mDNS watch needs avahi
sudo dnf install -y avahi avahi-tools   # or: apt install avahi-daemon avahi-utils
sudo systemctl enable --now avahi-daemon

# app
sudo mkdir -p /opt/shelly-dash/data
sudo cp -r collector.py server.py explore.py shelly_oauth.py requirements.txt units web /opt/shelly-dash/
sudo python3 -m venv /opt/shelly-dash/.venv
sudo /opt/shelly-dash/.venv/bin/pip install -r /opt/shelly-dash/requirements.txt

# Shelly Cloud client dependency (cloud fallback loop)
#   collector.py imports shelly_cloud from /root/shelly-temps and reads the
#   cloud auth key at /root/shelly-temps/.shelly_creds.json
#   {"auth_key": "...", "server_host": "shelly-XX.cloud.shelly.cloud"}
#   Get the auth_key from the Shelly app: Settings → Authorization → Cloud key.
#   mDNS wake capture works without this; the cloud loop just adds coverage.

sudo cp units/shelly-dash.service units/shelly-collector.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now shelly-collector shelly-dash
```

Both units run as root and log to journald. The webapp must never run alone
for long — it serves a dashboard over whatever the collector has written.

## Updating from GitHub

```sh
cd /opt/shelly-dash && git pull origin main
sudo systemctl restart shelly-collector shelly-dash
curl -s http://localhost:8088/api/overview | python3 -m json.tool | head
```

## API

| Endpoint | Returns |
|---|---|
| `/api/overview` | devices + latest sample + 6 h sparklines — one call paints the grid |
| `/api/samples?device=&from=&to=` | raw rows for one device in range, ascending |
| `/api/stats?device=&from=&to=` | per-field min / max / avg / n for one device |
| `/api/devices/{id}/name` | `POST {"name": "…"}` — persist a friendly label |
| `/api/export.csv?device=&from=&to=` | ML-ready CSV (`pandas.read_csv` the URL) |
| `/api/weather?device=&past_days=&forecast_days=` | Open-Meteo model past+forecast (temp °F, RH) + measured overlay for one device; server TTL-cached 15 min |
| `/api/explore?from=&to=&dims=&devices=&leads=&bucket=` | Explore data: per-dimension series (observed, forecast, lead N, sensors) + stats + skill. `dims`/`devices`/`leads` are comma lists; `bucket` = `auto` `raw` `hour` `3h` `6h` `day`; values metric |
| `/api/explore/catalog` | dimensions, leads, buckets, devices and sample span for the Explore UI |
| `/api/shelly/cloud` | OAuth state (configured? token/code expiry — no secrets) + the collector's last `cloud_ok` / `cloud_error` |
| `/api/shelly/oauth/start` | 302 to Shelly's OAuth login with `redirect_uri` = this host's callback |
| `/api/shelly/oauth/callback` | Shelly redirects here with `code`; stores the authorization, shows a result page |
| `/api/shelly/oauth/code` | `POST {"code": "…"}` (or a full callback URL) — manual fallback for the same exchange |
| `/api/shelly/cloud/check` | `POST` — fetches `/device/all_status` once and reports device/online counts |
| `/` | the dashboard UI (no CDN) |
| `/explore` | Explore tab |
| `/map` | property blueprint heatmap |

## Data

- SQLite at `/opt/shelly-dash/data/shelly.db` (WAL mode).
- Sparklines are the last 6 h from `/api/overview`; the maximized lanes
  fetch `/api/samples` per selected range.
- The collector re-auths to the Shelly Cloud on any error and ignores cloud
  cached snapshots older than 7 days.
