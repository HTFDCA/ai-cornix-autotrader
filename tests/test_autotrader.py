"""Tests for autotrader.py (no network: Telegram calls are replaced by fakes). Run: python3 -m pytest tests -q"""
import json
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import autotrader as AT  # noqa: E402

TRADE = json.loads((ROOT / "examples" / "trade_long_ladder.json").read_text())


def setup_home(tmp_path, **cfg):
    c = json.loads((ROOT / "config.example.json").read_text())
    c.update(cfg)
    (tmp_path / "config.json").write_text(json.dumps(c))
    return tmp_path, AT.load_config(tmp_path)


def write_trade(tmp_path, **kw):
    t = dict(TRADE, **kw)
    p = tmp_path / "t.json"
    p.write_text(json.dumps(t))
    return str(p)


def fake_send(counter):
    def f(text):
        counter.append(text)
        return {"message_id": 100 + len(counter), "chat": {"id": -1001}}
    return f


def test_check_ok(tmp_path):
    home, cfg = setup_home(tmp_path)
    assert AT.cmd_check(home, cfg, SimpleNamespace(trade=write_trade(tmp_path))) == 0


def test_stop_required(tmp_path):
    home, cfg = setup_home(tmp_path)
    t = dict(TRADE)
    t.pop("stop")
    s, err, warn = AT.build(t, cfg)
    assert any("stop-loss is required" in b for b in AT.limits(t, s, cfg, [], {"stopped": False}))


def test_leverage_and_symbol_limits(tmp_path):
    home, cfg = setup_home(tmp_path, max_leverage=3, blocked_symbols=["ETHUSDT"])
    s, err, warn = AT.build(TRADE, cfg)
    bad = AT.limits(TRADE, s, cfg, [], {"stopped": False})
    assert any("leverage 5x > max 3x" in b for b in bad)
    assert any("blocked_symbols" in b for b in bad)


def test_rationale_required(tmp_path):
    home, cfg = setup_home(tmp_path)
    t = dict(TRADE, rationale="looks good")
    s, err, warn = AT.build(t, cfg)
    assert any("rationale" in b for b in AT.limits(t, s, cfg, [], {"stopped": False}))


def test_market_entry_needs_reference_price(tmp_path):
    home, cfg = setup_home(tmp_path)
    t = dict(TRADE, entries=[], market_entry=True)
    s, err, warn = AT.build(t, cfg)
    assert any("reference_price" in b for b in AT.limits(t, s, cfg, [], {"stopped": False}))


def test_confirm_mode_needs_confirmed(tmp_path):
    home, cfg = setup_home(tmp_path, mode="confirm")
    sent = []
    args = SimpleNamespace(trade=write_trade(tmp_path), confirmed=False)
    assert AT.cmd_send(home, cfg, args, send_fn=fake_send(sent)) == 2 and not sent
    args.confirmed = True
    assert AT.cmd_send(home, cfg, args, send_fn=fake_send(sent)) == 0 and len(sent) == 1
    j = AT.load_journal(home)
    assert j[0]["status"] == "sent" and j[0]["telegram_message_id"] == 101 and "AI trade id: " + j[0]["id"] in sent[0]


def test_dry_run_never_sends(tmp_path):
    home, cfg = setup_home(tmp_path, mode="dry-run")
    sent = []
    assert AT.cmd_send(home, cfg, SimpleNamespace(trade=write_trade(tmp_path), confirmed=True),
                       send_fn=fake_send(sent)) == 0
    assert not sent and AT.load_journal(home) == []


def test_kill_switch(tmp_path):
    home, cfg = setup_home(tmp_path, mode="autonomous")
    AT.save_state(home, {"stopped": True, "offset": 0})
    sent = []
    assert AT.cmd_send(home, cfg, SimpleNamespace(trade=write_trade(tmp_path), confirmed=False),
                       send_fn=fake_send(sent)) == 1 and not sent


def test_cooldown_daily_and_open_limits(tmp_path):
    home, cfg = setup_home(tmp_path, mode="autonomous", min_seconds_between_signals=0, max_open_trades=2,
                           max_signals_per_day=10)
    sent = []
    args = SimpleNamespace(trade=write_trade(tmp_path), confirmed=False)
    assert AT.cmd_send(home, cfg, args, send_fn=fake_send(sent)) == 0
    assert AT.cmd_send(home, cfg, args, send_fn=fake_send(sent)) == 1          # same symbol: cooldown
    args2 = SimpleNamespace(trade=write_trade(tmp_path, symbol="BTCUSDT", entries=[60000, 59500], stop=58500,
                                              tps=[61000]), confirmed=False)
    assert AT.cmd_send(home, cfg, args2, send_fn=fake_send(sent)) == 0
    args3 = SimpleNamespace(trade=write_trade(tmp_path, symbol="XRPUSDT", entries=[2.0, 1.97], stop=1.92,
                                              tps=[2.06]), confirmed=False)
    assert AT.cmd_send(home, cfg, args3, send_fn=fake_send(sent)) == 1         # 2 open trades = max
    assert len(sent) == 2


def test_parse_events():
    assert AT.parse_event("ETH/USDT Entry 2 ✅ Average Entry Price: 2990")["n"] == 2
    e = AT.parse_event("Take-Profit target 1 ✅ Profit: 11.5% Period: 2 Hours")
    assert e["type"] == "tp" and e["n"] == 1 and e["result_pct"] == 11.5
    e = AT.parse_event("Closed at trailing stoploss after reaching take profit ⚠️ Profit: 4.2%")
    assert e["type"] == "close_stop" and e["result_pct"] == 4.2
    e = AT.parse_event("Stop Target Hit ⛔ Loss: 23.5%")
    assert e["type"] == "close_stop" and e["result_pct"] == -23.5
    assert AT.parse_event("All targets achieved 😎 Profit: 30%")["type"] == "close_tp_all"
    assert AT.parse_event("Cancelled ❌ Target achieved before entering the entry zone")["type"] == "close_cancelled"
    assert AT.parse_event("Good morning everyone") is None


def test_sync_matches_by_trade_id(tmp_path):
    home, cfg = setup_home(tmp_path, mode="autonomous")
    sent = []
    AT.cmd_send(home, cfg, SimpleNamespace(trade=write_trade(tmp_path), confirmed=False), send_fn=fake_send(sent))
    tid = AT.load_journal(home)[0]["id"]
    cornix_copy = {"message_id": 555, "text": sent[0]}           # Cornix re-posts the signal and replies to it
    batches = [[
        {"update_id": 1, "channel_post": {"message_id": 556, "date": 1800000000, "chat": {"id": -1001},
                                          "text": "Entry 1 ✅", "reply_to_message": cornix_copy}},
        {"update_id": 2, "channel_post": {"message_id": 557, "date": 1800000600, "chat": {"id": -1001},
                                          "text": "Take-Profit target 1 ✅ Profit: 7.1%", "reply_to_message": cornix_copy}},
        {"update_id": 3, "channel_post": {"message_id": 558, "date": 1800001200, "chat": {"id": -1001},
                                          "text": "Closed at trailing stoploss after reaching take profit Profit: 9.4%",
                                          "reply_to_message": cornix_copy}},
        {"update_id": 4, "channel_post": {"message_id": 559, "date": 1800001300, "chat": {"id": -1001},
                                          "text": "hello"}},
    ], []]
    AT.do_sync(home, cfg, get_updates=lambda off: batches.pop(0), quiet=True)
    row = AT.load_journal(home)[0]
    assert row["id"] == tid and row["status"] == "closed" and row["close_reason"] == "stop"
    assert row["entries_filled"] == 1 and row["tps_hit"] == 1 and row["result_pct"] == 9.4
    assert AT.load_state(home)["offset"] == 5


def test_closed_trade_frees_open_slot(tmp_path):
    home, cfg = setup_home(tmp_path)
    now = AT.now_utc()
    rows = [{"id": "a", "sent_at": (now - timedelta(hours=1)).isoformat(), "status": "closed", "symbol": "X",
             "telegram_message_id": 1},
            {"id": "b", "sent_at": (now - timedelta(hours=1)).isoformat(), "status": "sent", "symbol": "Y",
             "telegram_message_id": 2},
            {"id": "c", "sent_at": (now - timedelta(days=30)).isoformat(), "status": "sent", "symbol": "Z",
             "telegram_message_id": 3}]
    assert [r["id"] for r in AT.open_trades(rows, cfg, now)] == ["b"]


def test_token_never_in_files(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:SECRET_TOKEN_VALUE")
    home, cfg = setup_home(tmp_path, mode="autonomous")
    AT.cmd_send(home, cfg, SimpleNamespace(trade=write_trade(tmp_path), confirmed=False), send_fn=fake_send([]))
    for f in home.iterdir():
        assert "SECRET_TOKEN_VALUE" not in f.read_text()
