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


def find_closing_pnl_for_trade(session: HTTP, trade: dict) -> dict | None:
    """
    Найти запись closed_pnl на Bybit, которая соответствует ИМЕННО этой
    сделке из БД — по совпадению цены входа и по времени (закрытие не может
    быть раньше открытия). Простой факт, что на символе сейчас снова есть
    открытая позиция, не означает, что это та же самая сделка — символ мог
    закрыться и переоткрыться уже несколько раз с тех пор, поэтому сверяться
    с "сейчас на бирже есть позиция" недостаточно.
    """
    symbol      = trade["symbol"]
    entry_price = float(trade.get("entry_price") or 0)
    opened_raw  = trade.get("created_at") or f"{trade.get('date', '')} {trade.get('time', '')}"

    opened_dt = None
    try:
        opened_dt = datetime.fromisoformat(opened_raw)
    except (ValueError, TypeError):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                opened_dt = datetime.strptime(opened_raw, fmt)
                break
            except (ValueError, TypeError):
                continue

    records = get_recent_closed_pnl(session, symbol, limit=50)
    candidates = []
    for r in records:
        try:
            r_entry = float(r.get("avgEntryPrice") or 0)
            r_created_ms = int(r.get("createdTime") or 0)
        except (TypeError, ValueError):
            continue

        if entry_price and r_entry and abs(r_entry - entry_price) / entry_price > 0.005:
            continue  # цена входа не совпадает — это другая сделка на этом символе

        if opened_dt and r_created_ms:
            r_created = datetime.fromtimestamp(r_created_ms / 1000)
            if r_created < opened_dt - timedelta(minutes=5):
                continue  # это закрытие относится к более ранней сделке на символе

        candidates.append(r)

    if not candidates:
        return None

    # Берём самое раннее подходящее закрытие — это закрытие именно этой сделки,
    # а не более поздних переоткрытий того же символа.
    candidates.sort(key=lambda r: int(r.get("updatedTime") or 0))
    return candidates[0]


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


def close_trade_from_record(sym: str, t: dict, exit_price: float,
                             realized_pnl: float | None) -> None:
    """Закрыть одну сделку в БД по найденным данным о выходе и уведомить в Telegram."""
    trade_id = t["id"]
    entry    = float(t.get("entry_price") or 0)
    stop     = float(t.get("stop_price") or 0)
    tp1      = float(t.get("tp1") or 0)
    tp2      = float(t.get("tp2") or 0)
    qty      = float(t.get("qty_total") or 0)
    risk_amt = float(t.get("risk_amount") or 1)

    exit_type = determine_exit_type(exit_price, entry, stop, tp1, tp2)
    pnl = realized_pnl if realized_pnl is not None else (exit_price - entry) * qty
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

    # Текущие открытые позиции на Bybit — используются только как fallback,
    # НЕ как единственный критерий "сделка ещё открыта": символ мог
    # закрыться и переоткрыться заново после того, как бот вошёл в него.
    bybit_positions = get_bybit_positions(session)
    log.info(f"Открытые позиции на Bybit: {list(bybit_positions.keys()) or 'нет'}")

    for t in open_trades:
        sym      = t["symbol"]
        trade_id = t["id"]
        entry    = float(t.get("entry_price") or 0)

        # Ищем закрытие ИМЕННО этой сделки — по совпадению цены входа и
        # времени, а не по факту "сейчас на символе нет позиции".
        record = find_closing_pnl_for_trade(session, t)

        if record is not None:
            exit_price = float(record.get("avgExitPrice", 0)) or entry
            realized_pnl = float(record.get("closedPnl", 0))
            log.info(f"{sym} #{trade_id}: найдено закрытие в истории Bybit, синхронизирую...")
            close_trade_from_record(sym, t, exit_price, realized_pnl)
            continue

        # Закрытие не нашлось. Проверяем, совпадает ли текущая открытая
        # позиция на символе (если есть) с нашей записью по цене входа.
        pos = bybit_positions.get(sym)
        if pos:
            pos_entry = float(pos.get("avgPrice") or 0)
            if entry and pos_entry and abs(pos_entry - entry) / entry < 0.005:
                log.info(f"{sym} #{trade_id}: позиция ещё открыта (цена входа совпадает), пропускаю")
            else:
                log.warning(
                    f"{sym} #{trade_id}: на символе есть позиция, но по другой цене "
                    f"входа ({pos_entry} vs {entry}) — исходная сделка, похоже, уже "
                    f"закрылась, но запись о закрытии не найдена в истории Bybit "
                    f"(лимит истории?). Оставляю открытой для ручной проверки."
                )
            continue

        # Позиции на символе нет вообще, а закрытие в истории не нашлось —
        # крайний случай (например, история Bybit не содержит эту запись).
        log.warning(
            f"{sym} #{trade_id}: позиции нет и закрытие не найдено в истории — "
            f"оставляю открытой для ручной проверки"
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
