"""Forward-test journal: a permanent, hindsight-free record of every live signal.

Each actionable signal is written to a CSV when it fires. On later runs, any still-open
entry is checked against the price action that has happened since, and marked as a stop
or a target hit. Nothing here is retrospective — a row is written before the outcome is
known, which is exactly what makes the record trustworthy, and what a backtest can never
be.

After a few months, `python review.py` turns this into the only performance figure that
really counts: how the strategy did on live signals, in real time, with no hindsight.
"""
from __future__ import annotations
import os
from datetime import datetime, timezone

import pandas as pd

COLUMNS = ["id", "opened_utc", "dir", "entry", "stop", "tps", "risk",
           "conviction", "posture", "status", "hit", "closed_utc", "bars", "result_r", "best_r"]
OPEN = "open"

# Which columns hold words and which hold numbers. This has to be declared rather than
# inferred, because of a failure that cost a whole trading day:
#
#   A freshly opened row leaves `hit` and `closed_utc` empty. read_csv sees a column of
#   nothing but blanks and types it float64. Later, resolve() tries to write "1" into
#   `hit` to record that the first target was reached, and pandas 2.x refuses to put a
#   string in a float column — "Invalid value '' for dtype 'float64'". The whole journal
#   update is abandoned, so the position never advances: bars stays 0, best_r stays 0.0,
#   status stays open forever.
#
#   It could not show up until there was a signal to resolve. The first signal in 527
#   runs produced the first crash, on every run thereafter.
TEXT_COLS = ("id", "opened_utc", "dir", "tps", "posture", "status", "hit", "closed_utc")
NUM_COLS = ("entry", "stop", "risk", "conviction", "bars", "result_r", "best_r")


def load(path: str) -> pd.DataFrame:
    if os.path.exists(path):
        try:
            # dtype=str + keep_default_na=False: every cell arrives as text, so no
            # column is ever silently typed from blanks alone. Numbers are converted
            # back deliberately below.
            df = pd.read_csv(path, dtype=str, keep_default_na=False)
            for c in COLUMNS:
                if c not in df.columns:
                    df[c] = ""
            df = df[COLUMNS]
            for c in TEXT_COLS:
                df[c] = df[c].fillna("").astype(object)
            for c in NUM_COLS:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            # bars and best_r are counters, so a blank means zero, not unknown.
            # result_r stays NaN when blank, because "no result yet" is not a result.
            for c in ("bars", "best_r"):
                df[c] = df[c].fillna(0.0)
            return df
        except Exception as e:  # noqa
            print(f"[journal] could not read {path}: {e}")
    return pd.DataFrame(columns=COLUMNS)


def save(df: pd.DataFrame, path: str):
    df.to_csv(path, index=False)


def append_signal(df: pd.DataFrame, sig, now: datetime | None = None) -> tuple[pd.DataFrame, bool]:
    """Record a new LONG/SHORT. Returns (frame, added?). Duplicates are not re-recorded."""
    if sig.bias not in ("LONG", "SHORT") or sig.entry is None or not sig.tps:
        return df, False
    now = now or datetime.now(timezone.utc)
    sig_id = f"{now:%Y%m%dT%H%M}-{sig.bias}-{sig.entry}"
    if not df.empty and (df["id"].astype(str) == sig_id).any():
        return df, False
    # don't stack a second entry while one is still running
    if not df.empty and (df["status"].astype(str) == OPEN).any():
        return df, False

    row = {
        "id": sig_id, "opened_utc": now.isoformat(timespec="seconds"), "dir": sig.bias,
        "entry": sig.entry, "stop": sig.stop,
        "tps": "|".join(str(t) for t in sig.tps),
        "risk": sig.risk, "conviction": sig.conviction,
        "posture": sig.posture, "status": OPEN, "hit": "", "closed_utc": "",
        "bars": 0, "result_r": "", "best_r": 0.0,
    }
    return pd.concat([df, pd.DataFrame([row])], ignore_index=True), True


def _num(v, default: float = 0.0) -> float:
    """A number from a cell that may be blank, NaN or text. `float(x or 0.0)` is not
    enough: NaN is truthy, so it survives the `or` and then poisons every comparison
    it touches, silently freezing a counter instead of raising."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if f != f else f          # f != f is only true for NaN


def resolve(df: pd.DataFrame, candles: pd.DataFrame, cost_r: float = 0.05) -> tuple[pd.DataFrame, list]:
    """Walk open entries forward through candles that printed after they opened."""
    if df.empty or candles is None or candles.empty:
        return df, []
    closed = []
    for i, row in df.iterrows():
        if str(row.get("status")) != OPEN:
            continue
        try:
            opened = pd.Timestamp(row["opened_utc"]).tz_localize(None)
        except Exception:  # noqa
            continue
        later = candles[candles["datetime"] > opened]
        if later.empty:
            continue

        long = row["dir"] == "LONG"
        entry, stop, risk = float(row["entry"]), float(row["stop"]), float(row["risk"])
        tps = [float(x) for x in str(row["tps"]).split("|") if x not in ("", "nan")]
        if not tps:
            continue
        hit = [int(h) for h in str(row.get("hit") or "").split("|") if h.strip().isdigit()]
        best = _num(row.get("best_r"))        # NaN is falsy-looking but passes `or`
        status, closed_at = OPEN, None

        for _, bar in later.iterrows():
            hi, lo = float(bar["high"]), float(bar["low"])
            fav = (hi - entry) if long else (entry - lo)
            best = max(best, fav / risk if risk else 0.0)
            for n, tp in enumerate(tps, start=1):
                if (hi >= tp if long else lo <= tp) and n not in hit:
                    hit.append(n)
            stopped = lo <= stop if long else hi >= stop
            if stopped:                      # conservative: stop wins a tied bar
                status, closed_at = "stop", bar["datetime"]
                break
            if len(tps) in hit:                 # final target reached
                status, closed_at = f"tp{len(tps)}", bar["datetime"]
                break

        df.at[i, "hit"] = "|".join(str(h) for h in sorted(hit))
        df.at[i, "best_r"] = round(best, 2)
        # `later` is every candle since the row opened, recounted from scratch on each
        # run, so this is an assignment and not an increment. Adding it each time made
        # bars grow quadratically — 38, then 77, then 117 — for one afternoon's trade.
        df.at[i, "bars"] = len(later)
        if status != OPEN:
            df.at[i, "status"] = status
            df.at[i, "closed_utc"] = str(closed_at)
            df.at[i, "result_r"] = round(_scaled_r(hit, tps, entry, risk, cost_r), 2)
            closed.append({"id": row["id"], "dir": row["dir"], "status": status,
                           "result_r": df.at[i, "result_r"]})
    return df, closed


def _scaled_r(hit: list, tps: list, entry: float, risk: float, cost_r: float) -> float:
    """Scale out across however many targets the ladder has. Anything not banked by a
    target is assumed to come off at breakeven, since the stop moves up after TP1."""
    if not hit:
        return -1.0 - cost_r
    from .engine import tp_weights
    w = tp_weights(len(tps))
    r = sum(w[n - 1] * (abs(tps[n - 1] - entry) / risk) for n in hit if n <= len(tps))
    return r - cost_r


def summary(df: pd.DataFrame) -> str:
    if df.empty:
        return "No signals recorded yet."
    done = df[df["status"].astype(str) != OPEN]
    openn = len(df) - len(done)
    out = [f"Signals recorded: {len(df)}   resolved: {len(done)}   open: {openn}"]
    if done.empty:
        return "\n".join(out) + "\nNothing has resolved yet — nothing can be concluded."
    rs = pd.to_numeric(done["result_r"], errors="coerce").dropna()
    if rs.empty:
        return "\n".join(out)
    wins = (rs > 0).sum()
    out.append(f"Win rate: {100*wins/len(rs):.1f}%   total {rs.sum():+.2f}R   "
               f"average {rs.mean():+.2f}R")
    if len(rs) >= 2:
        se = rs.std(ddof=1) / (len(rs) ** 0.5)
        out.append(f"95% confidence range for average R: "
                   f"{rs.mean()-2*se:+.2f} to {rs.mean()+2*se:+.2f}")
    if len(rs) < 30:
        out.append(f"NOT YET MEANINGFUL — {len(rs)} resolved trades. Needs 30+.")
    return "\n".join(out)
