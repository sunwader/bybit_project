# Bybit Auto Trading Bot — Project Context

## Server
- **SSH:** `root@5.35.44.92 -p 2222`
- **Project path:** `/root/bybit_project/`
- **Note:** SSH from PowerShell (exit code 255 always) — use patches via Python in open SSH session
- **Deploy method for Cyrillic code:** `python3 -c "import base64; exec(base64.b64decode('...').decode())"`

## Services (systemd)
| Service | Purpose |
|---|---|
| `bybit-scheduler.service` | Main loop: scan → signal → open trade |
| `bybit-app.service` | Flask web journal (trade history) |
| `bybit-monitor.timer` | Runs monitor.py every few minutes |

- `trade_entry.py` and `monitor.py` are subprocesses — no restart needed after patching
- `scheduler.py` changes require: `systemctl restart bybit-scheduler.service`
- Logs: `tail -f /root/bybit_project/scheduler.log`

## Key Files
| File | Role |
|---|---|
| `scheduler.py` | Main loop, Telegram commands, calls scanner + trade_entry |
| `scanner.py` | Finds breakout candidates, RS filter |
| `trade_entry.py` | Opens position on Bybit (limit order + TP + stop) |
| `monitor.py` | Manages stop-loss (step-up trailing) |
| `sync_trades.py` | Syncs closed positions from Bybit → DB |
| `app.py` | Flask web journal |
| `db.py` | SQLite helpers |
| `trades.db` | SQLite database |

## Strategy: Bull Market Breakout
- **Entry:** 20-candle high breakout, limit order at breakout level
- **Risk:** 3% per trade, leverage x3
- **Stop:** ATR-based (min 6% from entry), stored as decimal in DB (`stop_distance_pct = 0.06`, NOT `6.0`)
- **TP1:** +2R, closes 20% of position (limit order placed immediately after fill)
- **TP2:** disabled (was 30% at +4R — removed)
- **Runner:** 80% of position, managed by trailing stop

## Filters
| Filter | Value |
|---|---|
| BTC regime | Swing lows ascending + price above EMA50/EMA200 on 4H |
| Volume 24H | ≥ $20M |
| Open Interest | ≥ $20M |
| Spread | ≤ 0.1% |
| Funding rate | ≤ 0.05% |
| RS override | Altcoin outperforms BTC by ≥ +5% over 24H → bypasses BTC filter |

## Stop Management (monitor.py)
Step-up trailing — stop rises as profit accumulates:
- **+1R profit** → stop to breakeven (entry + 0.1% buffer)
- **+2R profit** → stop to +1R
- **+3R profit** → stop to +2R
- **+4R profit** → stop to +3R

On each step, Bybit trailing stop is also activated: `trailingStop = entry × trailing_pct`

## Telegram Commands
- `/scan` — force immediate scan
- `/status` — bot status + balance
- `/stop` — stop scheduler

## Database
- **Path:** `/root/bybit_project/trades.db`
- **Tables:** `trades`, `transfers`
- **Important:** `stop_distance_pct` stored as decimal (e.g. `0.06` = 6%) — do NOT divide by 100 again
- `transfers` table: tracks deposits/withdrawals for adjusted P&L calculation

## Known Bugs Fixed
1. **Telegram commands not responding** — sequential `tg_check_command()` calls consumed each other's offset. Fixed with `tg_check_all_commands()` single API call.
2. **Breakeven stop firing immediately** — `risk_pct = float(...) / 100` double-divided decimal. Fixed by removing `/ 100`.
3. **False "order placed" Telegram messages** — `trade_entry.py` exited with `sys.exit(0)` on filter rejection. Fixed: exit(1) for all rejections.
4. **RS override not passed to trade_entry.py** — scanner marked candidates as RS override but trade_entry.py re-ran BTC filter. Fixed: `--rs-override` CLI flag.
5. **Double logging** — `FileHandler` in Python + `StandardOutput=append` in systemd both wrote to same file. Fixed: removed FileHandler, systemd handles file capture.
6. **Duplicate scan on /scan** — `/scan` triggered scan both in command handler AND in regular cycle. Fixed: removed redundant handler from top of main loop.
7. **XAUTUSDT duplicate trades (IDs 5,6)** — same position recorded 3x by sync_trades.py. Deleted duplicates.

## P&L Accounting
- Journal at `app.py` shows **adjusted P&L** = trade P&L + withdrawals − deposits
- Withdrawals/deposits tracked in `transfers` table
- To add a transfer: `sqlite3 /root/bybit_project/trades.db "INSERT INTO transfers (date, amount, direction, note) VALUES ('2026-08-28', 30.0, 'withdrawal', 'note');"`

## Patching Best Practices
```bash
# 1. Check exact text before patching
python3 -c "s=open('/root/bybit_project/FILE.py').read(); idx=s.find('search_term'); print(repr(s[idx-50:idx+200]))"

# 2. Apply patch
python3 << 'EOF'
s = open('/root/bybit_project/FILE.py').read()
s = s.replace('old', 'new')
open('/root/bybit_project/FILE.py', 'w').write(s)
import subprocess
r = subprocess.run(['python3', '-m', 'py_compile', '/root/bybit_project/FILE.py'])
print('syntax:', 'OK' if r.returncode==0 else 'ERROR')
EOF

# 3. For Cyrillic in strings — use heredoc << 'EOF' (not python3 -c)
# 4. For complex patches — use base64 encoding
```
