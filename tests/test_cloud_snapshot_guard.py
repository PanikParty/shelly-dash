#!/usr/bin/env python3
"""Regression test: cloud snapshots must not mask real local measurements.

Run: python3 tests/test_cloud_snapshot_guard.py   (plain asserts, no pytest)

A Shelly cloud status can carry a fresh sys.unixtime while carrying no sensor
readings (a non-H&T device on the same account, or a cached status with the
measurement components absent). samples is keyed by (device_id, minute), so
storing that all-NULL row let INSERT OR IGNORE silently discard a genuine
local mDNS reading from the same minute.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import collector

collector.DB = os.path.join(tempfile.mkdtemp(), "t.db")
collector.init_db()
NOW = 1_700_000_100
DID = "aabbccddeeff"
TS = 1_700_000_040                 # same minute bucket as the local reading
BUCKET = TS - (TS % 60)

NO_MEASUREMENT = {"sys": {"unixtime": TS}, "wifi": {"sta_ip": "192.168.2.50"}}
# A smart plug reports RSSI on every status but is not a climate sensor.
PLUG = {"sys": {"unixtime": TS},
        "wifi": {"rssi": -55, "sta_ip": "192.168.2.51"}}
MEASURED = {
    "sys": {"unixtime": TS},
    "temperature:0": {"tC": 21.5},
    "humidity:0": {"rh": 47.0},
    "devicepower:0": {"battery": {"percent": 88}},
    "wifi": {"rssi": -60, "sta_ip": "192.168.2.50"},
}


def insert_local(con):
    cur = con.execute(
        "INSERT OR IGNORE INTO samples(device_id, ts, t_c, rh, bat_pct, rssi)"
        " VALUES(?,?,?,?,?,?)",
        (DID, BUCKET, 21.5, 47.0, 88, -60))
    con.commit()
    return bool(cur.rowcount)


def rows(con):
    return con.execute(
        "SELECT ts, t_c, rh, bat_pct, rssi FROM samples WHERE device_id=?",
        (DID,)).fetchall()


# 1. Fresh cloud statuses with no climate reading must not occupy the bucket.
for bad in (NO_MEASUREMENT, PLUG):
    collector.DB = os.path.join(tempfile.mkdtemp(), "t.db")
    collector.init_db()
    con = collector.db()
    try:
        assert collector.store_cloud_snapshot(con, DID, bad, NOW) is False
        con.commit()
        assert rows(con) == [], rows(con)
    finally:
        con.close()

# 2. A real local reading for that minute then survives.
collector.DB = os.path.join(tempfile.mkdtemp(), "t.db")
collector.init_db()
con = collector.db()
try:
    assert collector.store_cloud_snapshot(con, DID, NO_MEASUREMENT, NOW) is False
    assert insert_local(con) is True
    got = rows(con)
    assert got == [(BUCKET, 21.5, 47.0, 88, -60)], got
finally:
    con.close()

# 3. A cloud snapshot with a real climate measurement still stores.
collector.DB = os.path.join(tempfile.mkdtemp(), "t2.db")
collector.init_db()
con = collector.db()
try:
    assert collector.store_cloud_snapshot(con, DID, MEASURED, NOW) is True
    con.commit()
    got = rows(con)
    assert got == [(BUCKET, 21.5, 47.0, 88, -60)], got
    # duplicate snapshot remains a no-op; an older climate snapshot loses to it
    assert collector.store_cloud_snapshot(con, DID, MEASURED, NOW) is False
    old = {"sys": {"unixtime": TS - 3600}, "temperature:0": {"tC": 19.0}}
    assert collector.store_cloud_snapshot(con, DID, old, NOW) is False
finally:
    con.close()

# 4. Ancient cached snapshots are still rejected by CLOUD_MAX_AGE_S.
collector.DB = os.path.join(tempfile.mkdtemp(), "t3.db")
collector.init_db()
con = collector.db()
try:
    ancient = {"sys": {"unixtime": NOW - collector.CLOUD_MAX_AGE_S - 1},
               "temperature:0": {"tC": 19.0}}
    assert collector.store_cloud_snapshot(con, DID, ancient, NOW) is False
    assert rows(con) == [], rows(con)
finally:
    con.close()

print("cloud snapshot guard: OK")