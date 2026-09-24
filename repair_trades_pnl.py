"""
repair_trades_pnl.py — разовый пересчёт P&L сделок бота по данным Bybit.

Старый sync_trades.py закрывал сделку по первой записи closed_pnl (частичный
TP1) и не учитывал закрытие runner'а — result_usd/result_r у таких сделок
занижены. Скрипт:
  1. для каждой закрытой сделки суммирует ВСЕ её закрытия из account_pnl
     (та же логика отбора, что в sync_trades.collect_trade_records) и
     обновляет result_usd / result_r / exit_price;
  2. находит сделки, помеченные закрытыми, но чей runner ещё открыт на Bybit,
     и возвращает их в статус open (чтобы monitor.py снова вёл их стоп).

По умолчанию — dry-run (ничего не пишет). Запись: --apply (перед ней
делается копия trades.db).

    python3 repair_trades_pnl.py            # показать, что изменится
    python3 repair_trades_pnl.py --apply    # применить
    python3 repair_trades_pnl.py --no-bybit # без обращения к Bybit (не трогать статусы)
"""

import argparse
import shutil
import sqlite3
from datetime import datetime

from db import DB_PATH, get_connection, update_trade
from sync_trades import (
    collect_trade_records, get_bybit_positions, trade_open_time,
)


def load(conn):
    trades = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY id")]
    ap = [dict(r) for r in conn.execute("SELECT * FROM account_pnl")]
    return trades, ap


def ap_as_bybit_records(rows):
    """Строки account_pnl -> формат записей Bybit, который понимает collect_trade_records."""
    out = []
    for r in rows:
        try:
            upd = datetime.strptime(r["closed_time"], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            continue
        out.append({
            "orderId": r["order_id"],
            "symbol": r["symbol"],
            "avgEntryPrice": r["avg_entry_price"],
            "avgExitPrice": r["avg_exit_price"],
            "closedPnl": r["closed_pnl"],
            "closedSize": r["qty"],
            "updatedTime": int(upd.timestamp() * 1000),
        })
    return out


def main() -> None:
    ap_ = argparse.ArgumentParser()
    ap_.add_argument("--apply", action="store_true")
    ap_.add_argument("--no-bybit", action="store_true")
    args = ap_.parse_args()

    conn = get_connection()
    trades, ap_rows = load(conn)
    conn.close()

    records_all = ap_as_bybit_records(ap_rows)
    by_sym_rec = {}
    for r in records_all:
        by_sym_rec.setdefault(r["symbol"], []).append(r)

    opens = {}
    for t in trades:
        ot = trade_open_time(t)
        if ot:
            opens.setdefault(t["symbol"], []).append((ot, t["id"]))
    for v in opens.values():
        v.sort()

    def next_open(t):
        ot = trade_open_time(t)
        for o, tid in opens.get(t["symbol"], []):
            if ot and o > ot and tid != t["id"]:
                return o
        return None

    positions = {}
    if not args.no_bybit:
        import os
        from dotenv import load_dotenv
        from pybit.unified_trading import HTTP
        load_dotenv()
        session = HTTP(testnet=os.getenv("TESTNET", "false").lower() == "true",
                       api_key=os.getenv("BYBIT_API_KEY", ""),
                       api_secret=os.getenv("BYBIT_API_SECRET", ""))
        positions = get_bybit_positions(session)

    used = set()
    updates, reopen = [], []
    for t in sorted(trades, key=lambda x: trade_open_time(x) or datetime.min):
        if t["status"] != "closed":
            continue
        entry = float(t.get("entry_price") or 0)

        # runner ещё торгуется на Bybit -> вернуть сделку в open
        pos = positions.get(t["symbol"])
        latest = max((tid for _, tid in opens.get(t["symbol"], [])), default=None)
        if pos and t["id"] == latest:
            pe = float(pos.get("avgPrice") or 0)
            if entry and pe and abs(pe - entry) / entry < 0.005:
                reopen.append(t)
                continue

        recs = collect_trade_records(by_sym_rec.get(t["symbol"], []), t, next_open(t), used)
        if not recs:
            continue
        used.update(r["orderId"] for r in recs)
        pnl = sum(float(r["closedPnl"]) for r in recs)
        wq = sum(float(r["closedSize"]) for r in recs if float(r["closedSize"]) > 0)
        wexit = (sum(float(r["closedSize"]) * float(r["avgExitPrice"]) for r in recs) / wq) if wq else t["exit_price"]
        risk = float(t.get("risk_amount") or 0)
        new = {"result_usd": round(pnl, 4), "exit_price": round(wexit, 8)}
        if risk:
            new["result_r"] = round(pnl / risk, 2)
        old = t["result_usd"]
        if old is None or abs(pnl - float(old)) > 0.01:
            updates.append((t, new, len(recs)))

    print(f"Сделок с изменённым P&L: {len(updates)}")
    tot_old = sum(float(t["result_usd"] or 0) for t, _, _ in updates)
    tot_new = sum(n["result_usd"] for _, n, _ in updates)
    for t, n, k in updates:
        print(f"  #{t['id']:4d} {t['symbol']:12s} записей={k}  ${float(t['result_usd'] or 0):+8.2f} -> ${n['result_usd']:+8.2f}"
              f"  R {t['result_r']} -> {n.get('result_r')}")
    print(f"Итого по изменённым: ${tot_old:+.2f} -> ${tot_new:+.2f}  (разница ${tot_new - tot_old:+.2f})")
    print(f"К возврату в статус open (runner ещё на бирже): {[ (t['id'], t['symbol']) for t in reopen ]}")

    if not args.apply:
        print("\nDRY-RUN: ничего не записано. Для применения: --apply")
        return

    backup = f"{DB_PATH}.bak_repair_{datetime.now():%Y%m%d_%H%M%S}"
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(backup)
    src.backup(dst)
    src.close(); dst.close()
    print(f"\nБэкап БД: {backup}")

    for t, n, _ in updates:
        update_trade(t["id"], n)
    for t in reopen:
        update_trade(t["id"], {"status": "open", "exit_price": None, "exit_type": None,
                               "result_usd": None, "result_r": None})
    print(f"Применено: обновлено {len(updates)}, возвращено в open {len(reopen)}")


if __name__ == "__main__":
    main()
