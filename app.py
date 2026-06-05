#!/usr/bin/env python3
"""paidads-api — registers paid AI Paid Ads Challenge buyers into the current
week's Zoom meeting (Zoom emails them the invite + join link). Verifies the
PayPal order server-side first (fails CLOSED on anything but a completed,
captured, correctly-priced order). A fresh Mon-Fri recurring meeting is created
lazily once per week. Stdlib only; serves JSON at /api/register and /api/health.

Run:  python3 app.py serve              # the HTTP service (systemd)
      python3 app.py test-register a@b  # create week meeting + register (skips PayPal)
      python3 app.py ensure-week        # pre-create this week's meeting (weekly timer)
"""
import os, sys, json, base64, socket, threading, time, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Zoom + PayPal creds are REQUIRED — the service must crash-fail rather than
# silently skip payment verification (no "verify-disabled" bypass).
ZOOM_ACCOUNT = os.environ["ZOOM_ACCOUNT_ID"]
ZOOM_CID     = os.environ["ZOOM_CLIENT_ID"]
ZOOM_CSEC    = os.environ["ZOOM_CLIENT_SECRET"]
ZOOM_HOST    = os.environ.get("ZOOM_HOST_USER", "mikee@aiinstall.co")
PP_CID       = os.environ["PAYPAL_CLIENT_ID"]
PP_SEC       = os.environ["PAYPAL_SECRET"]
PP_BASE      = os.environ.get("PAYPAL_BASE", "https://api-m.paypal.com")
PORT         = int(os.environ.get("PORT", "8133"))
HERE         = os.path.dirname(os.path.abspath(__file__))
STATE_FILE   = os.path.join(HERE, "state.json")
LOG_FILE     = os.path.join(HERE, "register.log")
DEADLETTER   = os.path.join(HERE, "unfulfilled.jsonl")
TZ           = ZoneInfo("America/New_York")
TIER_AMOUNT  = {"General": "5.00", "VIP": "10.00", "Platinum": "15.00"}

_lock = threading.Lock()
_zoom_tok = {"v": None, "exp": 0}
_pp_tok   = {"v": None, "exp": 0}


def log(msg):
    line = f"{datetime.now(TZ).isoformat()} {msg}"
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def record_unfulfilled(order_id, tier, name, reason, email="", mid=""):
    """Dead-letter a paid-but-unregistered buyer so a human can recover them
    (look the order up in PayPal, then `app.py test-register <email>`)."""
    rec = {"ts": datetime.now(TZ).isoformat(), "order": order_id, "tier": tier,
           "name": name, "email": email, "meeting": mid, "reason": reason}
    try:
        with open(DEADLETTER, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def _http(method, url, headers=None, data=None, timeout=25):
    h = dict(headers or {})
    if isinstance(data, dict):
        data = json.dumps(data).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, method=method, headers=h, data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:   # HTTPError/URLError propagate
        raw = r.read()
        return r.status, (json.loads(raw) if raw else {})


def _http_safe(method, url, headers=None, data=None, timeout=25):
    """Like _http but returns (status, body) for HTTP errors instead of raising.
    Network/timeout errors still raise (caller decides fail-open vs closed)."""
    try:
        return _http(method, url, headers, data, timeout)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            raw = json.loads(raw)
        except Exception:
            raw = raw.decode(errors="replace")
        return e.code, raw


# ---------- Zoom ----------
def zoom_token():
    now = time.time()
    if _zoom_tok["v"] and now < _zoom_tok["exp"] - 60:
        return _zoom_tok["v"]
    url = "https://zoom.us/oauth/token?" + urllib.parse.urlencode(
        {"grant_type": "account_credentials", "account_id": ZOOM_ACCOUNT})
    basic = base64.b64encode(f"{ZOOM_CID}:{ZOOM_CSEC}".encode()).decode()
    st, body = _http_safe("POST", url, {"Authorization": f"Basic {basic}"})
    if st != 200:
        raise RuntimeError(f"zoom token {st} {body}")
    _zoom_tok["v"] = body["access_token"]
    _zoom_tok["exp"] = now + body.get("expires_in", 3600)
    return _zoom_tok["v"]


def zoom_api(method, path, data=None):
    return _http_safe(method, "https://api.zoom.us/v2" + path,
                      {"Authorization": f"Bearer {zoom_token()}"}, data)


def week_monday():
    now = datetime.now(TZ)
    add = (7 - now.weekday()) % 7      # weekday: Mon0..Sun6
    if add == 0:
        add = 7                        # today is Monday -> the NEXT Monday (always an upcoming week)
    return (now + timedelta(days=add)).replace(hour=12, minute=0, second=0, microsecond=0)


def _load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save(s):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, STATE_FILE)


def ensure_meeting():
    """(meeting_id, week_key, start_iso) — lazily create this week's Mon-Fri meeting."""
    monday = week_monday()
    wk = monday.strftime("%Y-%m-%d")
    with _lock:
        st = _load()
        rec = st.get(wk)
        if rec and rec.get("id"):
            return rec["id"], wk, rec.get("start")
        start_iso = monday.strftime("%Y-%m-%dT%H:%M:%S")
        body = {
            "topic": f"The AI Paid Ads Challenge — Live (week of {monday.strftime('%b %d')})",
            "type": 8,                       # recurring meeting, fixed time
            "start_time": start_iso,
            "timezone": "America/New_York",
            "duration": 120,
            "recurrence": {"type": 2, "repeat_interval": 1, "weekly_days": "2,3,4,5,6", "end_times": 5},
            "settings": {
                "approval_type": 0,                      # registration on, auto-approve
                "registration_type": 1,                  # register once, attend any day
                "registrants_email_notification": True,  # Zoom emails the invite
                "registrants_confirmation_email": True,
                "waiting_room": True,
                "join_before_host": False,
            },
        }
        code, resp = zoom_api("POST", f"/users/{urllib.parse.quote(ZOOM_HOST)}/meetings", body)
        if code not in (200, 201):
            raise RuntimeError(f"create meeting {code} {resp}")
        mid = resp["id"]
        st.setdefault(wk, {}).update({"id": mid, "start": start_iso, "join_url": resp.get("join_url"),
                                      "created": datetime.now(TZ).isoformat(),
                                      "registered": st.get(wk, {}).get("registered", {})})
        _save(st)
        log(f"CREATED Zoom meeting {mid} for week {wk}")
        return mid, wk, start_iso


def add_registrant(mid, email, first, last):
    code, resp = zoom_api("POST", f"/meetings/{mid}/registrants",
                          {"email": email, "first_name": first or email.split("@")[0],
                           "last_name": last or "Attendee"})
    if code not in (200, 201):
        raise RuntimeError(f"add registrant {code} {resp}")
    return resp.get("join_url")


# ---------- PayPal verify (fail CLOSED except on genuinely transient errors) ----------
def paypal_token():
    now = time.time()
    if _pp_tok["v"] and now < _pp_tok["exp"] - 60:
        return _pp_tok["v"]
    basic = base64.b64encode(f"{PP_CID}:{PP_SEC}".encode()).decode()
    st, body = _http_safe("POST", PP_BASE + "/v1/oauth2/token",
                          {"Authorization": f"Basic {basic}",
                           "Content-Type": "application/x-www-form-urlencoded"},
                          b"grant_type=client_credentials")
    if st != 200:
        raise RuntimeError(f"paypal token {st} {body}")
    _pp_tok["v"] = body["access_token"]
    _pp_tok["exp"] = now + body.get("expires_in", 3000)
    return _pp_tok["v"]


def paypal_ok(order_id, tier):
    """True only if the order is COMPLETED, captured, and priced to match the tier
    (amount derived server-side from TIER_AMOUNT — the client cannot set it).
    Fails CLOSED on auth/config/4xx errors; fails open ONLY on transient
    network/429/5xx so a PayPal hiccup never strands a real buyer."""
    expected = TIER_AMOUNT.get(tier)
    if expected is None:
        return False, "unknown-tier"
    if not order_id:
        return False, "no-order"
    try:
        tok = paypal_token()
    except Exception as e:                      # bad/rotated creds, config break -> CLOSED
        log(f"WARN paypal token error (fail-CLOSED): {e}")
        return False, "token-error"
    try:
        st, order = _http_safe("GET", PP_BASE + f"/v2/checkout/orders/{urllib.parse.quote(order_id)}",
                               {"Authorization": f"Bearer {tok}"})
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:   # transient -> OPEN
        log(f"WARN paypal lookup network error (fail-open): {e}")
        return True, "verify-network-open"
    if st == 404:
        return False, "order-not-found"
    if st in (400, 401, 403, 422):              # our config / malformed -> CLOSED
        log(f"WARN paypal lookup {st} (fail-CLOSED): {order}")
        return False, f"lookup-{st}"
    if st == 429 or 500 <= st < 600:            # transient -> OPEN
        log(f"WARN paypal lookup {st} (fail-open transient)")
        return True, f"lookup-{st}-open"
    if st != 200:
        return False, f"lookup-{st}"
    if order.get("status") != "COMPLETED":
        return False, f"status-{order.get('status')}"
    try:
        cap = order["purchase_units"][0]["payments"]["captures"][0]
    except Exception:
        return False, "no-capture"
    if cap.get("status") != "COMPLETED":
        return False, f"capture-{cap.get('status')}"
    amt = cap.get("amount", {}).get("value")
    cur = cap.get("amount", {}).get("currency_code")
    try:
        if abs(float(amt) - float(expected)) > 0.005 or cur != "USD":
            return False, f"amount-{amt}{cur}!={expected}USD"
    except Exception:
        return False, "amount-unreadable"        # fail CLOSED if we expected an amount but can't read it
    return True, "ok"


def handle_register(p):
    email = (p.get("email") or "").strip()
    tier = (p.get("tier") or "").strip()
    order_id = (p.get("order") or p.get("orderID") or "").strip()
    name = (p.get("name") or "").strip()
    parts = name.split()
    first = parts[0] if parts else ""
    last = " ".join(parts[1:]) if len(parts) > 1 else ""

    if tier not in TIER_AMOUNT:
        log(f"WARN REGISTER unknown-tier tier={tier!r} order={order_id}")
        return {"ok": False, "error": "unknown tier"}

    ok, why = paypal_ok(order_id, tier)          # amount derived from tier, not the client
    if not ok:
        log(f"WARN REGISTER rejected paypal({why}) order={order_id} tier={tier} email={email}")
        return {"ok": False, "error": "payment not verified"}

    if not email:                                # paid but no email -> recoverable, don't drop it
        record_unfulfilled(order_id, tier, name, "no-email")
        log(f"WARN REGISTER no-email RECOVERABLE order={order_id} tier={tier} name={name!r}")
        return {"ok": False, "error": "missing email"}

    mid, wk, start = ensure_meeting()

    key = order_id or ("email:" + email)
    with _lock:                                  # idempotency: don't double-register / double-email
        reg = _load().get(wk, {}).get("registered", {})
        if key in reg:
            log(f"REGISTER duplicate key={key} week={wk}")
            return {"ok": True, "week": wk, "join_url": reg[key].get("join_url"), "duplicate": True}

    try:
        join = add_registrant(mid, email, first, last)
    except Exception as e:                        # paid + verified but Zoom failed -> dead-letter
        record_unfulfilled(order_id, tier, name, f"registrant-error:{e}", email=email, mid=mid)
        log(f"WARN REGISTER add_registrant FAILED order={order_id} email={email} mid={mid}: {e}")
        return {"ok": False, "error": "registrant"}

    with _lock:                                  # record only AFTER Zoom succeeds
        st = _load()
        st.setdefault(wk, {}).setdefault("registered", {})[key] = {
            "email": email, "join_url": join, "ts": datetime.now(TZ).isoformat()}
        _save(st)
    log(f"REGISTERED {email} tier={tier} order={order_id} week={wk} meeting={mid} verify={why}")
    return {"ok": True, "week": wk, "join_url": join}


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.split("?")[0] == "/api/health":
            return self._send(200, {"ok": True, "service": "paidads-api", "paypal_verify": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] != "/api/register":
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(n) if n else b"{}")
        except Exception:
            return self._send(400, {"ok": False, "error": "bad json"})
        try:
            self._send(200, handle_register(payload))
        except Exception as e:
            log(f"WARN REGISTER server error: {e}")
            self._send(200, {"ok": False, "error": "server error"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "test-register":
        email = sys.argv[2]
        name = sys.argv[3] if len(sys.argv) > 3 else "Test Attendee"
        parts = name.split()
        mid, wk, start = ensure_meeting()
        join = add_registrant(mid, email, parts[0], " ".join(parts[1:]) or "Attendee")
        print(json.dumps({"meeting": mid, "week": wk, "start": start, "join_url": join}, indent=2))
    elif cmd == "ensure-week":
        mid, wk, start = ensure_meeting()
        print(json.dumps({"meeting": mid, "week": wk, "start": start}, indent=2))
    else:
        log(f"paidads-api listening on 127.0.0.1:{PORT}")
        ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
