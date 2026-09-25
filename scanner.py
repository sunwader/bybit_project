"""
scanner.py — автоматический сканер фьючерсов Bybit.
Bull Market Breakout System.

Обходит все линейные перпетуальные фьючерсы, прогоняет каждый через
фильтры стратегии и выводит список кандидатов с точками входа.
Если найден кандидат — предлагает открыть сделку автоматически.

Использование:
    python scanner.py                  # сканировать и предложить лучший вход
    python scanner.py --top 5          # показать топ-5 кандидатов
    python scanner.py --auto           # открыть лучшую сделку без подтверждения
    python scanner.py --min-vol 100    # минимальный объём 100M USDT (default: 50M)
"""

import argparse
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd
from dotenv import load_dotenv
from pybit.unified_trading import HTTP

# ──────────────────────────────────────────────
# Конфигурация
# ──────────────────────────────────────────────

load_dotenv()

API_KEY    = os.getenv("BYBIT_API_KEY", "")
API_SECRET = os.getenv("BYBIT_API_SECRET", "")
TESTNET    = os.getenv("TESTNET", "false").lower() == "true"

LEVERAGE   = int(os.getenv("LEVERAGE", "2"))
RISK_PCT   = float(os.getenv("RISK_PCT", "0.0075"))

# Задержка между запросами к API (сек) — не превышаем rate limit
API_DELAY  = 0.3

# Фильтры ликвидности (можно переопределить через аргументы)
MIN_VOLUME_USD     = 20_000_000   # 20M USDT 24H оборот (было 50M)
MIN_OI_USD         = 20_000_000   # 20M USDT открытый интерес
MAX_SPREAD_PCT     = 0.1          # 0.1% спред
MAX_FUNDING_RATE   = 0.0005       # 0.05% за 8 часов

RS_LOOKBACK       = 24
RS_MIN_OUTPERFORM = 0.08

# Импульс BTC на входе: если BTC упал на BTC_ENTRY_SKIP_PCT % и больше за
# 4 часа — новые входы приостанавливаются (при -SKIP..0% trade_entry.py
# дополнительно вдвое режет риск). Ретро на реальных входах: средний
# результат входов при BTC 4ч < 0 отрицательный, при >= 0 — положительный.
BTC_ENTRY_SKIP_PCT = float(os.getenv("BTC_ENTRY_SKIP_PCT", "0.5"))

# Ширина стопа (должна вписываться в эти границы)
STOP_MIN_PCT = 0.06
STOP_MAX_PCT = 0.15

# Коэффициент ATR для определения уровня пробоя
# Пробой = цена пробивает недавний максимум + небольшой буфер
BREAKOUT_LOOKBACK  = 20   # свечей назад для поиска максимума (1H)
BREAKOUT_ATR_MULT  = 0.1  # вход = уровень + 0.1 * ATR

# Максимальное расстояние от текущей цены до уровня пробоя (в ATR)
# Если цена уже ушла дальше — пробой упущен
MAX_CHASE_ATR = 1.0

# ──────────────────────────────────────────────
# Логирование
# ──────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.FileHandler("scanner.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)


# ══════════════════════════════════════════════
# Структура данных — кандидат на вход
# ══════════════════════════════════════════════

@dataclass
class Candidate:
    symbol:           str
    current_price:    float
    breakout_level:   float
    entry_price:      float
    stop_price:       float
    stop_pct:         float
    tp1:              float
    tp2:              float
    atr:              float
    atr_pct:          float
    volume_24h:       float
    open_interest:    float
    spread_pct:       float
    funding_rate:     float
    score:            float = 0.0
    distance_to_breakout_pct: float = 0.0
    rs_override:       bool  = False
    rs_outperformance: float = 0.0
    filters_passed:   list  = field(default_factory=list)
    filters_failed:   list  = field(default_factory=list)


# ══════════════════════════════════════════════
# API-утилиты
# ══════════════════════════════════════════════

def create_session() -> HTTP:
    if not API_KEY or not API_SECRET:
        log.error("BYBIT_API_KEY и BYBIT_API_SECRET не заданы в .env")
        sys.exit(1)
    return HTTP(testnet=TESTNET, api_key=API_KEY, api_secret=API_SECRET)


def get_all_linear_symbols(session: HTTP) -> list[str]:
    """
    Получить все активные линейные перпетуальные фьючерсы с котировкой USDT.
    Исключает инвертированные контракты и срочные (delivery).
    """
    resp = session.get_instruments_info(category="linear", limit=1000)
    if resp["retCode"] != 0:
        raise RuntimeError(f"Инструменты: {resp['retMsg']}")

    symbols = []
    for item in resp["result"]["list"]:
        # Берём только бессрочные (PERPETUAL) с USDT котировкой
        if (
            item.get("contractType") == "LinearPerpetual"
            and item.get("quoteCoin") == "USDT"
            and item.get("status") == "Trading"
        ):
            symbols.append(item["symbol"])

    return sorted(symbols)


def get_tickers_bulk(session: HTTP) -> dict[str, dict]:
    """
    Получить тикеры для всех линейных инструментов за один запрос.
    Возвращает dict: symbol -> ticker_data.
    """
    resp = session.get_tickers(category="linear")
    if resp["retCode"] != 0:
        raise RuntimeError(f"Тикеры: {resp['retMsg']}")

    result = {}
    for t in resp["result"]["list"]:
        sym = t["symbol"]
        bid = float(t["bid1Price"]) if t.get("bid1Price") else 0.0
        ask = float(t["ask1Price"]) if t.get("ask1Price") else 0.0
        spread_pct = (ask - bid) / ask * 100 if ask > 0 else 999.0

        result[sym] = {
            "last_price":     float(t["lastPrice"]),
            "volume_24h_usd": float(t.get("turnover24h", 0)),
            "open_interest":  float(t.get("openInterestValue", 0)),
            "spread_pct":     spread_pct,
            "bid":            bid,
            "ask":            ask,
        }
    return result


def get_klines(session: HTTP, symbol: str, interval: str, limit: int = 50) -> pd.DataFrame:
    """Загрузить OHLCV-свечи в хронологическом порядке."""
    resp = session.get_kline(
        category="linear",
        symbol=symbol,
        interval=interval,
        limit=limit,
    )
    if resp["retCode"] != 0:
        raise RuntimeError(f"Свечи {symbol}/{interval}: {resp['retMsg']}")

    candles = resp["result"]["list"][::-1]
    df = pd.DataFrame(
        candles,
        columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"],
    )
    df = df.astype({
        "timestamp": "int64",
        "open":      "float64",
        "high":      "float64",
        "low":       "float64",
        "close":     "float64",
        "volume":    "float64",
        "turnover":  "float64",
    })
    return df


def get_funding_rate(session: HTTP, symbol: str) -> float:
    resp = session.get_funding_rate_history(
        category="linear",
        symbol=symbol,
        limit=1,
    )
    if resp["retCode"] != 0:
        return 0.0
    lst = resp["result"]["list"]
    return float(lst[0]["fundingRate"]) if lst else 0.0


def get_balance(session: HTTP) -> float:
    resp = session.get_wallet_balance(accountType="UNIFIED")
    if resp["retCode"] != 0:
        raise RuntimeError(f"Баланс: {resp['retMsg']}")
    return float(resp["result"]["list"][0]["totalEquity"])


# ══════════════════════════════════════════════
# Технический анализ
# ══════════════════════════════════════════════

def calculate_atr(df: pd.DataFrame, period: int = 14) -> float:
    """ATR по методу Уайлдера."""
    high  = df["high"]
    low   = df["low"]
    prev_close = df["close"].shift(1)

    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low  - prev_close).abs(),
    ], axis=1).max(axis=1)

    atr_series = tr.ewm(alpha=1.0 / period, adjust=False).mean()
    return float(atr_series.iloc[-1])


def calculate_ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def find_swing_lows(lows: pd.Series, window: int = 3) -> list[float]:
    values = lows.values
    result = []
    for i in range(window, len(values) - window):
        left_ok  = all(values[i] < values[i - j] for j in range(1, window + 1))
        right_ok = all(values[i] < values[i + j] for j in range(1, window + 1))
        if left_ok and right_ok:
            result.append(float(values[i]))
    return result[-4:]


def find_breakout_level(df_1h: pd.DataFrame, atr: float) -> float | None:
    """
    Определить уровень пробоя: максимум последних BREAKOUT_LOOKBACK свечей
    (исключая текущую незакрытую свечу).

    Условие пробоя: текущая цена выше этого максимума, но не дальше MAX_CHASE_ATR.
    Возвращает уровень или None если условие не выполнено.
    """
    if len(df_1h) < BREAKOUT_LOOKBACK + 1:
        return None

    # Берём закрытые свечи (все кроме последней)
    closed = df_1h.iloc[:-1]
    recent = closed.tail(BREAKOUT_LOOKBACK)

    breakout_level = float(recent["high"].max())
    current_price  = float(df_1h["close"].iloc[-1])

    # Цена должна быть выше уровня пробоя
    if current_price <= breakout_level:
        return None

    # Цена не должна уйти слишком далеко от уровня
    distance = current_price - breakout_level
    if distance > MAX_CHASE_ATR * atr:
        return None

    return breakout_level


def check_symbol_trend(df_1h: pd.DataFrame) -> tuple[bool, str]:
    """
    Проверить тренд монеты на 1H:
    - Цена выше EMA50
    - EMA20 выше EMA50 (бычье выравнивание)
    """
    if len(df_1h) < 55:
        return False, "Мало свечей для EMA50"

    close = df_1h["close"]
    current = float(close.iloc[-1])
    ema20 = float(calculate_ema(close, 20).iloc[-1])
    ema50 = float(calculate_ema(close, 50).iloc[-1])

    if current <= ema50:
        return False, f"Цена ${current:.4f} ниже EMA50 ${ema50:.4f}"
    if ema20 <= ema50:
        return False, f"EMA20 ${ema20:.4f} ниже EMA50 ${ema50:.4f}"

    return True, f"EMA20({ema20:.4f}) > EMA50({ema50:.4f}), цена выше"


def check_symbol_trend_4h(session: HTTP, symbol: str) -> tuple[bool, str]:
    """
    Дополнительное требование для RS-override: тренд монеты подтверждён не
    только на шумном 1H (см. check_symbol_trend), но и на 4H — том же
    таймфрейме, на котором проверяется сам BTC в check_btc_filter().
    """
    df_4h = get_klines(session, symbol, "240", limit=60)
    if len(df_4h) < 55:
        return False, "Мало 4H-свечей"

    close = df_4h["close"]
    current = float(close.iloc[-1])
    ema50 = float(calculate_ema(close, 50).iloc[-1])

    if current <= ema50:
        return False, f"4H: цена ${current:.4f} ниже EMA50 ${ema50:.4f}"

    return True, f"4H: цена выше EMA50 (${ema50:.4f})"


# ══════════════════════════════════════════════
# BTC-фильтр (вынесен отдельно — проверяется один раз)
# ══════════════════════════════════════════════

def check_btc_filter(session: HTTP) -> tuple[bool, str]:
    """Проверить глобальный BTC-режим (аналог trade_entry.py)."""
    df_4h = get_klines(session, "BTCUSDT", "240", limit=250)
    if len(df_4h) < 200:
        return False, "Мало 4H-свечей BTC"

    close_4h   = df_4h["close"]
    btc_price  = float(close_4h.iloc[-1])
    ema50      = float(calculate_ema(close_4h, 50).iloc[-1])
    ema200     = float(calculate_ema(close_4h, 200).iloc[-1])

    if btc_price <= ema50:
        return False, f"BTC ${btc_price:,.0f} ниже EMA50 ${ema50:,.0f}"
    if btc_price <= ema200:
        return False, f"BTC ${btc_price:,.0f} ниже EMA200 ${ema200:,.0f}"

    swing_lows = find_swing_lows(df_4h["low"], window=3)
    if len(swing_lows) < 3:
        return False, f"Мало swing low BTC ({len(swing_lows)})"
    if swing_lows[-1] <= swing_lows[-2]:
        return False, "BTC: нет higher low"
    if swing_lows[-2] <= swing_lows[-3]:
        return False, "BTC: нет higher low[-2]"

    df_1h = get_klines(session, "BTCUSDT", "60", limit=5)
    for _, candle in df_1h.tail(3).iterrows():
        change = (candle["close"] - candle["open"]) / candle["open"]
        if change <= -0.025:
            return False, f"BTC обвал {change:.1%} на 1H"

    return True, f"BTC OK: ${btc_price:,.0f} > EMA50(${ema50:,.0f}) > EMA200(${ema200:,.0f})"


# ══════════════════════════════════════════════
# Расчёт параметров сделки
# ══════════════════════════════════════════════

def check_relative_strength(symbol, df_alt, df_btc):
    lb=RS_LOOKBACK
    if len(df_alt)<lb+1 or len(df_btc)<lb+1: return False,"мало данных",0.0
    ar=(float(df_alt["close"].iloc[-1])-float(df_alt["close"].iloc[-(lb+1)]))/float(df_alt["close"].iloc[-(lb+1)])
    br=(float(df_btc["close"].iloc[-1])-float(df_btc["close"].iloc[-(lb+1)]))/float(df_btc["close"].iloc[-(lb+1)])
    out=ar-br
    msg=f"{symbol} {ar:+.1%}|BTC {br:+.1%}|d={out:+.1%}"
    if out>=RS_MIN_OUTPERFORM: return True,msg,out
    return False,f"{msg}(порог+{RS_MIN_OUTPERFORM:.0%})",out

def calculate_trade_params(
    current_price: float,
    breakout_level: float,
    atr: float,
    tick_size: float = 0.0001,
) -> dict:
    """
    Рассчитать entry, stop, TP1, TP2 по логике trade_entry.py.
    tick_size используется для приблизительного округления в сканере.
    """
    from decimal import Decimal, ROUND_DOWN

    def rp(price: float) -> float:
        if tick_size <= 0:
            return round(price, 6)
        tick = Decimal(str(tick_size))
        p    = Decimal(str(price))
        return float((p / tick).to_integral_value(rounding=ROUND_DOWN) * tick)

    entry_price = rp(breakout_level + BREAKOUT_ATR_MULT * atr)

    stop_v1 = breakout_level - 0.5 * atr
    stop_v2 = entry_price    - 2.0 * atr
    stop_v3 = entry_price    * 0.94
    stop_price = rp(min(stop_v1, stop_v2, stop_v3))

    stop_distance = entry_price - stop_price
    stop_pct      = stop_distance / entry_price if entry_price > 0 else 0.0

    R   = stop_distance
    tp1 = rp(entry_price + 2.0 * R)
    tp2 = rp(entry_price + 4.0 * R)

    return {
        "entry_price": entry_price,
        "stop_price":  stop_price,
        "stop_pct":    stop_pct,
        "R":           R,
        "tp1":         tp1,
        "tp2":         tp2,
    }


# ══════════════════════════════════════════════
# Оценка кандидата (score)
# ══════════════════════════════════════════════

def score_candidate(c: Candidate) -> float:
    """
    Рассчитать оценку кандидата. Выше — лучше.
    Критерии:
    - Объём (нормализованный логарифмически)
    - Близость к уровню пробоя (чем ближе — тем лучше)
    - Оптимальная ширина стопа (целевой диапазон 7–12%)
    - Низкий funding rate
    """
    import math

    score = 0.0

    # Объём: log10(volume) нормированный. 50M→0, 500M→1
    vol_score = max(0.0, math.log10(c.volume_24h / 50_000_000)) if c.volume_24h > 0 else 0.0
    score += min(vol_score, 2.0) * 20  # макс 40 очков

    # Близость к уровню пробоя (0% = уже на уровне, 100% = уровень далеко)
    dist_score = max(0.0, 1.0 - c.distance_to_breakout_pct / (MAX_CHASE_ATR * c.atr_pct))
    score += dist_score * 30  # макс 30 очков

    # Оптимальная ширина стопа (7–12%)
    optimal_stop = 0.09  # середина диапазона
    stop_deviation = abs(c.stop_pct - optimal_stop) / optimal_stop
    stop_score = max(0.0, 1.0 - stop_deviation)
    score += stop_score * 20  # макс 20 очков

    # Низкий funding rate (0 = отлично, 0.05% = 0 очков)
    fr_score = max(0.0, 1.0 - abs(c.funding_rate) / MAX_FUNDING_RATE)
    score += fr_score * 10  # макс 10 очков
    if c.rs_override:
        score -= 15
        score += min(c.rs_outperformance*100,10)
    return round(score, 1)


# ══════════════════════════════════════════════
# Основная логика сканирования
# ══════════════════════════════════════════════

def btc_return_4h(session: HTTP) -> float | None:
    """Изменение цены BTC за последние 4 часа, % (по закрытиям 5-минутных свечей)."""
    try:
        df = get_klines(session, "BTCUSDT", "5", limit=60)
    except Exception as e:
        log.warning(f"BTC 4ч: не удалось получить свечи — {e}")
        return None
    if len(df) < 50:
        return None
    close = df["close"]
    return (float(close.iloc[-1]) / float(close.iloc[-49]) - 1) * 100


def scan(
    session: HTTP,
    min_volume: float = MIN_VOLUME_USD,
    top_n: int = 5,
    btc_gate: bool = True,
) -> list[Candidate]:
    """
    Сканировать все фьючерсы и вернуть список кандидатов.
    btc_gate=False отключает приостановку входов при слабости BTC (для
    ручных разведочных запусков).
    """
    print("\n" + "═" * 64)
    print("  BYBIT FUTURES SCANNER  |  Bull Market Breakout System")
    print("═" * 64)
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    # ── Импульс BTC: при сильной слабости новые входы приостановлены ──
    btc4h = btc_return_4h(session)
    if btc4h is not None:
        print(f"\n  BTC за 4ч: {btc4h:+.2f}%")
        if btc_gate and btc4h <= -BTC_ENTRY_SKIP_PCT:
            msg = (f"BTC {btc4h:+.2f}% за 4ч <= -{BTC_ENTRY_SKIP_PCT:g}% — "
                   f"входы приостановлены")
            print(f"  [✗] {msg}")
            log.info(msg)
            return []

    # ── BTC-фильтр (один раз для всех) ──
    print("\n  Проверка BTC-режима...", end="", flush=True)
    btc_ok, btc_msg = check_btc_filter(session)
    mark = "✓" if btc_ok else "✗"
    print(f"\r  [{mark}] BTC: {btc_msg}")

    df_btc_1h = None
    if not btc_ok:
        print(f"  BTC не пройден -> RS-фильтр (порог +{RS_MIN_OUTPERFORM:.0%} за {RS_LOOKBACK}H)")
        try:
            df_btc_1h = get_klines(session, "BTCUSDT", "60", limit=RS_LOOKBACK+10)
        except Exception as e:
            print(f"  RS: ошибка BTC 1H: {e}")
            return []

    # ── Загрузка всех тикеров одним запросом ──
    print("  Загрузка тикеров...", end="", flush=True)
    all_tickers = get_tickers_bulk(session)
    print(f"\r  Загружено тикеров: {len(all_tickers)}")

    # ── Список всех активных символов ──
    all_symbols = get_all_linear_symbols(session)
    print(f"  Активных фьючерсов: {len(all_symbols)}")

    # ── Предфильтр по ликвидности (без API-запросов) ──
    liquid_symbols = []
    for sym in all_symbols:
        t = all_tickers.get(sym)
        if not t:
            continue
        if t["volume_24h_usd"] < min_volume:
            continue
        if t["open_interest"] < MIN_OI_USD:
            continue
        if t["spread_pct"] > MAX_SPREAD_PCT:
            continue
        liquid_symbols.append(sym)

    print(f"  После фильтра ликвидности: {len(liquid_symbols)} символов")
    print(f"\n  Сканирование...\n")

    candidates = []
    skipped    = 0

    for i, symbol in enumerate(liquid_symbols):
        # Пропускаем BTC и стейблкоины
        if symbol in ("BTCUSDT", "USDCUSDT", "USDTUSDT"):
            continue

        ticker = all_tickers.get(symbol, {})
        current_price  = ticker.get("last_price", 0.0)
        volume_24h     = ticker.get("volume_24h_usd", 0.0)
        open_interest  = ticker.get("open_interest", 0.0)
        spread_pct     = ticker.get("spread_pct", 999.0)

        if current_price <= 0:
            continue

        # Получаем 1H свечи для ATR и поиска пробоя
        try:
            df_1h = get_klines(session, symbol, "60", limit=60)
            time.sleep(API_DELAY)
        except Exception:
            skipped += 1
            continue

        if len(df_1h) < 30:
            skipped += 1
            continue

        atr     = calculate_atr(df_1h, period=14)
        atr_pct = atr / current_price if current_price > 0 else 0.0

        # Ищем уровень пробоя
        breakout_level = find_breakout_level(df_1h, atr)
        if breakout_level is None:
            skipped += 1
            continue

        # Проверяем тренд монеты
        trend_ok, trend_msg = check_symbol_trend(df_1h)
        if not trend_ok:
            skipped += 1
            continue

        # RS-фильтр (если BTC не подтверждён)
        rs_override = False
        rs_outperformance = 0.0
        if not btc_ok:
            rs_ok,rs_msg,rs_outperformance = check_relative_strength(symbol,df_1h,df_btc_1h)
            if not rs_ok:
                skipped += 1
                continue

            # RS-override — сигнал слабее честного BTC-фильтра, поэтому
            # дополнительно требуем тренд монеты и на 4H, не только на
            # шумном 1H (check_symbol_trend выше это уже проверила).
            try:
                trend4h_ok, trend4h_msg = check_symbol_trend_4h(session, symbol)
                time.sleep(API_DELAY)
            except Exception as e:
                skipped += 1
                continue
            if not trend4h_ok:
                skipped += 1
                continue

            rs_override = True
            log.info(f"  {symbol}: RS OK - {rs_msg} | {trend4h_msg}")

        # Получаем funding rate
        try:
            funding_rate = get_funding_rate(session, symbol)
            time.sleep(API_DELAY)
        except Exception:
            funding_rate = 0.0

        if abs(funding_rate) > MAX_FUNDING_RATE:
            skipped += 1
            continue

        # Рассчитываем параметры сделки
        params = calculate_trade_params(current_price, breakout_level, atr)

        stop_pct = params["stop_pct"]
        if stop_pct < STOP_MIN_PCT or stop_pct > STOP_MAX_PCT:
            skipped += 1
            continue

        # Проверка минимальной стоимости ордера (Bybit: мин. 5 USDT)
        # Используем приблизительный размер позиции от риска
        stop_distance = params["entry_price"] - params["stop_price"]
        if stop_distance <= 0:
            skipped += 1
            continue

        # Расстояние от текущей цены до уровня пробоя в %
        distance_pct = (current_price - breakout_level) / breakout_level

        # Собираем кандидата
        c = Candidate(
            symbol=symbol,
            current_price=current_price,
            breakout_level=breakout_level,
            entry_price=params["entry_price"],
            stop_price=params["stop_price"],
            stop_pct=stop_pct,
            tp1=params["tp1"],
            tp2=params["tp2"],
            atr=atr,
            atr_pct=atr_pct,
            volume_24h=volume_24h,
            open_interest=open_interest,
            spread_pct=spread_pct,
            funding_rate=funding_rate,
            distance_to_breakout_pct=distance_pct,
            rs_override=rs_override,
            rs_outperformance=rs_outperformance,
        )
        c.score = score_candidate(c)
        candidates.append(c)

        rs_tag = f" RS({rs_outperformance:+.0%})" if rs_override else ""
        print(f"  ✓ {symbol:<14} уровень=${breakout_level:.4f}  "
              f"вход=${params['entry_price']:.4f}  "
              f"стоп={stop_pct:.1%}  score={c.score}{rs_tag}")

    print(f"\n  Проверено: {len(liquid_symbols)}  |  "
          f"Кандидатов: {len(candidates)}  |  "
          f"Пропущено: {skipped}")

    # Сортируем по score (лучшие первые)
    candidates.sort(key=lambda x: x.score, reverse=True)
    return candidates[:top_n]


# ══════════════════════════════════════════════
# Вывод результатов
# ══════════════════════════════════════════════

def print_results(candidates: list[Candidate], balance: float) -> None:
    """Красиво вывести топ кандидатов."""
    if not candidates:
        print("\n  Кандидатов не найдено.")
        return

    risk_amount = balance * RISK_PCT

    print(f"\n{'═' * 64}")
    print(f"  ТОП КАНДИДАТОВ  |  Баланс: ${balance:,.2f}  |  "
          f"Риск/сделку: ${risk_amount:.2f}")
    print(f"{'═' * 64}")

    for rank, c in enumerate(candidates, 1):
        stop_distance = c.entry_price - c.stop_price
        qty_raw  = risk_amount / stop_distance if stop_distance > 0 else 0
        notional = qty_raw * c.entry_price
        margin   = notional / LEVERAGE

        print(f"\n  #{rank}  {c.symbol}  (score: {c.score})")
        print(f"  {'─' * 60}")
        print(f"  Текущая цена:   ${c.current_price:.4f}")
        print(f"  Уровень пробоя: ${c.breakout_level:.4f}  "
              f"(+{c.distance_to_breakout_pct:.2%} от уровня)")
        print(f"  Вход (лимит):   ${c.entry_price:.4f}")
        print(f"  Стоп-лосс:      ${c.stop_price:.4f}  (−{c.stop_pct:.1%})")
        print(f"  TP1 (+2R):      ${c.tp1:.4f}")
        print(f"  TP2 (+4R):      ${c.tp2:.4f}")
        print(f"  ATR(14,1H):     {c.atr:.4f}  ({c.atr_pct:.2%})")
        print(f"  Объём 24H:      ${c.volume_24h / 1e6:.1f}M")
        print(f"  OI:             ${c.open_interest / 1e6:.1f}M")
        print(f"  Спред:          {c.spread_pct:.4f}%")
        print(f"  Funding:        {c.funding_rate:.4%}")
        print(f"  Маржа ~:        ${margin:,.2f}  (x{LEVERAGE})")
        if c.rs_override:
            print(f"  RS-сигнал:      BTC не подтверждён, delta={c.rs_outperformance:+.1%}")

    print(f"\n{'═' * 64}")


# ══════════════════════════════════════════════
# Точка входа
# ══════════════════════════════════════════════

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Сканер фьючерсов Bybit — Bull Market Breakout"
    )
    parser.add_argument(
        "--top", type=int, default=5,
        help="Показать топ N кандидатов (default: 5)"
    )
    parser.add_argument(
        "--min-vol", type=float, default=20.0,
        help="Минимальный 24H объём в миллионах USDT (default: 20)"
    )
    parser.add_argument(
        "--auto", action="store_true",
        help="Автоматически открыть лучшую сделку без запроса"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Только вывести кандидатов, не открывать сделки"
    )
    parser.add_argument(
        "--no-btc-gate", action="store_true",
        help="Не приостанавливать входы при слабости BTC (только для ручной разведки)"
    )
    args = parser.parse_args()

    session = create_session()

    # Баланс
    try:
        balance = get_balance(session)
    except Exception as e:
        log.error(f"Баланс: {e}")
        sys.exit(1)

    # Сканирование
    candidates = scan(
        session,
        min_volume=args.min_vol * 1_000_000,
        top_n=args.top,
        btc_gate=not args.no_btc_gate,
    )

    # Вывод результатов
    print_results(candidates, balance)

    if not candidates or args.dry_run:
        sys.exit(0)

    # ── Выбор сделки ──
    best = candidates[0]

    if args.auto:
        # Автоматически берём лучшего кандидата
        chosen = best
        print(f"\n  [AUTO] Открываю сделку: {chosen.symbol} @ {chosen.breakout_level}")
    else:
        # Предлагаем выбор пользователю
        print(f"\n  Лучший кандидат: {best.symbol}  (score: {best.score})")
        print(f"  Уровень пробоя:  ${best.breakout_level:.4f}")
        print(f"  Вход:            ${best.entry_price:.4f}")
        print(f"  Стоп:            ${best.stop_price:.4f}  (−{best.stop_pct:.1%})")

        if len(candidates) > 1:
            print(f"\n  Доступные кандидаты:")
            for i, c in enumerate(candidates):
                print(f"    [{i + 1}] {c.symbol:<14} score={c.score}  "
                      f"уровень=${c.breakout_level:.4f}")
            try:
                choice = input(
                    f"\n  Выберите кандидата [1–{len(candidates)}] "
                    f"или Enter для лучшего: "
                ).strip()
                if choice.isdigit() and 1 <= int(choice) <= len(candidates):
                    chosen = candidates[int(choice) - 1]
                else:
                    chosen = best
            except (KeyboardInterrupt, EOFError):
                print("\n  Отменено.")
                sys.exit(0)
        else:
            chosen = best
            try:
                confirm = input("\n  Открыть эту сделку? [y/n]: ").strip().lower()
                if confirm != "y":
                    print("  Отменено.")
                    sys.exit(0)
            except (KeyboardInterrupt, EOFError):
                print("\n  Отменено.")
                sys.exit(0)

    # ── Запуск trade_entry.py ──
    print(f"\n  Запуск trade_entry.py {chosen.symbol} {chosen.breakout_level}...")
    print("─" * 64)

    cmd = [
        sys.executable,
        "trade_entry.py",
        chosen.symbol,
        str(chosen.breakout_level),
    ]

    try:
        result = subprocess.run(cmd, cwd=os.path.dirname(os.path.abspath(__file__)))
        sys.exit(result.returncode)
    except KeyboardInterrupt:
        print("\n  Прервано пользователем.")
        sys.exit(0)


if __name__ == "__main__":
    main()
