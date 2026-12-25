# nifty-algo

Chartink (and optionally TradingView) alerts → NIFTY option BUY → trailing stop and target → exit.
It runs on one AWS EC2 Ubuntu instance: FastAPI, SQLite (WAL), server-rendered HTML with plain JavaScript, Caddy for HTTPS and systemd.

* **Paper mode (default):** every fill is simulated. No broker credentials are needed.
* **Live mode (opt-in):** places real orders on **one** Zerodha account through Kite Connect. It refuses to start unless `TRADING_MODE=live` and `LIVE_TRADING_CONFIRM=I_ACCEPT_REAL_MONEY_RISK` are both set and Kite market data is configured. The UI cannot switch modes.

> Run paper mode on real Chartink signals for at least 1–2 weeks before going live. Options can lose money fast, and slippage or gaps can make the actual loss larger than the stop.

## How it works

```mermaid
flowchart TD
  CK[Chartink alert] --> CADDY[Caddy HTTPS :443]
  TV[TradingView alert - optional] --> CADDY
  CADDY --> API[FastAPI webhook: validate, dedup, store, HTTP 202]
  API --> Q[(SQLite events queue)]
  Q --> ENG[Engine: risk checks, contract, 1 position per contract]
  KITE[Kite WebSocket or replay feed] --> ENG
  ENG -->|paper| SIM[Simulated fills]
  ENG -->|live| ORD[Kite orders: LIMIT entry, SL-LIMIT stop, LIMIT exit]
  ENG --> UI[Dashboard over WebSocket]
```

1. **Alert.** The webhook URL holds an opaque route secret. The alert is validated, stored durably and answered with **HTTP 202** in milliseconds, so TradingView's 3-second limit is met. Retries are idempotent: the same alert returns `{"status":"duplicate"}` and never opens a second trade.
2. **Routing.** In Settings you choose, per indicator, which sources (Chartink, TradingView) and sides (CE, PE) are accepted. Changes apply to the next alert without a restart.
3. **Contract.** The app takes a fresh NIFTY spot from the feed, then picks the nearest unexpired listed expiry (skipping one that is ROLL_EXPIRY_DAYS=1 day away or less, where premiums are small and a 3% stop is noise) and the nearest listed strike from the Kite instrument master. You can configure an explicit expiry and strike instead. Quantity is lots × the contract's lot size.
4. **Entry.**
   * Paper: the first fresh tick after the signal, at its LTP (PAPER_ENTRY_PRICE=atp uses the day average traded price instead).
   * Live: a LIMIT BUY at LTP + 1%, a marketable limit (Kite rejects plain MARKET orders sent without market protection). P&L uses the **actual fill price**.
5. **Stop and target.** These apply to each trade on gross P&L, before charges.

| Peak gross P&L | Stop | Displayed target |
|---|---|---|
| start | entry × 0.97 | ₹1,000 |
| ≥ ₹500 | ₹0 (breakeven) | ₹1,500 |
| ≥ ₹1,000 | +₹500 | ₹2,000 |
| ≥ ₹1,500 | +₹1,000 | ₹2,000 |
| ≥ ₹2,000 | **exit (TARGET)** | |

   * A stop is a price: `entry + floor / quantity`, rounded up to the tick. It only ever tightens.
   * If one tick jumps over several thresholds, the highest tier applies.
   * In live mode the stop rests at the exchange as an **SL (stop-loss LIMIT) order**, because SL-M is not allowed for index options. The app modifies that order each time the trail rises.
   * At the target, the app cancels the SL order and then sells with a LIMIT at LTP − 2%.
   * If the SL order has not filled within 5 s of the LTP crossing the stop, the app exits directly (`*_FALLBACK`).
6. **Safety.**
   * Kill switch, with an option to also close open positions.
   * Limits on trades per day, daily loss and open positions.
   * Entry window 09:20–15:00 IST and square-off at 15:15 IST.
   * Every order carries a tag (`NAE<id>`, `NAS<id>`, `NAX<id>`), so after a restart the app finds its orders again instead of sending duplicates.

**Several strategies.** Each indicator in Settings is one strategy with its own CE/PE webhook URLs. In paper mode
every strategy is an independent book: its own position per contract, trades-per-day and daily-loss limits, so you
can run several Chartink scanners side by side and compare them in the dashboard's *Strategy performance* table
(trades, win %, targets, stops, total/average/best/worst P&L; set a start date in Settings to ignore old test trades).
Global caps `MAX_OPEN_TOTAL` and `MAX_DAILY_LOSS_TOTAL` apply across strategies; in live mode they default to 1 open
position and MAX_DAILY_LOSS, and one contract is never held twice.

**Internal strategies (no Chartink or TradingView needed).** With `MARKET_DATA=kite`, the app fetches completed
NIFTY 50 5-minute candles from the Kite historical API a few seconds after every candle closes and evaluates:

| Strategy | CE (+1) | PE (−1) |
|---|---|---|
| `macd` | MACD(12,26,9) histogram > 0 and rising | histogram < 0 and falling |
| `bollinger` | squeeze on the previous candle (BB(20,2) width < its 60-bar 25th percentile), then close > upper band | same squeeze, close < lower band |
| `cpr` | close > CPR top and (close > Camarilla H3, or close in the 60-bar Fib 38.2–61.8% zone with EMA9 > EMA21) | close < CPR bottom and (close < Camarilla L3, or close < Fib 61.8% with EMA9 < EMA21) |

CPR and Camarilla use the previous trading day's high/low/close. An alert is queued only when a strategy's state
changes on the latest completed candle, then follows the same pipeline as webhook alerts. Strategies appear as
indicators in Settings (enable/disable, CE/PE). New ones are added in `app/signals/strategies.py` (`STRATEGIES`).

**Internal twins of the Chartink scanners:** `go1_int` (EMA9/21 cross + RSI 55/45 + candle colour), `st_int`
(Supertrend(10,3) flip) and `orb_int` (close crossing the first 15-minute high/low after 09:30). Run them next to the
Chartink versions for a while; if they match, the Chartink alerts can be switched off.

**Trend-filtered variants:** `bollinger_htf15`, `cpr_htf15`, `go1_htf15` and `st_htf60` fire only when the base
strategy's fresh signal agrees with the higher-timeframe trend (15m or 60m close vs EMA20, completed bars only) - the
same rule as the backtest's "higher timeframe" option, so paper trades match the backtest. They get 20 days of candles
so the trend is warmed up; the originals keep their 7-day window and are unchanged.

**Backtest** (dashboard → Backtest): fetches 30–180 days of NIFTY 5-minute candles from Kite and replays the internal
strategies with the live entry/stop/trailing/target rules. Expired option prices are not available from Kite, so the
premium is modelled (ATM premium × delta × index move, no theta/IV), with an estimated charge per trade. Use it to
compare strategies, not to predict rupees. All trades can be downloaded as CSV.

**TradingView ports (off until backtested):** `bbkc_sqz` (Bollinger-Keltner squeeze fire + EMA21 + Supertrend),
`magicwave` (10:40 candle breakout + EMA21 + Supertrend) and `fvg` (fair value gap retest, score >= 3). Entries follow
the scripts; exits are this app's rules. They are added switched off; enable one in Settings only after a backtest.

**Time decay** (backtest option): premium lost per hour held, so wider stops are not flattered. A weekly ATM NIFTY
option loses very roughly Rs 10-15 a day; 2 per hour is a reasonable test value.

**Phone notifications:** set `WHATSAPP_PHONE` + `WHATSAPP_APIKEY` (CallMeBot, personal use) and/or
`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` in the env file. Every entry (with stop and target), exit and "needs
attention" is sent; Settings has a test button. Currently only entries (no stop shown) and target exits are sent;
"needs attention" (`NOTIFY_ATTENTION=true`, turn on before going live) and the 15:35 summary (`NOTIFY_SUMMARY=true`) are
off by default. Keys stay in the env file and are never logged.

**Daily routine (when Telegram/WhatsApp is set):** 08:55 brief (previous day, CPR, Kite login status); reminders for
plan check-ins at 09:45, 11:00, 12:30 and 14:00 and a warning 10 minutes later if no plan was saved; a 15:35
summary of the day. Entry, exit and attention messages carry a "seen" button on Telegram and are sent again every 10
minutes (3 times at most) until it is pressed. Nothing after the open is sent on a day without NIFTY candles.

**`cpr_am`:** cpr + 15-minute trend filter, entries only on candles closing before 13:00 (the setting that held up in
every backtest, with time decay, in both halves).

**Daily breakout levels (`lvl_brk`):** Settings → "Breakout levels for today": CE level, PE level and a time window. The
strategy buys the ATM CE on the first 5-minute close above the CE level and the ATM PE on the first close below the
PE level inside the window (one each per saved plan); exits use the normal rules.

**Compare settings** (same page): uses the form as the baseline and changes one thing at a time (stop 8/12/15/20%,
break-even stop from Rs 700/800 profit,
trend filter off/15m/60m, entries 09:30-14:30, no entries after 13:00, max 1-2 trades a day, skip Tuesday expiry,
30-minute cooldown) for every ticked strategy. Net P&L is split into the earlier and later half of the period; pick
on the earlier half and check the later half unchanged. The list is short on purpose: trying many combinations on the
same history finds settings that only looked good by luck. Entry hours, max trades a day and "skip Tuesday" can also
be set for a normal run.

Every position change is one guarded SQL update. After a restart, open positions resume with their saved peak and stop, and a position can never close twice.

## Run the local demo (no credentials)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest                          # 123 tests
python scripts/replay_demo.py   # deterministic: webhook -> ATP entry -> every milestone -> target; PE -> stop-loss
```

Try the dashboard locally with the replay feed:

```bash
export ADMIN_PASSWORD_HASH="$(python scripts/hash_password.py)"
TRADING_MODE=paper MARKET_DATA=replay ENFORCE_MARKET_HOURS=false COOKIE_SECURE=false \
ROUTE_SECRET=local-secret TRADINGVIEW_ENABLED=true DATABASE_PATH=data/local.db \
uvicorn app.main:app_factory --factory --host 127.0.0.1 --port 8000
# open http://127.0.0.1:8000 (user: admin), then in another shell:
BASE_URL=http://127.0.0.1:8000 SECRET=local-secret ./scripts/send_sample_alerts.sh
```

`ENFORCE_MARKET_HOURS=false` is for the paper demo only; live mode refuses it.

## Deploy on AWS EC2 (Ubuntu 24.04)

### 1. Elastic IP and security group (AWS Console)

1. **EC2 → Elastic IPs → Allocate Elastic IP address → Allocate.**
2. Select it → **Actions → Associate Elastic IP address** → Resource type *Instance* → choose your instance (and its private IP) → **Associate**.
3. **EC2 → Security Groups →** your instance's group → **Edit inbound rules**:
   * TCP 443 from `0.0.0.0/0` (webhooks and dashboard)
   * TCP 80 from `0.0.0.0/0` (Let's Encrypt certificate and redirect)
   * TCP 22 from **your own IP only** (SSH)

   Do not open 8000; the app listens on 127.0.0.1 only.

### 2. DuckDNS

At duckdns.org, sign in, create `<subdomain>` and set its **current ip** to your Elastic IP, then **update ip**. Check it with `dig +short <subdomain>.duckdns.org`, which must print the Elastic IP. Because the IP is static, no updater cron job is needed.

### 3. Server

```bash
sudo apt update && sudo apt install -y python3-venv git debian-keyring debian-archive-keyring apt-transport-https curl
# Caddy (official repository)
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy

sudo useradd --system --home /opt/nifty-algo --shell /usr/sbin/nologin niftyalgo
sudo git clone https://github.com/frazad09-cell/nifty-algo /opt/nifty-algo   # private repo: use a deploy key or a token
sudo python3 -m venv /opt/nifty-algo/.venv
sudo /opt/nifty-algo/.venv/bin/pip install -r /opt/nifty-algo/requirements.txt
sudo mkdir -p /opt/nifty-algo/data /etc/nifty-algo
sudo chown -R niftyalgo:niftyalgo /opt/nifty-algo/data

sudo cp /opt/nifty-algo/.env.example /etc/nifty-algo/env
sudo /opt/nifty-algo/.venv/bin/python /opt/nifty-algo/scripts/hash_password.py   # paste into ADMIN_PASSWORD_HASH
sudo nano /etc/nifty-algo/env        # PUBLIC_HOSTNAME, ROUTE_SECRET, ELASTIC_IP, ...
sudo chmod 600 /etc/nifty-algo/env

sudo cp /opt/nifty-algo/deploy/nifty-algo.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now nifty-algo
curl -s http://127.0.0.1:8000/healthz

sudo cp /opt/nifty-algo/deploy/Caddyfile /etc/caddy/Caddyfile
sudo sed -i 's/<subdomain>/YOURNAME/' /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile && sudo systemctl reload caddy
curl -s https://YOURNAME.duckdns.org/healthz
```

Update later with: `cd /opt/nifty-algo && sudo git pull && sudo /opt/nifty-algo/.venv/bin/pip install -r requirements.txt && sudo systemctl restart nifty-algo`. Check `journalctl -u nifty-algo -f`, and after a restart confirm in the dashboard that open positions show `RECOVERED`.

## Chartink setup

Settings shows the exact URLs. Create two alerts on your scan (or one alert per scan):

| Chartink alert | Webhook URL field |
|---|---|
| CE (buy call) | `https://<subdomain>.duckdns.org/webhooks/chartink/<indicator>/<route-secret>?side=C` |
| PE (buy put) | `https://<subdomain>.duckdns.org/webhooks/chartink/<indicator>/<route-secret>?side=P` |

Open the scan → **Create/Modify Alert** → paste the URL into **Webhook URL** → Save.

Chartink's native fields (`stocks`, `trigger_prices`, `triggered_at`, `scan_name`, `alert_name`) are stored for audit only; `trigger_prices` are never used as option prices. To bind an indicator to one scan, set *Chartink scan_name must equal* in Settings.

## TradingView setup (optional, paid plan)

Webhook alerts need a paid TradingView plan (Essential or above) **and two-factor authentication turned on** in your TradingView account. Then:

1. Create Alert → **Notifications** tab → tick **Webhook URL** and paste `https://<subdomain>.duckdns.org/webhooks/tradingview/<indicator>/<route-secret>`. CE and PE use the same URL.
2. **Message** field:
   * CE alert: `{"underlying":"NIFTY","action":"BUY","side":"C","signal_time":"{{time}}"}`
   * PE alert: `{"underlying":"NIFTY","action":"BUY","side":"P","signal_time":"{{time}}"}`
3. In Settings, tick **Accept TradingView webhooks** and assign TradingView to the indicator.

## Going live (one Zerodha account)

1. In the Kite developer console (developers.kite.trade), create an app.
   * Set **Redirect URL** to `https://<subdomain>.duckdns.org/kite/callback`.
   * Under **Profile → IP Whitelist**, enter your **Elastic IP**. Since 1 April 2026, Kite rejects API orders from IPs that are not whitelisted. WebSocket data works from any IP.
2. In `/etc/nifty-algo/env`:
   * Market data first: `MARKET_DATA=kite`, `KITE_API_KEY=...`, `KITE_API_SECRET=...`, `ELASTIC_IP=...`.
   * Restart the service and stay in **paper mode with real Kite data** for a while.
3. Every trading morning, open **Settings → Log in to Kite**. Kite access tokens expire daily.
4. In Settings, press **Verify outbound IP**. It must say *matches*.
5. Only then set `TRADING_MODE=live` and `LIVE_TRADING_CONFIRM=I_ACCEPT_REAL_MONEY_RISK`, and restart. The banner turns red.

Your orders stay well under the 10 orders/second threshold, so the exchange tags them with a generic algo ID and no algo registration is needed. Keep the API key, secret and token only in `/etc/nifty-algo/env` and the server database; never paste them in chat, commit them or put them in browser code.

## Security notes

* Admin login uses a PBKDF2 hash from the environment, server-side sessions, CSRF tokens on every write, and a same-origin check for writes and the WebSocket. Failed logins are throttled.
* Route secrets are redacted from app logs, uvicorn access logs and stored payloads (including Chartink's `webhook_url` echo). Caddy has no access log by default.
* Rotate the route secret in Settings if a URL leaks, then update Chartink and TradingView.

## What still needs real accounts

These were not tested here and need your real AWS, DuckDNS, Kite and TradingView accounts:

* Elastic IP association and security groups
* DuckDNS DNS and Caddy's certificate
* Kite login, instrument download, WebSocket ticks
* Real order placement and modification at Zerodha
* TradingView delivery

The test suite covers Kite order behaviour with an in-memory fake exchange (`app/broker.py: FakeBroker`).
