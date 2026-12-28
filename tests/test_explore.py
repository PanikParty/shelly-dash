#!/usr/bin/env python3
"""Explore API logic: bucketing, skill scoring, source splitting, lead parsing.

Run: python3 tests/test_explore.py   (plain asserts, no pytest, no network)
"""
import os
import sqlite3
import sys
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import explore as ex

# aggregation: mean / sum / max, None skipped, ascending
pts = [[7200, 2.0], [3600, 1.0], [3660, 3.0], [3700, None]]
assert ex.aggregate(pts, 3600) == [[3600, 2.0], [7200, 2.0]]
assert ex.aggregate(pts, 3600, "sum") == [[3600, 4.0], [7200, 2.0]]
assert ex.aggregate(pts, 3600, "max") == [[3600, 3.0], [7200, 2.0]]
assert ex.aggregate(pts, 0) == [[3600, 1.0], [3660, 3.0], [7200, 2.0]]

# skill only scores shared timestamps
s = ex.skill([[0, 3.0], [1, 1.0], [2, 9.0]], [[0, 1.0], [1, 1.0]])
assert s == {"n": 2, "bias": 1.0, "mae": 1.0, "rmse": 1.41}, s
assert ex.skill([[5, 1.0]], [[0, 1.0]])["n"] == 0

assert ex.dew_point(20.0, 50.0) == 9.26, ex.dew_point(20.0, 50.0)
assert ex.dew_point(20.0, None) is None and ex.dew_point(20.0, 0) is None
assert ex.auto_bucket(86400) == "raw" and ex.auto_bucket(30 * 86400) == "hour"
assert ex.auto_bucket(365 * 86400) == "6h" and ex.auto_bucket(800 * 86400) == "day"

# fake Open-Meteo: echo each requested var as hourly ts-derived values
calls = []
def fake(url):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    calls.append(url.split("?")[0])
    times = list(range(NOW - 100 * 86400, NOW + 20 * 86400, 3600))
    hourly = {"time": times}
    for v in q["hourly"][0].split(","):
        off = 1.0 if "previous_day" in v else 0.0
        hourly[v] = [10.0 + off for _ in times]
    return {"hourly": hourly}

NOW = 1_800_000_000
con = sqlite3.connect(":memory:")
con.executescript("""CREATE TABLE samples(device_id TEXT, ts INTEGER, t_c REAL, rh REAL, bat_pct REAL, rssi INTEGER);
CREATE TABLE devices(device_id TEXT PRIMARY KEY, name TEXT, first_seen INTEGER, last_seen INTEGER);
INSERT INTO devices VALUES('d1','Shed',0,0);""")
for i in range(48):
    con.execute("INSERT INTO samples VALUES('d1',?,12.0,50.0,90,-60)", (NOW - i * 3600,))

ex._cache = ex.TTLCache()
r = ex.explore(con, NOW - 90 * 86400, NOW + 5 * 86400, ["temp", "precip", "bogus"], ["d1", "nope"],
               [1, 3, 99], "hour", now=NOW, fetch=fake)
assert r["errors"] == [], r["errors"]
assert list(r["dims"]) == ["temp", "precip"]
assert r["leads"] == [1, 3]
# window older than the archive cutoff hits the archive API as well as forecast
assert ex.ARCHIVE_URL in calls and ex.FORECAST_URL in calls and ex.PREVIOUS_URL in calls
t = r["dims"]["temp"]
keys = [s["key"] for s in t["series"]]
assert keys == ["obs", "fcst", "lead1", "lead3", "dev:d1"], keys
obs = next(s for s in t["series"] if s["key"] == "obs")
fc = next(s for s in t["series"] if s["key"] == "fcst")
assert all(p[0] <= NOW for p in obs["points"]) and all(p[0] > NOW for p in fc["points"])
assert t["skill"]["lead1"]["bias"] == 1.0 and t["skill"]["dev:d1"]["bias"] == 2.0
# precip has no sensor series and sums per bucket
assert all(s["kind"] != "sensor" for s in r["dims"]["precip"]["series"])
assert r["dims"]["precip"]["agg"] == "sum"

# future clamp, bad windows
r = ex.explore(con, NOW - 86400, NOW + 400 * 86400, ["temp"], [], [], "auto", now=NOW, fetch=fake)
assert r["to"] == NOW + ex.MAX_FUTURE_S
for frm, to in ((NOW, NOW - 1), (NOW - 5 * 366 * 86400, NOW)):
    try:
        ex.explore(con, frm, to, ["temp"], [], [], now=NOW, fetch=fake)
        raise AssertionError("expected ValueError")
    except ValueError:
        pass

# upstream failure is reported, sensors still served
def boom(url):
    raise OSError("network down")
ex._cache = ex.TTLCache()
r = ex.explore(con, NOW - 86400, NOW, ["temp"], ["d1"], [1], now=NOW, fetch=boom)
assert len(r["errors"]) == 2 and [s["key"] for s in r["dims"]["temp"]["series"]] == ["dev:d1"]

print("ok: explore")
