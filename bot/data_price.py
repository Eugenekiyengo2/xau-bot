"""Price data (data path). Default provider: Twelve Data (free tier covers XAU/USD and
the intervals we need). Swap in any provider by reimplementing fetch_ohlcv().

Notes on the free tier: it allows a limited number of API credits per minute (8 at the
time of writing). We fetch 6 timeframes, so requests are paced and we only retry on
transport/rate-limit errors — never on a parsing bug, which would burn credits fast.
Spot gold often has NO volume field; that is normal and handled.
"""
from __future__ import annotations
import os
import time

import requests
import pandas as pd

# our timeframe -> Twelve Data interval. 3m is resampled from 1min (TD has no 3min).
TD_INTERVAL = {"1W": "1week", "1D": "1day", "4H": "4h", "30m": "30min", "15m": "15min", "3m": "1min"}
RESAMPLE = {"3m": "3min"}
OUTPUTSIZE = {"1W": 300, "1D": 400, "4H": 400, "30m": 400, "15m": 400, "3m": 400}

# seconds to wait between successive API calls, to stay under the per-minute credit cap
PACE_SECONDS = 9
_last_call_at = 0.0

# How long a timeframe's candles stay usable before they are worth re-downloading.
# A weekly bar does not change between two checks five minutes apart, so refetching
# it every run is pure waste; the 3-minute chart genuinely does move. Caching by
# timeframe is what makes frequent checking affordable on a free data plan.
CACHE_DIR = os.getenv("TF_CACHE_DIR", "tfcache")
CACHE_TTL_MIN = {"1W": 1440, "1D": 60, "4H": 60, "30m": 25, "15m": 12, "3m": 4}


# Bumped whenever cached candles become wrong rather than merely stale. v2 retires
# every file written before the timezone fix: those carry UTC+11 timestamps, and the
# weekly frame's TTL is 24h, so without this the bug would outlive the fix by a day.
CACHE_VERSION = "v2"


def _cache_file(symbol: str, tf: str) -> str:
    tag = symbol.replace("/", "").replace(" ", "").upper()
    return os.path.join(CACHE_DIR, f"{tag}_{tf}_{CACHE_VERSION}.csv")


def _from_cache(symbol: str, tf: str):
    """Return cached candles while they are still inside this timeframe's TTL."""
    path = _cache_file(symbol, tf)
    ttl = CACHE_TTL_MIN.get(tf, 10) * 60
    try:
        if not os.path.exists(path):
            return None
        age = time.time() - os.path.getmtime(path)
        if age > ttl:
            return None
        df = pd.read_csv(path, parse_dates=["datetime"])
        if df.empty:
            return None
        print(f"[data] {tf:>3}: {len(df)} bars (cached, {age/60:.0f}m old)")
        return df
    except Exception as e:  # noqa - a bad cache must never break a run
        print(f"[data] {tf} cache unreadable: {e}")
        return None


def _to_cache(symbol: str, tf: str, df: pd.DataFrame):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        df.to_csv(_cache_file(symbol, tf), index=False)
    except Exception as e:  # noqa
        print(f"[data] {tf} cache not written: {e}")


class RateLimited(Exception):
    pass


def _pace():
    """Space calls out so a free-tier per-minute credit cap is never hit."""
    global _last_call_at
    wait = PACE_SECONDS - (time.time() - _last_call_at)
    if wait > 0:
        time.sleep(wait)
    _last_call_at = time.time()


def fetch_ohlcv(tf: str, cfg) -> pd.DataFrame | None:
    """Fetch candles for one timeframe. Returns a DataFrame or None (never raises).

    Serves from cache while the timeframe's data is still current, which is what
    keeps a five-minute check cadence inside a free plan's daily call budget.
    """
    if getattr(cfg, "USE_TF_CACHE", True):
        cached = _from_cache(cfg.SYMBOL, tf)
        if cached is not None:
            return cached

    params = {
        "symbol": cfg.SYMBOL,                 # "XAU/USD"
        "interval": TD_INTERVAL[tf],
        "outputsize": OUTPUTSIZE[tf],
        "order": "ASC",
        "apikey": cfg.TWELVEDATA_API_KEY,
        "format": "JSON",
        # WITHOUT THIS, EVERY TIME-OF-DAY DECISION IN THE BOT IS WRONG.
        # Twelve Data defaults to the exchange's local timezone, which for these
        # symbols was resolving to UTC+11. The candles were fine; their labels were
        # eleven hours ahead. So at 07:00 UTC the engine read the last bar as 18:00,
        # in_killzone() compared 18 against 7-17 and refused, and sessions.py sliced
        # the "Asian range" out of the wrong candles. Measured across 440 production
        # observations: 204 confirmed setups were rejected by the clock alone.
        # Asking for UTC explicitly also immunises this against the exchange zone
        # shifting an hour at a DST boundary, which would move the window again
        # with nothing in the logs to say why.
        "timezone": "UTC",
    }
    rows = None
    for attempt in range(3):
        try:
            rows = _request(params)
            break
        except RateLimited as e:
            # the only error worth waiting out: pause past the minute boundary
            if attempt == 2:
                print(f"[data] {tf} rate-limited, giving up: {e}")
                return None
            print(f"[data] {tf} rate-limited, waiting 60s...")
            time.sleep(60)
        except requests.RequestException as e:
            if attempt == 2:
                print(f"[data] {tf} network error: {e}")
                return None
            time.sleep(3 * (attempt + 1))
        except Exception as e:  # noqa - a data/parse problem; retrying wastes credits
            print(f"[data] {tf} failed: {e}")
            return None

    if not rows:
        print(f"[data] {tf}: no candles returned")
        return None

    try:
        df = _to_frame(rows, tf)
    except Exception as e:  # noqa
        print(f"[data] {tf} could not be parsed: {e}")
        return None
    if getattr(cfg, "USE_TF_CACHE", True):
        _to_cache(cfg.SYMBOL, tf, df)
    return df


def _request(params: dict) -> list:
    _pace()
    resp = requests.get("https://api.twelvedata.com/time_series", params=params, timeout=30)
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"non-JSON response (HTTP {resp.status_code})")

    # Twelve Data reports problems in the body, not the status code
    if isinstance(data, dict) and data.get("status") == "error":
        msg = str(data.get("message", "twelvedata error"))
        if "credits" in msg.lower() or "rate limit" in msg.lower() or data.get("code") == 429:
            raise RateLimited(msg)
        raise RuntimeError(msg)
    if resp.status_code == 429:
        raise RateLimited(f"HTTP 429: {resp.text[:120]}")
    resp.raise_for_status()

    values = data.get("values") if isinstance(data, dict) else None
    if not values:
        raise RuntimeError(f"no 'values' in response: {str(data)[:160]}")
    return values


def _to_frame(rows: list, tf: str) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    for c in ("open", "high", "low", "close"):
        if c not in df.columns:
            raise RuntimeError(f"missing '{c}' column")
        df[c] = pd.to_numeric(df[c], errors="coerce")

    # Spot gold usually has no volume. Build the column safely either way.
    if "volume" in df.columns:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    else:
        df["volume"] = 0.0

    df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close", "datetime"])
    df = df.sort_values("datetime").reset_index(drop=True)

    if tf in RESAMPLE:
        df = _resample(df, RESAMPLE[tf])
    return df[["datetime", "open", "high", "low", "close", "volume"]]


def _resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    g = df.set_index("datetime").resample(rule)
    out = pd.DataFrame({
        "open": g["open"].first(),
        "high": g["high"].max(),
        "low": g["low"].min(),
        "close": g["close"].last(),
        "volume": g["volume"].sum(),
    }).dropna().reset_index()
    return out
