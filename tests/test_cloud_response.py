#!/usr/bin/env python3
"""Regression test for the cloud fallback response handling.

Run: python3 tests/test_cloud_response.py   (plain asserts, no pytest)

The 2026-12-18..21 failure: a rejected Shelly auth_key returns HTTP 200 with
{"isok": false, "errors": {...}} and no "data" key. The collector read
(resp.get("data") or {}) and logged "cloud: 0 devices" forever.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import collector

HEALTHY = {"isok": True,
           "data": {"devices": {"aabbccddeeff": {"name": "Kitchen", "gen": 3}}}}
REJECTED = {"isok": False,
            "errors": {"invalid_header": "Unauthorized! Wrong authorization header provided!",
                       "invalid_token": "The login information is invalid! Please login again!"}}

# healthy response still yields the device map
devs = collector.cloud_devices(HEALTHY)
assert list(devs) == ["aabbccddeeff"], devs

# every malformed/rejected shape raises instead of looking like an empty account
for bad in (REJECTED, {}, {"data": {}}, {"data": {"devices": []}}, {"data": "x"}, "nope"):
    try:
        collector.cloud_devices(bad)
    except RuntimeError as e:
        if bad is REJECTED:
            assert "invalid_token" in str(e), e
            assert "rejected" in str(e), e
    else:
        raise AssertionError(f"accepted bad cloud response: {bad!r}")

# state table round-trips and init_db is idempotent
collector.DB = os.path.join(tempfile.mkdtemp(), "t.db")
collector.init_db()
collector.init_db()
con = collector.db()
collector.set_state(con, "cloud_ok", json.dumps({"devices": 9, "stored": 1}), 100)
collector.set_state(con, "cloud_ok", json.dumps({"devices": 9, "stored": 0}), 200)
con.commit()
row = con.execute("SELECT value, ts FROM collector_state WHERE key='cloud_ok'").fetchone()
assert row == ('{"devices": 9, "stored": 0}', 200), row
con.close()

print("cloud_devices + collector_state: OK")
