#!/usr/bin/env python3
"""
cornix_signal.py - build and validate Cornix free-text signals (Telegram / Discord signal channels).

Two modes:
  build     signal parameters (JSON file or command line) -> a signal text in the Cornix free-text format
            + a validation report + trade metrics (average entry, risk to the stop, reward per TP)
  validate  an existing signal text -> parsed values + validation report

Supported (Cornix Signal Posting docs):
  * up to 10 entry targets, up to 10 take-profit targets, exactly one stop
  * Regular or Breakout signals (breakout: at most 2 entries), entry zone (two prices), market entry
  * leverage: Isolated / Cross, 1x..125x; "Exchanges:" line
  * Trailing Configuration (the header "Trailing Configuration:" is required by Cornix):
      Entry: Percentage (x%)                      min 0.4 %
      Take-Profit: Percentage (x%)                min 0.4 %
      Stop: Breakeven - Trigger: Target (n) | Percent (x%)        (percent min 0.05 %)
      Stop: Moving Target - Trigger: Target (n)                   (target only)
      Stop: Moving 2 Target - Trigger: Target (n)                 (target only, n >= 2)
      Stop: Percent Below Highest (p%) - Trigger: Target (n) | Percent (x%)
      Stop: Percent Below Triggers (p%) - Trigger: Target (n) | Percent (x%)
  * amount / risk lines ("Amount per trade 5%", "Risk 1% of your portfolio"), default cap 20 %

Cornix also limits a channel to 7 published signals per minute.

Entry and take-profit RATIOS are not parsed from a free-text signal by Cornix; they are set in the
channel's group trading configuration. They are used here only for the metrics (average entry, reward).

Usage:
  python3 cornix_signal.py build --json signal.json
  python3 cornix_signal.py build --symbol SOLUSDT --entries 151.2,150.1,148.9 --stop 146.5 \\
      --tps 153,155,158 --leverage 5 --stop-trailing breakeven --trigger target:1
  python3 cornix_signal.py validate signal.txt

Exit code 0 = valid (warnings allowed), 1 = errors. Not financial advice.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

MAX_TARGETS = 10
MIN_TRAIL_ENTRY_TP = 0.4
MIN_BREAKEVEN_PCT = 0.05
STOP_TYPES = {
    "breakeven": "Breakeven",
    "moving_target": "Moving Target",
    "moving_2_target": "Moving 2 Target",
    "percent_below_highest": "Percent Below Highest",
    "percent_below_triggers": "Percent Below Triggers",
}
TARGET_ONLY = ("moving_target", "moving_2_target")
WITH_PERCENT = ("percent_below_highest", "percent_below_triggers")


# ======================================================
# MODEL
# ======================================================
def fmt_price(x):
    """Plain decimal, no exponent, no trailing zeros."""
    s = f"{x:.12f}".rstrip("0").rstrip(".")
    return s if s else "0"


def pct(v):
    """Percent as in the Cornix examples: 0.4, 0.05, 0.0 (never an exponent, zero as 0.0)."""
    v = float(v)
    return "0.0" if v == 0 else f"{v:.4f}".rstrip("0").rstrip(".")


def pair_of(symbol, style):
    s = symbol.strip().upper().replace("/", "").replace("#", "")
    if style == "raw":
        return s
    for q in ("USDT", "USDC", "BUSD", "USD", "BTC", "ETH"):
        if s.endswith(q) and len(s) > len(q):
            return f"{s[:-len(q)]}/{q}"
    return s


def parse_trigger(spec):
    """'target:1' | 'percent:0.6' | 'target(1)' | '0.6%' -> ('target', 1) / ('percent', 0.6)"""
    if spec is None or spec == "":
        return None
    s = str(spec).strip().lower().replace("(", ":").replace(")", "").replace(" ", "")
    if s.endswith("%"):
        return ("percent", float(s[:-1]))
    kind, _, val = s.partition(":")
    if kind in ("target", "tp", "t"):
        return ("target", int(float(val)))
    if kind in ("percent", "pct", "p"):
        return ("percent", float(val.rstrip("%")))
    raise ValueError(f"bad trigger '{spec}' (use target:N or percent:X)")


def normalize(p):
    """Fill defaults and derived fields. p: dict with the signal parameters."""
    s = dict(p)
    s["symbol"] = str(s.get("symbol", "")).strip().upper()
    s["entries"] = [float(x) for x in (s.get("entries") or [])]
    s["tps"] = [float(x) for x in (s.get("tps") or [])]
    s["stop"] = float(s["stop"]) if s.get("stop") not in (None, "") else None
    s["signal_type"] = str(s.get("signal_type") or "regular").lower()
    s["exchanges"] = s.get("exchanges") or "Bybit USDT"
    s["leverage"] = s.get("leverage")
    s["leverage_type"] = (s.get("leverage_type") or "isolated").lower()
    s["entry_zone"] = bool(s.get("entry_zone"))
    s["market_entry"] = bool(s.get("market_entry"))
    s["trail_entry"] = s.get("trail_entry")
    s["trail_tp"] = s.get("trail_tp")
    s["stop_trailing"] = (s.get("stop_trailing") or "").lower().replace("-", "_").replace(" ", "_") or None
    s["stop_trailing_pct"] = s.get("stop_trailing_pct")
    s["trigger"] = parse_trigger(s.get("trigger")) if not isinstance(s.get("trigger"), (tuple, list)) else \
        tuple(s.get("trigger"))
    s["entry_ratios"] = s.get("entry_ratios")
    s["tp_ratios"] = s.get("tp_ratios")
    s["side"] = (s.get("side") or "").lower() or None
    if not s["side"] and s["entries"] and s["stop"] is not None:
        s["side"] = "long" if s["stop"] < s["entries"][0] else "short"
    s["pair_style"] = s.get("pair_style") or "slash"
    return s


# ======================================================
# VALIDATION
# ======================================================
def validate(s):
    err, warn = [], []
    e, tps, stop, side = s["entries"], s["tps"], s["stop"], s["side"]
    sign = 1 if side == "long" else -1
    if not s["symbol"]:
        err.append("symbol is missing")
    if not e and not s["market_entry"]:
        err.append("no entry targets (or set market_entry)")
    if len(e) > MAX_TARGETS:
        err.append(f"{len(e)} entries: Cornix accepts at most {MAX_TARGETS}")
    if len(tps) > MAX_TARGETS:
        err.append(f"{len(tps)} take-profits: Cornix accepts at most {MAX_TARGETS}")
    if any(x <= 0 for x in e + tps) or (stop is not None and stop <= 0):
        err.append("all prices must be positive numbers (prices, not percentages)")
    if stop is None:
        warn.append("no stop-loss: the trade has no protection unless the follower's bot sets a default stop")
    if s["signal_type"] == "breakout" and len(e) > 2:
        err.append("a Breakout signal can have at most 2 entry prices")
    if s["entry_zone"] and len(e) != 2:
        err.append("an entry zone needs exactly 2 prices (low-high)")
    if s["leverage"] is not None:
        lev = float(s["leverage"])
        if not 1 <= lev <= 125:
            err.append(f"leverage {lev:g}x outside 1..125")
        elif lev > 25:
            warn.append(f"leverage {lev:g}x is high: a small move against the trade is a large loss")
        if s["leverage_type"] not in ("isolated", "cross"):
            err.append("leverage type must be Isolated or Cross")
    if e and stop is not None and side in ("long", "short"):
        if any(sign * (x - stop) <= 0 for x in e):
            err.append(f"stop {fmt_price(stop)} must be {'below' if sign > 0 else 'above'} every entry for a {side}")
        if not s["entry_zone"] and s["signal_type"] == "regular" and len(e) > 1:
            if any(sign * (b - a) > 0 for a, b in zip(e, e[1:])):
                warn.append(f"entries are not ordered against the trade ({'descending' if sign > 0 else 'ascending'} "
                            f"for a {side}): check E1..En")
            gaps = [abs(b / a - 1) * 100 for a, b in zip(e, e[1:])]
            if min(gaps) < 0.1:
                warn.append(f"two entries are only {min(gaps):.3f}% apart: they act as one order")
    if tps and e and side in ("long", "short"):
        if any(sign * (t - e[0]) <= 0 for t in tps):
            warn.append("a take-profit is not beyond E1: with 'Close trade on TP before entry' Cornix may close the "
                        "signal immediately")
        if any(sign * (b - a) < 0 for a, b in zip(tps, tps[1:])):
            warn.append("take-profits are not ordered in the trade direction (TP1 nearest)")
        if stop is not None and any(sign * (t - stop) <= 0 for t in tps):
            err.append("a take-profit is on the stop side")
    for name, v in (("Entry", s["trail_entry"]), ("Take-Profit", s["trail_tp"])):
        if v is not None and float(v) < MIN_TRAIL_ENTRY_TP:
            err.append(f"trailing {name} {float(v):g}% is below the Cornix minimum {MIN_TRAIL_ENTRY_TP}%")
    if s["trail_tp"] is not None and not tps:
        warn.append("trailing Take-Profit is set but there are no take-profit targets")
    st, trig = s["stop_trailing"], s["trigger"]
    if st:
        if st not in STOP_TYPES:
            err.append(f"unknown stop trailing '{st}' (use: {', '.join(STOP_TYPES)})")
        elif not trig:
            err.append(f"stop trailing {STOP_TYPES[st]} needs a trigger (target:N or percent:X)")
        else:
            kind, val = trig
            if st in TARGET_ONLY and kind != "target":
                err.append(f"{STOP_TYPES[st]} must use a Target trigger")
            if kind == "target":
                if val < 1:
                    err.append("trigger target must be 1 or more")
                if st == "moving_2_target" and val < 2:
                    err.append("Moving 2 Target needs trigger Target (2) or higher")
                if not tps:
                    err.append("a Target trigger needs take-profit targets")
                elif val > len(tps):
                    err.append(f"trigger Target ({val}) but only {len(tps)} take-profit target(s)")
            elif kind == "percent":
                if st == "breakeven" and val < MIN_BREAKEVEN_PCT:
                    err.append(f"Breakeven percent trigger {val:g}% is below the minimum {MIN_BREAKEVEN_PCT}%")
                if val < 0:
                    err.append("percent trigger must be >= 0")
            if st in WITH_PERCENT:
                p = s["stop_trailing_pct"]
                if p is None or float(p) <= 0:
                    err.append(f"{STOP_TYPES[st]} needs its trailing percent (e.g. 0.4)")
                elif float(p) < 0.1:
                    warn.append(f"trailing {float(p):g}% is very tight: wicks will close the trade early")
                elif kind == "percent" and val > 0 and float(p) >= val:
                    warn.append(f"trailing {float(p):g}% >= trigger {val:g}%: the stop can land below breakeven "
                                f"right after activation")
    if s["trail_tp"] is not None and st in WITH_PERCENT:
        warn.append("trailing Take-Profit and a percent trailing stop together: check that this is intended")
    for key in ("entry_ratios", "tp_ratios"):
        r = s.get(key)
        if r:
            n = len(e) if key == "entry_ratios" else len(tps)
            if len(r) != n:
                warn.append(f"{key}: {len(r)} values for {n} targets")
            if abs(sum(float(x) for x in r) - 100) > 0.5:
                warn.append(f"{key} sum to {sum(float(x) for x in r):g}%, not 100%")
    amt = s.get("amount_pct")
    if amt is not None and not 0 < float(amt) <= 20:
        warn.append(f"amount {float(amt):g}%: Cornix caps amount lines at 20% by default")
    return err, warn


# ======================================================
# BUILD TEXT
# ======================================================
def build_text(s):
    side_t = "Long" if s["side"] == "long" else "Short"
    L = [f"#{pair_of(s['symbol'], s['pair_style'])}", "", f"Exchanges: {s['exchanges']}",
         f"Signal Type: {'Breakout' if s['signal_type'] == 'breakout' else 'Regular'} ({side_t})"]
    if s["leverage"] is not None:
        L.append(f"Leverage: {s['leverage_type'].capitalize()} ({float(s['leverage']):g}X)")
    if s.get("amount_pct") is not None:
        L.append(f"Amount per trade {float(s['amount_pct']):g}%")
    if s.get("risk_pct") is not None:
        L.append(f"Risk {float(s['risk_pct']):g}% of your portfolio")
    L.append("")
    if s["market_entry"] and not s["entries"]:
        L += ["Buy at current price", ""]            # Cornix keyword for a market entry (both directions)
    elif s["entry_zone"]:
        lo, hi = sorted(s["entries"])
        L += [f"Entry Zone: {fmt_price(lo)}-{fmt_price(hi)}", ""]   # Cornix: "Entry zone: 100-200"
    else:
        L.append("Entry Targets:")
        L += [f"{i}) {fmt_price(x)}" for i, x in enumerate(s["entries"], 1)]
        L.append("")
    if s["tps"]:
        L.append("Take-Profit Targets:")
        L += [f"{i}) {fmt_price(x)}" for i, x in enumerate(s["tps"], 1)]
        L.append("")
    if s["stop"] is not None:
        L += ["Stop Targets:", f"1) {fmt_price(s['stop'])}", ""]
    tl = []
    if s["trail_entry"] is not None:
        tl.append(f"Entry: Percentage ({pct(s['trail_entry'])}%)")
    if s["trail_tp"] is not None:
        tl.append(f"Take-Profit: Percentage ({pct(s['trail_tp'])}%)")
    if s["stop_trailing"] in STOP_TYPES and s["trigger"]:
        name = STOP_TYPES[s["stop_trailing"]]
        if s["stop_trailing"] in WITH_PERCENT:
            name += f" ({pct(s['stop_trailing_pct'])}%)"
        kind, val = s["trigger"]
        trig = f"Target ({int(val)})" if kind == "target" else f"Percent ({pct(val)}%)"
        tl.append(f"Stop: {name} - Trigger: {trig}")
    if tl:
        L += ["Trailing Configuration:", ""] + tl
    return "\n".join(L).rstrip() + "\n"


# ======================================================
# METRICS
# ======================================================
def metrics(s, fee_pct=0.11):
    e, tps, stop, side = s["entries"], s["tps"], s["stop"], s["side"]
    if not e or side not in ("long", "short"):
        return []
    sign = 1 if side == "long" else -1
    r = s.get("entry_ratios") or [1] * len(e)
    r = (list(r) + [r[-1]] * len(e))[:len(e)]
    w = [float(x) / sum(float(y) for y in r) for x in r]
    avg = sum(p * x for p, x in zip(e, w))
    lev = float(s["leverage"]) if s.get("leverage") else 1.0
    out = [f"E1 {fmt_price(e[0])} | full-ladder average {fmt_price(avg)} "
           f"({'entry ratios ' + '/'.join(f'{float(x):g}' for x in r) if s.get('entry_ratios') else 'equal ratios'})"]
    if len(e) > 1:
        gaps = [abs(b / a - 1) * 100 for a, b in zip(e, e[1:])]
        out.append(f"entry gaps: {' / '.join(f'{g:.2f}%' for g in gaps)} (smallest {min(gaps):.2f}%), "
                   f"ladder width {abs(e[-1] / e[0] - 1) * 100:.2f}%")
    if stop is not None:
        risk_e1 = sign * (e[0] - stop) / e[0] * 100
        risk_avg = sign * (avg - stop) / avg * 100
        out.append(f"risk to the stop: from E1 {risk_e1:.2f}% | from the full average {risk_avg:.2f}% "
                   f"= {risk_avg * lev:.1f}% of margin at {lev:g}x (+ fees)")
        if risk_avg * lev >= 100:
            out.append(f"WARNING: at {lev:g}x the full-ladder stop is beyond liquidation (>= 100% of margin)")
    for i, t in enumerate(tps, 1):
        rw = sign * (t / avg - 1) * 100
        rr = f" | R:R 1:{rw / (sign * (avg - stop) / avg * 100):.2f}" if stop is not None and avg != stop else ""
        out.append(f"TP{i} {fmt_price(t)}: {rw:+.2f}% from the full average, {sign * (t / e[0] - 1) * 100:+.2f}% "
                   f"from E1{rr}")
    if s["stop_trailing"] in WITH_PERCENT and s["trigger"] and s["trigger"][0] == "percent":
        out.append(f"trailing stop: activates at {s['trigger'][1]:g}% from the average entry, then follows the best "
                   f"price at {float(s['stop_trailing_pct']):g}% (first possible exit ~"
                   f"{s['trigger'][1] - float(s['stop_trailing_pct']):.2f}% - fees {fee_pct:g}%)")
    return out


# ======================================================
# PARSE (validate mode)
# ======================================================
NUM = r"[0-9]+(?:\.[0-9]+)?[kK]?"


def to_num(t):
    t = t.strip()
    return float(t[:-1]) * 1000 if t[-1:] in "kK" else float(t)


def parse_text(text):
    s = {"entries": [], "tps": [], "stop": None, "raw_issues": []}
    if "—" in text or "–" in text:
        s["raw_issues"].append("long dash (– or —) found: Cornix needs a standard hyphen (-)")
    lines = [l.strip() for l in text.splitlines()]
    sec = None
    trailing = False
    for l in lines:
        low = l.lower()
        if not l:
            continue
        m = re.match(r"^#?\s*([A-Z0-9]+)\s*/?\s*(USDT|USDC|BUSD|USD|BTC|ETH)\b", l.lstrip("#").upper()) \
            if l.startswith("#") else None
        if m:
            s["symbol"] = m.group(1) + m.group(2)
            continue
        if low.startswith("exchanges"):
            s["exchanges"] = l.split(":", 1)[-1].strip()
            continue
        if low.startswith("signal type"):
            s["signal_type"] = "breakout" if "breakout" in low else "regular"
            if "long" in low:
                s["side"] = "long"
            elif "short" in low:
                s["side"] = "short"
            continue
        if low.startswith("leverage") or low.startswith("lev"):
            mm = re.search(r"(\d+(?:\.\d+)?)\s*x", low)
            if mm:
                s["leverage"] = float(mm.group(1))
            s["leverage_type"] = "cross" if "cross" in low else "isolated"
            continue
        if low.startswith("trailing configuration"):
            trailing, sec = True, None
            continue
        if trailing:
            mm = re.match(r"entry:\s*percentage\s*\(\s*(" + NUM + r")\s*%\s*\)", low)
            if mm:
                s["trail_entry"] = float(mm.group(1))
                continue
            mm = re.match(r"take-profit:\s*percentage\s*\(\s*(" + NUM + r")\s*%\s*\)", low)
            if mm:
                s["trail_tp"] = float(mm.group(1))
                continue
            mm = re.match(r"stop:\s*([a-z0-9 ]+?)\s*(?:\(\s*(" + NUM + r")\s*%\s*\))?\s*-\s*trigger:\s*"
                          r"(target|percent)\s*\(\s*(" + NUM + r")\s*%?\s*\)", low)
            if mm:
                name = mm.group(1).strip().replace(" ", "_").replace("2_target", "2_target")
                s["stop_trailing"] = name
                s["stop_trailing_pct"] = float(mm.group(2)) if mm.group(2) else None
                s["trigger"] = (mm.group(3), int(float(mm.group(4))) if mm.group(3) == "target" else float(mm.group(4)))
                continue
            if re.match(r"^(entry|take-profit|take profit|stop)\s*:", low):
                s["raw_issues"].append(f"trailing line not in the Cornix format: '{l}'")
                continue
            trailing = False                 # any other line ends the trailing block
            continue
        if re.match(r"^(entry zone|entry targets|entries|entry|buy)\b", low):
            sec = "entries"
            if "zone" in low:
                s["entry_zone"] = True
            if "current price" in low:
                s["market_entry"] = True
            rest = l.split(":", 1)[1] if ":" in l else ""
            s["entries"] += [to_num(x) for x in re.findall(NUM, rest)]
            continue
        if re.match(r"^(take-profit targets|take profit|targets?|tp\d*|sell)\b", low):
            sec = "tps"
            rest = l.split(":", 1)[1] if ":" in l else ""
            s["tps"] += [to_num(x) for x in re.findall(NUM, rest)]
            continue
        if re.match(r"^(stop targets|stop loss|stop|sl)\b", low):
            sec = "stop"
            rest = l.split(":", 1)[1] if ":" in l else ""
            vals = re.findall(NUM, rest)
            if vals:
                s["stop"] = to_num(vals[0])
            continue
        mm = re.match(r"^\d+\)\s*(" + NUM + r")(?:\s*-\s*(" + NUM + r"))?", l)
        if mm and sec:
            vals = [to_num(mm.group(1))] + ([to_num(mm.group(2))] if mm.group(2) else [])
            if sec == "entries":
                s["entries"] += vals
            elif sec == "tps":
                s["tps"] += vals
            elif sec == "stop":
                if s["stop"] is not None:
                    s["raw_issues"].append("more than one stop target: Cornix uses a single stop")
                s["stop"] = vals[0]
            continue
        if sec and re.fullmatch(NUM, l):
            v_ = to_num(l)
            if sec == "entries":
                s["entries"].append(v_)
            elif sec == "tps":
                s["tps"].append(v_)
            elif s["stop"] is None:
                s["stop"] = v_
            continue
        if sec in ("entries",) and re.fullmatch(NUM + r"\s*-\s*" + NUM, l):
            s["entries"] += [to_num(x) for x in re.findall(NUM, l)]
    return s


# ======================================================
# CLI
# ======================================================
def floats(v):
    return [float(x) for x in str(v).replace(";", ",").split(",") if x.strip()] if v else []


def report(s, err, warn, extra=()):
    out = []
    for m in metrics(s):
        out.append("  " + m)
    out.append("")
    out += [f"ERROR: {m}" for m in err] + [f"WARNING: {m}" for m in warn] + list(extra)
    out.append("RESULT: " + ("VALID" if not err else f"INVALID ({len(err)} error(s))")
               + (f", {len(warn)} warning(s)" if warn else ""))
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build a signal text")
    b.add_argument("--json", help="JSON file with the parameters (keys = the long option names, lists as arrays)")
    b.add_argument("--symbol")
    b.add_argument("--side", choices=["long", "short"], help="default: from the stop vs E1")
    b.add_argument("--entries", help="E1..En, comma separated (max 10)")
    b.add_argument("--tps", help="TP1..TPn, comma separated (max 10)")
    b.add_argument("--stop", type=float)
    b.add_argument("--signal-type", choices=["regular", "breakout"])
    b.add_argument("--entry-zone", action="store_true", help="two entries written as an entry zone low - high")
    b.add_argument("--market-entry", action="store_true", help="no entry prices: enter at the current price")
    b.add_argument("--exchanges", help='e.g. "Bybit USDT" (default) or "Binance Futures"')
    b.add_argument("--leverage", type=float)
    b.add_argument("--leverage-type", choices=["isolated", "cross"])
    b.add_argument("--amount-pct", type=float, help="adds 'Amount per trade X%%'")
    b.add_argument("--risk-pct", type=float, help="adds 'Risk X%% of your portfolio'")
    b.add_argument("--trail-entry", type=float, help="trailing entry %% (min 0.4)")
    b.add_argument("--trail-tp", type=float, help="trailing take-profit %% (min 0.4)")
    b.add_argument("--stop-trailing", choices=list(STOP_TYPES))
    b.add_argument("--stop-trailing-pct", type=float, help="percent for percent_below_highest / _triggers")
    b.add_argument("--trigger", help="target:N or percent:X")
    b.add_argument("--entry-ratios", help="for the metrics only, e.g. 40,30,30")
    b.add_argument("--tp-ratios", help="for the checks only, e.g. 50,25,25")
    b.add_argument("--pair-style", choices=["slash", "raw"], help="#BTC/USDT (default) or #BTCUSDT")
    b.add_argument("--out", help="write the signal text to this file")
    v = sub.add_parser("validate", help="check an existing signal text")
    v.add_argument("file", help="text file with the signal ('-' = stdin)")
    args = ap.parse_args()

    if args.cmd == "validate":
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        dash = "—" in text or "–" in text
        raw = parse_text(text.replace("—", "-").replace("–", "-"))   # parse as if fixed, report the dash
        issues = raw.pop("raw_issues")
        s = normalize(raw)
        err, warn = validate(s)
        if dash:
            err.insert(0, "long dash (– or —) found: Cornix needs a standard hyphen (-); lines with it are ignored")
        err = [m for m in issues if m.startswith("trailing line")] + err
        warn = [m for m in issues if not m.startswith("trailing line")] + warn
        print(f"parsed: {s['symbol'] or '?'} {s['side'] or '?'} | entries {len(s['entries'])} | TPs {len(s['tps'])} | "
              f"stop {fmt_price(s['stop']) if s['stop'] is not None else '-'} | leverage "
              f"{s['leverage'] if s['leverage'] is not None else '-'} | trailing stop {s['stop_trailing'] or '-'}")
        print(report(s, err, warn))
        sys.exit(1 if err else 0)

    p = {}
    if args.json:
        p.update(json.loads(Path(args.json).read_text(encoding="utf-8")))
    for k, val in vars(args).items():
        if k in ("cmd", "json", "out") or val in (None, False):
            continue
        if k in ("entries", "tps", "entry_ratios", "tp_ratios"):
            val = floats(val)
        p[k] = val
    for k in ("entries", "tps", "entry_ratios", "tp_ratios"):
        if isinstance(p.get(k), str):
            p[k] = floats(p[k])
    s = normalize(p)
    err, warn = validate(s)
    text = build_text(s)
    print(text)
    print("-" * 60)
    print(report(s, err, warn))
    if args.out and not err:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"[OUT] {args.out}")
    sys.exit(1 if err else 0)


if __name__ == "__main__":
    main()
