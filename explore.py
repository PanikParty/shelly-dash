"""Explore: weather dimensions x forecasts x sensor data over arbitrary windows.

Pure query/aggregation logic for GET /api/explore, kept separate from
server.py so it can be tested without FastAPI or the network.

Sources (Open-Meteo, free, no key; all requested with timeformat=unixtime so
DST never bites):
  observed  - what the weather actually was. Recent past (< ARCHIVE_CUTOFF_D
              days) comes from the forecast API's analysis hours; older
              history comes from the ERA5 archive API (which lags ~5 days).
  forecast  - the latest forecast for hours after "now" (up to 16 days).
  lead N    - the forecast as it was issued N days before each hour
              (previous-runs API, N = 1..7). Lets you ask "how good was the
              3-day-out forecast last month?".
  sensors   - local Shelly samples from SQLite, bucketed the same way.

All values are metric (°C, %, km/h, mm, hPa, W/m²); the UI converts units.
"""

import json
import math
import ssl
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import datetime
from zoneinfo import ZoneInfo

LAT, LON = 32.791, -117.194
TZ = "America/Los_Angeles"

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
PREVIOUS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"

ARCHIVE_CUTOFF_D = 60        # older than this -> ERA5 archive
MAX_SPAN_S = 3 * 366 * 86400
MAX_FUTURE_S = 16 * 86400
LEADS = tuple(range(1, 8))

# key -> (label, unit, open-meteo hourly var, sensor field or None, agg)
DIMS = OrderedDict([
    ("temp",     ("Temperature",    "°C",   "temperature_2m",       "t_c",  "mean")),
    ("rh",       ("Humidity",       "%",    "relative_humidity_2m", "rh",   "mean")),
    ("dew",      ("Dew point",      "°C",   "dew_point_2m",         "dew",  "mean")),
    ("feels",    ("Feels like",     "°C",   "apparent_temperature", None,   "mean")),
    ("precip",   ("Precipitation",  "mm",   "precipitation",        None,   "sum")),
    ("cloud",    ("Cloud cover",    "%",    "cloud_cover",          None,   "mean")),
    ("wind",     ("Wind",           "km/h", "wind_speed_10m",       None,   "mean")),
    ("gust",     ("Wind gusts",     "km/h", "wind_gusts_10m",       None,   "max")),
    ("pressure", ("Pressure",       "hPa",  "surface_pressure",     None,   "mean")),
    ("solar",    ("Solar radiation", "W/m²", "shortwave_radiation", None,   "mean")),
])

BUCKETS = {"raw": 0, "hour": 3600, "3h": 10800, "6h": 21600, "day": 86400}


def auto_bucket(span_s):
    if span_s <= 3 * 86400:
        return "raw"
    if span_s <= 45 * 86400:
        return "hour"
    if span_s <= 120 * 86400:
        return "3h"
    if span_s <= 400 * 86400:
        return "6h"
    return "day"


def dew_point(t_c, rh):
    """Magnus approximation; None if either input is missing/invalid."""
    if t_c is None or rh is None or rh <= 0:
        return None
    a, b = 17.62, 243.12
    g = math.log(rh / 100.0) + a * t_c / (b + t_c)
    return round(b * g / (a - g), 2)


def bucket_start(ts, size, tz=ZoneInfo(TZ)):
    """Floor ts to a bucket. Day buckets align to local midnight."""
    if size <= 0:
        return ts
    if size == 86400:
        d = datetime.fromtimestamp(ts, tz)
        return int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    return ts - ts % size


def aggregate(points, size, agg="mean"):
    """[[ts, v], ...] -> bucketed [[bucket_ts, v], ...], ascending, None skipped."""
    if size <= 0:
        return sorted([p for p in points if p[1] is not None], key=lambda p: p[0])
    acc = {}
    for ts, v in points:
        if v is None:
            continue
        acc.setdefault(bucket_start(ts, size), []).append(v)
    out = []
    for b in sorted(acc):
        vs = acc[b]
        if agg == "sum":
            val = sum(vs)
        elif agg == "max":
            val = max(vs)
        else:
            val = sum(vs) / len(vs)
        out.append([b, round(val, 2)])
    return out


def summarize(points):
    vs = [p[1] for p in points if p[1] is not None]
    if not vs:
        return {"n": 0, "min": None, "max": None, "mean": None}
    return {"n": len(vs), "min": round(min(vs), 2), "max": round(max(vs), 2),
            "mean": round(sum(vs) / len(vs), 2)}


def skill(pred, ref):
    """Error of pred vs ref on shared bucket timestamps: bias (pred-ref), MAE, RMSE."""
    r = dict((ts, v) for ts, v in ref)
    diffs = [v - r[ts] for ts, v in pred if ts in r and v is not None and r[ts] is not None]
    if not diffs:
        return {"n": 0, "bias": None, "mae": None, "rmse": None}
    n = len(diffs)
    return {"n": n, "bias": round(sum(diffs) / n, 2),
            "mae": round(sum(abs(d) for d in diffs) / n, 2),
            "rmse": round(math.sqrt(sum(d * d for d in diffs) / n), 2)}


# ---- Open-Meteo fetching ------------------------------------------------

try:
    import certifi
    _CA = certifi.where()
except Exception:
    _CA = None


def http_json(url, timeout=30):
    ctx = ssl.create_default_context()
    if _CA:
        ctx.load_verify_locations(_CA)
    req = urllib.request.Request(url, headers={"User-Agent": "shelly-dash/1.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode())


class TTLCache:
    def __init__(self, size=96):
        self.size, self.d = size, OrderedDict()

    def get(self, k):
        hit = self.d.get(k)
        if hit and hit[0] > time.time():
            self.d.move_to_end(k)
            return hit[1]
        return None

    def put(self, k, v, ttl):
        self.d[k] = (time.time() + ttl, v)
        self.d.move_to_end(k)
        while len(self.d) > self.size:
            self.d.popitem(last=False)


_cache = TTLCache()


def _local_date(ts):
    return datetime.fromtimestamp(ts, ZoneInfo(TZ)).date()


def om_hourly(base, variables, frm, to, fetch=http_json, now=None):
    """Fetch hourly vars over [frm, to] -> {var: [[ts, v], ...]}. Cached:
    ranges touching the last week refresh every 15 min, settled history daily."""
    now = now or int(time.time())
    q = {"latitude": LAT, "longitude": LON, "hourly": ",".join(variables),
         "timezone": TZ, "timeformat": "unixtime",
         "start_date": _local_date(frm).isoformat(),
         "end_date": _local_date(to).isoformat()}
    url = base + "?" + urllib.parse.urlencode(q)
    j = _cache.get(url)
    if j is None:
        j = fetch(url)
        if not isinstance(j, dict) or "hourly" not in j:
            raise RuntimeError((j or {}).get("reason", "no hourly data") if isinstance(j, dict) else "bad response")
        _cache.put(url, j, 900 if to > now - 7 * 86400 else 86400)
    h = j["hourly"]
    times = h.get("time", [])
    out = {}
    for var in variables:
        vals = h.get(var) or []
        out[var] = [[t, v] for t, v in zip(times, vals) if frm <= t <= to and v is not None]
    return out


def observed_and_forecast(variables, frm, to, now, fetch=http_json):
    """Observed history (archive + recent analysis) and latest forecast."""
    cutoff = now - ARCHIVE_CUTOFF_D * 86400
    series = {v: [] for v in variables}
    if frm < cutoff:
        part = om_hourly(ARCHIVE_URL, variables, frm, min(to, cutoff - 1), fetch, now)
        for v in variables:
            series[v] += part[v]
    if to >= cutoff:
        part = om_hourly(FORECAST_URL, variables, max(frm, cutoff), to, fetch, now)
        for v in variables:
            series[v] += part[v]
    obs = {v: [p for p in series[v] if p[0] <= now] for v in variables}
    fc = {v: [p for p in series[v] if p[0] > now] for v in variables}
    return obs, fc


def lead_forecasts(variables, leads, frm, to, now, fetch=http_json):
    """{(var, lead): [[ts, v], ...]} for forecasts issued `lead` days earlier."""
    if not leads:
        return {}
    names = [f"{v}_previous_day{n}" for v in variables for n in leads]
    part = om_hourly(PREVIOUS_URL, names, frm, to, fetch, now)
    return {(v, n): part[f"{v}_previous_day{n}"] for v in variables for n in leads}


# ---- assembly -----------------------------------------------------------

def sensor_series(con, device_ids, frm, to):
    """{device_id: {"name", "t_c": [[ts,v]], "rh": ..., "dew": ...}}"""
    out = {}
    for did in device_ids:
        row = con.execute("SELECT device_id, name FROM devices WHERE device_id=?", (did,)).fetchone()
        if not row:
            continue
        rows = con.execute(
            "SELECT ts, t_c, rh FROM samples WHERE device_id=? AND ts BETWEEN ? AND ? ORDER BY ts",
            (did, frm, to)).fetchall()
        out[did] = {"name": row[1] or did,
                    "t_c": [[r[0], r[1]] for r in rows],
                    "rh": [[r[0], r[2]] for r in rows],
                    "dew": [[r[0], dew_point(r[1], r[2])] for r in rows]}
    return out


def explore(con, frm, to, dims, devices, leads, bucket="auto", now=None, fetch=http_json):
    now = now or int(time.time())
    errors = []
    to = min(to, now + MAX_FUTURE_S)
    if to <= frm:
        raise ValueError("'to' must be after 'from'")
    if to - frm > MAX_SPAN_S:
        raise ValueError("window too large (max ~3 years)")
    dims = [d for d in dims if d in DIMS] or ["temp"]
    leads = sorted({n for n in leads if n in LEADS})
    if bucket not in BUCKETS:
        bucket = auto_bucket(to - frm)
    size = BUCKETS[bucket]
    # skill is always scored on at least hourly alignment (model is hourly)
    ssize = max(size, 3600)
    variables = [DIMS[d][2] for d in dims]

    obs, fc, lf = {}, {}, {}
    try:
        obs, fc = observed_and_forecast(variables, frm, to, now, fetch)
    except Exception as e:
        errors.append(f"observed/forecast fetch failed: {e}")
    if leads and frm <= now:
        try:
            lf = lead_forecasts(variables, leads, frm, min(to, now), now, fetch)
        except Exception as e:
            errors.append(f"previous-run forecast fetch failed: {e}")
    sens = sensor_series(con, devices, frm, to) if devices else {}

    out = OrderedDict()
    for d in dims:
        label, unit, var, sfield, agg = DIMS[d]
        series, stats, sk = [], {}, {}
        o_raw = obs.get(var, [])
        o = aggregate(o_raw, size, agg)
        o_s = aggregate(o_raw, ssize, agg)
        if o:
            series.append({"key": "obs", "kind": "observed", "label": "Observed"})
            series[-1]["points"] = o
        f = aggregate(fc.get(var, []), size, agg)
        if f:
            series.append({"key": "fcst", "kind": "forecast", "label": "Forecast (latest)", "points": f})
        for n in leads:
            raw = lf.get((var, n), [])
            pts = aggregate(raw, size, agg)
            if pts:
                k = f"lead{n}"
                series.append({"key": k, "kind": "lead", "lead": n,
                               "label": f"Forecast {n}d ahead", "points": pts})
                sk[k] = skill(aggregate(raw, ssize, agg), o_s)
        if sfield:
            for did, s in sens.items():
                pts = aggregate(s[sfield], size, agg)
                if pts:
                    k = f"dev:{did}"
                    series.append({"key": k, "kind": "sensor", "device_id": did,
                                   "label": s["name"], "points": pts})
                    sk[k] = skill(aggregate(s[sfield], ssize, agg), o_s)
        for s in series:
            stats[s["key"]] = summarize(s["points"])
        out[d] = {"label": label, "unit": unit, "agg": agg, "sensor": bool(sfield),
                  "series": series, "stats": stats, "skill": sk}

    return {"now": now, "from": frm, "to": to, "bucket": bucket, "bucket_s": size,
            "leads": leads, "dims": out, "errors": errors,
            "source": "Open-Meteo.com", "lat": LAT, "lon": LON, "tz": TZ}


def catalog(con):
    devs = [{"device_id": r[0], "name": r[1] or r[0], "first_seen": r[2], "last_seen": r[3]}
            for r in con.execute("SELECT device_id, name, first_seen, last_seen FROM devices "
                                 "ORDER BY COALESCE(name, device_id)")]
    span = con.execute("SELECT MIN(ts), MAX(ts) FROM samples").fetchone()
    return {"dims": [{"key": k, "label": v[0], "unit": v[1], "sensor": bool(v[3]), "agg": v[4]}
                     for k, v in DIMS.items()],
            "leads": list(LEADS), "buckets": list(BUCKETS) + ["auto"],
            "devices": devs, "samples_from": span[0], "samples_to": span[1],
            "max_span_s": MAX_SPAN_S, "max_future_s": MAX_FUTURE_S}
