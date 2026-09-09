"""
monitor.py — мониторинг открытых позиций.
Bull Market Breakout System.

Запускается каждые 5 минут через systemd.
Переносит стоп в безубыток когда позиция достигает +1R прибыли.

Логика:
    1R достигнут (прибыль >= риск) → стоп = вход + 0.1% (буфер)
    TP1 исполнен (цена >= tp1)     → стоп = вход + 1% (дополнительная защита)
"""

import logging
import os
import sys
import requests
from decimal import Decimal, ROUND_DOWN
from datetime import datetime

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

# Буфер над входом при переносе стопа в безубыток (0.1%)
BREAKEVEN_BUFFER = 0.001

# ──────────────────────────────────────────────
# Логирование
# ──────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.FileHandler("monitor.log", encoding="utf-8"),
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
# Вспомогательные функции
# ──────────────────────────────────────────────

def round_price(price: float, tick_size: float) -> float:
    tick = Decimal(str(tick_size))
    p    = Decimal(str(price))
    return float((p / tick).to_integral_value(rounding=ROUND_DOWN) * tick)


def get_tick_size(session: HTTP, symbol: str) -> float:
    try:
        resp = session.get_instruments_info(category="linear", symbol=symbol)
        info = resp["result"]["list"][0]["priceFilter"]
        return float(info["tickSize"])
    except Exception:
        return 0.0001


def get_current_stop(session: HTTP, symbol: str) -> float:
    """Получить текущий стоп-лосс позиции с Bybit."""
    try:
        resp = session.get_positions(category="linear", symbol=symbol)
        pos  = resp.get("result", {}).get("list", [])
        if pos:
            return float(pos[0].get("stopLoss", 0))
    except Exception:
        pass
    return 0.0


# ──────────────────────────────────────────────
# Основная логика
# ──────────────────────────────────────────────

def check_and_move_stops(session: HTTP) -> None:
    trades = get_all_trades()
    open_trades = [t for t in trades if t.get("status") == "open"]

    if not open_trades:
        log.info("Открытых позиций нет")
        return

    log.info(f"Проверяю {len(open_trades)} открытых позиций...")

    for t in open_trades:
        symbol     = t.get("symbol")
        entry      = float(t.get("entry_price") or 0)
        stop       = float(t.get("stop_price") or 0)
        risk_pct   = float(t.get("stop_distance_pct") or 0.06)
        tp1          = float(t.get("tp1") or 0)
        trailing_pct = float(t.get("trailing_pct") or 0.10)
        trade_id     = t["id"]

        if not symbol or not entry or not stop:
            continue

        # Текущая цена
        try:
            resp  = session.get_tickers(category="linear", symbol=symbol)
            price = float(resp["result"]["list"][0]["lastPrice"])
        except Exception as e:
            log.warning(f"{symbol}: не удалось получить цену — {e}")
            continue

        risk_usd      = entry * risk_pct
        breakeven_stop = round(entry * (1 + BREAKEVEN_BUFFER), 6)
        profit_pct    = (price - entry) / entry

        log.info(
            f"{symbol} #{trade_id}: цена={price:.4f} вход={entry:.4f} "
            f"стоп={stop:.4f} прибыль={profit_pct*100:.2f}%"
        )

        # Ступенчатый трейлинг стопа
        profit_usd = (price - entry) * float(t.get("qty_total") or 0)
        one_r_usd  = risk_usd * float(t.get("qty_total") or 0)
        if profit_usd < one_r_usd:
            log.info(f"  → +1R не достигнут (прибыль ${profit_usd:.2f} < риск ${one_r_usd:.2f})")
            continue
        # Ступени: +1R→BE, +2R→+1R, +3R→+2R, +4R→+3R
        tick_size = get_tick_size(session, symbol)
        if tick_size == 0:
            tick_size = 0.0001
        profit_in_r = profit_usd / one_r_usd if one_r_usd > 0 else 0
        if profit_in_r >= 4:
            new_stop = round_price(entry * (1 + 3 * risk_pct), tick_size)
            reason   = f"+{profit_in_r:.1f}R → стоп на +3R"
        elif profit_in_r >= 3:
            new_stop = round_price(entry * (1 + 2 * risk_pct), tick_size)
            reason   = f"+{profit_in_r:.1f}R → стоп на +2R"
        elif profit_in_r >= 2:
            new_stop = round_price(entry * (1 + risk_pct), tick_size)
            reason   = f"+{profit_in_r:.1f}R → стоп на +1R"
        else:
            new_stop = round_price(entry * (1 + BREAKEVEN_BUFFER), tick_size)
            reason   = "+1R достигнут → безубыток"
                # Проверяем текущий стоп на Bybit (не двигать если уже выставлен правильно)
        current_bybit_stop = get_current_stop(session, symbol)
        if current_bybit_stop >= new_stop:
            log.info(f"  → стоп на Bybit ({current_bybit_stop:.4f}) уже >= нового ({new_stop:.4f})")
            # Обновляем БД если там устаревшее значение
            if stop < new_stop:
                update_trade(trade_id, {"stop_price": new_stop})
            continue

        # Двигаем стоп на Bybit
        try:
            trailing_distance = round(entry * trailing_pct, 8)
            session.set_trading_stop(
                category="linear",
                symbol=symbol,
                stopLoss=str(new_stop),
                slTriggerBy="LastPrice",
                trailingStop=str(trailing_distance),
                positionIdx=0,
            )
            log.info(f"  ✓ {symbol} стоп перенесён: {stop:.4f} → {new_stop:.4f} ({reason})")

            # Обновляем БД
            update_trade(trade_id, {"stop_price": new_stop})

            tg_send(
                f"🔒 <b>{symbol}</b> — стоп перенесён в безубыток\n"
                f"   Причина: {reason}\n"
                f"   Новый стоп: <code>${new_stop}</code>\n"
                f"   Цена входа: <code>${entry}</code>\n"
                f"   Текущая цена: <code>${price:.4f}</code>"
            )

        except Exception as e:
            log.error(f"  ✗ {symbol}: ошибка при установке стопа — {e}")


def main() -> None:
    log.info("=" * 50)
    log.info(f"Monitor запущен: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    init_db()

    session = HTTP(
        testnet=TESTNET,
        api_key=API_KEY,
        api_secret=API_SECRET,
    )

    check_and_move_stops(session)

    log.info("Monitor завершён")


if __name__ == "__main__":
    main()
