#!/usr/bin/env python3
"""4-sigma daily Bollinger mean-reversion paper line (long only, no leverage).

Separate paper line. It does not touch any other line in this repo.

RULE (fixed once, never tuned):
  Universe : USDT perpetual futures listed on BOTH MEXC and Bitget (liquidity screen).
  Bars     : completed UTC daily candles. MEXC prices; Bitget where MEXC has no contract.
  Band     : the 20 closes ENDING THE DAY BEFORE the day being judged
             (mean m, population sd s). The day's own close is never inside its own band.
  Entry    : at that day's close, if close < m - 4*s, long, $5 notional, no leverage, no stop.
  Exit     : at the close of the first day whose close > m (same 20-day window), or at day 10.
  Caps     : 4 slots of $5 on a $20 account, at most one new entry per day.
  Costs    : 0.12% round trip on the $5 notional (MEXC taker is 0.01%/side, so conservative).

Files written by this line only:
  bollinger4d_state.json     account state; survives restarts; idempotent per bar
  bollinger4d_trades.csv     every closed trade, append only
  bollinger4d_signals.csv    every signal seen each day, with the action taken
  bollinger4d_report.md      human readable report, rewritten each run

Usage:
  python bollinger4d.py                 run one step against live data
  python bollinger4d.py --init          start clean: set last_bar to the newest completed bar
  python bollinger4d.py --replay 1500   replay N calendar days, print stats, write nothing
  python bollinger4d.py --universe      print universe counts and exit
"""

import csv
import json
import os
import statistics
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(ROOT, "bollinger4d_state.json")
TRADES_PATH = os.path.join(ROOT, "bollinger4d_trades.csv")
SIGNALS_PATH = os.path.join(ROOT, "bollinger4d_signals.csv")
REPORT_PATH = os.path.join(ROOT, "bollinger4d_report.md")
EVENTS_PATH = os.path.join(ROOT, "bollinger4d_events.json")

LINE = "bollinger4d"
START_EQUITY = 20.0
SLOTS = 4
SLOT_NOTIONAL = 5.0
FEE_ROUND_TRIP = 0.0012
LOOKBACK = 20
SD_MULT = 4.0
MAX_HOLD_DAYS = 10
UA = "momen-paper-line/1.0"

MEXC_DETAIL = "https://contract.mexc.com/api/v1/contract/detail"
MEXC_KLINE = "https://contract.mexc.com/api/v1/contract/kline/{sym}?interval=Day1"
BITGET_CONTRACTS = "https://api.bitget.com/api/v2/mix/market/contracts?productType=usdt-futures"
BITGET_CANDLES = (
    "https://api.bitget.com/api/v2/mix/market/candles"
    "?symbol={sym}&productType=usdt-futures&granularity=1D&limit=200"
)


# ------------------------------------------------------------------------------ http
def get_json(url, tries=3, timeout=25):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i < tries - 1:
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET failed {url}: {last}")


# -------------------------------------------------------------------------- universe
def mexc_coins():
    data = get_json(MEXC_DETAIL).get("data") or []
    out = set()
    for c in data:
        if c.get("quoteCoin") != "USDT" or c.get("settleCoin") != "USDT":
            continue
        if str(c.get("state", 0)) not in ("0", ""):
            continue
        out.add(c["baseCoin"])
    return out


def bitget_coins():
    data = get_json(BITGET_CONTRACTS).get("data") or []
    out = set()
    for c in data:
        sym = c.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        if c.get("symbolStatus") not in (None, "normal"):
            continue
        out.add(sym[: -len("USDT")])
    return out


def universe():
    """USDT perps listed on both venues; falls back to the union if one list fails."""
    mexc, bitget = set(), set()
    try:
        mexc = mexc_coins()
    except Exception as exc:  # noqa: BLE001
        print(f"WARN mexc universe failed: {exc}", file=sys.stderr)
    try:
        bitget = bitget_coins()
    except Exception as exc:  # noqa: BLE001
        print(f"WARN bitget universe failed: {exc}", file=sys.stderr)
    both = mexc & bitget
    if both:
        return sorted(both), mexc, bitget
    return sorted(mexc | bitget), mexc, bitget


# ------------------------------------------------------------------------------ bars
def _today():
    return datetime.now(timezone.utc).date()


def mexc_bars(coin):
    d = get_json(MEXC_KLINE.format(sym=f"{coin}_USDT")).get("data") or {}
    bars = []
    for ts, close in zip(d.get("time") or [], d.get("close") or []):
        if not close:
            continue
        bars.append((datetime.fromtimestamp(int(ts), tz=timezone.utc).date(), float(close)))
    bars.sort()
    today = _today()
    return [b for b in bars if b[0] < today]


def bitget_bars(coin):
    d = get_json(BITGET_CANDLES.format(sym=f"{coin}USDT")).get("data") or []
    bars = []
    for row in d:
        bars.append(
            (
                datetime.fromtimestamp(int(row[0]) / 1000, tz=timezone.utc).date(),
                float(row[4]),
            )
        )
    bars.sort()
    today = _today()
    return [b for b in bars if b[0] < today]


def bars_for(coin, on_mexc):
    if on_mexc:
        try:
            bars = mexc_bars(coin)
            if len(bars) >= LOOKBACK + 1:
                return "mexc", bars
        except Exception:  # noqa: BLE001 - fall through to Bitget
            pass
    return "bitget", bitget_bars(coin)


def load_bars(coins, mexc_set):
    out = {}

    def one(coin):
        try:
            return coin, bars_for(coin, coin in mexc_set)
        except Exception as exc:  # noqa: BLE001 - one bad coin must not stop the run
            print(f"WARN bars {coin}: {exc}", file=sys.stderr)
            return coin, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        for coin, res in pool.map(one, coins):
            if res and len(res[1]) >= LOOKBACK + 1:
                out[coin] = {"source": res[0], "bars": res[1]}
    return out


# ---------------------------------------------------------------------------- engine
def band_excl(bars, k):
    """Mean and population sd of the 20 closes ending the day BEFORE index k."""
    if k < LOOKBACK:
        return None
    window = [c for _, c in bars[k - LOOKBACK : k]]
    return sum(window) / LOOKBACK, statistics.pstdev(window)


def index_by_date(bars):
    return {d: k for k, (d, _) in enumerate(bars)}


def step_day(state, data, idx, day):
    """Advance the account by one completed bar. Returns events for reporting."""
    events = {"closed": [], "opened": [], "signals": []}

    # 1) exits first, so a slot can free up and be used the same day
    for pos in list(state["open"]):
        coin = pos["coin"]
        info = data.get(coin)
        k = idx[coin].get(day)
        if info is None or k is None:
            continue
        bd = band_excl(info["bars"], k)
        if bd is None:
            continue
        mean, _sd = bd
        close = info["bars"][k][1]
        held = k - pos["entry_index"]
        reason = None
        if close > mean:
            reason = "mean"
        elif held >= MAX_HOLD_DAYS:
            reason = "day10"
        if reason:
            pnl_pct = close / pos["entry_price"] - 1.0 - FEE_ROUND_TRIP
            trade = {
                "coin": coin,
                "entry_date": pos["entry_date"],
                "entry_price": pos["entry_price"],
                "exit_date": day.isoformat(),
                "exit_price": close,
                "days_held": held,
                "pnl_usd": round(SLOT_NOTIONAL * pnl_pct, 4),
                "pnl_pct": round(pnl_pct * 100, 3),
                "exit_reason": reason,
                "source": pos.get("source", ""),
            }
            state["open"].remove(pos)
            state["closed"].append(trade)
            state["realized_pnl"] = round(state["realized_pnl"] + trade["pnl_usd"], 6)
            events["closed"].append(trade)

    # 2) one new entry per day, deepest z first, only into a free slot
    open_coins = {p["coin"] for p in state["open"]}
    cands = []
    for coin, info in data.items():
        k = idx[coin].get(day)
        if k is None:
            continue
        bd = band_excl(info["bars"], k)
        if bd is None:
            continue
        mean, sd = bd
        if sd <= 0:
            continue
        close = info["bars"][k][1]
        if close < mean - SD_MULT * sd:
            cands.append(
                {
                    "coin": coin,
                    "k": k,
                    "close": close,
                    "mean": mean,
                    "sd": sd,
                    "z": (close - mean) / sd,
                    "source": info["source"],
                }
            )
    cands.sort(key=lambda s: s["z"])

    picked = None
    for sig in cands:
        if sig["coin"] in open_coins:
            action = "skipped_already_open"
        elif len(state["open"]) >= SLOTS:
            action = "skipped_no_slot"
        elif picked is not None:
            action = "skipped_one_per_day"
        else:
            picked = sig
            action = "entered"
        events["signals"].append({**sig, "action": action, "day": day.isoformat()})

    if picked:
        state["open"].append(
            {
                "coin": picked["coin"],
                "entry_date": day.isoformat(),
                "entry_index": picked["k"],
                "entry_price": picked["close"],
                "z": round(picked["z"], 3),
                "notional": SLOT_NOTIONAL,
                "source": picked["source"],
            }
        )
        events["opened"].append(picked)

    if events["signals"]:
        append_csv(
            SIGNALS_PATH,
            ["date", "coin", "close", "mean", "sd", "z", "action", "source"],
            [
                [
                    s["day"],
                    s["coin"],
                    s["close"],
                    round(s["mean"], 10),
                    round(s["sd"], 10),
                    round(s["z"], 3),
                    s["action"],
                    s["source"],
                ]
                for s in events["signals"]
            ],
        )
    for t in events["closed"]:
        append_csv(TRADES_PATH, list(t.keys()), [list(t.values())])

    state["last_bar"] = day.isoformat()
    return events


def stats(state):
    closed = state["closed"]
    n = len(closed)
    wins = sum(1 for t in closed if t["pnl_usd"] > 0)
    pcts = [t["pnl_pct"] for t in closed]
    equity = START_EQUITY
    peak, max_dd = START_EQUITY, 0.0
    for t in closed:
        equity += t["pnl_usd"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "trades": n,
        "wins": wins,
        "losses": n - wins,
        "win_rate": round(100.0 * wins / n, 1) if n else 0.0,
        "avg_pct": round(sum(pcts) / n, 3) if n else 0.0,
        "median_pct": round(statistics.median(pcts), 3) if n else 0.0,
        "equity": round(equity, 4),
        "pnl_usd": round(equity - START_EQUITY, 4),
        "max_drawdown_usd": round(max_dd, 4),
    }


# ----------------------------------------------------------------------------- files
def append_csv(path, header, rows):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(header)
        w.writerows(rows)


def fresh_state():
    return {
        "line": LINE,
        "version": 2,
        "started_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "start_equity": START_EQUITY,
        "slots": SLOTS,
        "slot_notional": SLOT_NOTIONAL,
        "fee_round_trip": FEE_ROUND_TRIP,
        "rule": (
            "entry: close < mean20 - 4*sd20 of the 20 closes ending the previous day; "
            "exit: close > that mean, or day 10; long only, no leverage, no stop; "
            "4 slots x $5, max 1 new entry/day"
        ),
        "last_bar": None,
        "realized_pnl": 0.0,
        "open": [],
        "closed": [],
    }


def load_state():
    if not os.path.exists(STATE_PATH):
        return fresh_state()
    with open(STATE_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=False)
        fh.write("\n")
    os.replace(tmp, STATE_PATH)


def write_report(state, events, data, day, note=""):
    st = stats(state)
    closed = state["closed"]
    L = []
    L.append("# 4-sigma daily Bollinger paper line")
    L.append("")
    L.append(
        "Separate paper line. Long only, no leverage, no stop. $20 account, 4 slots of $5, "
        "at most one new entry per day. Fees 0.12% round trip."
    )
    L.append("")
    L.append("- **Entry:** on a completed daily close, buy when `close < mean20 - 4*sd20`, "
             "where mean and sd are taken over the 20 closes ending the *previous* day.")
    L.append("- **Exit:** at the close of the first day whose close > that same mean20, "
             "or at day 10, whichever comes first.")
    L.append("- **Universe:** USDT perpetuals listed on both MEXC and Bitget "
             f"({len(data)} coins had enough daily history at the last run). "
             "MEXC prices, Bitget where MEXC has no contract.")
    L.append(f"- **Last completed bar processed:** {state['last_bar']}")
    L.append(f"- **Started:** {state['started_utc']}")
    L.append("")
    L.append("## Bottom line")
    L.append("")
    L.append(f"- Equity: **${st['equity']:.2f}** (start ${START_EQUITY:.2f}, {st['pnl_usd']:+.2f})")
    L.append(f"- Closed trades: {st['trades']} ({st['wins']}W / {st['losses']}L, "
             f"win rate {st['win_rate']}%)")
    L.append(f"- Average per trade: {st['avg_pct']:+.2f}% · median {st['median_pct']:+.2f}%")
    L.append(f"- Max drawdown so far: ${st['max_drawdown_usd']:.2f}")
    L.append(f"- Open now: {len(state['open'])}/{SLOTS} slots")
    L.append("")
    if note:
        L.append(note)
        L.append("")
    if state["open"]:
        L.append("## Open positions")
        L.append("")
        L.append("| coin | entered | entry price | z at entry | source |")
        L.append("|---|---|---|---|---|")
        for p in state["open"]:
            L.append(f"| {p['coin']} | {p['entry_date']} | {p['entry_price']:.8g} | "
                     f"{p.get('z', 0):.2f} | {p.get('source', '')} |")
        L.append("")
    L.append("## Closed trades (newest last)")
    L.append("")
    if closed:
        L.append("| # | coin | entry | exit | days | entry px | exit px | P&L | reason |")
        L.append("|---|---|---|---|---|---|---|---|---|")
        start = max(1, len(closed) - 39)
        for i, t in enumerate(closed[-40:], start=start):
            L.append(
                f"| {i} | {t['coin']} | {t['entry_date']} | {t['exit_date']} | {t['days_held']} | "
                f"{t['entry_price']:.8g} | {t['exit_price']:.8g} | "
                f"${t['pnl_usd']:+.2f} ({t['pnl_pct']:+.2f}%) | {t['exit_reason']} |"
            )
    else:
        L.append("_No closed trades yet._")
    L.append("")
    L.append("## This run")
    L.append("")
    L.append(f"- Bar: {day}")
    L.append(f"- Signals seen: {len(events['signals'])}")
    if events["opened"]:
        for o in events["opened"]:
            L.append(f"- Opened {o['coin']} at {o['close']:.8g} (z {o['z']:.2f})")
    else:
        L.append("- Opened: none")
    if events["closed"]:
        for c in events["closed"]:
            L.append(f"- Closed {c['coin']}: {c['pnl_pct']:+.2f}% (${c['pnl_usd']:+.2f}), {c['exit_reason']}")
    else:
        L.append("- Closed: none")
    L.append("")
    L.append("_Paper only. No orders are sent anywhere; prices are public exchange data._")
    L.append("")
    with open(REPORT_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L))


def write_events(state, events, day):
    """Small machine-readable digest of this run, for the daily notification."""
    st = stats(state)
    payload = {
        "line": LINE,
        "bar": day.isoformat(),
        "run_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "closed": events.get("closed", []),
        "opened": [
            {"coin": o["coin"], "price": o["close"], "z": round(o["z"], 2), "source": o["source"]}
            for o in events.get("opened", [])
        ],
        "signals": len(events.get("signals", [])),
        "open_now": [{"coin": p["coin"], "entry_date": p["entry_date"],
                      "entry_price": p["entry_price"], "z": p.get("z", 0)} for p in state["open"]],
        "totals": st,
    }
    with open(EVENTS_PATH, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1)
        fh.write("\n")


# ------------------------------------------------------------------------------ main
def prepare():
    coins, mexc_set, _bitget_set = universe()
    if not coins:
        raise SystemExit("no coins from either venue")
    data = load_bars(coins, mexc_set)
    if len(data) < 20:
        raise SystemExit(f"too few coins with data ({len(data)})")
    idx = {c: index_by_date(i["bars"]) for c, i in data.items()}
    return data, idx


def init():
    data, _idx = prepare()
    latest = max(max(d for d, _ in i["bars"]) for i in data.values())
    state = fresh_state()
    state["last_bar"] = latest.isoformat()
    save_state(state)
    write_report(state, {"closed": [], "opened": [], "signals": []}, data, latest,
                 note=f"Initialised on {latest}: no historical entries are back-filled. "
                      "The first decision is made on the next daily close.")
    print(f"initialised at {latest} with {len(data)} coins")


def run_once():
    data, idx = prepare()
    state = load_state()
    latest = max(max(d for d, _ in i["bars"]) for i in data.values())
    if state["last_bar"] is None:
        state["last_bar"] = latest.isoformat()
        save_state(state)
    start = datetime.strptime(state["last_bar"], "%Y-%m-%d").date() + timedelta(days=1)
    cal = sorted({d for i in data.values() for d, _ in i["bars"]})
    todo = [d for d in cal if start <= d <= latest]
    events = {"closed": [], "opened": [], "signals": []}
    if not todo:
        print(f"nothing new: last_bar={state['last_bar']} latest={latest}")
        write_report(state, events, data, latest)
        write_events(state, events, latest)
        save_state(state)
        return state, events, data, latest
    for day in todo:
        ev = step_day(state, data, idx, day)
        for k in events:
            events[k].extend(ev[k])
        print(f"{day}: signals={len(ev['signals'])} opened={len(ev['opened'])} closed={len(ev['closed'])}")
    save_state(state)
    write_report(state, events, data, todo[-1])
    write_events(state, events, todo[-1])
    print(json.dumps(stats(state), indent=1))
    return state, events, data, todo[-1]


def replay(days):
    data, idx = prepare()
    cal = sorted({d for i in data.values() for d, _ in i["bars"]})[-days:]
    state = fresh_state()
    for day in cal:
        step_day(state, data, idx, day)
    last = cal[-1]
    for pos in list(state["open"]):
        info = data[pos["coin"]]
        closes = [c for d, c in info["bars"] if d <= last]
        if not closes:
            continue
        pnl_pct = closes[-1] / pos["entry_price"] - 1.0 - FEE_ROUND_TRIP
        state["closed"].append({
            "coin": pos["coin"], "entry_date": pos["entry_date"], "entry_price": pos["entry_price"],
            "exit_date": last.isoformat(), "exit_price": closes[-1],
            "days_held": (last - datetime.strptime(pos["entry_date"], "%Y-%m-%d").date()).days,
            "pnl_usd": round(SLOT_NOTIONAL * pnl_pct, 4), "pnl_pct": round(pnl_pct * 100, 3),
            "exit_reason": "replay_end", "source": pos.get("source", ""),
        })
    state["open"] = []
    print(json.dumps({"bars": [cal[0].isoformat(), last.isoformat()], "coins": len(data),
                      **stats(state)}, indent=1))


def main(argv):
    if "--universe" in argv:
        coins, mexc, bitget = universe()
        print(json.dumps({"used": len(coins), "mexc": len(mexc), "bitget": len(bitget),
                          "both": len(mexc & bitget)}, indent=1))
        return
    if "--init" in argv:
        init()
        return
    if "--replay" in argv:
        replay(int(argv[argv.index("--replay") + 1]))
        return
    run_once()


if __name__ == "__main__":
    main(sys.argv[1:])
