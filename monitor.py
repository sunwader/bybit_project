"""
monitor.py — мониторинг открытых позиций.
Bull Market Breakout System.

Запускается каждые 5 минут через systemd.
Подтягивает стоп по ступеням прибыли (STOP_LADDER) и держит нативный трейлинг.

Логика:
    +1R    → стоп = вход + 0.1% (безубыток)
    +1.25R → стоп на +0.25R,  +1.5R → +0.5R
    +2R → +1R,  +3R → +2R,  +4R → +3R
    Трейлинг запускается и тогда, когда стоп уже выставлен вручную.
"""

import csv
import json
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

# Ступени стопа: (прибыль, R) -> (уровень стопа, R от входа), от старшей к младшей.
# До первой ступени (от +1R) стоп стоит в безубытке. Ступени +1.25R и +1.5R
# закрывают «мёртвую зону» между +1R и TP1 (+2R): по симуляции на реальных
# входах ~28% сделок доходили туда и отдавали прибыль обратно в ноль.
# Ступень плотнее (+1.75R -> +0.75R) уже вредит — стоп выбивает runner'ы.
STOP_LADDER = ((4.0, 3.0), (3.0, 2.0), (2.0, 1.0), (1.5, 0.5), (1.25, 0.25))

# Правило «слабость BTC» (только уведомления, ничего не закрывает):
# BTC упал на BTC_WEAK_DROP_PCT % и больше за BTC_WEAK_WINDOW_H часов ->
# позиции ниже BTC_WEAK_KEEP_R рекомендуется срезать, остальным — стоп в
# безубыток. Подобрано симуляцией на реальных входах (см. историю коммитов).
BTC_WEAK_DROP_PCT = float(os.getenv("BTC_WEAK_DROP_PCT", "1.0"))
BTC_WEAK_WINDOW_H = 4
BTC_WEAK_KEEP_R   = 0.5
# Эпизод слабости заканчивается, когда падение сократилось до этой доли порога
BTC_WEAK_RESET_FRAC = 0.5

_BASE_DIR         = os.path.dirname(os.path.abspath(__file__))
BTC_WEAK_STATE    = os.path.join(_BASE_DIR, "btc_weak_state.json")
BTC_WEAK_SHADOW   = os.path.join(_BASE_DIR, "btc_weak_shadow.csv")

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


def get_trailing_stop(session: HTTP, symbol: str) -> float:
    """Дистанция нативного трейлинг-стопа позиции на Bybit (0 — не задан)."""
    try:
        resp = session.get_positions(category="linear", symbol=symbol)
        pos  = resp.get("result", {}).get("list", [])
        if pos:
            return float(pos[0].get("trailingStop") or 0)
    except Exception:
        pass
    return 0.0


def ladder_target(profit_in_r: float) -> tuple[float, str]:
    """(целевой стоп в R от входа, причина) для прибыли >= +1R. 0.0 = безубыток."""
    for pr, sr in STOP_LADDER:
        if profit_in_r >= pr:
            return sr, f"+{profit_in_r:.1f}R → стоп на +{sr:g}R"
    return 0.0, "+1R достигнут → безубыток"


def ensure_native_trailing(session: HTTP, symbol: str, entry: float,
                           trailing_pct: float, tick_size: float) -> None:
    """
    Запустить нативный трейлинг-стоп, если он ещё не задан. Нужно, когда стоп
    уже выставлен на нужном (или более высоком) уровне — например, подтянут
    вручную: обычный путь включает трейлинг только вместе с переносом стопа.
    Стоп-лосс не трогаем, только добавляем трейлинг.
    """
    try:
        if get_trailing_stop(session, symbol) > 0:
            return
        distance = round_price(entry * trailing_pct, tick_size)
        session.set_trading_stop(
            category="linear",
            symbol=symbol,
            trailingStop=str(distance),
            positionIdx=0,
        )
        log.info(f"  ✓ {symbol}: нативный трейлинг запущен (дистанция {distance})")
    except Exception as e:
        log.warning(f"  {symbol}: не удалось запустить трейлинг — {e}")


# ──────────────────────────────────────────────
# Слабость BTC — только уведомления
# ──────────────────────────────────────────────

def btc_return_pct(session: HTTP, window_h: int = BTC_WEAK_WINDOW_H) -> float | None:
    """Изменение цены BTC за window_h часов в % (по закрытиям 5-минутных свечей)."""
    n = window_h * 12
    resp = session.get_kline(category="linear", symbol="BTCUSDT", interval="5", limit=n + 5)
    lst = resp.get("result", {}).get("list", [])  # свежие свечи первыми
    if len(lst) <= n:
        return None
    now_close, then_close = float(lst[0][4]), float(lst[n][4])
    return (now_close / then_close - 1) * 100 if then_close else None


def advise_for_trade(t: dict, price: float) -> tuple[float, str]:
    """(результат в R сейчас, рекомендация) для открытой сделки."""
    entry    = float(t.get("entry_price") or 0)
    risk_pct = float(t.get("stop_distance_pct") or 0.06)
    r_now = (price - entry) / (entry * risk_pct) if entry and risk_pct else 0.0
    if r_now < BTC_WEAK_KEEP_R:
        return r_now, f"срезать (ниже +{BTC_WEAK_KEEP_R:g}R)"
    if float(t.get("stop_price") or 0) >= entry * (1 + BREAKEVEN_BUFFER):
        return r_now, "стоп уже в безубытке — держать"
    return r_now, "стоп в безубыток"


def _load_weak_state() -> dict:
    try:
        with open(BTC_WEAK_STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"active": False, "notified": []}


def _save_weak_state(state: dict) -> None:
    with open(BTC_WEAK_STATE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def btc_weakness_check(session: HTTP, open_trades: list[dict]) -> None:
    """
    Если BTC упал на BTC_WEAK_DROP_PCT % и больше за BTC_WEAK_WINDOW_H часов —
    один раз на эпизод (для каждой сделки) шлём в Telegram рекомендацию и
    пишем срабатывание в btc_weak_shadow.csv для последующей сверки с
    реальным исходом. Ничего на бирже не меняет.
    """
    ret = btc_return_pct(session)
    if ret is None:
        log.warning("BTC-слабость: недостаточно свечей BTC")
        return

    state    = _load_weak_state()
    notified = set(state.get("notified", []))
    weak     = ret <= -BTC_WEAK_DROP_PCT

    if not weak:
        if state.get("active") and ret > -BTC_WEAK_DROP_PCT * BTC_WEAK_RESET_FRAC:
            log.info(f"BTC-слабость закончилась (BTC {ret:+.2f}% за {BTC_WEAK_WINDOW_H}ч)")
            _save_weak_state({"active": False, "notified": []})
        return

    fresh = [t for t in open_trades if t["id"] not in notified]
    if not fresh:
        return

    tickers = session.get_tickers(category="linear").get("result", {}).get("list", [])
    prices  = {x["symbol"]: float(x["lastPrice"]) for x in tickers if x.get("lastPrice")}

    lines, rows, done = [], [], set()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for t in fresh:
        price = prices.get(t["symbol"])
        if not price:
            continue
        r_now, action = advise_for_trade(t, price)
        lines.append(f"• <b>{t['symbol']}</b>: {r_now:+.1f}R → {action}")
        rows.append([now, f"{ret:.2f}", t["id"], t["symbol"], t.get("entry_price"), price,
                     f"{r_now:.2f}", action])
        done.add(t["id"])

    if not lines:
        return

    log.info(f"BTC-слабость: BTC {ret:+.2f}% за {BTC_WEAK_WINDOW_H}ч, рекомендаций: {len(lines)}")
    tg_send(
        f"⚠️ <b>BTC {ret:+.2f}% за {BTC_WEAK_WINDOW_H}ч</b> — слабость рынка "
        f"(порог −{BTC_WEAK_DROP_PCT:g}%)\n" + "\n".join(lines) +
        "\n<i>Это подсказка — ничего не закрыто автоматически.</i>"
    )

    new_file = not os.path.exists(BTC_WEAK_SHADOW)
    with open(BTC_WEAK_SHADOW, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "btc_ret_pct", "trade_id", "symbol", "entry", "price", "r_now", "advice"])
        w.writerows(rows)

    _save_weak_state({"active": True, "notified": sorted(notified | done)})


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

    # Сбой этой подсказки не должен мешать управлению стопами ниже.
    try:
        btc_weakness_check(session, open_trades)
    except Exception as e:
        log.warning(f"BTC-слабость: ошибка проверки — {e}")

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
        # Ступени (см. STOP_LADDER): от +1R безубыток, дальше подтягиваем по таблице
        tick_size = get_tick_size(session, symbol)
        if tick_size == 0:
            tick_size = 0.0001
        profit_in_r = profit_usd / one_r_usd if one_r_usd > 0 else 0
        stop_r, reason = ladder_target(profit_in_r)
        new_stop = round_price(
            entry * (1 + (stop_r * risk_pct if stop_r > 0 else BREAKEVEN_BUFFER)),
            tick_size,
        )
        # Проверяем текущий стоп на Bybit (не двигать если уже выставлен правильно)
        current_bybit_stop = get_current_stop(session, symbol)
        if current_bybit_stop >= new_stop:
            log.info(f"  → стоп на Bybit ({current_bybit_stop:.4f}) уже >= нового ({new_stop:.4f})")
            # Обновляем БД если там устаревшее значение
            if stop < new_stop:
                update_trade(trade_id, {"stop_price": new_stop})
            # Стоп уже на месте (например, подтянут вручную) — трейлинг всё равно нужен
            ensure_native_trailing(session, symbol, entry, trailing_pct, tick_size)
            continue

        # Двигаем стоп на Bybit
        try:
            trailing_distance = round_price(entry * trailing_pct, tick_size)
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
                f"🔒 <b>{symbol}</b> — стоп подтянут\n"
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
