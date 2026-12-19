"""Signed "profit taken" webhook for stock Profit Vault sweeps.

When a live (paper or real) stock fill moves realized profit into the Stocks
Profit Vault, Daytrader POSTs one small signed JSON event to
PROFIT_WEBHOOK_URL so an alert can fire at that exact moment. Nothing polls.

* Both PROFIT_WEBHOOK_URL and PROFIT_WEBHOOK_SECRET must be set, else no-op.
* Only stock sweeps with amount > 0 are sent, and only from a newly applied
  fill (virtual_books.VirtualBooks.apply_fill). Loading or migrating the saved
  books file never sends anything.
* The POST runs on a daemon thread with a 5 s timeout and every error is
  swallowed and logged (without the secret), so it can never block or break
  the trading path.

Signature (Stripe-style): header
  X-Daytrader-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256>
over b"<t>." + raw request body, keyed with PROFIT_WEBHOOK_SECRET.
"""
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.request

TIMEOUT_SECONDS = 5
SIGNATURE_HEADER = "X-Daytrader-Signature"


def _settings(env=None):
    env = os.environ if env is None else env
    url = str(env.get("PROFIT_WEBHOOK_URL") or "").strip()
    secret = str(env.get("PROFIT_WEBHOOK_SECRET") or "").strip()
    return url, secret


def enabled(env=None):
    url, secret = _settings(env)
    return bool(url and secret)


def sign(secret, ts_sec, body_bytes):
    return hmac.new(secret.encode("utf-8"), f"{int(ts_sec)}.".encode("utf-8") + body_bytes,
                    hashlib.sha256).hexdigest()


def build_payload(sweep, stocks_total=None):
    return {
        "event": "profit_taken",
        "book": "stocks",
        "symbol": sweep.get("symbol"),
        "trade_pnl": sweep.get("trade_pnl"),
        "amount": sweep.get("amount"),
        "vault_after": sweep.get("vault_after"),
        "stocks_total": None if stocks_total is None else round(float(stocks_total), 2),
        "fill_id": sweep.get("fill_id"),
        "ts": sweep.get("ts"),
    }


def _log(kind, **data):
    try:
        print(f"[notifier] {kind}: {json.dumps(data)}", flush=True)
    except Exception:
        pass


def send(body_bytes, url, secret, opener=None):
    """POST one signed body. Never raises; returns True on a 2xx response."""
    try:
        ts_sec = int(time.time())
        sig = sign(secret, ts_sec, body_bytes)
        req = urllib.request.Request(url, data=body_bytes, method="POST", headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER: f"t={ts_sec},v1={sig}",
            "User-Agent": "daytrader-profit-webhook/1",
        })
        opener = opener or urllib.request.urlopen
        with opener(req, timeout=TIMEOUT_SECONDS) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
        ok = 200 <= int(status) < 300
        _log("profit_webhook_sent" if ok else "profit_webhook_rejected", status=int(status))
        return ok
    except Exception as exc:  # network, HTTP error, bad URL: never propagate
        code = getattr(exc, "code", None)
        _log("profit_webhook_failed", error=type(exc).__name__, status=code)
        return False


def notify_profit_sweep(book, sweep, stocks_total=None, env=None, background=True):
    """Fire the webhook for one new stock profit sweep. Returns the thread or None."""
    try:
        if book != "stocks" or not isinstance(sweep, dict):
            return None
        try:
            amount = float(sweep.get("amount") or 0)
        except (TypeError, ValueError):
            return None
        if not amount > 0:
            return None
        url, secret = _settings(env)
        if not url or not secret:
            return None
        body = json.dumps(build_payload(sweep, stocks_total), separators=(",", ":")).encode("utf-8")
        if not background:
            send(body, url, secret)
            return None
        thread = threading.Thread(target=send, args=(body, url, secret),
                                  name="profit-webhook", daemon=True)
        thread.start()
        return thread
    except Exception as exc:
        _log("profit_webhook_skipped", error=type(exc).__name__)
        return None
