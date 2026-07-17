# Dhan NIFTY Options Agent — local dashboard, wired to real Dhan orders

## The architecture, in one paragraph

There is **one** program: `engine.py`. It logs into Dhan, polls live NIFTY,
runs the signal engine, and places orders (or simulates them in paper mode).
`server.py` starts that engine and serves a local webpage (`static/dashboard.html`)
that shows its live state and lets you start/stop it and change mode. When
the dashboard shows an entry, that's not a separate simulation catching up
to reality — it's a direct read of the same object that placed (or would
place) the real order. This replaces the Claude.ai artifact entirely; **don't
use the artifact for trading anymore**, it can't be connected to anything.

By default (`DATA_SOURCE=free` in `.env`), prices come from Yahoo Finance
and option security IDs from Dhan's free public scrip-master CSV, so **no
Dhan Data API subscription is required** — only the free Trading APIs
(orders, positions). See `DHAN_API_SETUP.md` for details, or set
`DATA_SOURCE=dhan` if you do have a Data API subscription and want Dhan's
own live feed instead.

Files:
- `engine.py` — auth, live data, signal engine, order placement, the
  `DhanAgentEngine` class. Nothing in here is Claude.ai-specific; it's a
  normal Python module.
- `server.py` — the one you actually run. Starts a local Flask server on
  `http://localhost:8765` serving the dashboard and a small JSON API.
- `static/dashboard.html` — the dashboard page itself (plain HTML/JS/Chart.js,
  no build step).
- `cli.py` — optional headless alternative to `server.py` if you don't want
  a browser involved at all (e.g. running as a background service).

## Setup procedure

1. **Get your API TOTP secret** from Dhan (different from your everyday
   login 2FA): Dhan web → Profile → DhanHQ Trading APIs → enable API access.
   It shows a QR code and a base32 secret for programmatic login — copy the
   secret.
2. **Enable static IP whitelisting** on your Dhan account — required for
   placing/modifying/cancelling real orders. Without it, live orders will
   fail with an auth/IP error (paper mode still works fine without this).
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
4. Copy `.env.example` to `.env` and fill in `DHAN_CLIENT_ID`, `DHAN_PIN`,
   `DHAN_TOTP_SECRET`. Leave `PAPER_TRADING=true` for now — don't change
   this until everything below checks out.
5. **Verify two values that change over time before trusting anything:**
   - `NIFTY_LOT_SIZE` — NSE revises this periodically (75→65 in Jan 2026).
     Check your Dhan option-chain screen or nseindia.com.
   - `DHAN_VIX_SECURITY_ID` — a community-documented value I couldn't
     independently confirm. Check it with the self-test below.
6. Run the connectivity self-test (no orders, no loop):
   ```bash
   python cli.py --test
   ```
   Confirm NIFTY LTP, India VIX, nearest expiry, and option chain all look
   like real, sane numbers.
7. Start the real thing:
   ```bash
   python server.py
   ```
   Open **http://localhost:8765** in your normal browser (not Claude.ai).
   Click **Start Agent** on the page when you're ready — it does not trade
   automatically just because the server is running.
8. Leave the terminal window open. Closing it stops the whole agent —
   dashboard and trading both, since they're the same process.

## Going live

Everything above runs in `PAPER_TRADING=true` — simulated fills, no real
orders, but using 100% real market data and the real signal engine. Only
after you've watched it behave sensibly across real sessions should you set
`PAPER_TRADING=false` in `.env` and restart `server.py`. From then on,
"Start Agent" places real orders on your Dhan account, sized by
`LOTS_PER_TRADE` × `NIFTY_LOT_SIZE`.

## Why the price can't refresh in milliseconds on free data

This comes up often enough to spell out clearly: **polling faster does not
get you closer to real-time on a free source.**

- Yahoo Finance's own backend refreshes its quote on the order of seconds,
  not milliseconds. Polling it more often than that just re-asks for a
  number that hasn't changed yet — it buys nothing.
- Polling a free, unofficial public endpoint at high frequency (sub-second)
  risks it rate-limiting or blocking your IP outright, which would break
  the agent entirely, not speed it up.
- Genuine millisecond-level tick data only exists on a real exchange **push**
  feed (data streamed to you), not **polling** (you repeatedly asking "what's
  the price now?"). That's what Dhan's paid Data API WebSocket provides —
  it's a fundamentally different kind of connection, not just a smaller
  number in a config file.

`POLL_SECONDS=8` (the current default) is close to the realistic floor for
safely polling free public data. If sub-second reaction time genuinely
matters to your strategy, the only real path is subscribing to Dhan's Data
APIs and switching to their WebSocket feed (`DATA_SOURCE=dhan` plus a
WebSocket client, which would need to be added — ask if you want this built
once/if you subscribe).

## Reading the thought stream — how to tell it's working yourself

Each cycle logs two lines:

```
09:27:29  Open positions: 0 | Unrealized: +0.00 | Realized today: +0.00
09:27:29  px=24019.60 rsi=43.8 macd=-0.43 score=-10/100 (±35) -> HOLD
```

- **`px`** — the real polled NIFTY price that cycle. This should visibly
  change most cycles during market hours; if it's frozen for many minutes
  in a row while the market is open, something's actually stuck (check the
  terminal for warnings).
- **`score` vs `(±threshold)`** — the signal strength compared to your
  mode's bar (conservative 72 / moderate 52 / aggressive 35). `HOLD` when
  `|score| < threshold` is **correct behavior**, not a stall — most cycles
  should be HOLD. Seeing nothing but HOLD for a while is normal, not a bug.
- A **BUY/SELL** line followed by an `Entered ...` line means a paper (or
  real, if `PAPER_TRADING=false`) order was actually placed.
- Repeated `⚠`/`WARNING` lines about fetch failures, unresolved legs, or
  rate limits are the actual signs of something needing attention — not
  a long streak of HOLDs.

## Trade & signal history — auditing "how did that P&L number happen?"

Everything used to be in-memory only, which meant a "Realized Today"
number with no way to trace where it came from, and no history once the
process restarted. There's now a real database behind it (`db.py`):

- **Every signal decision** (price, RSI, MACD, score, action) gets logged
  to a `signals` table, every cycle
- **Every trade open and close** gets logged to a `trades` table, with the
  exit reason (SL/TP) and realized P&L per leg

Defaults to **SQLite** — zero setup, a single file `dhan_agent.db` right in
this folder. Open it with any free SQLite browser (e.g. "DB Browser for
SQLite") to poke around directly, or use what's already built in:

- The dashboard's **Trade History** panel lists every closed trade with its
  realized P&L — add them up yourself and it'll match "Realized Today"
  exactly, because that's literally where the number comes from now
- It also shows a live **cross-check** next to the panel title: the DB's
  own independent sum vs. the engine's running total — if these ever
  disagree (e.g. after a crash mid-write), you'll see it flagged
- `GET /api/trades` and `GET /api/signals` return raw JSON if you want to
  query/export it yourself

If you specifically want **MySQL** instead (e.g. you already run a server
and prefer it), set in `.env`:
```
DB_BACKEND=mysql
DB_HOST=localhost
DB_PORT=3306
DB_USER=your_user
DB_PASSWORD=your_password
DB_NAME=dhan_agent
```
then `pip install -r requirements-mysql.txt`. Everything else (dashboard,
API endpoints) works identically either way — `db.py` abstracts the
difference.

## Safety features (unchanged from before, still all here)

- `MAX_DAILY_LOSS` — halts new entries once today's realized loss hits this;
  open positions are still monitored/closed normally.
- `MAX_OPEN_POSITIONS` — caps concurrent exposure.
- Fails safe: if the option chain or a strike can't be resolved, that leg is
  skipped rather than guessed.
- No exchange holiday calendar — it only checks IST weekday + 09:15–15:30.
  Don't leave it unattended on a market holiday without adding one.

## What's genuinely uncertain and worth a skeptical first look

Built from Dhan's public v2 API docs and the current `dhanhq` SDK, but I
can't run it against a live account from here:

- Exact JSON field casing for `/optionchain` and `/optionchain/expirylist`
  (`UnderlyingScrip`/`UnderlyingSeg`/`Expiry`) — check
  `https://dhanhq.co/docs/v2/option-chain/` if these error.
- `DhanLogin.generate_token()`'s response field name — the code checks a
  few common variants; if login fails with "unexpected token response",
  print `data` in `TokenManager._generate()` and add the real key.
- `DHAN_VIX_SECURITY_ID` (see above).

Each of these fails safe — a clear log line and a skipped action, never a
guess made with real money.
