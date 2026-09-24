"""
sync_trades.py — синхронизация статусов сделок с Bybit.
Bull Market Breakout System.

Запускается каждые 5 минут через systemd (тот же таймер что и monitor.py,
или отдельный). Проверяет открытые сделки в БД и закрывает те,
по которым позиция на Bybit уже не существует.

Логика определения типа выхода:
    - Цена выхода ниже стопа       → stop_loss
    - Цена выхода выше TP1         → tp1
    - Цена выхода выше TP2         → tp2
    - Иначе                        → manual
"""

import logging
import os
import sys
import requests
from datetime import datetime, timedelta

from dotenv import load_dotenv
from pybit.unified_trading import HTTP

from db import init_db, get_all_trades, update_trade

# ──────────────────────────────────────────────
# Конфигурация
# ──────────────────────────────────────────────

load_dotenv()

API_KEY    = os.getenv("BYBIT_API_KEY", "")
API_SECRET = os.getenv("BYBIT_API_SECRET", "")
TESTNET    = os.getenv("TESTNET", "false").lower() == "true"

TELEGRAM_TOKEN   = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# ──────────────────────────────────────────────
# Логирование
# ──────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.FileHandler("sync_trades.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# Telegram
# ──────────────────────────────────────────────

def tg_send(text: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as e:
        log.warning(f"Telegram: {e}")


# ──────────────────────────────────────────────
# Основная логика
# ──────────────────────────────────────────────

def get_bybit_positions(session: HTTP) -> dict[str, dict]:
    """
    Получить все открытые позиции на Bybit.
    Возвращает dict: symbol -> position_data.
    Только позиции с size > 0.
    """
    resp = session.get_positions(category="linear", settleCoin="USDT")
    result = {}
    for pos in resp.get("result", {}).get("list", []):
        size = float(pos.get("size", 0))
        if size > 0:
            result[pos["symbol"]] = pos
    return result


def get_recent_closed_pnl(session: HTTP, symbol: str, limit: int = 50) -> list[dict]:
    """
    Получить историю закрытых P&L по символу за последние записи.
    """
    try:
        resp = session.get_closed_pnl(
            category="linear",
            symbol=symbol,
            limit=limit,
        )
        return resp.get("result", {}).get("list", [])
    except Exception:
        return []


def parse_trade_time(raw: str | None) -> datetime | None:
    """Время входа сделки из БД (created_at в ISO или 'date time') — локальное время сервера."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt)
            except (ValueError, TypeError):
                continue
    return None


def trade_open_time(trade: dict) -> datetime | None:
    return parse_trade_time(trade.get("created_at")) or parse_trade_time(
        f"{trade.get('date', '')} {trade.get('time', '')}".strip()
    )


def collect_trade_records(records: list[dict], trade: dict,
                          next_open: datetime | None = None,
                          used_ids: set | None = None) -> list[dict]:
    """
    Отобрать ВСЕ записи closed_pnl, относящиеся к этой сделке.

    Одна сделка на Bybit — это несколько записей: частичное закрытие по TP1
    и закрытие runner'а (стоп/трейлинг/ручное). Поэтому берём все, а не одну:
    - цена входа совпадает со сделкой (в пределах 0.5%);
    - закрытие не раньше входа сделки;
    - закрытие раньше входа СЛЕДУЮЩЕЙ сделки по тому же символу (иначе это уже
      её записи — символ мог переоткрыться по близкой цене).
    """
    entry_price = float(trade.get("entry_price") or 0)
    opened_dt = trade_open_time(trade)
    out = []
    for r in records:
        try:
            r_entry = float(r.get("avgEntryPrice") or 0)
            r_closed_ms = int(r.get("updatedTime") or 0)
        except (TypeError, ValueError):
            continue
        if used_ids is not None and r.get("orderId") in used_ids:
            continue
        if entry_price and r_entry and abs(r_entry - entry_price) / entry_price > 0.005:
            continue
        if r_closed_ms:
            r_closed = datetime.fromtimestamp(r_closed_ms / 1000)
            if opened_dt and r_closed < opened_dt - timedelta(minutes=5):
                continue
            if next_open and r_closed >= next_open:
                continue
        out.append(r)
    out.sort(key=lambda r: int(r.get("updatedTime") or 0))
    return out


def find_trade_records(session: HTTP, trade: dict, next_open: datetime | None,
                       used_ids: set | None = None) -> list[dict]:
    records = get_recent_closed_pnl(session, trade["symbol"], limit=100)
    return collect_trade_records(records, trade, next_open, used_ids)


def summarize_records(records: list[dict], fallback_entry: float) -> tuple[float, float, float]:
    """(суммарный P&L, средневзвешенная цена выхода, цена последнего закрытия)."""
    pnl = sum(float(r.get("closedPnl") or 0) for r in records)
    w_sum = q_sum = 0.0
    for r in records:
        q = float(r.get("closedSize") or r.get("qty") or 0)
        px = float(r.get("avgExitPrice") or 0)
        if q > 0 and px > 0:
            w_sum += q * px
            q_sum += q
    avg_exit = (w_sum / q_sum) if q_sum else fallback_entry
    last_exit = float(records[-1].get("avgExitPrice") or 0) or avg_exit
    return pnl, avg_exit, last_exit


def determine_exit_type(exit_price: float, entry: float, stop: float,
                        tp1: float, tp2: float) -> str:
    """Определить тип выхода по цене."""
    if tp2 and exit_price >= tp2 * 0.99:
        return "tp2"
    if tp1 and exit_price >= tp1 * 0.99:
        return "tp1"
    if stop and exit_price <= stop * 1.01:
        return "stop_loss"
    return "manual"


def close_trade_from_records(sym: str, t: dict, records: list[dict]) -> None:
    """
    Закрыть сделку в БД по ВСЕМ её закрытиям на Bybit (TP1 + runner) и
    уведомить в Telegram. P&L — сумма по всем записям, цена выхода —
    средневзвешенная по объёму, тип выхода — по последнему закрытию.
    """
    trade_id = t["id"]
    entry    = float(t.get("entry_price") or 0)
    stop     = float(t.get("stop_price") or 0)
    tp1      = float(t.get("tp1") or 0)
    tp2      = float(t.get("tp2") or 0)
    risk_amt = float(t.get("risk_amount") or 1)

    pnl, exit_price, last_exit = summarize_records(records, entry)
    exit_type = determine_exit_type(last_exit, entry, stop, tp1, tp2)
    result_r = round(pnl / risk_amt, 2) if risk_amt else 0.0

    update_trade(trade_id, {
        "status":     "closed",
        "exit_price": exit_price,
        "exit_type":  exit_type,
        "result_usd": round(pnl, 4),
        "result_r":   result_r,
    })

    log.info(
        f"  #{trade_id} {sym}: закрыта @ ${exit_price:.4f} "
        f"тип={exit_type} P&L={pnl:+.2f}$ R={result_r:+.2f}"
    )

    emoji = "✅" if pnl > 0 else "🔴"
    tg_send(
        f"{emoji} <b>{sym}</b> — позиция закрыта\n"
        f"   Тип: {exit_type}\n"
        f"   Вход:  <code>${entry:.4f}</code>\n"
        f"   Выход: <code>${exit_price:.4f}</code>\n"
        f"   P&L:   <code>{pnl:+.2f} USDT</code>  ({result_r:+.2f}R)"
    )


def sync(session: HTTP) -> None:
    trades = get_all_trades()
    open_trades = [t for t in trades if t.get("status") == "open"]

    if not open_trades:
        log.info("Открытых сделок в БД нет")
        return

    log.info(f"Проверяю {len(open_trades)} открытых сделок в БД...")

    bybit_positions = get_bybit_positions(session)
    log.info(f"Открытые позиции на Bybit: {list(bybit_positions.keys()) or 'нет'}")

    # Момент входа следующей сделки по тому же символу — верхняя граница для
    # записей закрытия текущей (см. collect_trade_records).
    opens_by_symbol: dict[str, list[tuple[datetime, int]]] = {}
    for t in trades:
        ot = trade_open_time(t)
        if ot:
            opens_by_symbol.setdefault(t["symbol"], []).append((ot, t["id"]))
    for lst in opens_by_symbol.values():
        lst.sort()

    def next_open_after(t: dict) -> datetime | None:
        ot = trade_open_time(t)
        for o, tid in opens_by_symbol.get(t["symbol"], []):
            if ot and o > ot and tid != t["id"]:
                return o
        return None

    used_ids: set = set()

    for t in sorted(open_trades, key=lambda x: trade_open_time(x) or datetime.min):
        sym      = t["symbol"]
        trade_id = t["id"]
        entry    = float(t.get("entry_price") or 0)

        # 1) Пока позиция ЭТОЙ сделки открыта на бирже — сделка остаётся open,
        #    даже если TP1 уже частично закрыл её: runner (80%) ещё в игре, и
        #    monitor.py должен продолжать вести его стоп.
        pos = bybit_positions.get(sym)
        if pos:
            pos_entry = float(pos.get("avgPrice") or 0)
            if entry and pos_entry and abs(pos_entry - entry) / entry < 0.005:
                log.info(f"{sym} #{trade_id}: позиция ещё открыта (цена входа совпадает), пропускаю")
                continue

        # 2) Позиция этой сделки плоская — собираем ВСЕ её закрытия (TP1 +
        #    runner) и закрываем сделку по их сумме.
        records = find_trade_records(session, t, next_open_after(t), used_ids)
        if records:
            used_ids.update(r.get("orderId") for r in records)
            log.info(f"{sym} #{trade_id}: позиция закрыта, записей закрытия: {len(records)}, синхронизирую...")
            close_trade_from_records(sym, t, records)
            continue

        log.warning(
            f"{sym} #{trade_id}: позиция закрыта, но записей закрытия в истории Bybit "
            f"не найдено — оставляю открытой для ручной проверки"
        )


def main() -> None:
    log.info("=" * 50)
    log.info(f"Sync запущен: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    init_db()

    session = HTTP(
        testnet=TESTNET,
        api_key=API_KEY,
        api_secret=API_SECRET,
    )

    sync(session)

    log.info("Sync завершён")


if __name__ == "__main__":
    main()
