"""Shelly Cloud OAuth tokens (Cloud Control API / real-time events).

Docs: https://shelly-api-docs.shelly.cloud/cloud-control-api/real-time-events

Flow
----
1. The account owner is sent to
   ``https://my.shelly.cloud/oauth_login.html?client_id=shelly-diy
   &redirect_uri=<our callback>&state=<nonce>`` and signs in at shelly.cloud.
   The password is typed into Shelly's page, never into this host.
2. Shelly redirects to ``<callback>?code=<JWT auth code>&state=<nonce>``.
   The auth code is itself a JWT; its payload carries ``user_api_url`` (the
   account's API host) and ``sub`` (the client id).
3. ``GET {user_api_url}/oauth/auth?client_id=<sub>&grant_type=code&code=<code>``
   returns ``{"access_token": <JWT>}`` — short lived (``exp`` in the payload).
4. API calls use ``Authorization: Bearer <access_token>``, e.g.
   ``GET {user_api_url}/device/all_status?show_info=true&no_shared=true``.

The auth code is durable: when the access token expires the same code is
exchanged again for a fresh one (this is what ALLTERCO/ushelly does). Only
when the code itself expires does the owner have to log in again.

Credentials live in the shared ``/root/shelly-temps/.shelly_creds.json``
(``SHELLY_CREDS`` overrides) under an ``oauth`` key, merged alongside the
legacy ``auth_key`` fields so nothing else that reads that file breaks.
"""

import base64
import json
import os
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

CREDS = os.environ.get("SHELLY_CREDS", "/root/shelly-temps/.shelly_creds.json")
CLIENT_ID = "shelly-diy"
LOGIN_URL = "https://my.shelly.cloud/oauth_login.html"
REFRESH_MARGIN_S = 90          # refresh the access token this long before exp
ARCHIVE_STATE_KEY = "cloud_oauth"


class OAuthError(Exception):
    """Any failure of the OAuth exchange or an OAuth API call."""


# ---- credentials file ---------------------------------------------------

def creds_path(path=None):
    return path or CREDS


def load_creds(path=None):
    """Whole creds JSON as a dict ({} when the file is missing)."""
    try:
        with open(creds_path(path)) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise OAuthError(f"cannot read creds file {creds_path(path)}: {e}")


def save_creds(creds, path=None):
    """Atomic write, 0600 — the file holds account credentials."""
    p = creds_path(path)
    d = os.path.dirname(p) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".shelly_creds.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(creds, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ---- JWT helpers --------------------------------------------------------

def jwt_payload(token):
    """Decode the payload of a JWT without verifying it (we only read our own
    tokens' exp / user_api_url). Returns None when it is not a JWT."""
    if not isinstance(token, str) or token.count(".") != 2:
        return None
    seg = token.split(".")[1]
    seg += "=" * (-len(seg) % 4)
    try:
        d = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8"))
    except Exception:
        return None
    return d if isinstance(d, dict) else None


# ---- HTTP ---------------------------------------------------------------

def _ssl_ctx():
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


def fetch_json(url, headers=None, timeout=20):
    h = {"User-Agent": "shelly-dash/1.0", "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        raise OAuthError(f"HTTP {e.code} from {url.split('?')[0]}: {body}")


# ---- token exchange -----------------------------------------------------

def exchange_auth_code(auth_code, fetch=None):
    """Swap a stored auth code for a fresh access token."""
    payload = jwt_payload(auth_code)
    if not payload or not payload.get("user_api_url"):
        raise OAuthError("not a Shelly OAuth authorization code "
                         "(no user_api_url in it)")
    host = str(payload["user_api_url"]).rstrip("/")
    client_id = payload.get("sub") or CLIENT_ID
    q = urllib.parse.urlencode({"client_id": client_id, "grant_type": "code",
                                "code": auth_code})
    j = (fetch or fetch_json)(f"{host}/oauth/auth?{q}",
                              {"Accept": "application/json"})
    if not isinstance(j, dict) or not isinstance(j.get("access_token"), str):
        raise OAuthError(f"token exchange rejected: {str(j)[:200]}")
    tok = j["access_token"]
    tp = jwt_payload(tok) or {}
    exp = tp.get("exp")
    if not isinstance(exp, (int, float)) or exp <= time.time():
        raise OAuthError("token exchange returned an already-expired token")
    return {"access_token": tok, "access_token_exp": int(exp),
            "user_api_url": host, "client_id": client_id}


def store_auth_code(auth_code, path=None, fetch=None, now=None):
    """Exchange + persist the OAuth authorization (callback / paste handler)."""
    now = int(now or time.time())
    auth_code = (auth_code or "").strip()
    if not auth_code:
        raise OAuthError("empty authorization code")
    ex = exchange_auth_code(auth_code, fetch=fetch)
    cp = jwt_payload(auth_code) or {}
    creds = load_creds(path)
    creds["oauth"] = {
        "auth_code": auth_code,
        "client_id": ex["client_id"],
        "user_api_url": ex["user_api_url"],
        "access_token": ex["access_token"],
        "access_token_exp": ex["access_token_exp"],
        "code_exp": cp.get("exp"),
        "obtained_at": now,
    }
    save_creds(creds, path)
    return dict(creds["oauth"])


def access_token(path=None, fetch=None, now=None, force=False):
    """A currently valid access token, refreshing it from the stored code."""
    now = int(now or time.time())
    creds = load_creds(path)
    o = creds.get("oauth") or {}
    if not o.get("auth_code"):
        raise OAuthError("no Shelly OAuth authorization stored — press "
                         "☁ Shelly cloud in the dashboard to connect")
    exp = o.get("access_token_exp") or 0
    if not force and o.get("access_token") and exp > now + REFRESH_MARGIN_S:
        return o["access_token"]
    ex = exchange_auth_code(o["auth_code"], fetch=fetch)
    o.update(access_token=ex["access_token"], access_token_exp=ex["access_token_exp"],
             user_api_url=ex["user_api_url"])
    creds["oauth"] = o
    save_creds(creds, path)
    return o["access_token"]


def api_get(path, params=None, creds_path_=None, fetch=None, now=None):
    """GET {user_api_url}{path}?params with the OAuth bearer token."""
    tok = access_token(path=creds_path_, fetch=fetch, now=now)
    # read the host after access_token(): a refresh can re-write user_api_url
    host = ((load_creds(creds_path_).get("oauth") or {})
            .get("user_api_url") or "").rstrip("/")
    if not host:
        raise OAuthError("stored OAuth authorization has no user_api_url")
    url = f"{host}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return (fetch or fetch_json)(url, {"Authorization": "Bearer " + tok})


def status(path=None, now=None):
    """Public status for the dashboard — never includes tokens or codes."""
    now = int(now or time.time())
    creds = load_creds(path)
    o = creds.get("oauth") or {}
    code_exp = o.get("code_exp")
    token_exp = o.get("access_token_exp")
    return {
        "configured": bool(o.get("auth_code")),
        "user_api_url": o.get("user_api_url"),
        "client_id": o.get("client_id") or CLIENT_ID,
        "token_exp": token_exp,
        "token_valid": bool(token_exp and token_exp > now),
        "code_exp": code_exp,
        "code_valid": True if (o.get("auth_code") and not code_exp)
                      else bool(code_exp and code_exp > now),
        "obtained_at": o.get("obtained_at"),
        "legacy_auth_key": bool(creds.get("auth_key")),
        "creds_file": creds_path(path),
        "login_url": LOGIN_URL,
    }


def devices_status_map(resp):
    """Normalise /device/all_status into the {mac: {...}} shape the collector's
    cloud loop expects (same shape as the legacy /interface/device/list)."""
    if not isinstance(resp, dict):
        raise OAuthError(f"cloud: unexpected response {type(resp).__name__}")
    if resp.get("isok") is False:
        raise OAuthError(f"cloud rejected: {resp.get('errors') or str(resp)[:200]}")
    data = resp.get("data")
    st_map = data.get("devices_status") if isinstance(data, dict) else None
    if not isinstance(st_map, dict):
        raise OAuthError(f"cloud response has no devices_status: {str(resp)[:200]}")
    out = {}
    for did, st in st_map.items():
        if not isinstance(st, dict):
            continue
        info = st.get("_dev_info") or {}
        status = {k: v for k, v in st.items() if k != "_dev_info"}
        gen = info.get("gen")
        out[str(did).lower()] = {
            "name": st.get("name") or info.get("name"),
            "gen": str(gen).lstrip("G") if gen is not None else None,
            "type": info.get("code"),
            "online": info.get("online"),
            "ss": {"status": status},
        }
    return out
