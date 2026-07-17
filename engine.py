"""
engine.py — shared core for the Dhan-connected NIFTY options trading agent.

This module holds everything that actually talks to Dhan and makes trading
decisions: auto-refreshing auth, live market data, the ported signal engine,
order placement, and position tracking — plus a `DhanAgentEngine` class that
wraps all of it into a start/stop-able background service with an
inspectable `get_state()` snapshot.

Two things run on top of this module:
  - dhan_trading_agent.py — a plain CLI runner (headless, logs to console/file)
  - server.py             — a local web server that exposes this engine's
                             state over HTTP and serves dashboard.html, so you
                             get one dashboard that is directly wired to real
                             Dhan orders (not a disconnected visual copy).

SAFETY FIRST — READ BEFORE USE
--------------------------------------------------------------------------
- Defaults to PAPER_TRADING=true. Real orders require an explicit opt-in in
  your .env file.
- Enforces a MAX_DAILY_LOSS circuit breaker and MAX_OPEN_POSITIONS cap.
- Only trades while it detects the NSE cash market is open (IST, Mon-Fri,
  09:15-15:30). It does NOT know about exchange holidays — check the NSE
  holiday calendar yourself, or add one, before trusting it on a holiday.
- The India VIX security ID and NIFTY lot size are configurable in .env
  because they change periodically — verify both against your Dhan app /
  the NSE website before switching PAPER_TRADING off.
- Order Placement/Modification/Cancellation on Dhan requires static IP
  whitelisting on your account (Dhan support -> API access). Live orders
  will fail with an auth/IP error until that's set up.
- This is not financial advice and comes with no guarantee of profitability.
  Run it in paper mode for a good while and read every log line before you
  ever flip PAPER_TRADING to false.
--------------------------------------------------------------------------
"""

import os
import sys
import csv
import io
import json
import time
import signal
import logging
import threading
import traceback
from collections import deque
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

import db

load_dotenv()

# ─────────────────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────────────────
CLIENT_ID        = os.getenv("DHAN_CLIENT_ID", "").strip()
PIN               = os.getenv("DHAN_PIN", "").strip()
TOTP_SECRET       = os.getenv("DHAN_TOTP_SECRET", "").strip()
API_KEY           = os.getenv("DHAN_API_KEY", "").strip()
API_SECRET        = os.getenv("DHAN_API_SECRET", "").strip()
PAPER_TRADING     = os.getenv("PAPER_TRADING", "true").strip().lower() != "false"
AGENT_MODE        = os.getenv("AGENT_MODE", "moderate").strip().lower()
POLL_SECONDS      = int(os.getenv("POLL_SECONDS", "8"))  # lower = tighter signal timing, but more load on Yahoo's free endpoint (risk of it rate-limiting/blocking you if pushed too low)
LOTS_PER_TRADE    = int(os.getenv("LOTS_PER_TRADE", "1"))
NIFTY_LOT_SIZE    = int(os.getenv("NIFTY_LOT_SIZE", "65"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "5"))
MAX_DAILY_LOSS    = float(os.getenv("MAX_DAILY_LOSS", "5000"))
LOG_LEVEL         = os.getenv("LOG_LEVEL", "INFO").upper()
VIX_SECURITY_ID   = os.getenv("DHAN_VIX_SECURITY_ID", "21")  # community-documented; only used if DATA_SOURCE=dhan

# "free" (default) — NIFTY/VIX price from Yahoo Finance, option security IDs from
#   Dhan's free public scrip-master CSV. No Dhan Data API subscription needed.
# "dhan" — use Dhan's paid marketfeed/option-chain endpoints instead (better
#   accuracy/latency, but requires an active Data APIs subscription).
DATA_SOURCE       = os.getenv("DATA_SOURCE", "free").strip().lower()
YAHOO_NIFTY_SYMBOL = os.getenv("YAHOO_NIFTY_SYMBOL", "^NSEI")
YAHOO_VIX_SYMBOL   = os.getenv("YAHOO_VIX_SYMBOL", "^INDIAVIX")
SCRIP_MASTER_URL   = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"

NIFTY_SECURITY_ID = 13          # NSE NIFTY 50 index, well-documented Dhan constant
NIFTY_SEGMENT     = "IDX_I"
OPT_SEGMENT        = "NSE_FNO"
BASE               = "https://api.dhan.co/v2"
TOKEN_CACHE_PATH   = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dhan_token_cache.json")
IST                 = ZoneInfo("Asia/Kolkata")

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler("dhan_agent.log")],
)
log = logging.getLogger("dhan-agent")

if not CLIENT_ID or not PIN or not TOTP_SECRET:
    log.error("Missing DHAN_CLIENT_ID / DHAN_PIN / DHAN_TOTP_SECRET in .env — see .env.example. Exiting.")
    sys.exit(1)

if PAPER_TRADING:
    log.info("Running in PAPER TRADING mode — no real orders will be placed. Set PAPER_TRADING=false in .env to go live.")
else:
    log.warning("=" * 70)
    log.warning("LIVE TRADING IS ENABLED — real orders will be sent to your Dhan account.")
    log.warning("Ctrl+C now within 5s to abort if this wasn't intended.")
    log.warning("=" * 70)
    time.sleep(5)

log.info(f"Data source: {DATA_SOURCE.upper()}"
          + (" — Yahoo Finance for prices, free Dhan scrip-master CSV for option IDs (no Data API subscription needed)"
             if DATA_SOURCE != "dhan" else " — Dhan's paid marketfeed/option-chain endpoints"))

db.init_db()
log.info(f"Trade/signal history database ready ({db.DB_BACKEND}"
          + (f": {db.SQLITE_PATH})" if db.DB_BACKEND != "mysql" else f" @ {db.DB_HOST}/{db.DB_NAME})"))


# ─────────────────────────────────────────────────────────────────────────
# Auth — auto-refreshing access token via PIN + TOTP (no manual token copy)
# ─────────────────────────────────────────────────────────────────────────
class TokenManager:
    """
    Generates a fresh Dhan access token using DhanLogin(client_id).generate_token(pin, totp)
    and caches it to disk. Refreshes proactively before Dhan's ~24h expiry and
    reactively on any 401 response, so the process can run unattended for days
    without you ever pasting a token by hand.
    """

    def __init__(self, client_id, pin, totp_secret, cache_path, api_key="", api_secret=""):
        self.client_id = client_id
        self.pin = pin
        self.totp_secret = totp_secret
        self.cache_path = cache_path
        self.api_key = api_key
        self.api_secret = api_secret
        self._token = None
        self._fetched_at = 0
        self._load_cache()

    def _load_cache(self):
        if os.path.exists(self.cache_path):
            try:
                with open(self.cache_path) as f:
                    d = json.load(f)
                if d.get("client_id") == self.client_id:
                    self._token = d.get("access_token")
                    self._fetched_at = d.get("fetched_at", 0)
            except Exception as e:
                log.debug(f"Token cache unreadable, ignoring: {e}")

    def _save_cache(self):
        try:
            with open(self.cache_path, "w") as f:
                json.dump({"client_id": self.client_id, "access_token": self._token,
                           "fetched_at": self._fetched_at}, f)
            os.chmod(self.cache_path, 0o600)
        except Exception as e:
            log.warning(f"Could not write token cache: {e}")

    def _generate(self):
        import inspect
        import pyotp
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
        from dhanhq import DhanLogin

        code = pyotp.TOTP(self.totp_secret).now()
        log.info("Logging into Dhan via PIN + TOTP (waiting up to 20s)...")

        # DhanLogin's constructor has varied across dhanhq SDK versions — some
        # take just client_id, others also take the app's api_key/api_secret
        # from the "Generate API Key" screen. Introspect and call whichever
        # shape is actually installed rather than guessing.
        try:
            sig = inspect.signature(DhanLogin.__init__)
            params = list(sig.parameters)
        except (TypeError, ValueError):
            params = []

        def _do_login():
            if "api_key" in params and self.api_key:
                login = DhanLogin(self.client_id, api_key=self.api_key, api_secret=self.api_secret)
            else:
                login = DhanLogin(self.client_id)
            return login.generate_token(self.pin, code)

        # The SDK's own HTTP call has no built-in timeout, so a slow/unresponsive
        # Dhan endpoint would otherwise hang this forever with no error at all.
        # Force a hard 20s ceiling instead.
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                data = pool.submit(_do_login).result(timeout=20)
        except FutureTimeoutError:
            raise RuntimeError(
                "Dhan login timed out after 20s with no response. This usually means "
                "the login endpoint is slow/unreachable right now, not a wrong credential — "
                "check your internet connection and try again in a minute."
            )
        except Exception as e:
            raise RuntimeError(f"Dhan TOTP login failed — check DHAN_PIN/DHAN_TOTP_SECRET (and DHAN_API_KEY if your dhanhq version requires it): {e}")

        # Dhan returns {"status":"error","message":"..."} for things like rate
        # limits — surface that message directly rather than treating it as
        # an unrecognized shape.
        if isinstance(data, dict) and str(data.get("status", "")).lower() == "error":
            raise RuntimeError(f"Dhan rejected the login: {data.get('message', data)}")

        # Field name has varied across dhanhq SDK versions; check a few.
        token = None
        if isinstance(data, dict):
            token = data.get("accessToken") or data.get("access_token") or data.get("token")
        if not token:
            raise RuntimeError(f"Unexpected token response shape from Dhan — inspect and adjust TokenManager._generate(): {data}")

        self._token = token
        self._fetched_at = time.time()
        self._save_cache()
        log.info("Fetched a fresh Dhan access token via automated TOTP login.")
        return token

    def get(self, force=False):
        age_hours = (time.time() - self._fetched_at) / 3600 if self._fetched_at else 999
        age_seconds = (time.time() - self._fetched_at) if self._fetched_at else 999999
        if force and self._token and age_seconds < 130:
            # Dhan only allows generating a token once every 2 minutes. If we
            # just got one and are already being asked to force-refresh, the
            # 401 that triggered this is very likely NOT a bad token — reuse
            # what we have and let the real error (permissions/subscription,
            # most commonly Data APIs not enabled on the account) surface.
            log.warning("Skipping token refresh — Dhan rate-limits new tokens to one per 2 minutes and one was just issued. "
                        "If calls keep failing with 401, this usually means the account is missing a required "
                        "subscription (e.g. Data APIs) rather than a bad credential — check web.dhan.co -> Profile -> "
                        "DhanHQ Trading APIs -> Data APIs.")
            return self._token
        if force or not self._token or age_hours > 20:  # refresh a margin before the ~24h expiry
            return self._generate()
        return self._token


token_mgr = TokenManager(CLIENT_ID, PIN, TOTP_SECRET, TOKEN_CACHE_PATH, API_KEY, API_SECRET)


def dhan_request(method, path, **kwargs):
    """Thin REST wrapper: attaches a valid token, retries once on 401."""
    url = f"{BASE}{path}"
    last_resp = None
    for attempt in range(2):
        token = token_mgr.get(force=(attempt == 1))
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "access-token": token,
            "client-id": CLIENT_ID,
        }
        try:
            last_resp = requests.request(method, url, headers=headers, timeout=10, **kwargs)
        except requests.RequestException as e:
            log.warning(f"Network error calling {path}: {e}")
            return None
        if last_resp.status_code == 401 and attempt == 0:
            log.warning(f"401 from {path} — refreshing token and retrying once")
            continue
        return last_resp
    return last_resp


# ─────────────────────────────────────────────────────────────────────────
# Market hours (IST, no holiday calendar — see docstring)
# ─────────────────────────────────────────────────────────────────────────
def market_status():
    now = datetime.now(IST)
    if now.weekday() >= 5:
        return "weekend"
    t = now.time()
    if t < dtime(9, 15):
        return "pre-market"
    if t > dtime(15, 30):
        return "closed"
    return "open"


# ─────────────────────────────────────────────────────────────────────────
# Indicators — direct ports of sma/ema/rsi/macd/bollinger from the artifact
# ─────────────────────────────────────────────────────────────────────────
def ema_series(vals, p):
    k = 2 / (p + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi_last(vals, p=14):
    if len(vals) <= p:
        return 50.0
    gains = losses = 0.0
    for j in range(len(vals) - p, len(vals)):
        x = vals[j] - vals[j - 1]
        if x > 0:
            gains += x
        else:
            losses -= x
    if losses == 0:
        losses = 1e-9
    rs = gains / losses
    return 100 - 100 / (1 + rs)


def macd_last(vals, f=12, s=26, sig=9):
    if len(vals) < s + sig:
        return 0.0
    ef, es = ema_series(vals, f), ema_series(vals, s)
    ml = [a - b for a, b in zip(ef, es)]
    return ml[-1]


def bollinger_last(vals, p=20, m=2):
    if len(vals) < p:
        return None, None
    window = vals[-p:]
    mean = sum(window) / p
    std = (sum((x - mean) ** 2 for x in window) / p) ** 0.5
    return mean + m * std, mean - m * std  # upper, lower


# ─────────────────────────────────────────────────────────────────────────
# Agent brain — faithful port of the artifact's scoring/strategy logic
# ─────────────────────────────────────────────────────────────────────────
THRESHOLDS = {"conservative": 72, "moderate": 52, "aggressive": 35}


def agent_brain(prices, iv, pos_count, mode):
    price = prices[-1]
    atm = round(price / 100) * 100
    rsi = rsi_last(prices)
    macd = macd_last(prices)
    upper, lower = bollinger_last(prices)

    score = 0
    signals = []

    if rsi < 25:
        score += 40; signals.append(("RSI", round(rsi, 1), "bull", "Deeply oversold — strong mean-reversion candidate"))
    elif rsi < 38:
        score += 22; signals.append(("RSI", round(rsi, 1), "bull", "Oversold territory"))
    elif rsi > 75:
        score -= 40; signals.append(("RSI", round(rsi, 1), "bear", "Deeply overbought — distribution likely"))
    elif rsi > 62:
        score -= 22; signals.append(("RSI", round(rsi, 1), "bear", "Overbought territory"))
    else:
        signals.append(("RSI", round(rsi, 1), "neutral", "Neutral zone — no directional edge"))

    if macd > 8:
        score += 30; signals.append(("MACD", round(macd, 2), "bull", "Strong bullish momentum"))
    elif macd > 0:
        score += 15; signals.append(("MACD", round(macd, 2), "bull", "Mild bullish divergence"))
    elif macd < -8:
        score -= 30; signals.append(("MACD", round(macd, 2), "bear", "Strong bearish momentum"))
    else:
        score -= 15; signals.append(("MACD", round(macd, 2), "bear", "Mild bearish divergence"))

    if upper is not None and lower is not None:
        if price < lower * 0.998:
            score += 30; signals.append(("BB", "Below lower", "bull", "Price pierced lower band — reversion expected"))
        elif price > upper * 1.002:
            score -= 30; signals.append(("BB", "Above upper", "bear", "Price pierced upper band — rejection likely"))
        elif price < (lower + upper) / 2:
            score += 5; signals.append(("BB", "Lower half", "bull", "Price in lower half of range"))
        else:
            score -= 5; signals.append(("BB", "Upper half", "bear", "Price in upper half of range"))

    if iv > 30:
        score *= 0.85
        signals.append(("IV", f"{iv}%", "caution", f"High IV ({iv}%) — premium elevated, prefer spreads"))
    else:
        signals.append(("IV", f"{iv}%", "neutral", f"IV normal ({iv}%) — standard options pricing"))

    threshold = THRESHOLDS.get(mode, 52)
    score = max(-100, min(100, round(score)))
    conf = round(abs(score) / 100 * 100)

    action, strategy, legs, sl_pct, tp_pct = "HOLD", None, [], 0, 0
    if score >= threshold and pos_count < MAX_OPEN_POSITIONS:
        action = "BUY"
        if iv < 26:
            strategy, sl_pct, tp_pct = "Bull Call Spread", 18, 28
            legs = [("BUY", atm, "CE"), ("SELL", atm + 100, "CE")]
        else:
            strategy, sl_pct, tp_pct = "Long Straddle", 22, 40
            legs = [("BUY", atm, "CE"), ("BUY", atm, "PE")]
    elif score <= -threshold and pos_count < MAX_OPEN_POSITIONS:
        action = "SELL"
        if iv < 26:
            strategy, sl_pct, tp_pct = "Bear Put Spread", 18, 28
            legs = [("BUY", atm, "PE"), ("SELL", atm - 100, "PE")]
        else:
            strategy, sl_pct, tp_pct = "Iron Condor", 15, 22
            legs = [("SELL", atm + 100, "CE"), ("BUY", atm + 200, "CE"),
                    ("SELL", atm - 100, "PE"), ("BUY", atm - 200, "PE")]

    return {"action": action, "score": score, "conf": conf, "signals": signals, "strategy": strategy,
            "legs": legs, "sl_pct": sl_pct, "tp_pct": tp_pct, "atm": atm, "price": price,
            "rsi": rsi, "macd": macd, "threshold": threshold}


# ─────────────────────────────────────────────────────────────────────────
# Market data — "free" mode (default): Yahoo Finance for prices, Dhan's free
# public scrip-master CSV for option security IDs. "dhan" mode: Dhan's paid
# marketfeed/option-chain endpoints (requires Data API subscription).
# ─────────────────────────────────────────────────────────────────────────
def _yahoo_quote(symbol):
    try:
        resp = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            params={"interval": "1m", "range": "1d"},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
        )
        if resp.status_code != 200:
            log.warning(f"Yahoo quote fetch failed for {symbol}: HTTP {resp.status_code}")
            return None
        d = resp.json()
        price = d["chart"]["result"][0]["meta"].get("regularMarketPrice")
        return float(price) if price is not None else None
    except Exception as e:
        log.warning(f"Yahoo quote fetch failed for {symbol}: {e}")
        return None


_scrip_cache = {"rows": None, "cols": None, "fetched_at": 0}


def _find_col(fieldnames, *substrings):
    for fn in fieldnames:
        up = fn.upper()
        if all(s in up for s in substrings):
            return fn
    return None


def load_scrip_master(force=False):
    """Downloads (and caches for 24h) Dhan's free, unauthenticated instrument
    list — no Data API subscription required, it's a plain static CSV."""
    now = time.time()
    if not force and _scrip_cache["rows"] is not None and (now - _scrip_cache["fetched_at"]) < 24 * 3600:
        return _scrip_cache["rows"], _scrip_cache["cols"]
    try:
        resp = requests.get(SCRIP_MASTER_URL, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.warning(f"Could not download free Dhan scrip master ({e}); reusing previous copy if any")
        return _scrip_cache["rows"], _scrip_cache["cols"]
    try:
        reader = csv.DictReader(io.StringIO(resp.text))
        rows = list(reader)
    except Exception as e:
        log.warning(f"Could not parse scrip master CSV: {e}")
        return _scrip_cache["rows"], _scrip_cache["cols"]
    if not rows:
        log.warning("Downloaded scrip master but it was empty")
        return None, None
    cols = {
        "id": _find_col(rows[0].keys(), "SECURITY", "ID"),
        "symbol": _find_col(rows[0].keys(), "TRADING", "SYMBOL") or _find_col(rows[0].keys(), "SYMBOL"),
        "expiry": _find_col(rows[0].keys(), "EXPIRY"),
        "strike": _find_col(rows[0].keys(), "STRIKE"),
        "opttype": _find_col(rows[0].keys(), "OPTION", "TYPE"),
        "instr": _find_col(rows[0].keys(), "INSTRUMENT"),
    }
    missing = [k for k, v in cols.items() if v is None]
    if missing:
        log.warning(f"Scrip master: could not confidently identify columns {missing} — "
                    f"available headers: {list(rows[0].keys())}. Option resolution may fail; "
                    f"see DHAN_API_SETUP.md.")
    _scrip_cache.update(rows=rows, cols=cols, fetched_at=now)
    log.info(f"Loaded free Dhan scrip master: {len(rows)} instruments")
    return rows, cols


def _is_nifty_index_option(row, cols):
    sym = (row.get(cols["symbol"]) or "").upper() if cols.get("symbol") else ""
    instr = (row.get(cols["instr"]) or "").upper() if cols.get("instr") else ""
    if any(x in sym for x in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")):
        return False
    return "NIFTY" in sym and ("OPTIDX" in instr or "OPT" in instr)


def _parse_expiry(s):
    if not s:
        return None
    s = s.strip().split(" ")[0]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def get_nearest_expiry_free():
    rows, cols = load_scrip_master()
    if not rows or not cols or not cols.get("expiry"):
        return None
    today = datetime.now(IST).date()
    dated = set()
    for r in rows:
        if not _is_nifty_index_option(r, cols):
            continue
        d = _parse_expiry(r.get(cols["expiry"]))
        if d:
            dated.add(d)
    if not dated:
        return None
    upcoming = sorted(d for d in dated if d >= today)
    return upcoming[0] if upcoming else sorted(dated)[-1]


def resolve_leg_free(strike, opt_type, expiry_date=None):
    """Free-mode leg resolution: security_id + actual listed strike from the
    scrip master. No live premium here — that's read from real fills via
    Dhan's own /positions endpoint in live mode, or roughly estimated for
    paper-mode display via estimate_premium()."""
    rows, cols = load_scrip_master()
    if not rows or not cols:
        return None
    if expiry_date is None:
        expiry_date = get_nearest_expiry_free()
    if expiry_date is None:
        return None
    candidates = []
    for r in rows:
        if not _is_nifty_index_option(r, cols):
            continue
        if _parse_expiry(r.get(cols["expiry"])) != expiry_date:
            continue
        ot = (r.get(cols["opttype"]) or "").upper()
        if opt_type.upper() not in ot:
            continue
        try:
            sk = float(r.get(cols["strike"]) or 0)
        except ValueError:
            continue
        sid = r.get(cols["id"])
        if not sid:
            continue
        candidates.append((abs(sk - strike), sid, sk))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    _, sid, sk = candidates[0]
    return {"security_id": sid, "strike": sk}


def estimate_premium(spot, strike, opt_type, iv_pct, days_to_expiry):
    """Rough paper-mode-only premium estimate (intrinsic + a simple extrinsic
    approximation). Real trades never use this — live entries are corrected
    against the actual average fill price read back from Dhan's /positions."""
    intrinsic = max(0.0, (spot - strike) if opt_type.upper() == "CE" else (strike - spot))
    t = max(days_to_expiry, 0.5) / 365
    extrinsic = spot * (iv_pct / 100) * (t ** 0.5) * 0.4
    return round(intrinsic + extrinsic, 2)


def fetch_nifty_ltp():
    if DATA_SOURCE == "dhan":
        resp = dhan_request("POST", "/marketfeed/quote", data=json.dumps({NIFTY_SEGMENT: [NIFTY_SECURITY_ID]}))
        if resp is None or resp.status_code != 200:
            log.warning(f"NIFTY quote fetch failed: {getattr(resp,'status_code',None)} {getattr(resp,'text','')[:200]}")
            return None
        try:
            d = resp.json()
            return float(d["data"][NIFTY_SEGMENT][str(NIFTY_SECURITY_ID)]["last_price"])
        except Exception as e:
            log.warning(f"Could not parse NIFTY quote response ({e}): {resp.text[:200]}")
            return None
    return _yahoo_quote(YAHOO_NIFTY_SYMBOL)


def fetch_india_vix():
    if DATA_SOURCE == "dhan":
        resp = dhan_request("POST", "/marketfeed/quote", data=json.dumps({NIFTY_SEGMENT: [int(VIX_SECURITY_ID)]}))
        if resp is None or resp.status_code != 200:
            return None
        try:
            d = resp.json()
            return float(d["data"][NIFTY_SEGMENT][str(VIX_SECURITY_ID)]["last_price"])
        except Exception:
            return None
    return _yahoo_quote(YAHOO_VIX_SYMBOL)


def get_nearest_expiry():
    """Returns an ISO date string ('YYYY-MM-DD') for the nearest NIFTY
    weekly/monthly expiry, from whichever DATA_SOURCE is configured."""
    if DATA_SOURCE == "dhan":
        resp = dhan_request("POST", "/optionchain/expirylist",
                             data=json.dumps({"UnderlyingScrip": NIFTY_SECURITY_ID, "UnderlyingSeg": NIFTY_SEGMENT}))
        if resp is None or resp.status_code != 200:
            log.warning(f"Expiry list fetch failed: {getattr(resp,'status_code',None)} {getattr(resp,'text','')[:300]}")
            return None
        try:
            dates = resp.json()["data"]
            return sorted(dates)[0]
        except Exception as e:
            log.warning(f"Could not parse expiry list ({e}): {resp.text[:300]}")
            return None
    d = get_nearest_expiry_free()
    return d.isoformat() if d else None


def get_option_chain(expiry):
    """Only used in DATA_SOURCE=dhan mode (requires paid option-chain API)."""
    if DATA_SOURCE != "dhan":
        return None
    resp = dhan_request("POST", "/optionchain",
                         data=json.dumps({"UnderlyingScrip": NIFTY_SECURITY_ID, "UnderlyingSeg": NIFTY_SEGMENT,
                                           "Expiry": expiry}))
    if resp is None or resp.status_code != 200:
        log.warning(f"Option chain fetch failed: {getattr(resp,'status_code',None)} {getattr(resp,'text','')[:300]}")
        return None
    try:
        return resp.json()["data"]
    except Exception as e:
        log.warning(f"Could not parse option chain ({e}): {resp.text[:300]}")
        return None


def resolve_leg(strike, opt_type, expiry_date=None, chain=None):
    """Unified leg resolver for both data-source modes.
    dhan mode: reads security_id + live LTP out of a fetched option chain.
    free mode: reads security_id + listed strike from the scrip master;
    LTP is None here (see estimate_premium / sync_position_from_broker)."""
    if DATA_SOURCE == "dhan":
        if chain is None:
            return None
        oc = chain.get("oc", {})
        key = f"{float(strike):.6f}"
        row = oc.get(key)
        if row is None:
            try:
                closest = min(oc.keys(), key=lambda k: abs(float(k) - strike))
                row = oc.get(closest)
            except ValueError:
                return None
        if row is None:
            return None
        side = row.get(opt_type.lower())
        if not side:
            return None
        return {"security_id": side.get("security_id"), "ltp": side.get("last_price"), "strike": strike}
    return resolve_leg_free(strike, opt_type, expiry_date)


# ─────────────────────────────────────────────────────────────────────────
# Order placement
# ─────────────────────────────────────────────────────────────────────────
def place_order(security_id, transaction_type, quantity, correlation_id):
    payload = {
        "dhanClientId": CLIENT_ID,
        "correlationId": correlation_id,
        "transactionType": transaction_type,       # BUY | SELL
        "exchangeSegment": OPT_SEGMENT,
        "productType": "INTRADAY",
        "orderType": "MARKET",
        "validity": "DAY",
        "securityId": str(security_id),
        "quantity": str(quantity),
        "disclosedQuantity": "",
        "price": "",
        "triggerPrice": "",
        "afterMarketOrder": False,
    }
    if PAPER_TRADING:
        log.info(f"[PAPER] Would place {transaction_type} x{quantity} on security_id={security_id}")
        return {"paper": True, "orderId": f"PAPER-{correlation_id}", **payload}

    resp = dhan_request("POST", "/orders", data=json.dumps(payload))
    if resp is None:
        log.error("Order placement failed — no response (network error)")
        return None
    if resp.status_code not in (200, 201, 202):
        log.error(f"Order placement rejected ({resp.status_code}): {resp.text[:400]}")
        return None
    log.info(f"LIVE order placed: {transaction_type} x{quantity} security_id={security_id} -> {resp.text[:200]}")
    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text}


def fetch_dhan_positions():
    """GET /positions — part of the free Trading APIs, NOT gated by the paid
    Data API subscription. Used in free mode to get real fill prices and live
    unrealized P&L for positions actually held on Dhan."""
    resp = dhan_request("GET", "/positions")
    if resp is None or resp.status_code != 200:
        log.warning(f"Positions fetch failed: {getattr(resp,'status_code',None)} {getattr(resp,'text','')[:200]}")
        return []
    try:
        data = resp.json()
        return data if isinstance(data, list) else data.get("data", [])
    except Exception as e:
        log.warning(f"Could not parse positions response ({e})")
        return []


# ─────────────────────────────────────────────────────────────────────────
# Position tracking (works the same whether paper or live; live fills are
# reconciled against Dhan's own order/position endpoints, not re-derived here)
# ─────────────────────────────────────────────────────────────────────────
class Position:
    def __init__(self, leg_side, security_id, strike, opt_type, entry_ltp, qty, sl_pct, tp_pct, strategy, trade_id=None):
        self.trade_id = trade_id          # correlates this leg to its row in the trades table
        self.leg_side = leg_side          # BUY | SELL (this leg's direction)
        self.security_id = security_id
        self.strike = strike
        self.opt_type = opt_type
        self.entry = entry_ltp
        self.ltp = entry_ltp
        self.qty = qty
        self.sl_pct = sl_pct
        self.tp_pct = tp_pct
        self.strategy = strategy
        self.opened_at = datetime.now(IST)
        self.closed = False
        self.realized = 0.0
        self.broker_unrealized = None  # set from Dhan's free /positions endpoint when trading live

    def unrealized(self):
        if self.broker_unrealized is not None:
            return round(self.broker_unrealized, 2)
        direction = 1 if self.leg_side == "BUY" else -1
        return round((self.ltp - self.entry) * direction * self.qty * NIFTY_LOT_SIZE, 2)

    def check_exit(self):
        if self.broker_unrealized is not None and self.entry:
            cost_basis = self.entry * self.qty * NIFTY_LOT_SIZE
            move_pct = (self.broker_unrealized / cost_basis * 100) if cost_basis else 0
        else:
            move_pct = ((self.ltp - self.entry) / self.entry * 100) if self.entry else 0
            if self.leg_side == "SELL":
                move_pct *= -1
        if move_pct <= -self.sl_pct:
            return "SL"
        if move_pct >= self.tp_pct:
            return "TP"
        return None


def refresh_positions_ltp(positions, chain):
    """dhan-mode only: read live LTPs for each held leg out of a fetched option chain."""
    if not chain:
        return
    for pos in positions:
        leg = resolve_leg(pos.strike, pos.opt_type, chain=chain)
        if leg and leg.get("ltp") is not None:
            pos.ltp = leg["ltp"]


def sync_position_from_broker(pos, retries=3, delay=2):
    """After a REAL order, pull the actual average fill price + live
    unrealized P&L from Dhan's free /positions endpoint instead of guessing —
    this is what makes free-mode entries trustworthy despite no live premium
    feed at order time."""
    for _ in range(retries):
        time.sleep(delay)
        rows = fetch_dhan_positions()
        for r in rows:
            sid = str(r.get("securityId") or r.get("security_id") or "")
            if sid == str(pos.security_id):
                avg = r.get("buyAvg") or r.get("costPrice") or r.get("sellAvg")
                if avg:
                    try:
                        pos.entry = float(avg)
                        pos.ltp = float(avg)
                    except (TypeError, ValueError):
                        pass
                unrl = r.get("unrealizedProfit")
                if unrl is not None:
                    try:
                        pos.broker_unrealized = float(unrl)
                    except (TypeError, ValueError):
                        pass
                return True
    log.warning(f"Could not confirm real fill price for security_id={pos.security_id} from /positions after order — "
                f"keeping the estimated entry price; verify manually in the Dhan app.")
    return False


def refresh_positions_from_broker(positions):
    """free-mode live tracking: refresh each held position's broker-reported
    unrealized P&L from Dhan's free /positions endpoint each cycle."""
    if not positions:
        return
    rows = fetch_dhan_positions()
    if not rows:
        return
    by_id = {}
    for r in rows:
        sid = str(r.get("securityId") or r.get("security_id") or "")
        if sid:
            by_id[sid] = r
    for pos in positions:
        r = by_id.get(str(pos.security_id))
        if not r:
            continue
        unrl = r.get("unrealizedProfit")
        if unrl is not None:
            try:
                pos.broker_unrealized = float(unrl)
            except (TypeError, ValueError):
                pass


def close_position(pos, correlation_id, reason="MANUAL"):
    exit_side = "SELL" if pos.leg_side == "BUY" else "BUY"
    place_order(pos.security_id, exit_side, pos.qty * NIFTY_LOT_SIZE, correlation_id)
    pos.closed = True
    pos.realized = pos.unrealized()
    log.info(f"Closed {pos.strategy} leg {pos.opt_type}{pos.strike} ({pos.leg_side}) — realized {pos.realized:+.2f}")
    if pos.trade_id:
        try:
            db.log_trade_close(pos.trade_id, pos.ltp, datetime.now(IST).isoformat(timespec="seconds"), reason, pos.realized)
        except Exception as e:
            log.warning(f"Could not write trade close to DB: {e}")
    return pos.realized


# ─────────────────────────────────────────────────────────────────────────
# DhanAgentEngine — start/stop-able background service wrapping everything
# above. Both the CLI runner and the local web server use this same class,
# so "what the dashboard shows" and "what actually trades on Dhan" are
# guaranteed to be the same process, not two separate simulations.
# ─────────────────────────────────────────────────────────────────────────
class DhanAgentEngine:
    def __init__(self):
        self._thread = None
        self._stop_flag = threading.Event()
        self._lock = threading.Lock()

        self.prices = []
        self.open_positions = []
        self.day_realized_pnl = 0.0
        self.day_key = datetime.now(IST).date()
        self.squared_off_today = False
        self.corr_seq = 0

        self.mode = AGENT_MODE
        self.paper_trading = PAPER_TRADING
        self.running = False
        self.last_decision = None
        self.last_status = market_status()
        self.thoughts = deque(maxlen=200)

    # -- logging into both the shared logger and the in-memory thought feed --
    def log_thought(self, msg, kind="info"):
        entry = {"t": datetime.now(IST).strftime("%H:%M:%S"), "msg": msg, "kind": kind}
        with self._lock:
            self.thoughts.append(entry)
        log.info(msg)

    def set_mode(self, mode):
        mode = (mode or "").strip().lower()
        if mode not in THRESHOLDS:
            return False
        self.mode = mode
        self.log_thought(f"Mode changed to {mode.upper()} (threshold ±{THRESHOLDS[mode]})", "info")
        return True

    # -- lifecycle --
    def start(self):
        if self.running:
            return
        self._stop_flag.clear()
        self.running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self.log_thought(f"🤖 Agent started — mode={self.mode} paper_trading={self.paper_trading}", "action")

    def stop(self):
        self._stop_flag.set()
        self.running = False
        self.log_thought("⏸ Agent stopped by user", "action")

    # -- main loop --
    def _loop(self):
        while not self._stop_flag.is_set():
            try:
                self._cycle()
            except Exception as e:
                self.log_thought(f"Loop error: {e}", "risk")
                log.debug(traceback.format_exc())
                self._stop_flag.wait(10)
                continue
            wait_s = POLL_SECONDS if self.last_status == "open" else 60
            self._stop_flag.wait(wait_s)

    def _cycle(self):
        today = datetime.now(IST).date()
        if today != self.day_key:
            self.day_key = today
            self.day_realized_pnl = 0.0
            self.squared_off_today = False
            self.log_thought("New trading day — realized P&L counter reset", "info")

        status = market_status()
        self.last_status = status

        # Always refresh the displayed price (even outside market hours, this
        # just shows the last close — same as any real broker terminal would).
        # Signal generation and order logic below stay strictly gated to
        # status == "open" so nothing trades outside market hours.
        price = fetch_nifty_ltp()
        if price is not None:
            with self._lock:
                self.prices.append(price)
                self.prices = self.prices[-300:]

        if status != "open":
            if self.open_positions and not self.squared_off_today:
                # Auto square-off: these are INTRADAY orders and shouldn't be
                # left open past the session. Close everything proactively
                # instead of leaving it to the broker's own forced square-off
                # (which can happen at a worse price and later than intended).
                self.log_thought(f"Market {status} — auto square-off: closing {len(self.open_positions)} position(s)", "risk")
                for pos in list(self.open_positions):
                    self.corr_seq += 1
                    pnl = close_position(pos, f"EOD-{self.corr_seq}", reason="EOD_SQUAREOFF")
                    self.day_realized_pnl += pnl
                    self.open_positions.remove(pos)
                    self.log_thought(
                        f"{'[PAPER] ' if self.paper_trading else ''}EOD closed {pos.strategy} "
                        f"{pos.opt_type}{pos.strike} — {pnl:+.2f}", "trade")
                self.squared_off_today = True
            elif self.open_positions:
                self.log_thought(f"Market {status} — {len(self.open_positions)} position(s) still open, monitoring only", "info")
            return

        if price is None:
            return

        expiry_str = get_nearest_expiry()
        expiry_date = _parse_expiry(expiry_str) if expiry_str else None
        chain = get_option_chain(expiry_str) if (expiry_str and DATA_SOURCE == "dhan") else None
        iv = fetch_india_vix() or 15.0

        # keep open positions' P&L current
        if DATA_SOURCE == "dhan" and chain:
            refresh_positions_ltp(self.open_positions, chain)
        elif DATA_SOURCE != "dhan" and not self.paper_trading:
            refresh_positions_from_broker(self.open_positions)
        elif DATA_SOURCE != "dhan" and self.paper_trading:
            # No live premium feed in free/paper mode — re-run the same
            # estimate used at entry against the CURRENT price, each cycle,
            # so simulated P&L actually moves instead of freezing at entry.
            days_to_exp = max((expiry_date - datetime.now(IST).date()).days, 0) if expiry_date else 1
            for pos in self.open_positions:
                pos.ltp = estimate_premium(price, pos.strike, pos.opt_type, iv, days_to_exp)

        # manage exits first
        for pos in list(self.open_positions):
            reason = pos.check_exit()
            if reason:
                self.corr_seq += 1
                pnl = close_position(pos, f"EXIT-{reason}-{self.corr_seq}", reason=reason)
                self.day_realized_pnl += pnl
                self.open_positions.remove(pos)
                self.log_thought(
                    f"{'[PAPER] ' if self.paper_trading else ''}Closed {pos.strategy} "
                    f"{pos.opt_type}{pos.strike} ({reason}) — {pnl:+.2f}", "trade")

        if len(self.prices) < 35:
            self.last_decision = None
            self.log_thought(f"Warming up — {len(self.prices)}/35 ticks before signals are meaningful", "info")
            return

        decision = agent_brain(self.prices, iv, len(self.open_positions), self.mode)
        self.last_decision = decision
        try:
            db.log_signal(price, decision["rsi"], decision["macd"], decision["score"], decision["threshold"],
                           decision["action"], self.mode)
        except Exception as e:
            log.warning(f"Could not write signal to DB: {e}")
        self.log_thought(
            f"px={price:.2f} rsi={decision['rsi']:.1f} macd={decision['macd']:.2f} "
            f"score={decision['score']:+d}/100 (±{decision['threshold']}) -> {decision['action']}"
            + (f" [{decision['strategy']}]" if decision["strategy"] else ""), "info")

        if decision["action"] in ("BUY", "SELL"):
            if self.day_realized_pnl <= -MAX_DAILY_LOSS:
                self.log_thought(f"Daily loss limit hit ({self.day_realized_pnl:.2f} <= -{MAX_DAILY_LOSS}) — skipping new entries", "risk")
            elif len(self.open_positions) >= MAX_OPEN_POSITIONS:
                self.log_thought("Max open positions reached — skipping new entry", "risk")
            elif not expiry_str or (DATA_SOURCE == "dhan" and not chain):
                self.log_thought("No option data available this cycle — skipping entry (fail-safe)", "risk")
            else:
                days_to_exp = max((expiry_date - datetime.now(IST).date()).days, 0) if expiry_date else 1
                for leg_side, strike, opt_type in decision["legs"]:
                    leg = resolve_leg(strike, opt_type, expiry_date, chain)
                    if not leg or leg.get("security_id") is None:
                        self.log_thought(f"Could not resolve {opt_type}{strike} — skipping this leg", "risk")
                        continue
                    entry_ltp = leg.get("ltp")
                    if entry_ltp is None:
                        entry_ltp = estimate_premium(price, leg.get("strike", strike), opt_type, iv, days_to_exp)
                    self.corr_seq += 1
                    place_order(leg["security_id"], leg_side, LOTS_PER_TRADE * NIFTY_LOT_SIZE, f"ENTRY-{self.corr_seq}")
                    trade_id = f"{int(time.time()*1000)}-{self.corr_seq}"
                    pos = Position(
                        leg_side=leg_side, security_id=leg["security_id"], strike=leg.get("strike", strike),
                        opt_type=opt_type, entry_ltp=entry_ltp, qty=LOTS_PER_TRADE,
                        sl_pct=decision["sl_pct"], tp_pct=decision["tp_pct"], strategy=decision["strategy"],
                        trade_id=trade_id,
                    )
                    if not self.paper_trading:
                        sync_position_from_broker(pos)  # true up to the real fill price from Dhan
                    self.open_positions.append(pos)
                    try:
                        db.log_trade_open(trade_id, pos.strategy, pos.leg_side, pos.security_id, pos.strike,
                                           pos.opt_type, pos.qty, pos.entry, pos.opened_at.isoformat(timespec="seconds"))
                    except Exception as e:
                        log.warning(f"Could not write trade open to DB: {e}")
                    self.log_thought(
                        f"{'[PAPER] ' if self.paper_trading else ''}Entered {leg_side} {opt_type}{pos.strike} "
                        f"@ {pos.entry:.2f}{'(est.)' if leg.get('ltp') is None and self.paper_trading else ''} "
                        f"({decision['strategy']})", "trade")

        unrealized = sum(p.unrealized() for p in self.open_positions)
        self.log_thought(f"Open positions: {len(self.open_positions)} | Unrealized: {unrealized:+.2f} | "
                          f"Realized today: {self.day_realized_pnl:+.2f}", "info")

    # -- snapshot for the dashboard / any consumer --
    def get_state(self):
        with self._lock:
            positions = [{
                "strategy": p.strategy, "leg_side": p.leg_side, "strike": p.strike, "opt_type": p.opt_type,
                "entry": p.entry, "ltp": p.ltp, "qty": p.qty, "unrealized": p.unrealized(),
                "opened_at": p.opened_at.strftime("%H:%M:%S"),
            } for p in self.open_positions]
            decision = None
            if self.last_decision:
                d = dict(self.last_decision)
                d["signals"] = [{"ind": s[0], "val": s[1], "bias": s[2], "note": s[3]} for s in d.get("signals", [])]
                decision = d
            return {
                "running": self.running,
                "paper_trading": self.paper_trading,
                "mode": self.mode,
                "market_status": self.last_status,
                "price": self.prices[-1] if self.prices else None,
                "prices": self.prices[-150:],
                "decision": decision,
                "positions": positions,
                "realized_today": round(self.day_realized_pnl, 2),
                "unrealized": round(sum(p.unrealized() for p in self.open_positions), 2),
                "thoughts": list(self.thoughts)[-50:],
            }
