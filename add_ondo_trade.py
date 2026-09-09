"""
Добавить позицию ONDOUSDT в базу данных.
Запусти на сервере: python3 add_ondo_trade.py
"""

import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "trades.db"

entry     = 0.352
qty       = 142.0
leverage  = 3
stop_pct  = 3.0

stop_price = round(entry * (1 - stop_pct / 100), 4)
tp1        = round(entry * 1.03, 4)
tp2        = round(entry * 1.06, 4)
notional   = round(entry * qty, 4)
margin     = round(notional / leverage, 2)
risk_amt   = round(notional * stop_pct / 100, 4)

# Дата открытия — вчерашний день (когда реально открылась)
opened_at  = datetime(2026, 5, 6, 14, 7)

conn = sqlite3.connect(DB_PATH)
cursor = conn.execute("""
INSERT INTO trades (
    date, time, symbol,
    entry_price, breakout_level, stop_price, stop_distance_pct,
    position_notional, leverage, required_margin,
    risk_amount, risk_pct,
    tp1, tp2,
    qty_total, qty_tp1, qty_tp2, qty_runner,
    status, notes, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
""", (
    opened_at.strftime("%Y-%m-%d"),
    opened_at.strftime("%H:%M"),
    "ONDOUSDT",
    entry, entry, stop_price, stop_pct,
    notional, leverage, margin,
    risk_amt, stop_pct,
    tp1, tp2,
    qty, round(qty * 0.5, 1), round(qty * 0.3, 1), round(qty * 0.2, 1),
    "open",
    "Открыта вручную — лимитный ордер передвинут на Bybit 2026-05-06",
    opened_at.strftime("%Y-%m-%d %H:%M:%S"),
    opened_at.strftime("%Y-%m-%d %H:%M:%S"),
))
conn.commit()
trade_id = cursor.lastrowid
conn.close()

print(f"✅ ONDOUSDT добавлена в БД. ID записи: {trade_id}")
print(f"   Вход:     ${entry}")
print(f"   Кол-во:   {qty}")
print(f"   Стоп:     ${stop_price}  (-{stop_pct}%)")
print(f"   TP1:      ${tp1}")
print(f"   TP2:      ${tp2}")
print(f"   Маржа:    ${margin}")
print(f"   Риск:     ${risk_amt}")
print(f"\nОткрой веб-журнал — сделка должна появиться.")
