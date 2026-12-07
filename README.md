# AI Cornix autotrader

A Claude skill that lets an AI agent trade on its own through **Cornix** and **Telegram**:

```
AI agent finds a trade  ->  checked Cornix signal  ->  your Telegram channel  ->  Cornix opens the trade on your exchange
        ^                                                                                         |
        +------------------------  Cornix replies are read back into a trade journal  <-----------+
```

The agent decides **what** to trade: its own analysis of market data, an idea from TradingView, YouTube or the
news that it checked against the chart. The skill decides **whether** the signal may be sent: Cornix format check
plus hard limits in a config file that the agent cannot argue with.

- Cornix free-text signal format: up to 10 entries, 10 take-profits, one stop, leverage, entry zone, market entry,
  trailing configuration (checked with the bundled `cornix_signal.py`)
- Hard limits: stop required, max leverage, max stop distance, max signals per day, max open trades, cooldown per
  symbol, allowed / blocked symbols, long / short switch, written rationale required, kill switch
- Three modes: `dry-run` (never sends), `confirm` (default: a human approves every signal), `autonomous`
- Trade journal (`trades.jsonl`): signal, rationale, sources, then Cornix events: entries filled, take-profits,
  stop, close, cancel, result %
- The bot token is read only from an environment variable, never written to a file
- Python 3.9+, standard library only, tests included

## Setup

1. **Bot**: create a Telegram bot with @BotFather and copy its token. Use a bot that does nothing else (another
   program reading the same bot's updates would take them away from `sync`).
2. **Channel**: create a Telegram channel for the AI signals and add the bot as an administrator that can post.
   Use a separate channel: do not mix AI trades with signals other people follow.
3. **Cornix**: connect the channel to Cornix as a signal source and turn on auto-trading for it with the exchange
   account you want the AI to trade (start with a small or demo account). Set the amount per trade, entry and
   take-profit ratios in Cornix: they are not part of the signal. If Cornix posts trade updates in the channel as
   replies to the signal, `sync` records them in the journal.
4. **Skill**: copy this folder to your skills folder (for Claude Code: `~/.claude/skills/ai-cornix-autotrader`).
5. **Config**: copy `config.example.json` to `autotrader_data/config.json` and set your limits and `chat_id`.
6. **Token**, in the shell where the agent runs (never in a file you share):

```bash
export TELEGRAM_BOT_TOKEN="123456:your-token"
export TELEGRAM_CHAT_ID="@your_channel"        # or chat_id in config.json
```

The agent needs internet access to `api.telegram.org`. Claude Code on your own computer or server has it; some
cloud sandboxes block it.

## Usage

Ask the agent, for example: "Find one swing trade on Bybit futures for today and send it through the autotrader".
It writes a trade JSON, runs `check`, and in `confirm` mode shows you the signal and its rationale before sending.

```bash
python3 scripts/autotrader.py check examples/trade_long_ladder.json
python3 scripts/autotrader.py send examples/trade_long_ladder.json            # confirm mode: asks first
python3 scripts/autotrader.py send examples/trade_long_ladder.json --confirmed
python3 scripts/autotrader.py sync
python3 scripts/autotrader.py status
python3 scripts/autotrader.py stop                                            # kill switch
```

Example signal sent to the channel:

```
#ETH/USDT

Exchanges: Bybit USDT
Signal Type: Regular (Long)
Leverage: Isolated (5X)

Entry Targets:
1) 3010
2) 2975
3) 2940

Take-Profit Targets:
1) 3080
2) 3150
3) 3240

Stop Targets:
1) 2870

Trailing Configuration:

Stop: Breakeven - Trigger: Target (1)

───────────────
🤖 AI trade id: 3f9c2a1b7e
```

The trade id links Cornix replies back to the trade in the journal.

## Config

| Key | Default | Meaning |
|---|---|---|
| `mode` | `confirm` | `dry-run` / `confirm` / `autonomous` |
| `chat_id` | | channel, if `TELEGRAM_CHAT_ID` is not set |
| `exchanges` | `Bybit USDT` | the `Exchanges:` line of the signal |
| `max_leverage` | 10 | |
| `leverage_type` | `isolated` | `isolated` / `cross` / `any` |
| `max_stop_distance_pct` / `min_stop_distance_pct` | 15 / 0.3 | stop distance from E1 (market entry: from `reference_price`) |
| `max_risk_pct_line` | 2 | cap for an optional "Risk X% of your portfolio" line |
| `max_signals_per_day` | 5 | per UTC day |
| `max_open_trades` | 3 | trades without a close reply |
| `symbol_cooldown_hours` | 12 | |
| `min_seconds_between_signals` | 15 | Cornix accepts at most 7 signals per minute |
| `allowed_symbols` / `blocked_symbols` | [] | empty allowed list = any symbol |
| `allow_long` / `allow_short` | true | |
| `require_rationale` / `min_rationale_chars` | true / 40 | |
| `assume_closed_after_hours` | 168 | an open trade with no reply for this long stops counting as open |

## Tests

```bash
python3 -m pytest tests -q
```

## Who made this

Made by **HTF Adaptive DCA Signals**. Our own channel runs on a separate rules-based trading system; this skill is a
general tool for letting an AI agent place and track trades through Cornix.
See also our [Cornix signal builder](https://github.com/HTFDCA/cornix-signal-builder),
[DCA backtester](https://github.com/HTFDCA/dca-backtester) and
[trade results video](https://github.com/HTFDCA/trade-results-video) skills.

- Telegram channel: https://t.me/freesignalsch
- Auto-trade the signals with Cornix: https://dashboard.cornix.io/register/E2B9CD75
- Copy our account on Bybit: https://bybit.onelink.me/EhY6/w3ffhm7b?action=inviteToCopy

The Cornix and Bybit links are referral links; using them costs you nothing extra. Not affiliated with Cornix.

## Support this project

Free and open source. If it saves you time, you can support further development with USDT:

| Network | Address |
|---|---|
| BNB Smart Chain (BEP20) | `0x3824A8920199CB059a22297bfCFeDd555df093cb` |
| Ethereum (ERC20) | `0x3824A8920199CB059a22297bfCFeDd555df093cb` |
| Tron (TRC20) | `TYzVA6S7F8kUnPsQj8kebYcSc1nRobqQwB` |

Send **USDT only**, and only on the network shown next to the address. Coins sent on another network may be lost.
Starring the repository and sharing it helps too.

## Disclaimer

An AI agent can be wrong, confident and fast at the same time. Start in `dry-run`, then `confirm`, on a small or
demo account; use `autonomous` only with limits you can afford to lose. The skill checks the signal format and your
limits, not whether a trade is a good idea. Not financial advice. Trading leveraged futures can lose part or all of
your capital.

## License

MIT
