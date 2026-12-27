#!/usr/bin/env python3
"""Live paper-trading bot for the predicted-options-all-week-01 race.

Strategy in one line: sell defined-risk iron condors (short put and
call near 0.10-0.15 delta, long wings beyond them) on four underlyings
across two venues, harvest theta, and flatten everything before the
race deadline. Crypto short and wing strikes are chosen as a pair:
the strike nearest a target delta is worthless if the wing beyond it
cannot fill, so both legs must quote tight spreads together.

Execution is built around how the venue actually fills: contracts
whose quoted spread exceeds 10% of mid are refused, fills happen at
bid/ask rather than mid, and limit prices must sit on the venue
increment grid (5 BTC, 0.2 ETH, 0.01 US). Legs are therefore chosen
only from tight-spread quotes at expiries far enough out for those
quotes to exist, and every limit crosses the quote.

Venues
------
* Deribit crypto options (BTC_USDC / ETH_USDC), quoted from Deribit's
  public ticker endpoints, traded through predicted.gg. 24/7.
* US listed options on SPY and QQQ, priced with a Black-Scholes model
  fed by Yahoo's public chart data, traded only in regular NYSE hours.

Only ``asset_class == "option"`` orders are ever sent. The BTC-USD bind
position that anchors this entry is not the bot's business.

Modes: --once (one management/opening cycle), --status, --flatten,
--dry-run (plan and print orders, send nothing).

Environment: PREDICTED_API_KEY, RACE_COMMIT8 (8 hex chars), BOT_STATE
(path of the JSON state file). Optional BOT_NOW_ISO overrides the clock
for testing. The API key is never logged.

Standard library only.
"""

import argparse
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

API_BASE = "https://api.predicted.gg"
DERIBIT_BASE = "https://www.deribit.com/api/v2/public"
YAHOO_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Race calendar (UTC). No new positions from 18:00, flatten from 20:00,
# hard deadline 21:30 on 2027-01-04.
NO_NEW_AFTER = datetime(2027, 1, 4, 18, 0, tzinfo=timezone.utc)
FLATTEN_FROM = datetime(2027, 1, 4, 20, 0, tzinfo=timezone.utc)
RACE_END = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)

MAX_ORDERS_PER_CYCLE = 20
RETRY_MIN_GAP = timedelta(minutes=25)   # don't re-place a leg too eagerly
REOPEN_COOLDOWN = timedelta(hours=6)    # pause after closing an underlying

DERIBIT_RE = re.compile(r"^(BTC|ETH)_USDC-\d{1,2}[A-Z]{3}\d{2}-\d+-[CP]$")
OCC_RE = re.compile(r"^(SPY|QQQ)\d{6}[CP]\d{8}$")

# Per-underlying knobs. "tick" is the venue price increment a limit
# price must be a multiple of: 5 for BTC options, 0.2 for ETH options,
# 0.01 for US listed options. A limit that is not an exact multiple is
# rejected outright, so every limit is rounded onto the grid below.
CRYPTO = {
    "BTC": {"step": 0.01, "strike_step": 1000, "credit_frac": 0.0045,
            "maxloss_frac": 0.06, "index": "btc_usd", "tick": 5.0},
    "ETH": {"step": 0.1, "strike_step": 50, "credit_frac": 0.0025,
            "maxloss_frac": 0.05, "index": "eth_usd", "tick": 0.2},
}
US_UNDERLYINGS = ("SPY", "QQQ")
US_TICK = 0.01

# Fill realism on predicted.gg: an option order is refused when the
# contract's quoted spread is wider than 10% of mid (a spread of at
# most $0.10 is always allowed), and fills happen at the quote, never
# at mid -- buys pay the ask, sells receive the bid. Leg selection
# therefore treats spread as a hard gate just under the 10% refusal
# line, and every limit price crosses the quote. The margin is
# deliberately thin (9.5%): live wing quotes were seen sitting at
# 9.0-9.5% of mid, and a fatter safety margin rejected every one of
# them while the venue itself would have accepted the order.
MAX_SPREAD_FRAC = 0.095
MAX_SPREAD_ABS = 0.10
# Crypto pair bands. A short leg is only useful with a fillable wing
# beyond it, and on a coarse strike grid (BTC steps of 1000, ETH of
# 50) the nearest fillable wing can sit at a higher delta than the
# textbook 0.04 -- or force the short one strike closer to the money
# than 0.10. The bands are therefore wide, and scoring (not the band
# edges) expresses the preference for ~0.12-delta shorts and
# ~0.05-delta wings. A pair outside these bands is not traded.
SHORT_DELTA_BAND = (0.08, 0.25)
WING_DELTA_BAND = (0.03, 0.18)
MAX_PAIR_WIDTH_FRAC = 0.08     # wing width cap, fraction of spot
MIN_PAIR_CREDIT_FRAC = 0.03    # crossing credit vs width, per side
# Crypto expiries closer than this have far-OTM spreads far too wide
# to fill; start the Friday ladder at least this far out and walk to
# later Fridays when a leg still fails the spread gate. An expiry
# after the race deadline is fine: flattening runs before it.
CRYPTO_MIN_DAYS_TO_EXPIRY = 6
US_CREDIT_FRAC_TOTAL = 0.0035        # split evenly across SPY and QQQ
US_MAXLOSS_FRAC = 0.04               # per underlying
RISK_FREE = 0.04


class ApiError(Exception):
    """Raised by the transport for HTTP >= 400 responses."""

    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status}: {str(body)[:300]}")
        self.status = status
        self.body = body


# --------------------------------------------------------------------------
# Transport. A wrapper may replace TRANSPORT wholesale (e.g. to route via
# a proxy); signature: (method, url, headers, body_bytes) -> dict JSON,
# raising ApiError for HTTP >= 400.
# --------------------------------------------------------------------------

def _default_transport(method, url, headers, body):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    hdrs.update(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    last_exc = None
    for attempt in range(4):
        req = urllib.request.Request(url, data=body, headers=hdrs,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            if exc.code >= 500 and attempt < 3:
                last_exc = ApiError(exc.code, raw[:300])
                time.sleep(2 ** attempt)
                continue
            raise ApiError(exc.code, raw.decode("utf-8", "replace"))
        except (http.client.IncompleteRead, ConnectionError,
                TimeoutError, urllib.error.URLError) as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise ApiError(0, f"transport failure: {exc}")
    raise ApiError(0, f"transport failure: {last_exc}")


TRANSPORT = _default_transport


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def now_utc():
    override = os.environ.get("BOT_NOW_ISO")
    if override:
        dt = datetime.fromisoformat(override.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def fnum(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def fmt_qty(qty):
    s = f"{qty:.8f}".rstrip("0").rstrip(".")
    return s if s else "0"


def fmt_price(price):
    return f"{max(price, 0.01):.2f}"


def floor_to_step(value, step):
    # Rounded so 24 steps of 0.1 is 2.4, not 2.4000000000000004.
    return round(math.floor(value / step + 1e-9) * step, 8)


def price_increment(symbol):
    """Venue limit-price increment for an option symbol."""
    info = parse_symbol(symbol)
    if info and info["venue"] == "deribit":
        return CRYPTO[info["underlying"]]["tick"]
    return US_TICK


def round_limit(price, side, symbol):
    """Snap a limit price onto the venue increment grid.

    Rounding must never pull the limit back inside the quote it is
    meant to cross, so buys round up and sells round down. The result
    is at least one increment, and is cleaned to cents so float dust
    cannot turn an exact multiple into a near-miss.
    """
    tick = price_increment(symbol)
    units = price / tick
    if side == "buy":
        units = math.ceil(units - 1e-9)
    else:
        units = math.floor(units + 1e-9)
    return round(max(units, 1) * tick, 2)


def spread_fillable(bid, ask):
    """True when the quoted spread is inside the venue's fill gate.

    Mirrors the refusal rule (spread over 10% of mid is rejected,
    spread at most $0.10 always passes) with a safety margin, so a
    leg picked here should still be acceptable when the order lands.
    """
    if bid <= 0 or ask <= 0 or ask < bid:
        return False
    spread = ask - bid
    if spread <= MAX_SPREAD_ABS + 1e-9:   # float dust on a $0.10 spread
        return True
    mid = (bid + ask) / 2.0
    return mid > 0 and spread <= MAX_SPREAD_FRAC * mid


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price_delta(spot, strike, years, sigma, is_call, rate=RISK_FREE):
    """Black-Scholes price and delta for a European option."""
    years = max(years, 0.5 / 365.0)
    sigma = max(sigma, 0.01)
    d1 = (math.log(spot / strike)
          + (rate + 0.5 * sigma * sigma) * years) / (sigma * math.sqrt(years))
    d2 = d1 - sigma * math.sqrt(years)
    disc = math.exp(-rate * years)
    if is_call:
        price = spot * norm_cdf(d1) - strike * disc * norm_cdf(d2)
        delta = norm_cdf(d1)
    else:
        price = strike * disc * norm_cdf(-d2) - spot * norm_cdf(-d1)
        delta = norm_cdf(d1) - 1.0
    return max(price, 0.0), delta


def occ_symbol(underlying, expiry, is_call, strike):
    return (f"{underlying}{expiry:%y%m%d}{'C' if is_call else 'P'}"
            f"{int(round(strike * 1000)):08d}")


def deribit_symbol(underlying, expiry_dt, strike, is_call):
    months = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
              "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
    tag = f"{expiry_dt.day}{months[expiry_dt.month - 1]}{expiry_dt:%y}"
    return f"{underlying}_USDC-{tag}-{int(strike)}-{'C' if is_call else 'P'}"


def parse_symbol(symbol):
    """Return dict(venue, underlying, expiry(date), strike, is_call) or None."""
    m = re.match(r"^(BTC|ETH)_USDC-(\d{1,2})([A-Z]{3})(\d{2})-(\d+)-([CP])$",
                 symbol or "")
    if m:
        months = {name: i + 1 for i, name in enumerate(
            ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
             "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}
        exp = date(2000 + int(m.group(4)), months[m.group(3)],
                   int(m.group(2)))
        return {"venue": "deribit", "underlying": m.group(1), "expiry": exp,
                "strike": float(m.group(5)), "is_call": m.group(6) == "C"}
    m = re.match(r"^(SPY|QQQ)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$",
                 symbol or "")
    if m:
        exp = date(2000 + int(m.group(2)), int(m.group(3)), int(m.group(4)))
        return {"venue": "us", "underlying": m.group(1), "expiry": exp,
                "strike": int(m.group(6)) / 1000.0,
                "is_call": m.group(5) == "C"}
    return None


def valid_option_symbol(symbol):
    return bool(DERIBIT_RE.match(symbol or "") or OCC_RE.match(symbol or ""))


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

def load_state(path):
    state = {"n": 0, "peak_equity": None, "day": None, "day_start_equity": None,
             "condors": {}, "closed_at": {}, "no_reopen": [], "history": []}
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                state.update(loaded)
        except (OSError, ValueError):
            pass
    return state


def save_state(path, state):
    if not path:
        return
    state["history"] = state.get("history", [])[-200:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------

class Bot:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.api_key = os.environ.get("PREDICTED_API_KEY", "")
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        self.state_path = os.environ.get("BOT_STATE", "")
        self.state = load_state(self.state_path)
        self.orders_this_cycle = 0
        self.sent = []
        self.notes = []
        self._book_cache = None   # Deribit book summary, fetched once

    def _save(self):
        # Dry runs must leave the persisted state untouched.
        if not self.dry_run:
            save_state(self.state_path, self.state)

    # -- HTTP plumbing -----------------------------------------------------
    def _headers(self):
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def api_get(self, path):
        return TRANSPORT("GET", API_BASE + path, self._headers(), None)

    def public_get(self, url):
        return TRANSPORT("GET", url, {}, None)

    def account(self):
        return self.api_get("/v1/account")

    def positions(self):
        data = self.api_get("/v1/positions")
        if isinstance(data, dict):
            items = data.get("items") or data.get("positions") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        return [p for p in items if abs(fnum(p.get("qty"))) > 0]

    def option_positions(self, positions):
        return [p for p in positions
                if valid_option_symbol(p.get("symbol", ""))]

    # -- order sending -----------------------------------------------------
    def send_order(self, symbol, side, qty, limit_price=None):
        """Validate and (unless dry-run) place one options order."""
        if self.orders_this_cycle >= MAX_ORDERS_PER_CYCLE:
            self.notes.append(f"skip {symbol}: cycle order cap reached")
            return None
        if not valid_option_symbol(symbol):
            self.notes.append(f"skip {symbol}: symbol fails options pattern")
            return None
        if qty <= 0:
            self.notes.append(f"skip {symbol}: qty <= 0")
            return None
        if limit_price is not None and limit_price <= 0:
            self.notes.append(f"skip {symbol}: limit <= 0")
            return None
        if limit_price is not None:
            # Last line of defence: whatever the caller computed, the
            # wire price is an exact venue increment, rounded so it
            # still crosses the quote it was aimed at.
            limit_price = round_limit(limit_price, side, symbol)
        self.state["n"] = int(self.state.get("n", 0)) + 1
        n = self.state["n"]
        client_id = f"mf1.{self.commit8}.{n}"
        payload = {
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "limit" if limit_price is not None else "market",
            "qty": fmt_qty(qty),
            "time_in_force": "day",
            "client_order_id": client_id,
        }
        if limit_price is not None:
            payload["limit_price"] = fmt_price(limit_price)
        self.orders_this_cycle += 1
        desc = (f"{side} {fmt_qty(qty)} {symbol} "
                f"{'limit ' + payload['limit_price'] if limit_price else 'market'}"
                f" [{client_id}]")
        if self.dry_run:
            self.sent.append("DRY " + desc)
            return {"dry_run": True, "client_order_id": client_id}
        try:
            resp = TRANSPORT("POST", API_BASE + "/v1/orders", self._headers(),
                             json.dumps(payload).encode("utf-8"))
        except ApiError as exc:
            self.notes.append(f"REJECTED {desc}: {exc}")
            self._save()
            return None
        self.sent.append(desc)
        self._save()  # persist counter after send
        return resp

    # -- Deribit market data ----------------------------------------------
    def deribit_spot(self, underlying):
        cfg = CRYPTO[underlying]
        data = self.public_get(
            f"{DERIBIT_BASE}/get_index_price?index_name={cfg['index']}")
        result = data.get("result", data) if isinstance(data, dict) else {}
        return fnum(result.get("index_price"))

    def deribit_ticker(self, symbol):
        try:
            data = self.public_get(
                f"{DERIBIT_BASE}/ticker?instrument_name={symbol}")
        except ApiError:
            return None
        result = data.get("result", data) if isinstance(data, dict) else {}
        if not result or result.get("best_bid_price") is None \
                and result.get("mark_price") is None:
            return None
        greeks = result.get("greeks") or {}
        return {
            "bid": fnum(result.get("best_bid_price")),
            "ask": fnum(result.get("best_ask_price")),
            "mark": fnum(result.get("mark_price")),
            "delta": fnum(greeks.get("delta")),
            "spot": fnum(result.get("underlying_price")),
        }

    @staticmethod
    def deribit_expiries(now, count=3):
        """Friday 08:00 UTC expiry ladder, nearest usable first.

        The nearest Friday is often unusable for far-OTM legs: with
        only a few days left their quoted spreads run well past the
        venue's 10%-of-mid fill gate, so every order bounces. The
        following Friday quotes the same deltas at a few percent of
        mid. Start at least CRYPTO_MIN_DAYS_TO_EXPIRY out and offer
        the next Fridays as fallbacks; expiries past the race
        deadline are acceptable because flattening precedes it.
        """
        day = now.date()
        # weekday(): Monday=0 ... Friday=4
        offset = (4 - day.weekday()) % 7
        cand = datetime.combine(day + timedelta(days=offset), dtime(8, 0),
                                tzinfo=timezone.utc)
        while cand - now < timedelta(days=CRYPTO_MIN_DAYS_TO_EXPIRY):
            cand += timedelta(days=7)
        return [cand + timedelta(days=7 * i) for i in range(count)]

    @classmethod
    def deribit_expiry(cls, now):
        return cls.deribit_expiries(now, count=1)[0]

    def deribit_book(self):
        """Whole USDC option book summary in one call, cached per cycle.

        Returns {symbol: {bid, ask, mark, spot}}. The summary carries
        no greeks, so it is used only to enumerate the strikes that
        actually exist and to pre-filter by quoted spread; delta and
        the final spread check come from the per-instrument ticker.
        An empty dict means the summary was unavailable and callers
        fall back to walking the strike grid directly.
        """
        if self._book_cache is not None:
            return self._book_cache
        book = {}
        try:
            data = self.public_get(
                f"{DERIBIT_BASE}/get_book_summary_by_currency"
                "?currency=USDC&kind=option")
            rows = data.get("result", []) if isinstance(data, dict) else []
            for row in rows or []:
                symbol = row.get("instrument_name") or ""
                if DERIBIT_RE.match(symbol):
                    book[symbol] = {
                        "bid": fnum(row.get("bid_price")),
                        "ask": fnum(row.get("ask_price")),
                        "mark": fnum(row.get("mark_price")),
                        "spot": fnum(row.get("underlying_price")),
                    }
        except ApiError:
            book = {}
        self._book_cache = book
        return book

    def deribit_side_candidates(self, underlying, expiry, spot, is_call):
        """Every fillable leg on one side of one expiry, by strike.

        Strikes come from the real listed book when the summary is
        available (every strike the venue lists, not a percentage
        ladder that can step over the one strike that would have
        worked), otherwise from the underlying's strike grid. A leg
        is kept only when its live ticker spread passes the fill
        gate; delta filtering happens in the pair picker.
        """
        step = CRYPTO[underlying]["strike_step"]
        if is_call:
            lo, hi = spot * 1.02, spot * 1.35
        else:
            lo, hi = spot * 0.74, spot * 0.98
        book = self.deribit_book()
        strikes = []
        for symbol, quote in book.items():
            info = parse_symbol(symbol)
            if not info or info["underlying"] != underlying \
                    or info["expiry"] != expiry.date() \
                    or info["is_call"] != is_call \
                    or not lo <= info["strike"] <= hi:
                continue
            # Cheap pre-filter: no point spending a ticker call on a
            # contract whose summary spread already fails the gate.
            if spread_fillable(quote["bid"], quote["ask"]):
                strikes.append(info["strike"])
        if not strikes and not book:
            first = math.ceil(lo / step) * step
            strike = first
            while strike <= hi:
                strikes.append(float(strike))
                strike += step
        candidates = []
        for strike in sorted(set(strikes)):
            symbol = deribit_symbol(underlying, expiry, strike, is_call)
            tick = self.deribit_ticker(symbol)
            if not tick or not spread_fillable(tick["bid"], tick["ask"]):
                continue
            mid = (tick["bid"] + tick["ask"]) / 2.0
            candidates.append({
                "symbol": symbol, "strike": float(strike),
                "is_call": is_call, "tick": tick, "liquid": True,
                "delta": abs(tick["delta"]),
                "spread_frac": (tick["ask"] - tick["bid"]) / mid
                if mid else 1.0,
            })
        return candidates

    def deribit_pick_pair(self, underlying, expiry, spot, is_call):
        """Best fillable short+wing pair on one side, or None.

        Short and wing are chosen together, never independently:
        picking the short nearest 0.10 delta first and then hunting
        for a wing beyond it fails whenever the strikes beyond that
        short quote wide or not at all, even when shifting the short
        one strike toward the money makes the original short strike
        itself a perfectly good wing. Every combination of fillable
        legs is scored instead, so a slightly-too-close short with a
        real wing beats a textbook short with an imaginary one.

        A pair must have a short delta inside SHORT_DELTA_BAND, a
        wing delta inside WING_DELTA_BAND and clearly below the
        short's, a bounded width, and positive net credit at crossing
        prices (short sold at its bid, wing bought at its ask, both
        snapped to the venue increment grid) worth at least
        MIN_PAIR_CREDIT_FRAC of the width. Scoring prefers shorts
        near 0.12 delta, wings near 0.05, tight spreads, and narrow
        width; spreads above 5% of mid score worse because they
        carry an extra execution cost on top of crossing.
        """
        candidates = self.deribit_side_candidates(
            underlying, expiry, spot, is_call)
        max_width = MAX_PAIR_WIDTH_FRAC * spot
        best = None
        for short in candidates:
            if not SHORT_DELTA_BAND[0] <= short["delta"] \
                    <= SHORT_DELTA_BAND[1]:
                continue
            short_px = round_limit(short["tick"]["bid"], "sell",
                                   short["symbol"])
            for wing in candidates:
                if is_call and wing["strike"] <= short["strike"]:
                    continue
                if not is_call and wing["strike"] >= short["strike"]:
                    continue
                if not WING_DELTA_BAND[0] <= wing["delta"] \
                        <= WING_DELTA_BAND[1]:
                    continue
                if wing["delta"] > short["delta"] - 0.015:
                    continue
                width = abs(wing["strike"] - short["strike"])
                if width > max_width:
                    continue
                wing_px = round_limit(wing["tick"]["ask"], "buy",
                                      wing["symbol"])
                credit = short_px - wing_px
                if credit <= 0 or credit < MIN_PAIR_CREDIT_FRAC * width:
                    continue
                # Width is penalised hard: a far wing at a prettier
                # delta doubles the maximum loss for a little extra
                # credit, and this race's scoring punishes the tail
                # far more than it rewards the credit.
                score = abs(short["delta"] - 0.12) \
                    + 0.7 * abs(wing["delta"] - 0.055) \
                    + 0.5 * max(0.0, short["spread_frac"] - 0.05) \
                    + 0.5 * max(0.0, wing["spread_frac"] - 0.05) \
                    + 1.5 * width / spot
                pair = {"short": short, "wing": wing, "width": width,
                        "credit": credit, "score": score}
                if best is None or score < best["score"]:
                    best = pair
        return best

    # -- US market data ----------------------------------------------------
    def us_quote(self, underlying):
        data = self.public_get(
            f"{YAHOO_BASE}/{underlying}?range=3mo&interval=1d")
        result = ((data.get("chart") or {}).get("result") or [{}])[0] \
            if isinstance(data, dict) else {}
        meta = result.get("meta") or {}
        spot = fnum(meta.get("regularMarketPrice"))
        closes = []
        quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
        for c in quote.get("close") or []:
            if c:
                closes.append(float(c))
        if spot <= 0 and closes:
            spot = closes[-1]
        # Realised vol over the last 20 sessions, marked up for IV.
        sigma = 0.15
        if len(closes) >= 6:
            tail = closes[-21:]
            rets = [math.log(tail[i] / tail[i - 1])
                    for i in range(1, len(tail)) if tail[i - 1] > 0]
            if len(rets) >= 5:
                mean = sum(rets) / len(rets)
                var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
                sigma = math.sqrt(var) * math.sqrt(252) * 1.15
        sigma = min(0.45, max(0.10, sigma))
        return spot, sigma

    @staticmethod
    def us_session_open(now):
        et = now.astimezone(ZoneInfo("America/New_York"))
        if et.weekday() >= 5:
            return False
        if (et.month, et.day) in ((1, 1), (12, 25), (7, 4)):
            return False
        return dtime(9, 30) <= et.time() < dtime(16, 0)

    @staticmethod
    def us_expiry(now):
        """NYSE session 6-12 calendar days out (daily expiries).

        A two-day expiry makes the 0.10-delta premium so small that
        an ordinary one- or two-cent listed spread is already wider
        than the venue's 10%-of-mid fill gate. A week out, the same
        delta carries a premium several times larger and the spread
        is a small fraction of it. Expiry after the race deadline
        is fine; flattening runs before it.
        """
        et_date = now.astimezone(ZoneInfo("America/New_York")).date()
        for add in range(6, 13):
            cand = et_date + timedelta(days=add)
            if cand.weekday() < 5 and (cand.month, cand.day) not in \
                    ((1, 1), (12, 25), (7, 4)):
                return cand
        return et_date + timedelta(days=7)

    def us_pick_leg(self, underlying, expiry, spot, sigma, years, is_call,
                    target_delta, beyond_strike=None):
        best = None
        lo = int(spot * 0.82)
        hi = int(spot * 1.18) + 1
        for strike in range(lo, hi + 1):
            if is_call and strike <= spot:
                continue
            if not is_call and strike >= spot:
                continue
            if beyond_strike is not None:
                if is_call and strike <= beyond_strike:
                    continue
                if not is_call and strike >= beyond_strike:
                    continue
            price, delta = bs_price_delta(spot, strike, years, sigma, is_call)
            score = abs(abs(delta) - target_delta)
            if best is None or score < best["score"]:
                best = {"symbol": occ_symbol(underlying, expiry, is_call,
                                             strike),
                        "strike": float(strike), "is_call": is_call,
                        "model": price, "delta": delta, "score": score}
        return best

    # -- condor bookkeeping -------------------------------------------------
    def adopt_positions(self, positions):
        """Rebuild condor records from live positions if state lost them."""
        known = {leg["symbol"] for c in self.state["condors"].values()
                 for leg in c["legs"]}
        groups = {}
        for pos in self.option_positions(positions):
            if pos["symbol"] in known:
                continue
            info = parse_symbol(pos["symbol"])
            if not info:
                continue
            groups.setdefault(info["underlying"], []).append((pos, info))
        for underlying, legs in groups.items():
            if underlying in self.state["condors"]:
                continue
            rec_legs, credit_total, qty = [], 0.0, 0.0
            for pos, info in legs:
                q = fnum(pos.get("qty"))
                avg = fnum(pos.get("avg_entry_price"))
                credit_total -= q * avg
                qty = max(qty, abs(q))
                rec_legs.append({
                    "symbol": pos["symbol"], "strike": info["strike"],
                    "is_call": info["is_call"],
                    "role": "short" if q < 0 else "wing",
                    "qty": abs(q), "entry_price": avg})
            venue = legs[0][1]["venue"]
            mult = 100.0 if venue == "us" else 1.0
            self.state["condors"][underlying] = {
                "venue": venue, "underlying": underlying,
                "expiry": legs[0][1]["expiry"].isoformat(),
                "legs": rec_legs, "qty": qty,
                "credit_per_unit": credit_total / (qty * mult) if qty else 0,
                "credit_total": credit_total,
                "opened_at": now_utc().isoformat(), "attempts": 0,
                "last_attempt_at": None, "status": "open", "adopted": True}
            self.notes.append(f"adopted live {underlying} condor from positions")

    def condor_filled_legs(self, condor, positions):
        by_symbol = {p["symbol"]: fnum(p.get("qty")) for p in positions}
        filled, missing = [], []
        for leg in condor["legs"]:
            q = by_symbol.get(leg["symbol"], 0.0)
            ok = q <= -leg["qty"] * 0.999 if leg["role"] == "short" \
                else q >= leg["qty"] * 0.999
            (filled if ok else missing).append(leg)
        return filled, missing

    def leg_open_price(self, condor, leg, aggressive):
        """Crossing limit price to open a leg; None if no usable quote.

        Fills happen at the quote (sell at bid, buy at ask), so a
        limit parked inside the spread simply never fills. Shorts
        are offered at the bid and wings bid at the ask, each
        snapped onto the venue increment grid without uncrossing.
        An aggressive retry steps one increment further through the
        quote in case it moved since the ticker read. A leg whose
        spread has blown past the fill gate is not chased at all.
        """
        side = "sell" if leg["role"] == "short" else "buy"
        if condor["venue"] == "deribit":
            tick = self.deribit_ticker(leg["symbol"])
            if not tick or not spread_fillable(tick["bid"], tick["ask"]):
                return None
            raw = tick["bid"] if side == "sell" else tick["ask"]
            if aggressive:
                tick_size = price_increment(leg["symbol"])
                raw += -tick_size if side == "sell" else tick_size
            return round_limit(raw, side, leg["symbol"])
        spot, sigma = self.us_quote(condor["underlying"])
        if spot <= 0:
            return None
        expiry = date.fromisoformat(condor["expiry"])
        years = max((expiry - now_utc().date()).days, 1) / 365.0
        model, _ = bs_price_delta(spot, leg["strike"], years, sigma,
                                  leg["is_call"])
        # No live US quote feed: cross a model-centred spread wide
        # enough to reach the far side of a typical listed quote,
        # wider still on an aggressive retry.
        haircut = 0.15 if aggressive else 0.10
        raw = model * (1.0 - haircut if side == "sell" else 1.0 + haircut)
        return round_limit(raw, side, leg["symbol"])

    def leg_close_price(self, condor, leg):
        """Crossing limit price to close a leg, on the increment grid."""
        side = "buy" if leg["role"] == "short" else "sell"
        if condor["venue"] == "deribit":
            tick = self.deribit_ticker(leg["symbol"])
            if not tick or tick["ask"] <= 0:
                return None
            # Buy shorts back at the ask, sell wings at the bid. The
            # minimum is one venue increment, not a cent: a BTC wing
            # quoted under $5 still needs a $5-grid limit to exist.
            raw = tick["ask"] if side == "buy" else tick["bid"]
            return round_limit(raw, side, leg["symbol"])
        spot, sigma = self.us_quote(condor["underlying"])
        if spot <= 0:
            return None
        expiry = date.fromisoformat(condor["expiry"])
        years = max((expiry - now_utc().date()).days, 1) / 365.0
        model, _ = bs_price_delta(spot, leg["strike"], years, sigma,
                                  leg["is_call"])
        raw = model * (1.10 if side == "buy" else 0.90)
        return round_limit(raw, side, leg["symbol"])

    def close_condor(self, underlying, reason, positions, market=False):
        condor = self.state["condors"].get(underlying)
        if not condor:
            return
        by_symbol = {p["symbol"]: fnum(p.get("qty")) for p in positions}
        self.notes.append(f"close {underlying} condor: {reason}")
        for leg in condor["legs"]:
            q = by_symbol.get(leg["symbol"], 0.0)
            if abs(q) <= 0:
                continue
            side = "buy" if q < 0 else "sell"
            price = None if market else self.leg_close_price(condor, leg)
            self.send_order(leg["symbol"], side, abs(q), price)
        condor["status"] = "closing"
        condor["close_reason"] = reason
        self.state["closed_at"][underlying] = now_utc().isoformat()
        if "profit" in reason and now_utc() > FLATTEN_FROM - timedelta(days=2):
            if underlying not in self.state["no_reopen"]:
                self.state["no_reopen"].append(underlying)

    def condor_mark(self, condor):
        """Return (cost_to_close_per_unit, spot, worst_short_delta)."""
        cost, spot, worst = 0.0, 0.0, 0.0
        if condor["venue"] == "deribit":
            spot = self.deribit_spot(condor["underlying"])
            for leg in condor["legs"]:
                tick = self.deribit_ticker(leg["symbol"])
                if not tick:
                    return None, spot, worst
                spot = spot or tick["spot"]
                if leg["role"] == "short":
                    cost += tick["mark"]
                    worst = max(worst, abs(tick["delta"]))
                else:
                    cost -= tick["mark"]
            return cost, spot, worst
        spot, sigma = self.us_quote(condor["underlying"])
        if spot <= 0:
            return None, spot, worst
        expiry = date.fromisoformat(condor["expiry"])
        years = max((expiry - now_utc().date()).days, 1) / 365.0
        for leg in condor["legs"]:
            model, delta = bs_price_delta(spot, leg["strike"], years, sigma,
                                          leg["is_call"])
            if leg["role"] == "short":
                cost += model
                worst = max(worst, abs(delta))
            else:
                cost -= model
        return cost, spot, worst

    # -- opening ------------------------------------------------------------
    def open_crypto(self, underlying, equity, credit_scale):
        cfg = CRYPTO[underlying]
        now = now_utc()
        spot = self.deribit_spot(underlying)
        if spot <= 0:
            self.notes.append(f"skip {underlying}: no index price")
            return
        # Walk the Friday ladder until one expiry offers a fillable
        # short+wing pair on BOTH sides. Each side is searched as a
        # pair (see deribit_pick_pair): a side fails only when no
        # combination of its own strikes works, and the log says
        # which side failed. A condor still needs all four legs at
        # one expiry, so a one-sided expiry is passed over for a
        # later Friday -- but that never blocks the other underlying,
        # whose opening is attempted independently.
        for expiry in self.deribit_expiries(now):
            put_pair = self.deribit_pick_pair(
                underlying, expiry, spot, False)
            call_pair = self.deribit_pick_pair(
                underlying, expiry, spot, True)
            if not put_pair or not call_pair:
                missing = "put" if not put_pair else "call"
                if not put_pair and not call_pair:
                    missing = "put and call"
                self.notes.append(
                    f"{underlying} exp {expiry.date()}: no fillable "
                    f"{missing} pair, trying later Friday")
                continue

            def open_px(leg, role):
                # Realistic fill prices, not mid: a short sale
                # receives the bid, a wing purchase pays the ask,
                # each snapped onto the increment grid in the
                # direction that keeps the limit crossing.
                t = leg["tick"]
                side = "sell" if role == "short" else "buy"
                raw = t["bid"] if side == "sell" else t["ask"]
                return round_limit(raw, side, leg["symbol"])

            legs_spec = [(put_pair["short"], "short"),
                         (put_pair["wing"], "wing"),
                         (call_pair["short"], "short"),
                         (call_pair["wing"], "wing")]
            # Sizing credit is what crossing actually collects; each
            # pair already proved its own side positive.
            credit_per_coin = put_pair["credit"] + call_pair["credit"]
            width = max(put_pair["width"], call_pair["width"])
            maxloss_per_coin = max(width - credit_per_coin, 1.0)
            target_credit = equity * cfg["credit_frac"] * credit_scale
            qty = floor_to_step(target_credit / credit_per_coin, cfg["step"])
            qty_cap = floor_to_step(
                equity * cfg["maxloss_frac"] / maxloss_per_coin, cfg["step"])
            qty = min(qty, qty_cap)
            if qty < cfg["step"]:
                qty = cfg["step"] if qty_cap >= cfg["step"] else 0.0
            if qty <= 0:
                self.notes.append(
                    f"skip {underlying}: sizing below one step")
                return
            legs = [{"symbol": leg["symbol"], "strike": leg["strike"],
                     "is_call": leg["is_call"], "role": role, "qty": qty,
                     "entry_price": open_px(leg, role)}
                    for leg, role in legs_spec]
            self._place_condor(underlying, "deribit", expiry.date(), legs,
                               qty, credit_per_coin, credit_per_coin * qty)
            return
        self.notes.append(
            f"skip {underlying}: no Friday with four fillable legs")

    def open_us(self, underlying, equity, credit_scale):
        now = now_utc()
        expiry = self.us_expiry(now)
        spot, sigma = self.us_quote(underlying)
        if spot <= 0:
            self.notes.append(f"skip {underlying}: no Yahoo quote")
            return
        years = max((expiry - now.date()).days, 1) / 365.0
        short_put = self.us_pick_leg(underlying, expiry, spot, sigma, years,
                                     False, 0.10)
        short_call = self.us_pick_leg(underlying, expiry, spot, sigma, years,
                                      True, 0.10)
        if not short_put or not short_call:
            self.notes.append(f"skip {underlying}: no strikes")
            return
        wing_put = self.us_pick_leg(underlying, expiry, spot, sigma, years,
                                    False, 0.04,
                                    beyond_strike=short_put["strike"])
        wing_call = self.us_pick_leg(underlying, expiry, spot, sigma, years,
                                     True, 0.04,
                                     beyond_strike=short_call["strike"])
        if not wing_put or not wing_call:
            self.notes.append(f"skip {underlying}: no wings")
            return
        legs_spec = [(short_put, "short"), (wing_put, "wing"),
                     (short_call, "short"), (wing_call, "wing")]

        def open_px(leg, role):
            # Cross a model-centred spread (sell 10% under model,
            # buy 10% over) and snap to the cent grid, so the limit
            # reaches the far side of the listed quote instead of
            # resting inside it. Credit below uses these same
            # prices, i.e. what crossing is expected to collect.
            side = "sell" if role == "short" else "buy"
            raw = leg["model"] * (0.90 if side == "sell" else 1.10)
            return round_limit(raw, side, leg["symbol"])

        credit_per_share = sum(
            (1 if role == "short" else -1) * open_px(leg, role)
            for leg, role in legs_spec)
        if credit_per_share <= 0:
            self.notes.append(f"skip {underlying}: non-positive model credit")
            return
        width = max(short_put["strike"] - wing_put["strike"],
                    wing_call["strike"] - short_call["strike"])
        maxloss_per_contract = max(width - credit_per_share, 0.01) * 100.0
        target_credit = equity * (US_CREDIT_FRAC_TOTAL / 2.0) * credit_scale
        qty = int(target_credit // (credit_per_share * 100.0))
        qty_cap = int((equity * US_MAXLOSS_FRAC) // maxloss_per_contract)
        qty = min(qty, qty_cap)
        if qty < 1:
            qty = 1 if qty_cap >= 1 else 0
        if qty < 1:
            self.notes.append(f"skip {underlying}: max-loss cap below 1 contract")
            return
        legs = [{"symbol": leg["symbol"], "strike": leg["strike"],
                 "is_call": leg["is_call"], "role": role, "qty": float(qty),
                 "entry_price": open_px(leg, role)}
                for leg, role in legs_spec]
        self._place_condor(underlying, "us", expiry, legs, float(qty),
                           credit_per_share, credit_per_share * 100.0 * qty)

    def _place_condor(self, underlying, venue, expiry, legs, qty,
                      credit_per_unit, credit_total):
        condor = {"venue": venue, "underlying": underlying,
                  "expiry": expiry.isoformat(), "legs": legs, "qty": qty,
                  "credit_per_unit": credit_per_unit,
                  "credit_total": credit_total,
                  "opened_at": now_utc().isoformat(), "attempts": 0,
                  "last_attempt_at": now_utc().isoformat(),
                  "status": "opening"}
        self.state["condors"][underlying] = condor
        # Wings first, so a filled short is never naked while we work.
        accepted = 0
        for leg in sorted(legs, key=lambda l: 0 if l["role"] == "wing" else 1):
            side = "sell" if leg["role"] == "short" else "buy"
            if self.send_order(leg["symbol"], side, leg["qty"],
                               leg["entry_price"]) is not None:
                accepted += 1
        # Sent is not filled. The condor stays "opening" until a
        # later cycle sees the legs in live positions; manage_condor
        # retries whatever is missing and unwinds filled legs rather
        # than assuming the full condor exists.
        self._save()
        self.notes.append(
            f"placed {underlying} condor exp {expiry} qty {fmt_qty(qty)} "
            f"credit ~{credit_total:.2f} "
            f"({accepted}/{len(legs)} orders accepted, fills unconfirmed)")

    # -- management ---------------------------------------------------------
    def manage_condor(self, underlying, positions):
        """Return True if the condor still occupies this underlying."""
        condor = self.state["condors"][underlying]
        now = now_utc()
        filled, missing = self.condor_filled_legs(condor, positions)

        if condor.get("status") == "closing":
            if not filled:
                del self.state["condors"][underlying]
                self.notes.append(f"{underlying} condor fully closed")
                return False
            # Retry the close once per cycle at crossing prices.
            self.close_condor(underlying, condor.get("close_reason", "retry"),
                              positions,
                              market=now >= FLATTEN_FROM)
            return True

        if missing and not self.dry_run:
            last = condor.get("last_attempt_at")
            last_dt = datetime.fromisoformat(last) if last else None
            if last_dt and now - last_dt < RETRY_MIN_GAP:
                self.notes.append(
                    f"{underlying}: {len(missing)} leg(s) unfilled, "
                    "waiting before retry")
                return True
            attempts = int(condor.get("attempts", 0))
            if attempts >= 2:
                # Two chases are enough. Never leave a naked short: close
                # whatever filled and abandon the condor.
                self.notes.append(
                    f"{underlying}: legs still missing after 2 retries, "
                    "unwinding filled legs")
                self.close_condor(underlying, "unfilled legs unwind",
                                  positions)
                return True
            aggressive = attempts >= 1
            sent_any = False
            for leg in missing:
                price = self.leg_open_price(condor, leg, aggressive)
                if price is None:
                    # Spread currently outside the fill gate; sending
                    # would only bounce. Wait for a quotable book.
                    self.notes.append(
                        f"{underlying}: {leg['symbol']} spread outside "
                        "fill gate, not chasing this cycle")
                    continue
                side = "sell" if leg["role"] == "short" else "buy"
                if self.send_order(leg["symbol"], side, leg["qty"],
                                   price) is not None:
                    sent_any = True
            naked_short = any(leg["role"] == "short" for leg in filled)
            if sent_any or naked_short:
                # Burn a retry only when orders actually went out, or
                # when a filled short is sitting naked and the clock
                # matters. With nothing filled and nothing quotable,
                # waiting costs nothing.
                condor["attempts"] = attempts + 1
                condor["last_attempt_at"] = now.isoformat()
            return True

        if not missing and condor.get("status") == "opening":
            # Every leg confirmed in live positions: only now is the
            # condor actually open.
            condor["status"] = "open"
            self.notes.append(
                f"{underlying} condor confirmed filled, now open")

        expiry = date.fromisoformat(condor["expiry"])
        if condor["venue"] == "deribit":
            expiry_dt = datetime.combine(expiry, dtime(8, 0),
                                         tzinfo=timezone.utc)
            if expiry_dt - now <= timedelta(hours=12):
                self.close_condor(underlying, "within 12h of expiry", positions)
                return True
            time_left = expiry_dt - now
        else:
            if expiry <= now.astimezone(ZoneInfo("America/New_York")).date():
                if self.us_session_open(now):
                    self.close_condor(underlying, "expiry day", positions)
                return True
            if expiry <= date(2027, 1, 4) and now >= datetime(
                    2027, 1, 4, 15, 0, tzinfo=timezone.utc):
                self.close_condor(underlying, "final day expiry", positions)
                return True
            time_left = datetime.combine(expiry, dtime(21, 0),
                                         tzinfo=timezone.utc) - now

        cost, spot, worst_delta = self.condor_mark(condor)
        if cost is None:
            self.notes.append(f"{underlying}: mark unavailable, holding")
            return True
        credit = condor["credit_per_unit"]
        short_strikes = [l["strike"] for l in condor["legs"]
                         if l["role"] == "short"]
        touched = spot > 0 and short_strikes and \
            (spot <= min(short_strikes) or spot >= max(short_strikes))
        if touched:
            self.close_condor(underlying, f"spot {spot:.2f} touched short strike",
                              positions)
        elif worst_delta >= 0.30:
            self.close_condor(underlying,
                              f"short delta {worst_delta:.2f} >= 0.30", positions)
        elif credit > 0 and cost - credit >= 1.1 * credit:
            self.close_condor(
                underlying,
                f"mark loss {cost - credit:.2f} >= 1.1x credit {credit:.2f}",
                positions)
        elif credit > 0 and cost <= 0.25 * credit \
                and time_left > timedelta(days=1):
            self.close_condor(underlying,
                              f"profit take: mark {cost:.2f} <= 25% of credit",
                              positions)
        else:
            self.notes.append(
                f"hold {underlying}: mark {cost:.2f} vs credit {credit:.2f}, "
                f"spot {spot:.2f}, worst short delta {worst_delta:.2f}")
        return True

    def flatten_all(self, positions, reason):
        opts = self.option_positions(positions)
        if not opts:
            self.notes.append("flatten: no option positions")
        for pos in opts:
            q = fnum(pos.get("qty"))
            self.send_order(pos["symbol"], "buy" if q < 0 else "sell",
                            abs(q), None)  # market: certainty over price
        self.notes.append(f"flatten ({reason}): {len(opts)} position(s)")
        for underlying in list(self.state["condors"]):
            self.state["condors"][underlying]["status"] = "closing"
            self.state["condors"][underlying]["close_reason"] = reason

    # -- modes ---------------------------------------------------------------
    def print_summary(self, account, positions):
        print(f"equity {account.get('equity')} cash {account.get('cash')} "
              f"buying_power {account.get('buying_power')}")
        for pos in positions:
            print(f"  pos {pos.get('symbol')} qty {pos.get('qty')} "
                  f"avg {pos.get('avg_entry_price')} "
                  f"mark {pos.get('mark_price')} "
                  f"value {pos.get('market_value')}")
        for note in self.notes:
            print(f"  note: {note}")
        for line in self.sent:
            print(f"  order: {line}")
        if not self.sent:
            print("  order: none")

    def run_status(self):
        account = self.account()
        positions = self.positions()
        self.print_summary(account, positions)
        return 0

    def run_flatten(self):
        account = self.account()
        positions = self.positions()
        self.flatten_all(positions, "manual --flatten")
        if not self.dry_run:
            self._save()
        self.print_summary(account, positions)
        return 0

    def run_once(self):
        now = now_utc()
        account = self.account()
        positions = self.positions()
        equity = fnum(account.get("equity"))
        if equity <= 0:
            print("equity unavailable; doing nothing")
            return 1

        # Bookkeeping: peak equity and start-of-day equity.
        peak = self.state.get("peak_equity")
        self.state["peak_equity"] = max(equity, peak or equity)
        today = now.date().isoformat()
        if self.state.get("day") != today:
            self.state["day"] = today
            self.state["day_start_equity"] = equity
        drawdown = 0.0
        if self.state["peak_equity"]:
            drawdown = (self.state["peak_equity"] - equity) \
                / self.state["peak_equity"]

        self.adopt_positions(positions)

        if now >= FLATTEN_FROM or drawdown >= 0.05:
            reason = "final flatten window" if now >= FLATTEN_FROM \
                else f"drawdown {drawdown:.1%} >= 5%"
            self.flatten_all(positions, reason)
        else:
            occupied = set()
            for underlying in list(self.state["condors"]):
                if self.manage_condor(underlying, positions):
                    occupied.add(underlying)

            credit_scale = 1.0
            may_open = True
            if drawdown >= 0.035:
                may_open = False
                self.notes.append(
                    f"drawdown {drawdown:.1%} >= 3.5%: close-only mode")
            elif drawdown >= 0.02:
                credit_scale = 0.5
                self.notes.append(
                    f"drawdown {drawdown:.1%} >= 2%: half-size openings")
            if now >= NO_NEW_AFTER:
                may_open = False
                self.notes.append("past 2027-01-04T18:00Z: no new positions")

            if may_open:
                for underlying in ("BTC", "ETH"):
                    if underlying in occupied:
                        continue
                    if not self._reopen_allowed(underlying, now):
                        continue
                    self.open_crypto(underlying, equity, credit_scale)
                if self.us_session_open(now):
                    for underlying in US_UNDERLYINGS:
                        if underlying in occupied:
                            continue
                        if not self._reopen_allowed(underlying, now):
                            continue
                        self.open_us(underlying, equity, credit_scale)
                else:
                    self.notes.append("US session closed: no SPY/QQQ orders")

        self.state["history"].append({
            "at": now.isoformat(), "equity": equity,
            "orders": len(self.sent), "notes": self.notes[-8:]})
        if not self.dry_run:
            self._save()
        self.print_summary(account, positions)
        return 0

    def _reopen_allowed(self, underlying, now):
        if underlying in self.state.get("no_reopen", []):
            self.notes.append(f"skip {underlying}: no reopen after late profit take")
            return False
        closed = self.state.get("closed_at", {}).get(underlying)
        if closed:
            closed_dt = datetime.fromisoformat(closed)
            if now - closed_dt < REOPEN_COOLDOWN:
                self.notes.append(
                    f"skip {underlying}: reopen cooldown after close")
                return False
        return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true",
                        help="run one management/opening cycle")
    parser.add_argument("--status", action="store_true",
                        help="print account and positions, send nothing")
    parser.add_argument("--flatten", action="store_true",
                        help="close every option position")
    parser.add_argument("--dry-run", action="store_true",
                        help="plan orders and print them, send nothing")
    args = parser.parse_args(argv)

    bot = Bot(dry_run=args.dry_run)
    if not re.fullmatch(r"[0-9a-f]{8}", bot.commit8 or ""):
        if args.dry_run:
            bot.commit8 = "00000000"
        else:
            print("RACE_COMMIT8 must be 8 hex characters", file=sys.stderr)
            return 2
    if not bot.api_key and not args.dry_run:
        print("PREDICTED_API_KEY is not set", file=sys.stderr)
        return 2
    try:
        if args.status:
            return bot.run_status()
        if args.flatten:
            return bot.run_flatten()
        return bot.run_once()
    except ApiError as exc:
        print(f"API error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
