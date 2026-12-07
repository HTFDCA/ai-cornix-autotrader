---
name: ai-cornix-autotrader
description: Lets the agent trade on its own through Cornix and Telegram - turn a trade idea into a checked Cornix signal, send it to the user's Telegram channel (Cornix executes it on their exchange), and read Cornix replies back into a trade journal. Use when the user asks you to find and place trades via Cornix, post a signal to their channel, check open AI trades or report how the AI trades went.
---

# AI Cornix autotrader

You find the trade. The script checks it, sends it to the user's Telegram channel, and Cornix executes it on the
user's exchange account. Cornix replies in the channel (entries filled, take-profits, stop, close) are read back
into a journal, so you can see how your trades went.

Everything runs through `scripts/autotrader.py` (Python 3.9+, no packages). Data folder: `--home`, else
`$AUTOTRADER_HOME`, else `./autotrader_data` (config.json, trades.jsonl, state.json).

## Every session

1. `python3 scripts/autotrader.py sync` - record new Cornix replies (Telegram keeps updates for about 24 h, so sync
   at least once a day).
2. `python3 scripts/autotrader.py status` - kill switch, signals today, open trades, results.

## Placing a trade

1. **Find an idea** any way you can: your own analysis of market data (candles, volume, open interest, funding), an
   idea from TradingView, YouTube or news that you checked against the chart. Do not invent prices: read them.
2. **Write the trade JSON** to a file:

```json
{
  "symbol": "ETHUSDT", "side": "long",
  "entries": [3010, 2975, 2940], "stop": 2870, "tps": [3080, 3150, 3240],
  "leverage": 5, "leverage_type": "isolated",
  "stop_trailing": "breakeven", "trigger": "target:1",
  "rationale": "why this trade, what invalidates it",
  "sources": ["own analysis of Bybit 4h candles", "https://..."],
  "timeframe": "4h", "confidence": "low | medium | high"
}
```

   Market entry: `"market_entry": true`, no `entries`, and `"reference_price"` = the current price. Up to 10 entries
   and 10 take-profits, exactly one stop (required). Optional Cornix fields: `entry_zone`, `signal_type`
   ("breakout"), `trail_entry`, `trail_tp`, `stop_trailing` (breakeven / moving_target / moving_2_target /
   percent_below_highest / percent_below_triggers) with `trigger` ("target:N" or "percent:X") and
   `stop_trailing_pct`, `risk_pct`. Entry / take-profit ratios are NOT part of a Cornix signal: they come from the
   user's Cornix settings.
3. `python3 scripts/autotrader.py check trade.json` - fix every error and every limit it reports.
4. `python3 scripts/autotrader.py send trade.json` - behaviour depends on `mode` in config.json:
   - `dry-run`: nothing is sent.
   - `confirm` (default): the script stops with CONFIRMATION REQUIRED. Show the user the signal text and your
     rationale, and wait. Only after the user explicitly approves THIS signal run
     `send trade.json --confirmed`.
   - `autonomous`: sent at once. Use it only if the user set this mode themselves.

## Rules you must follow

- Never pass `--confirmed` without the user's explicit approval of that exact signal in this conversation.
- Never change config.json (mode, limits, symbols) or run `resume` unless the user asks you to. If a limit blocks a
  trade, report it; do not work around it (for example by changing the symbol or splitting a trade).
- Never print, store or ask for the bot token in chat. It lives only in the environment variable
  `TELEGRAM_BOT_TOKEN`. If it is missing, tell the user how to set it in their own shell.
- Every trade has a stop and a written rationale. No averaging down outside the planned entries, no revenge trades
  after a loss.
- Report results honestly, losses included (`status`, `journal`). Results are Cornix per-trade percentages, not
  account percentages.
- `stop` (kill switch) blocks all sending. Run it at once if the user says stop, or if something looks wrong
  (repeated losses, unexpected replies, wrong channel).

## Commands

| Command | What it does |
|---|---|
| `check TRADE.json` | signal text + format check + limits, nothing sent |
| `send TRADE.json [--confirmed]` | check, then send by mode; writes the journal |
| `sync` | read Telegram updates, attach Cornix replies to trades |
| `status` | kill switch, today's count, open and closed trades |
| `journal --last N` | last N journal records (JSON) |
| `stop` / `resume` | kill switch on / off |

Exit codes: 0 ok, 1 errors or limits, 2 confirmation required.

Network: the agent's environment must reach `https://api.telegram.org`. If it cannot, say so instead of retrying
through other tools.

Not financial advice. Leveraged trading can lose part or all of the account.
