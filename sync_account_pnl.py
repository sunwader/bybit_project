"""
sync_account_pnl.py — синхронизация ВСЕЙ истории закрытого P&L аккаунта с Bybit.
Bull Market Breakout System.

В отличие от sync_trades.py (который работает только со сделками,
открытыми через trade_entry.py), этот скрипт тянет closed P&L по ВСЕМ
инструментам аккаунта напрямую с Bybit — независимо от того, какой
стратегией/вручную была открыта позиция. Данные пишутся в отдельную
таблицу account_pnl и не пересекаются с таблицей trades, которой управляют
monitor.py/sync_trades.py для живых позиций бота.

Использование:
    python sync_account_pnl.py             # инкрементальный синк (последняя страница)
    python sync_account_pnl.py --backfill  # разовое восстановление всей истории
"""

import argparse
import logging
import os
import sys
from datetime import datetime, timedelta

from dotenv import load_dotenv
from pybit.unified_trading import HTTP

from db import init_db, save_account_pnl_rows

# ──────────────────────────────────────────────
# Конфигурация
# ──────────────────────────────────────────────

load_dotenv()

API_KEY    = os.getenv("BYBIT_API_KEY", "")
API_SECRET = os.getenv("BYBIT_API_SECRET", "")
TESTNET    = os.getenv("TESTNET", "false").lower() == "true"

# ──────────────────────────────────────────────
# Логирование
# ──────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.FileHandler("sync_account_pnl.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# Вспомогательные функции
# ──────────────────────────────────────────────

def _ms_to_str(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _record_to_row(r: dict) -> dict | None:
    order_id = r.get("orderId")
    if not order_id:
        return None
    try:
        return {
            "order_id":        order_id,
            "symbol":          r.get("symbol"),
            "side":            r.get("side"),
            "qty":             float(r.get("qty") or 0),
            "avg_entry_price": float(r.get("avgEntryPrice") or 0),
            "avg_exit_price":  float(r.get("avgExitPrice") or 0),
            "closed_pnl":      float(r.get("closedPnl") or 0),
            "opened_time":     _ms_to_str(r.get("createdTime")),
            "closed_time":     _ms_to_str(r.get("updatedTime")),
            "created_at":      datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    except (TypeError, ValueError) as e:
        log.warning(f"Пропускаю запись {order_id}: не удалось разобрать поля ({e})")
        return None


def fetch_page(session: HTTP, cursor: str | None = None, limit: int = 200,
               start_ms: int | None = None, end_ms: int | None = None) -> tuple[list[dict], str | None]:
    """
    Получить одну страницу closed P&L по всем символам сразу.
    startTime/endTime опциональны — но Bybit ограничивает разницу между
    ними максимум 7 днями (ErrCode 10001), поэтому для бэкфилла за весь
    срок жизни аккаунта нужно идти окнами по 7 дней (см. backfill()).
    """
    kwargs = {"category": "linear", "limit": limit}
    if cursor:
        kwargs["cursor"] = cursor
    if start_ms is not None:
        kwargs["startTime"] = start_ms
    if end_ms is not None:
        kwargs["endTime"] = end_ms
    resp = session.get_closed_pnl(**kwargs)
    if resp.get("retCode") != 0:
        raise RuntimeError(f"get_closed_pnl: {resp.get('retMsg')}")
    result = resp.get("result", {})
    return result.get("list", []), result.get("nextPageCursor") or None


# ──────────────────────────────────────────────
# Режимы синхронизации
# ──────────────────────────────────────────────

# Не имеет смысла запрашивать историю раньше первого пополнения счёта —
# ограничивает бэкфилл разумным сроком вместо бесконечного хождения назад.
BACKFILL_EARLIEST = datetime(2026, 4, 1)

# Bybit: startTime/endTime не могут отличаться больше чем на 7 дней.
WINDOW = timedelta(days=7)


def backfill(session: HTTP) -> None:
    """
    Пройти всю доступную историю closed P&L окнами по 7 дней (ограничение
    Bybit на startTime/endTime), от текущего момента назад до
    BACKFILL_EARLIEST, и сохранить всё найденное.
    """
    log.info(f"Бэкфилл всей истории P&L аккаунта (окнами по {WINDOW.days} дней)...")
    end_dt = datetime.now()
    total_seen = 0
    total_inserted = 0
    window_n = 0

    while end_dt > BACKFILL_EARLIEST:
        window_n += 1
        start_dt = end_dt - WINDOW
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms   = int(end_dt.timestamp() * 1000)

        cursor = None
        window_seen = 0
        page = 0
        while True:
            page += 1
            records, cursor = fetch_page(session, cursor=cursor, start_ms=start_ms, end_ms=end_ms)
            if not records:
                break
            rows = [row for r in records if (row := _record_to_row(r)) is not None]
            inserted = save_account_pnl_rows(rows)
            window_seen += len(records)
            total_seen += len(records)
            total_inserted += inserted
            if not cursor:
                break

        log.info(
            f"Окно {window_n} [{start_dt:%Y-%m-%d} -> {end_dt:%Y-%m-%d}]: "
            f"получено {window_seen} записей ({page} стр.)"
        )
        end_dt = start_dt

    log.info(f"Бэкфилл завершён: всего просмотрено {total_seen}, новых записей {total_inserted}")


def sync_recent(session: HTTP) -> None:
    """Инкрементальный синк — одна страница последних записей."""
    records, _ = fetch_page(session, limit=50)
    if not records:
        log.info("Новых закрытых записей нет")
        return

    rows = [row for r in records if (row := _record_to_row(r)) is not None]
    inserted = save_account_pnl_rows(rows)
    log.info(f"Проверено {len(records)} последних записей, новых {inserted}")


# ──────────────────────────────────────────────
# Точка входа
# ──────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Синхронизация P&L аккаунта с Bybit")
    parser.add_argument("--backfill", action="store_true",
                         help="Разово восстановить всю историю (иначе — инкрементальный синк)")
    args = parser.parse_args()

    log.info("=" * 50)
    log.info(f"sync_account_pnl запущен: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    init_db()

    session = HTTP(
        testnet=TESTNET,
        api_key=API_KEY,
        api_secret=API_SECRET,
    )

    if args.backfill:
        backfill(session)
    else:
        sync_recent(session)

    log.info("sync_account_pnl завершён")


if __name__ == "__main__":
    main()
