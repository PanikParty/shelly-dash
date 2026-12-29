#!/usr/bin/env python3
"""Shelly Cloud OAuth helper: JWT parsing, token refresh, creds merge, mapping.

Run: python3 tests/test_shelly_oauth.py   (plain asserts, no network)
"""
import base64
import json
import os
import stat
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import shelly_oauth as so


def b64(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


def jwt(payload):
    return f"{b64({'alg': 'HS256'})}.{b64(payload)}.sig"


NOW = 1_800_000_000
CODE = jwt({"sub": "shelly-diy", "user_api_url": "https://shelly-1-eu.shelly.cloud:6022/api",
            "exp": NOW + 30 * 86400})
TOKEN = jwt({"exp": NOW + 3600, "jti": "t1"})

calls = []


def fake_fetch(url, headers=None, timeout=20):
    calls.append((url, headers))
    if "/oauth/auth" in url:
        assert "client_id=shelly-diy" in url and "grant_type=code" in url, url
        assert "code=" in url
        return {"access_token": TOKEN}
    raise AssertionError("unexpected fetch: " + url)


# ---- JWT decoding ----
assert so.jwt_payload(CODE)["sub"] == "shelly-diy"
assert so.jwt_payload("not-a-jwt") is None
assert so.jwt_payload("a.b") is None

# ---- creds: merge, never clobber, 0600 ----
with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, ".shelly_creds.json")
    with open(p, "w") as f:
        json.dump({"mode": "key", "email": "e@x", "password": "pw",
                   "auth_key": "KEY", "server_host": "https://h"}, f)
    os.chmod(p, 0o644)

    auth = so.store_auth_code(CODE, path=p, fetch=fake_fetch, now=NOW)
    assert auth["access_token"] == TOKEN
    assert auth["access_token_exp"] == NOW + 3600
    assert auth["user_api_url"] == "https://shelly-1-eu.shelly.cloud:6022/api"
    assert auth["client_id"] == "shelly-diy"
    assert auth["code_exp"] == NOW + 30 * 86400
    merged = json.load(open(p))
    assert merged["email"] == "e@x" and merged["auth_key"] == "KEY"   # legacy kept
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600                  # secret-safe

    # a valid cached token is reused without calling out
    calls.clear()
    assert so.access_token(path=p, fetch=fake_fetch, now=NOW + 10) == TOKEN
    assert calls == []

    # near/after expiry it re-exchanges the stored code
    assert so.access_token(path=p, fetch=fake_fetch, now=NOW + 3600 - 5) == TOKEN
    assert len(calls) == 1 and calls[0][0].startswith(
        "https://shelly-1-eu.shelly.cloud:6022/api/oauth/auth?")

    # api_get carries the bearer token to the stored host
    def fake_ok(url, headers=None, timeout=20):
        calls.append((url, headers))
        return {"isok": True, "data": {"devices_status": {
            "DC4F2276846A": {"_dev_info": {"id": "DC4F2276846A", "gen": "G3",
                                            "code": "S3SN-0U12A", "online": True},
                              "temperature:0": {"tC": 21.5}, "humidity:0": {"rh": 48},
                              "wifi": {"rssi": -61, "sta_ip": "192.168.2.50"},
                              "sys": {"unixtime": NOW - 30}},
            "x": "not-a-dict"}}}
    calls.clear()
    resp = so.api_get("/device/all_status", {"show_info": "true"}, creds_path_=p,
                      fetch=fake_ok, now=NOW + 10)
    assert calls[0][0] == ("https://shelly-1-eu.shelly.cloud:6022/api/device/all_status"
                           "?show_info=true"), calls[0][0]
    assert calls[0][1]["Authorization"] == "Bearer " + TOKEN
    devs = so.devices_status_map(resp)
    assert list(devs) == ["dc4f2276846a"]
    d0 = devs["dc4f2276846a"]
    assert d0["gen"] == "3" and d0["type"] == "S3SN-0U12A" and d0["online"] is True
    st = d0["ss"]["status"]
    assert "_dev_info" not in st and st["temperature:0"]["tC"] == 21.5
    assert st["wifi"]["sta_ip"] == "192.168.2.50"

    # an expired code can still be decoded for its host, but the exchange
    # rejects it -> error surfaces (never a silent empty device list)
    def fake_bad(url, headers=None, timeout=20):
        return {"isok": False, "errors": {"invalid_token": "expired"}}
    try:
        so.store_auth_code(CODE, path=p, fetch=lambda *a, **k: {"error": "invalid"},
                           now=NOW)
        raise AssertionError("expected OAuthError")
    except so.OAuthError:
        pass
    for bad in ({"isok": False, "errors": {"invalid_token": "x"}}, {"data": {}},
                [], {"isok": True, "data": {"devices_status": {}}}):
        if isinstance(bad, dict) and bad.get("data", {}).get("devices_status") == {}:
            assert so.devices_status_map(bad) == {}     # real empty account is fine
            continue
        try:
            so.devices_status_map(bad)
            raise AssertionError(f"expected OAuthError for {bad!r}")
        except so.OAuthError:
            pass

    # status is public: no token, no code
    st = so.status(path=p, now=NOW + 10)
    assert st["configured"] and st["code_valid"] and st["token_valid"]
    assert "access_token" not in st and "auth_code" not in st
    blob = json.dumps(st)
    assert TOKEN not in blob and CODE not in blob and "KEY" not in blob
    assert so.status(path=p, now=NOW + 31 * 86400)["code_valid"] is False

    # nothing stored -> clear error, not a crash
    p2 = os.path.join(d, "empty.json")
    assert so.status(path=p2)["configured"] is False
    try:
        so.access_token(path=p2)
        raise AssertionError("expected OAuthError")
    except so.OAuthError as e:
        assert "no Shelly OAuth authorization" in str(e)

    # a non-JWT paste is rejected with a useful message
    try:
        so.store_auth_code("garbage", path=p2, fetch=fake_fetch)
        raise AssertionError("expected OAuthError")
    except so.OAuthError as e:
        assert "no user_api_url" in str(e)

print("ok: shelly_oauth")
