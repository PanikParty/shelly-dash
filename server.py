#!/usr/bin/env python3
"""Shelly climate dashboard server: query API + rename + ML export + UI.

  /api/overview          devices + latest sample + 6h sparklines (one call
                         paints the whole card grid)
  /api/samples           rows for one device in [from,to], ascending
  /api/stats             per-field min/max/avg/n for one device + range
  /api/devices/{id}/name POST {"name": ...} — persist a friendly label
  /api/export.csv        ML-ready CSV (pandas.read_csv the URL)
  /api/weather           Open-Meteo model (past+forecast) + local sensor overlay
  /api/explore           weather dims x observed/forecast/lead-N x sensors, any window
  /api/explore/catalog   dims, leads, buckets, devices for the Explore tab
  /                      the dashboard UI (web/index.html, no CDN)
Run: uvicorn server:app --host 0.0.0.0 --port 8088
"""

import csv
import io
import json
import os
import secrets
import ssl
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Query, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse)
from fastapi.staticfiles import StaticFiles

import explore as ex
import shelly_oauth as so

DB = os.environ.get("SHELLY_DB", "/opt/shelly-dash/data/shelly.db")
WEB = Path(os.environ.get("SHELLY_WEB", "/opt/shelly-dash/web"))
FIELDS = ("t_c", "rh", "bat_pct", "rssi")
SPARK_WINDOW_S = 6 * 3600

# ---- weather (Open-Meteo, free, no key) --------------------------------
W_LAT, W_LON = 32.791, -117.194          # property (Bay Park, San Diego)
W_TZ = "America/Los_Angeles"
W_URL = ("https://api.open-meteo.com/v1/forecast"
         "?latitude={lat}&longitude={lon}"
         "&hourly=temperature_2m,relative_humidity_2m"
         "&temperature_unit=fahrenheit"
         "&timezone={tz}&past_days={pd}&forecast_days={fd}")
W_MAX_AGE_S = 15 * 60                    # server-side cache for API friendliness
try:
    import certifi
    _CA = certifi.where()
except Exception:
    _CA = None

_weather_cache = {"ts": 0, "pd": 0, "fd": 0, "data": None}


def _fetch_weather(past_days: int, forecast_days: int) -> dict:
    """Hourly model temp (°F) + RH from now-past_days to now+forecast_days,
    as [{ts, t_f, rh}] epoch-ascending. Raises on network/parse failure."""
    url = W_URL.format(lat=W_LAT, lon=W_LON, tz=W_TZ,
                       pd=past_days, fd=forecast_days)
    ctx = ssl.create_default_context()
    if _CA:
        ctx.load_verify_locations(_CA)
    req = urllib.request.Request(url, headers={"User-Agent": "shelly-dash/1.0"})
    with urllib.request.urlopen(req, timeout=25, context=ctx) as r:
        j = json.loads(r.read().decode())
    h = j["hourly"]
    tz = ZoneInfo(W_TZ)
    points = []
    for iso, tf, rh in zip(h["time"], h["temperature_2m"], h["relative_humidity_2m"]):
        ts = int(datetime.fromisoformat(iso).replace(tzinfo=tz).timestamp())
        if tf is None or rh is None:
            continue
        points.append({"ts": ts, "t_f": tf, "rh": rh})
    points.sort(key=lambda p: p["ts"])
    return {"source": "Open-Meteo.com", "tz": W_TZ,
            "lat": W_LAT, "lon": W_LON, "generated": int(time.time()),
            "points": points}


def get_weather(past_days: int = 14, forecast_days: int = 16) -> dict:
    """TTL-cached model weather; on a fresh fetch failure serves the last
    good payload if still young, otherwise lets the error propagate."""
    now = int(time.time())
    c = _weather_cache
    if (c["data"] and now - c["ts"] < W_MAX_AGE_S
            and c["pd"] == past_days and c["fd"] == forecast_days):
        return c["data"]
    fresh = _fetch_weather(past_days, forecast_days)
    c.update(ts=now, pd=past_days, fd=forecast_days, data=fresh)
    return fresh

app = FastAPI(title="shelly-dash")


def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    """Idempotent schema — the collector owns writes, but the API must answer
    (empty) queries before the first sample ever lands."""
    con = db()
    con.executescript("""
    CREATE TABLE IF NOT EXISTS samples(
      device_id TEXT NOT NULL,
      ts        INTEGER NOT NULL,
      t_c       REAL,
      rh        REAL,
      bat_pct   REAL,
      rssi      INTEGER,
      PRIMARY KEY(device_id, ts)
    );
    CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
    CREATE TABLE IF NOT EXISTS devices(
      device_id  TEXT PRIMARY KEY,
      name       TEXT,
      ip         TEXT,
      hostname   TEXT,
      app        TEXT,
      model      TEXT,
      gen        INTEGER,
      fw         TEXT,
      first_seen INTEGER,
      last_seen  INTEGER
    );
    CREATE TABLE IF NOT EXISTS collector_state(
      key   TEXT PRIMARY KEY,
      value TEXT,
      ts    INTEGER
    );""")
    con.commit()
    con.close()


init_db()


@app.get("/api/overview")
def overview():
    now = int(time.time())
    con = db()
    devs = con.execute("SELECT * FROM devices ORDER BY COALESCE(name, device_id)").fetchall()
    out = []
    for d in devs:
        did = d["device_id"]
        latest = con.execute(
            "SELECT ts, t_c, rh, bat_pct, rssi FROM samples"
            " WHERE device_id=? ORDER BY ts DESC LIMIT 1", (did,)).fetchone()
        spark_rows = con.execute(
            "SELECT ts, t_c, rh FROM samples WHERE device_id=? AND ts>=?"
            " ORDER BY ts", (did, now - SPARK_WINDOW_S)).fetchall()
        count = con.execute(
            "SELECT COUNT(*) c, MIN(ts) lo FROM samples WHERE device_id=?",
            (did,)).fetchone()
        out.append({
            "device_id": did,
            "name": d["name"],
            "ip": d["ip"],
            "app": d["app"],
            "model": d["model"],
            "gen": d["gen"],
            "fw": d["fw"],
            "first_seen": d["first_seen"],
            "last_seen": d["last_seen"],
            "latest": dict(latest) if latest else None,
            "spark": {
                "t_c": [[r["ts"], r["t_c"]] for r in spark_rows if r["t_c"] is not None],
                "rh": [[r["ts"], r["rh"]] for r in spark_rows if r["rh"] is not None],
            },
            "count": count["c"],
            "first_ts": count["lo"],
        })
    con.close()
    return {"now": now, "devices": out}


@app.get("/api/samples")
def samples(device: str,
            frm: int = Query(0, alias="from"),
            to: int = Query(2**31, alias="to"),
            limit: int = Query(20000, le=200000)):
    con = db()
    rows = con.execute(
        f"""SELECT ts, {','.join(FIELDS)} FROM samples
            WHERE device_id=? AND ts BETWEEN ? AND ? ORDER BY ts LIMIT ?""",
        (device, frm, to, limit)).fetchall()
    con.close()
    return {"samples": [dict(r) for r in rows]}


@app.get("/api/stats")
def stats(device: str,
          frm: int = Query(0, alias="from"),
          to: int = Query(2**31, alias="to")):
    con = db()
    out = {}
    for f in FIELDS:
        r = con.execute(
            f"""SELECT MIN({f}) lo, MAX({f}) hi, AVG({f}) avg, COUNT({f}) n
                FROM samples WHERE device_id=? AND ts BETWEEN ? AND ?
                AND {f} IS NOT NULL""",
            (device, frm, to)).fetchone()
        out[f] = {"min": r["lo"], "max": r["hi"], "avg": r["avg"], "n": r["n"]}
    con.close()
    return out


@app.post("/api/devices/{device_id}/name")
async def rename(device_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "json body required"}, status_code=400)
    name = (body.get("name") or "").strip()[:64] or None
    con = db()
    cur = con.execute("UPDATE devices SET name=? WHERE device_id=?", (name, device_id))
    con.commit()
    con.close()
    if not cur.rowcount:
        return JSONResponse({"error": "unknown device"}, status_code=404)
    return {"device_id": device_id, "name": name}


@app.get("/api/health")
def health():
    """Collector health the dashboard and monitors can poll.

    cloud.ok is false when the last cloud poll was rejected (expired auth_key)
    or when the collector has never recorded one. The local mDNS path keeps
    storing samples regardless; this only reports the fallback.
    """
    now = int(time.time())
    con = db()
    rows = {}
    try:
        for r in con.execute("SELECT key, value, ts FROM collector_state"):
            rows[r["key"]] = (r["value"], r["ts"])
    except sqlite3.OperationalError:
        pass                       # table not created yet (first boot)
    con.close()
    ok_v, ok_ts = rows.get("cloud_ok", (None, None))
    err_v, err_ts = rows.get("cloud_error", (None, None))
    ok_d = json.loads(ok_v) if ok_v else {}
    err_d = json.loads(err_v) if err_v else {}
    return {"now": now, "cloud": {
        "ok": bool(ok_ts) and (not err_ts or ok_ts >= err_ts),
        "last_ok_ts": ok_ts,
        "last_ok_age_s": (now - ok_ts) if ok_ts else None,
        "devices": ok_d.get("devices"),
        "stored_last": ok_d.get("stored"),
        "error": err_d.get("error"),
        "failing_since": err_d.get("since"),
    }}


@app.get("/api/weather")
def weather(device: str = Query(None),
            past_days: int = Query(14, ge=1, le=92),
            forecast_days: int = Query(16, ge=1, le=16)):
    """Outdoor weather context for the dashboard footer chart.

    - model: Open-Meteo hourly temp (°F) + RH, past_days before now and
      forecast_days after, server-side TTL-cached (15 min).
    - local:  Shelly samples for one sensor over the same window (t_c °C),
      so measured reality can be overlaid against the model.
    """
    try:
        w = get_weather(past_days, forecast_days)
        err = None
    except Exception as e:                      # network down / API hiccup
        w = None
        err = f"weather fetch failed: {e}"
    con = db()
    now = int(time.time())
    frm = now - past_days * 86400
    to = now + forecast_days * 86400
    local = None
    if device:
        row = con.execute("SELECT device_id, name FROM devices WHERE device_id=?",
                          (device,)).fetchone()
        if row:
            pts = con.execute(
                "SELECT ts, t_c, rh FROM samples WHERE device_id=? AND ts BETWEEN ? AND ?"
                " ORDER BY ts", (device, frm, to)).fetchall()
            local = {
                "device_id": row["device_id"],
                "name": row["name"],
                "points": [{"ts": r["ts"], "t_c": r["t_c"], "rh": r["rh"]}
                           for r in pts],
            }
    # outdoor candidates for the overlay dropdown: sensors whose name hints
    # outside the conditioned envelope
    out = []
    for r in con.execute("SELECT device_id, name FROM devices ORDER BY COALESCE(name, device_id)"):
        nm = (r["name"] or "").lower()
        if any(k in nm for k in ("shed", "garage", "backyard", "outdoor", "patio")):
            out.append({"device_id": r["device_id"], "name": r["name"]})
    con.close()
    return {"now": now,
            "model": w,
            "error": err,
            "local": local,
            "outdoor_candidates": out}


@app.get("/api/export.csv", response_class=PlainTextResponse)
def export_csv(device: str = Query(None),
               frm: int = Query(0, alias="from"),
               to: int = Query(2**31, alias="to")):
    con = db()
    if device:
        rows = con.execute(
            f"""SELECT device_id, ts, {','.join(FIELDS)} FROM samples
                WHERE device_id=? AND ts BETWEEN ? AND ? ORDER BY ts""",
            (device, frm, to)).fetchall()
    else:
        rows = con.execute(
            f"""SELECT device_id, ts, {','.join(FIELDS)} FROM samples
                WHERE ts BETWEEN ? AND ? ORDER BY device_id, ts""",
            (frm, to)).fetchall()
    con.close()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["device_id", "ts", *FIELDS])
    for r in rows:
        w.writerow([r[k] for k in ("device_id", "ts", *FIELDS)])
    return PlainTextResponse(
        buf.getvalue(),
        headers={"Content-Disposition": "attachment; filename=shelly-samples.csv"})


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")


# ---- Shelly Cloud OAuth (browser shortcut for refreshing the cloud token) ----
# Flow: /api/shelly/oauth/start -> my.shelly.cloud/oauth_login.html -> back to
# /api/shelly/oauth/callback?code=... which stores the authorization code and a
# first access token; shelly_oauth.py re-exchanges the code whenever the short
# lived access token expires, so this login is only needed when the code itself
# expires. Docs: shelly-api-docs.shelly.cloud/cloud-control-api/real-time-events

OAUTH_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>shellydash — Shelly cloud</title>
<meta name="color-scheme" content="dark">
<style>
 body{{margin:0;background:#0d1117;color:#e6edf3;font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;font-size:13px;line-height:1.5}}
 main{{max-width:640px;margin:8vh auto;padding:22px 26px;background:#161b22;border:1px solid #2b3444;border-radius:10px}}
 h1{{font-size:16px;margin:0 0 12px}} .ok{{color:#3fb950}} .bad{{color:#f85149}}
 p{{margin:8px 0}} a{{color:#58a6ff}} code{{color:#8b98a9;font-size:11px}}
 textarea{{width:100%;height:90px;background:#0c1116;color:#e6edf3;border:1px solid #2b3444;border-radius:6px;padding:8px;font-family:inherit;font-size:12px}}
 button{{background:#1c2330;color:#e6edf3;border:1px solid #2b3444;border-radius:6px;padding:6px 14px;font-family:inherit;font-size:12px;cursor:pointer}}
 button:hover{{border-color:#58a6ff}} .dim{{color:#8b98a9}}
</style></head><body><main>
<h1>{head}</h1>
<p class="{cls}">{msg}</p>
{detail}
<p><a href="/">← back to shellydash</a></p>
{form}
</main>{script}</body></html>"""

OAUTH_FORM = """<details id="manual"><summary class="dim" style="cursor:pointer">No redirect back? paste the code or the address bar URL</summary>
<p class="dim">You can also sign in at
<code>my.shelly.cloud/oauth_login.html?client_id=shelly-diy&amp;redirect_uri={cb}</code> and copy the
<code>code=…</code> value from the address it lands on.</p>
<textarea id="code" placeholder="code=... or the whole callback URL"></textarea>
<p><button id="go">Connect</button> <span id="res" class="dim"></span></p>
</details>
<script>
document.getElementById("go").onclick = async () => {{
  const res = document.getElementById("res");
  res.textContent = "exchanging…"; res.className = "dim";
  try {{
    const r = await fetch("/api/shelly/oauth/code", {{method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify({{code: document.getElementById("code").value}})}});
    const j = await r.json();
    if (j.ok) {{
      res.className = "ok";
      res.textContent = "connected — access token valid to " + new Date(j.token_exp * 1000).toLocaleString();
      setTimeout(() => location.replace("/"), 1600);
    }} else {{ res.className = "bad"; res.textContent = j.error || ("HTTP " + r.status); }}
  }} catch (e) {{ res.className = "bad"; res.textContent = e.message; }}
}};
</script>"""

OAUTH_DETAIL_JS = """<script>setTimeout(() => location.replace("/"), 1800);</script>"""


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _oauth_page(ok, msg, detail="", form=False, redirect_home=False, cb=""):
    html = OAUTH_PAGE.format(
        head="Shelly cloud " + ("connected" if ok else "connection failed"),
        cls="ok" if ok else "bad", msg=_esc(msg), detail=detail,
        form=(OAUTH_FORM.format(cb=_esc(cb)) if form else ""),
        script=(OAUTH_DETAIL_JS if redirect_home else ""))
    return HTMLResponse(html, status_code=200 if ok else 400)


@app.get("/api/shelly/cloud")
def shelly_cloud():
    """OAuth state + what the collector last said about the cloud fallback."""
    st = so.status()
    con = db()
    try:
        rows = con.execute("SELECT key, value, ts FROM collector_state"
                           " WHERE key IN ('cloud_ok','cloud_error')").fetchall()
    finally:
        con.close()
    col = {}
    for r in rows:
        try:
            v = json.loads(r["value"]) if r["value"] else None
        except ValueError:
            v = r["value"]
        col[r["key"]] = {"ts": r["ts"], "value": v}
    st["collector"] = col
    st["ready"] = bool(st["configured"] and st["code_valid"])
    st["now"] = int(time.time())
    return st


@app.get("/api/shelly/oauth/start")
def shelly_oauth_start(request: Request):
    """Redirect the browser to Shelly's OAuth login for this host's callback."""
    base = str(request.base_url).rstrip("/")
    callback = base + "/api/shelly/oauth/callback"
    q = urllib.parse.urlencode({"client_id": so.CLIENT_ID,
                                "redirect_uri": callback,
                                "state": secrets.token_urlsafe(12)})
    return RedirectResponse(f"{so.LOGIN_URL}?{q}", status_code=302)


@app.get("/api/shelly/oauth/callback")
def shelly_oauth_callback(request: Request, code: str = "", state: str = "",
                          error: str = "", error_description: str = ""):
    """Shelly redirects here with ?code=<JWT>. Exchange it and store it."""
    cb = str(request.base_url).rstrip("/") + "/api/shelly/oauth/callback"
    if error or not code:
        return _oauth_page(False, error_description or error or
                           "Shelly did not return an authorization code.",
                           form=True, cb=cb)
    try:
        auth = so.store_auth_code(code)
    except Exception as e:
        return _oauth_page(False, f"token exchange failed: {e}", form=True, cb=cb)
    exp = auth.get("access_token_exp") or 0
    when = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S") if exp else "?"
    return _oauth_page(True, f"Access token stored — valid until {when}. "
                             "The collector picks it up within a minute.",
                       detail='<p class="dim">api host: <code>'
                              + _esc(auth.get("user_api_url", "")) + "</code></p>",
                       redirect_home=True)


@app.post("/api/shelly/oauth/code")
async def shelly_oauth_code(request: Request):
    """Manual fallback: accept a pasted `code=...` value or callback URL."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw = str(body.get("code") or body.get("url") or body.get("redirect") or "").strip()
    if "code=" in raw or raw.startswith("http"):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        raw = (q.get("code") or [""])[0] or raw
    try:
        so.store_auth_code(raw)
        return {"ok": True, **so.status()}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.post("/api/shelly/cloud/check")
def shelly_cloud_check():
    """Fetch /device/all_status once — proves the stored token actually works."""
    try:
        resp = so.api_get("/device/all_status",
                          {"show_info": "true", "no_shared": "true"})
        devs = so.devices_status_map(resp)
        return {"ok": True, "devices": len(devs),
                "online": sum(1 for d in devs.values() if d.get("online"))}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)


@app.get("/api/explore/catalog")
def explore_catalog():
    con = db()
    try:
        return ex.catalog(con)
    finally:
        con.close()


@app.get("/api/explore")
def explore_api(frm: int = Query(..., alias="from"),
                to: int = Query(...),
                dims: str = Query("temp,rh"),
                devices: str = Query(""),
                leads: str = Query(""),
                bucket: str = Query("auto")):
    """Arbitrary-window exploration. dims/devices/leads are comma lists;
    leads are forecast lead days 1..7; bucket raw|hour|3h|6h|day|auto."""
    try:
        lead_list = [int(x) for x in leads.split(",") if x.strip()]
    except ValueError:
        return JSONResponse({"error": "leads must be integers"}, status_code=400)
    con = db()
    try:
        return ex.explore(con, frm, to,
                          [d for d in dims.split(",") if d],
                          [d for d in devices.split(",") if d],
                          lead_list, bucket)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    finally:
        con.close()


@app.get("/explore")
def explore_view():
    return FileResponse(WEB / "explore.html")


@app.get("/map")
def map_view():
    return FileResponse(WEB / "map.html")


app.mount("/", StaticFiles(directory=WEB), name="static")
