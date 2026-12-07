#!/usr/bin/env python3
"""
autotrader.py - let an AI agent trade through Cornix: trade idea (JSON) -> checked Cornix signal -> your Telegram
channel -> Cornix executes it on your exchange account. Cornix replies in the channel are read back into a journal.

The agent decides WHAT to trade (its own analysis, ideas found on TradingView / YouTube / news - its choice).
This script decides WHETHER it may be sent: format check (cornix_signal.py) + hard limits from config.json that the
agent cannot talk its way around (stop required, max leverage, max signals per day, max open trades, cooldown per
symbol, allowed / blocked symbols, kill switch).

Commands:
  check   TRADE.json              build the signal text, run the format check and the limits; nothing is sent
  send    TRADE.json [--confirmed]  same checks, then send according to config "mode":
                                    dry-run     never sends (prints what would be sent)
                                    confirm     sends only with --confirmed (after the HUMAN approved this signal)
                                    autonomous  sends without confirmation
  sync                            read new Telegram updates, attach Cornix replies (entries filled, take-profits,
                                  stop, close, cancel, profit / loss %) to the trades in the journal
  status                          kill switch, today's signals, open trades, closed trades and their results
  journal [--last N]              print the last N journal records
  stop / resume                   kill switch: block / allow sending

Secrets: the bot token is read ONLY from the environment variable TELEGRAM_BOT_TOKEN and is never written to a file
or printed. The channel: TELEGRAM_CHAT_ID (or "chat_id" in config.json), e.g. @my_channel or -100123456789.

Data folder (config.json, trades.jsonl, state.json): --home, else AUTOTRADER_HOME, else ./autotrader_data.

Not financial advice. Leveraged trading can lose part or all of the money on the account.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cornix_signal as CS  # noqa: E402

DEFAULT_CONFIG = {
    "mode": "confirm",                 # dry-run | confirm | autonomous
    "chat_id": "",                     # or env TELEGRAM_CHAT_ID
    "exchanges": "Bybit USDT",         # the "Exchanges:" line of the signal
    "max_leverage": 10,
    "leverage_type": "isolated",       # isolated | cross | any
    "max_stop_distance_pct": 15.0,     # stop distance from E1 (or from reference_price for a market entry)
    "min_stop_distance_pct": 0.3,
    "max_risk_pct_line": 2.0,          # cap for an optional "Risk X% of your portfolio" line
    "max_signals_per_day": 5,          # UTC day
    "max_open_trades": 3,
    "symbol_cooldown_hours": 12,       # no new signal on a symbol this soon after the previous one
    "min_seconds_between_signals": 15, # Cornix accepts at most 7 signals per minute per channel
    "allowed_symbols": [],             # empty = any symbol
    "blocked_symbols": [],
    "allow_long": True,
    "allow_short": True,
    "require_rationale": True,
    "min_rationale_chars": 40,
    "assume_closed_after_hours": 168,  # an open trade without any Cornix reply for this long stops counting as open
}
MODES = ("dry-run", "confirm", "autonomous")
FINAL = ("closed",)
TRADE_ID_RE = re.compile(r"AI trade id:\s*([A-Za-z0-9]{6,16})")


# ======================================================
# FILES
# ======================================================
def home_dir(arg):
    return Path(arg or os.environ.get("AUTOTRADER_HOME") or "autotrader_data").expanduser().resolve()


def load_config(home):
    path = home / "config.json"
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        user = json.loads(path.read_text(encoding="utf-8"))
        unknown = sorted(set(user) - set(DEFAULT_CONFIG))
        if unknown:
            raise SystemExit(f"config.json: unknown keys {unknown}")
        cfg.update(user)
    if cfg["mode"] not in MODES:
        raise SystemExit(f"config.json: mode must be one of {MODES}")
    return cfg


def load_state(home):
    p = home / "state.json"
    st = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    st.setdefault("stopped", False)
    st.setdefault("offset", 0)
    return st


def save_state(home, st):
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / "state.json.tmp"
    tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
    tmp.replace(home / "state.json")


def load_journal(home):
    p = home / "trades.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def save_journal(home, rows):
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / "trades.jsonl.tmp"
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    tmp.replace(home / "trades.jsonl")


def now_utc():
    return datetime.now(timezone.utc)


def parse_ts(s):
    return datetime.fromisoformat(s)


# ======================================================
# TELEGRAM
# ======================================================
def token():
    t = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not t:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set (export it in the shell; never put it in a file you share)")
    return t


def chat_id(cfg):
    c = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or str(cfg.get("chat_id") or "").strip()
    if not c:
        raise SystemExit("no channel: set TELEGRAM_CHAT_ID or chat_id in config.json (e.g. @my_channel)")
    return c


def tg_call(method, payload, timeout=40):
    """Telegram Bot API call. Errors never include the token."""
    url = f"https://api.telegram.org/bot{token()}/{method}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode())
        except Exception:
            raise SystemExit(f"Telegram {method}: HTTP {e.code}")
    except urllib.error.URLError as e:
        raise SystemExit(f"Telegram {method}: cannot reach api.telegram.org ({e.reason}). Does this environment "
                         f"have internet access?")
    if not data.get("ok"):
        raise SystemExit(f"Telegram {method}: {data.get('description', 'error')}")
    return data["result"]


# ======================================================
# CHECKS
# ======================================================
def build(trade, cfg):
    p = {k: v for k, v in trade.items() if k not in ("rationale", "sources", "timeframe", "confidence",
                                                     "reference_price", "notes")}
    p.setdefault("exchanges", cfg["exchanges"])
    s = CS.normalize(p)
    err, warn = CS.validate(s)
    return s, err, warn


def limits(trade, s, cfg, journal, state, now=None):
    """Hard limits. Returns a list of reasons the signal may not be sent (empty = allowed)."""
    now = now or now_utc()
    bad = []
    if state.get("stopped"):
        bad.append("kill switch is ON (autotrader.py stop) - run 'resume' only if the human asked for it")
    sym, side = s["symbol"], s["side"]
    if s["stop"] is None:
        bad.append("a stop-loss is required")
    if side not in ("long", "short"):
        bad.append("side is unknown (set side, or a stop below / above E1)")
    if side == "long" and not cfg["allow_long"]:
        bad.append("long trades are disabled in config")
    if side == "short" and not cfg["allow_short"]:
        bad.append("short trades are disabled in config")
    lev = s["leverage"]
    if lev is None:
        bad.append("leverage is required (the signal must say it, not the bot default)")
    elif float(lev) > float(cfg["max_leverage"]):
        bad.append(f"leverage {float(lev):g}x > max {float(cfg['max_leverage']):g}x")
    if cfg["leverage_type"] != "any" and s["leverage_type"] != cfg["leverage_type"]:
        bad.append(f"leverage type must be {cfg['leverage_type']}")
    allowed = [x.upper() for x in cfg["allowed_symbols"]]
    if allowed and sym not in allowed:
        bad.append(f"{sym} is not in allowed_symbols")
    if sym in [x.upper() for x in cfg["blocked_symbols"]]:
        bad.append(f"{sym} is in blocked_symbols")
    ref = s["entries"][0] if s["entries"] else None
    if ref is None and trade.get("reference_price") is not None:
        ref = float(trade["reference_price"])
    if s["stop"] is not None:
        if ref is None:
            bad.append("market entry: add reference_price (the current price) so the stop distance can be checked")
        else:
            dist = abs(s["stop"] / float(ref) - 1) * 100
            if dist > float(cfg["max_stop_distance_pct"]):
                bad.append(f"stop is {dist:.2f}% from {'E1' if s['entries'] else 'the reference price'}, "
                           f"max {float(cfg['max_stop_distance_pct']):g}%")
            if dist < float(cfg["min_stop_distance_pct"]):
                bad.append(f"stop is only {dist:.2f}% away, min {float(cfg['min_stop_distance_pct']):g}%")
    if s.get("risk_pct") is not None and float(s["risk_pct"]) > float(cfg["max_risk_pct_line"]):
        bad.append(f"risk line {float(s['risk_pct']):g}% > max {float(cfg['max_risk_pct_line']):g}%")
    if cfg["require_rationale"] and len(str(trade.get("rationale") or "").strip()) < int(cfg["min_rationale_chars"]):
        bad.append(f"rationale is required (at least {cfg['min_rationale_chars']} characters: why this trade, "
                   f"where the idea came from)")
    sent = [r for r in journal if r.get("status") != "dry_run" and r.get("telegram_message_id")]
    today = [r for r in sent if parse_ts(r["sent_at"]).date() == now.date()]
    if len(today) >= int(cfg["max_signals_per_day"]):
        bad.append(f"{len(today)} signals sent today, max {cfg['max_signals_per_day']}")
    if len(open_trades(sent, cfg, now)) >= int(cfg["max_open_trades"]):
        bad.append(f"{len(open_trades(sent, cfg, now))} trades open, max {cfg['max_open_trades']}")
    same = [r for r in sent if r["symbol"] == sym]
    if same:
        last = max(parse_ts(r["sent_at"]) for r in same)
        if now - last < timedelta(hours=float(cfg["symbol_cooldown_hours"])):
            bad.append(f"{sym}: previous signal {(now - last).total_seconds() / 3600:.1f} h ago, cooldown "
                       f"{float(cfg['symbol_cooldown_hours']):g} h")
    if sent:
        last_any = max(parse_ts(r["sent_at"]) for r in sent)
        if (now - last_any).total_seconds() < float(cfg["min_seconds_between_signals"]):
            bad.append(f"wait {cfg['min_seconds_between_signals']} s between signals (Cornix: max 7 per minute)")
    return bad


def open_trades(sent, cfg, now=None):
    now = now or now_utc()
    out = []
    for r in sent:
        if r.get("status") in FINAL:
            continue
        last = parse_ts(r.get("last_event_at") or r["sent_at"])
        if now - last > timedelta(hours=float(cfg["assume_closed_after_hours"])):
            continue
        out.append(r)
    return out


def signal_text(s, trade_id):
    return CS.build_text(s).rstrip() + f"\n\n───────────────\n🤖 AI trade id: {trade_id}\n"


# ======================================================
# CORNIX REPLIES
# ======================================================
def parse_event(text):
    """Cornix reply text -> event dict, or None if it is not a trade update."""
    t = text or ""
    ev = {}
    m = re.search(r"Profit:\s*([+-]?\d+(?:[.,]\d+)?)\s*%", t, re.I)
    if m:
        ev["result_pct"] = float(m.group(1).replace(",", "."))
    m = re.search(r"Loss:\s*([+-]?\d+(?:[.,]\d+)?)\s*%", t, re.I)
    if m:
        ev["result_pct"] = -abs(float(m.group(1).replace(",", ".")))
    if "All entries achieved" in t:
        ev["type"] = "entries_all"
    elif re.search(r"\bEntry\s+(\d+)\s*✅", t, re.I):
        ev["type"] = "entry"
        ev["n"] = int(re.search(r"\bEntry\s+(\d+)\s*✅", t, re.I).group(1))
    elif "All targets achieved" in t:
        ev["type"] = "close_tp_all"
    elif re.search(r"Take-Profit\s+target\s+(\d+)", t, re.I):
        ev["type"] = "tp"
        ev["n"] = int(re.search(r"Take-Profit\s+target\s+(\d+)", t, re.I).group(1))
    elif re.search(r"Stop Target Hit|Closed at (trailing )?stop\s*loss|Stop[- ]Loss", t, re.I):
        ev["type"] = "close_stop"
    elif re.search(r"Closed due to opposite direction signal", t, re.I):
        ev["type"] = "close_opposite"
    elif "Cancelled" in t or "Canceled" in t:
        ev["type"] = "close_cancelled"
    elif "result_pct" in ev:
        ev["type"] = "result"
    else:
        return None
    return ev


def apply_event(row, ev, when, line):
    row.setdefault("events", []).append({"at": when, "type": ev["type"], "n": ev.get("n"),
                                         "result_pct": ev.get("result_pct"), "text": line[:160]})
    row["last_event_at"] = when
    if ev["type"] in ("entry", "entries_all"):
        n = row.get("entries_count", 0) if ev["type"] == "entries_all" else ev["n"]
        row["entries_filled"] = max(row.get("entries_filled", 0), n)
        if row.get("status") == "sent":
            row["status"] = "active"
    elif ev["type"] == "tp":
        row["tps_hit"] = max(row.get("tps_hit", 0), ev["n"])
        if ev.get("result_pct") is not None:
            row["last_result_pct"] = ev["result_pct"]
        if row.get("status") == "sent":
            row["status"] = "active"
    elif ev["type"].startswith("close_"):
        row["status"] = "closed"
        row["close_reason"] = ev["type"][6:]
        row["closed_at"] = when
        if ev.get("result_pct") is not None:
            row["result_pct"] = ev["result_pct"]
        elif ev["type"] == "close_cancelled":
            row["result_pct"] = 0.0


def match_row(journal, msg):
    reply = msg.get("reply_to_message") or {}
    text = reply.get("text") or reply.get("caption") or ""
    m = TRADE_ID_RE.search(text)
    if m:
        for r in journal:
            if r["id"] == m.group(1):
                return r
    rid = reply.get("message_id")
    chat = str((msg.get("chat") or {}).get("id"))
    for r in journal:
        if r.get("telegram_message_id") == rid and (not r.get("telegram_chat_id") or str(r["telegram_chat_id"]) == chat):
            return r
    return None


def do_sync(home, cfg, get_updates=None, quiet=False):
    st = load_state(home)
    journal = load_journal(home)
    get_updates = get_updates or (lambda off: tg_call("getUpdates", {
        "offset": off, "timeout": 0, "allowed_updates": ["channel_post", "edited_channel_post", "message",
                                                         "edited_message"]}))
    total, matched = 0, 0
    while True:
        ups = get_updates(st["offset"])
        if not ups:
            break
        for u in ups:
            st["offset"] = max(st["offset"], int(u["update_id"]) + 1)
            msg = u.get("channel_post") or u.get("edited_channel_post") or u.get("message") or u.get("edited_message")
            if not msg or not msg.get("reply_to_message"):
                continue
            total += 1
            ev = parse_event(msg.get("text") or msg.get("caption") or "")
            if not ev:
                continue
            row = match_row(journal, msg)
            if row is None:
                continue
            when = datetime.fromtimestamp(int(msg.get("date", time.time())), timezone.utc).isoformat()
            line = (msg.get("text") or msg.get("caption") or "").strip().replace("\n", " | ")
            # an edited message repeats an event: skip exact duplicates
            if any(e["type"] == ev["type"] and e.get("n") == ev.get("n") and e.get("result_pct") == ev.get("result_pct")
                   for e in row.get("events", [])):
                continue
            apply_event(row, ev, when, line)
            matched += 1
        save_state(home, st)
    save_journal(home, journal)
    if not quiet:
        print(f"[SYNC] replies seen {total} | trade updates recorded {matched} | next offset {st['offset']}")
    return matched


# ======================================================
# COMMANDS
# ======================================================
def read_trade(path):
    try:
        trade = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SystemExit(f"cannot read the trade JSON {path}: {e}")
    if not isinstance(trade, dict):
        raise SystemExit("the trade JSON must be an object")
    return trade


def show(s, err, warn, bad, trade_id="PREVIEW"):
    print(signal_text(s, trade_id))
    print("-" * 60)
    print(CS.report(s, err, warn))
    if bad:
        print("LIMITS: NOT ALLOWED")
        for b in bad:
            print(f"  - {b}")
    else:
        print("LIMITS: ok")


def cmd_check(home, cfg, args):
    trade = read_trade(args.trade)
    s, err, warn = build(trade, cfg)
    bad = limits(trade, s, cfg, load_journal(home), load_state(home))
    show(s, err, warn, bad)
    return 1 if err or bad else 0


def cmd_send(home, cfg, args, send_fn=None):
    trade = read_trade(args.trade)
    s, err, warn = build(trade, cfg)
    journal, st = load_journal(home), load_state(home)
    bad = limits(trade, s, cfg, journal, st)
    trade_id = uuid.uuid4().hex[:10]
    show(s, err, warn, bad, trade_id)
    if err or bad:
        print("\nNOT SENT: fix the errors / limits above.")
        return 1
    mode = cfg["mode"]
    if mode == "dry-run":
        print("\nDRY-RUN: not sent (config mode dry-run).")
        return 0
    if mode == "confirm" and not args.confirmed:
        print("\nCONFIRMATION REQUIRED: show this signal and its rationale to the human. Send it only after an "
              "explicit yes, with: send TRADE.json --confirmed")
        return 2
    text = signal_text(s, trade_id)
    cid = chat_id(cfg)
    send_fn = send_fn or (lambda t: tg_call("sendMessage", {"chat_id": cid, "text": t,
                                                            "disable_web_page_preview": True}))
    res = send_fn(text)
    row = {"id": trade_id, "sent_at": now_utc().isoformat(), "mode": mode, "confirmed": bool(args.confirmed),
           "symbol": s["symbol"], "side": s["side"], "entries": s["entries"], "market_entry": s["market_entry"],
           "entries_count": len(s["entries"]) or 1, "tps": s["tps"], "stop": s["stop"], "leverage": s["leverage"],
           "rationale": trade.get("rationale"), "sources": trade.get("sources"), "timeframe": trade.get("timeframe"),
           "confidence": trade.get("confidence"), "warnings": warn,
           "telegram_message_id": res.get("message_id"), "telegram_chat_id": (res.get("chat") or {}).get("id"),
           "status": "sent", "entries_filled": 0, "tps_hit": 0, "events": []}
    journal.append(row)
    save_journal(home, journal)
    print(f"\nSENT: trade {trade_id} | {s['symbol']} {s['side']} | message {row['telegram_message_id']}")
    return 0


def cmd_status(home, cfg, args):
    journal, st = load_journal(home), load_state(home)
    sent = [r for r in journal if r.get("telegram_message_id")]
    now = now_utc()
    today = [r for r in sent if parse_ts(r["sent_at"]).date() == now.date()]
    op = open_trades(sent, cfg, now)
    closed = [r for r in sent if r.get("status") == "closed"]
    res = [r["result_pct"] for r in closed if r.get("result_pct") is not None and r.get("close_reason") != "cancelled"]
    print(f"mode {cfg['mode']} | kill switch {'ON (sending blocked)' if st['stopped'] else 'off'} | "
          f"signals today {len(today)}/{cfg['max_signals_per_day']} | open {len(op)}/{cfg['max_open_trades']}")
    print(f"closed {len(closed)} | with result {len(res)} | wins {sum(x > 0 for x in res)} | "
          f"losses {sum(x < 0 for x in res)} | sum of Cornix results {sum(res):+.2f}% "
          f"(per-trade %, not account %)")
    for r in op:
        print(f"  OPEN {r['id']} {r['symbol']} {r['side']} | sent {r['sent_at'][:16]} | entries filled "
              f"{r.get('entries_filled', 0)}/{r.get('entries_count')} | TPs {r.get('tps_hit', 0)}/{len(r.get('tps') or [])}")
    for r in closed[-10:]:
        rp = r.get("result_pct")
        print(f"  CLOSED {r['id']} {r['symbol']} {r['side']} | {r.get('close_reason')} | "
              f"{'result unknown' if rp is None else f'{rp:+.2f}%'}")
    return 0


def cmd_journal(home, cfg, args):
    for r in load_journal(home)[-args.last:]:
        print(json.dumps(r, ensure_ascii=False))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", help="data folder (config.json, trades.jsonl, state.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("trade")
    s = sub.add_parser("send")
    s.add_argument("trade")
    s.add_argument("--confirmed", action="store_true", help="the human approved THIS signal (mode confirm)")
    sub.add_parser("sync")
    sub.add_parser("status")
    j = sub.add_parser("journal")
    j.add_argument("--last", type=int, default=10)
    sub.add_parser("stop")
    sub.add_parser("resume")
    args = ap.parse_args(argv)
    home = home_dir(args.home)
    cfg = load_config(home)
    if args.cmd == "check":
        return cmd_check(home, cfg, args)
    if args.cmd == "send":
        return cmd_send(home, cfg, args)
    if args.cmd == "sync":
        do_sync(home, cfg)
        return 0
    if args.cmd == "status":
        return cmd_status(home, cfg, args)
    if args.cmd == "journal":
        return cmd_journal(home, cfg, args)
    st = load_state(home)
    st["stopped"] = args.cmd == "stop"
    save_state(home, st)
    print(f"kill switch {'ON: sending is blocked' if st['stopped'] else 'off: sending allowed'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
