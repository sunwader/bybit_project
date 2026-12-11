"""
assistant.py — ассистент ручной торговли на Bybit (USDT-перпетуалы).

Не открывает и не закрывает позиции. Сопровождает позиции, открытые вручную:
  1. Новая позиция без стопа -> стоп на бирже по волатильности: ATR_MULT × ATR(14) на часовых
     свечах (в пределах MIN_STOP_PCT…MAX_STOP_PCT от входа). Если стоп уже стоит — берётся он.
     Расстояние до этого стопа = 1R.
  2. Сразу же ставится нативный трейлинг-стоп Bybit (TRAILING_PCT от входа), который сам
     активируется при +1R. Стоп и трейлинг живут на бирже и работают без ассистента.
  3. Лестница стопа, как в прежнем боте: +1R -> безубыток (+0.1%), +1.25R -> +0.25R,
     +1.5R -> +0.5R, +2R -> +1R, +3R -> +2R, +4R -> +3R.
  4. Уведомления в Telegram: новая позиция, стоп поставлен/подтянут, позиция закрыта.
  5. Добор: стоп подтягивается так, чтобы риск в долларах остался прежним (только ближе).
  6. Алерты о новых исторических максимумах монет (ath_alerts.py).
  7. Ежедневный отчёт в 10:00 МСК: закрытые/открытые позиции, P&L за сутки (daily_report.py).

Правила безопасности:
  - стоп только подтягивается в сторону прибыли и никогда не отодвигается;
  - вручную поставленный стоп ближе расчётного не трогается;
  - DRY_RUN=true — только лог и уведомления, на бирже ничего не меняется.

Запуск: python assistant.py (бесконечный цикл, опрос раз в POLL_SEC секунд).
"""

import json
import logging
import os
import sys
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import requests
from dotenv import load_dotenv

load_dotenv()
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

API_KEY    = os.getenv("BYBIT_API_KEY", "")
API_SECRET = os.getenv("BYBIT_API_SECRET", "")
TESTNET    = os.getenv("TESTNET", "false").lower() == "true"
DEMO       = os.getenv("DEMO", "false").lower() == "true"     # демо-счёт Bybit
DRY_RUN    = os.getenv("DRY_RUN", "false").lower() == "true"

TELEGRAM_TOKEN   = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

POLL_SEC     = int(os.getenv("ASSIST_POLL_SEC", "30"))
ATR_MULT     = float(os.getenv("ASSIST_ATR_MULT", "2.0"))
ATR_PERIOD   = 14
MIN_STOP_PCT = float(os.getenv("ASSIST_MIN_STOP_PCT", "0.01"))
MAX_STOP_PCT = float(os.getenv("ASSIST_MAX_STOP_PCT", "0.15"))
TRAILING_PCT = float(os.getenv("ASSIST_TRAILING_PCT", "0.10"))
BREAKEVEN_BUFFER = 0.001
STOP_LADDER = ((4.0, 3.0), (3.0, 2.0), (2.0, 1.0), (1.5, 0.5), (1.25, 0.25))

BASE_DIR   = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "assistant_state.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[logging.FileHandler(os.path.join(BASE_DIR, "assistant.log"), encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("assistant")


# ──────────────────────────────────────────────
# Чистая логика (покрыта тестами)
# ──────────────────────────────────────────────

def atr_wilder(highs: list[float], lows: list[float], closes: list[float], period: int = ATR_PERIOD) -> float:
    """ATR по Уайлдеру; свечи в хронологическом порядке."""
    if len(closes) < period + 1:
        raise ValueError("мало свечей для ATR")
    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
           for i in range(1, len(closes))]
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def initial_stop(side: str, entry: float, atr: float) -> float:
    """Стоп по волатильности, ограниченный MIN/MAX_STOP_PCT от входа."""
    dist = min(max(ATR_MULT * atr, entry * MIN_STOP_PCT), entry * MAX_STOP_PCT)
    return entry - dist if side == "Buy" else entry + dist


def profit_r(side: str, entry: float, price: float, risk: float) -> float:
    if risk <= 0:
        return 0.0
    return ((price - entry) if side == "Buy" else (entry - price)) / risk


def ladder_stop(side: str, entry: float, risk: float, r_now: float) -> tuple[float, str] | None:
    """Целевой стоп по лестнице или None, если +1R ещё не достигнут."""
    if r_now < 1.0:
        return None
    sign = 1 if side == "Buy" else -1
    for pr, sr in STOP_LADDER:
        if r_now >= pr:
            return entry + sign * sr * risk, f"+{r_now:.1f}R → стоп на +{sr:g}R"
    return entry * (1 + sign * BREAKEVEN_BUFFER), f"+{r_now:.1f}R → безубыток"


def is_tighter(side: str, new: float, current: float) -> bool:
    """Новый стоп ближе к прибыли, чем текущий (0 = стопа нет)."""
    if current <= 0:
        return True
    return new > current if side == "Buy" else new < current


def round_stop(side: str, price: float, tick: float) -> float:
    """Округление до шага цены в сторону от рынка (лонг вниз, шорт вверх)."""
    t, p = Decimal(str(tick)), Decimal(str(price))
    mode = ROUND_FLOOR if side == "Buy" else ROUND_CEILING
    return float((p / t).to_integral_value(rounding=mode) * t)


def valid_vs_market(side: str, stop: float, mark: float) -> bool:
    """Bybit отклонит стоп лонга не ниже рынка и стоп шорта не выше рынка."""
    return stop < mark if side == "Buy" else stop > mark


# ──────────────────────────────────────────────
# Состояние и уведомления
# ──────────────────────────────────────────────

def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


def tg_send(text: str) -> None:
    if DRY_RUN:
        text = "🧪 <b>DRY RUN</b>\n" + text
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}, timeout=10)
    except Exception as e:
        log.warning(f"Telegram: {e}")


# ──────────────────────────────────────────────
# Биржа
# ──────────────────────────────────────────────

_ticks: dict[str, float] = {}


def tick_size(session, symbol: str) -> float:
    if symbol not in _ticks:
        info = session.get_instruments_info(category="linear", symbol=symbol)["result"]["list"][0]
        _ticks[symbol] = float(info["priceFilter"]["tickSize"])
    return _ticks[symbol]


def hourly_atr(session, symbol: str) -> float:
    lst = session.get_kline(category="linear", symbol=symbol, interval="60", limit=100)["result"]["list"]
    lst = list(reversed(lst))[:-1]          # по возрастанию времени, без незакрытой свечи
    return atr_wilder([float(x[2]) for x in lst], [float(x[3]) for x in lst], [float(x[4]) for x in lst])


def open_positions(session) -> list[dict]:
    out, cursor = [], ""
    while True:
        p = {"category": "linear", "settleCoin": "USDT", "limit": 200}
        if cursor:
            p["cursor"] = cursor
        r = session.get_positions(**p)["result"]
        out += [x for x in r["list"] if float(x.get("size") or 0) > 0]
        cursor = r.get("nextPageCursor") or ""
        if not cursor:
            return out


def set_protection(session, pos: dict, stop: float | None = None,
                   trail_dist: float | None = None, trail_active: float | None = None) -> None:
    p = {"category": "linear", "symbol": pos["symbol"], "positionIdx": int(pos.get("positionIdx") or 0),
         "tpslMode": "Full"}
    if stop is not None:
        p.update(stopLoss=str(stop), slTriggerBy="LastPrice")
    if trail_dist is not None:
        p["trailingStop"] = str(trail_dist)
        if trail_active is not None:
            p["activePrice"] = str(trail_active)
    if DRY_RUN:
        log.info(f"  [DRY_RUN] set_trading_stop {p}")
        return
    session.set_trading_stop(**p)


def last_closed_pnl(session, symbol: str) -> float | None:
    try:
        lst = session.get_closed_pnl(category="linear", symbol=symbol, limit=1)["result"]["list"]
        return float(lst[0]["closedPnl"]) if lst else None
    except Exception:
        return None


# ──────────────────────────────────────────────
# Основной цикл
# ──────────────────────────────────────────────

def key_of(pos: dict) -> str:
    return f"{pos['symbol']}:{pos['side']}:{pos.get('positionIdx') or 0}"


def handle_new(session, pos: dict, st: dict) -> dict:
    sym, side = pos["symbol"], pos["side"]
    entry = float(pos["avgPrice"]); mark = float(pos.get("markPrice") or entry)
    cur_stop = float(pos.get("stopLoss") or 0)
    tick = tick_size(session, sym)
    own = cur_stop > 0                     # стоп уже стоит — никогда его не заменяем
    if own and valid_vs_market(side, cur_stop, entry) and abs(entry - cur_stop) >= entry * MIN_STOP_PCT:
        stop, src, risk = cur_stop, "ваш стоп", abs(entry - cur_stop)
    else:
        calc = round_stop(side, initial_stop(side, entry, hourly_atr(session, sym)), tick)
        risk = abs(entry - calc)          # 1R по волатильности
        stop, src = (cur_stop, "ваш стоп (1R по ATR)") if own else (calc, f"{ATR_MULT:g}×ATR(1ч)")
    sign = 1 if side == "Buy" else -1
    trail_dist = max(round_stop("Buy", entry * TRAILING_PCT, tick), tick)
    trail_active = round_stop("Sell" if side == "Buy" else "Buy", entry + sign * risk, tick)

    if not own and not valid_vs_market(side, stop, mark):
        tg_send(f"🚨 <b>{sym}</b> {side}: позиция без стопа, расчётный стоп <code>{stop}</code> "
                f"уже за рынком (<code>{mark}</code>). Поставьте стоп или закройте вручную!")
        log.warning(f"{sym}: расчётный стоп {stop} за рынком {mark} — только уведомление")
        return {}
    has_trail = float(pos.get("trailingStop") or 0) > 0
    set_protection(session, pos, stop=None if own else stop,
                   trail_dist=None if has_trail else trail_dist,
                   trail_active=None if has_trail else trail_active)
    log.info(f"{sym} {side}: новая позиция, вход {entry}, стоп {stop} ({src}), 1R = {risk:.6g}")
    tg_send(f"🆕 <b>{sym}</b> {'лонг' if side == 'Buy' else 'шорт'} — взята под защиту\n"
            f"   Вход: <code>{entry}</code>\n"
            f"   Стоп: <code>{stop}</code> ({src}; 1R = {risk / entry * 100:.1f}%)\n"
            f"   Трейлинг {TRAILING_PCT:.0%} от входа включится на +1R (<code>{trail_active}</code>)"
            + ("" if not has_trail else "\n   Трейлинг уже был задан — не трогаю"))
    return {"symbol": sym, "side": side, "entry": entry, "risk": risk, "stop": stop, "size": pos["size"],
            "risk_usd": risk * float(pos["size"])}


def add_on_stop(side: str, entry: float, size: float, risk_usd: float) -> tuple[float, float]:
    """После добора: (стоп, 1R) так, чтобы риск в долларах остался прежним."""
    d = risk_usd / size if size > 0 else 0.0
    return (entry - d if side == "Buy" else entry + d), d


def handle_add(session, pos: dict, t: dict, price: float, entry: float, size: float) -> None:
    """Добор: подтянуть стоп так, чтобы риск в $ не вырос. Стоп только приближается."""
    sym, side = t["symbol"], t["side"]
    risk_usd = t.get("risk_usd") or t["risk"] * float(t["size"])
    stop, d = add_on_stop(side, entry, size, risk_usd)
    stop = round_stop(side, stop, tick_size(session, sym))
    cur = float(pos.get("stopLoss") or 0)
    t["risk"], t["risk_usd"] = d, risk_usd
    log.info(f"{sym}: добор {t['size']} → {size}, средняя {t['entry']} → {entry}; "
             f"стоп для риска ${risk_usd:.2f}: {stop} (сейчас {cur})")
    if not is_tighter(side, stop, cur):
        tg_send(f"➕ <b>{sym}</b> — добор, средняя <code>{entry}</code>\n"
                f"   Ваш стоп <code>{cur}</code> уже не дальше нужного — не трогаю")
        return
    if not valid_vs_market(side, stop, price):
        tg_send(f"🚨 <b>{sym}</b> — добор: чтобы риск остался ${risk_usd:.2f}, стоп должен быть "
                f"<code>{stop}</code>, но цена уже за ним (<code>{price}</code>). "
                f"Риск вырос — решите вручную!")
        log.warning(f"{sym}: стоп после добора {stop} за рынком {price} — только уведомление")
        return
    set_protection(session, pos, stop=stop)
    t["stop"] = stop
    tg_send(f"➕ <b>{sym}</b> — добор, стоп подтянут\n"
            f"   Средняя: <code>{t['entry']}</code> → <code>{entry}</code>\n"
            f"   Стоп: <code>{cur}</code> → <code>{stop}</code> (риск остаётся ${risk_usd:.2f})")


def handle_open(session, pos: dict, t: dict, price: float) -> None:
    sym, side = t["symbol"], t["side"]
    entry = float(pos["avgPrice"]); size = float(pos["size"])
    t.setdefault("risk_usd", t["risk"] * float(t["size"]))
    if size > float(t["size"]) * (1 + 1e-9):              # добор
        handle_add(session, pos, t, price, entry, size)
    elif abs(entry - t["entry"]) / t["entry"] > 1e-9:
        log.info(f"{sym}: средняя цена {t['entry']} → {entry}, 1R остаётся {t['risk']:.6g}")
    t["entry"], t["size"] = entry, pos["size"]
    r_now = profit_r(side, entry, price, t["risk"])
    tgt = ladder_stop(side, entry, t["risk"], r_now)
    if not tgt:
        return
    stop, reason = tgt
    stop = round_stop(side, stop, tick_size(session, sym))
    cur = float(pos.get("stopLoss") or 0)
    if not is_tighter(side, stop, cur) or not valid_vs_market(side, stop, price):
        return
    set_protection(session, pos, stop=stop)
    t["stop"] = stop
    log.info(f"{sym}: стоп {cur} → {stop} ({reason})")
    tg_send(f"🔒 <b>{sym}</b> — стоп подтянут\n   {reason}\n   Новый стоп: <code>{stop}</code>\n"
            f"   Вход: <code>{entry}</code>, цена: <code>{price}</code>")


def cycle(session, state: dict) -> dict:
    positions = open_positions(session)
    tickers = {x["symbol"]: float(x["lastPrice"])
               for x in session.get_tickers(category="linear")["result"]["list"] if x.get("lastPrice")}
    seen = set()
    for pos in positions:
        k = key_of(pos); seen.add(k)
        try:
            if k not in state:
                t = handle_new(session, pos, {})
                if t:
                    state[k] = t
            else:
                handle_open(session, pos, state[k], tickers.get(pos["symbol"], float(pos["markPrice"])))
        except Exception as e:
            log.error(f"{pos['symbol']}: ошибка — {e}")
    for k in seen:
        if k in state:
            state[k].pop("missing", None)
    for k in [k for k in state if k not in seen]:
        # закрытой считаем позицию, пропавшую два опроса подряд (защита от сбойного ответа API)
        state[k]["missing"] = state[k].get("missing", 0) + 1
        if state[k]["missing"] < 2:
            continue
        t = state.pop(k)
        pnl = last_closed_pnl(session, t["symbol"])
        log.info(f"{t['symbol']}: позиция закрыта, PnL {pnl}")
        tg_send(f"✅ <b>{t['symbol']}</b> — позиция закрыта"
                + (f"\n   Результат: <code>{pnl:+.2f} USDT</code>" if pnl is not None else ""))
    return state


def main() -> None:
    from pybit.unified_trading import HTTP
    session = HTTP(testnet=TESTNET, demo=DEMO, api_key=API_KEY, api_secret=API_SECRET)
    log.info(f"Ассистент запущен (DRY_RUN={DRY_RUN}, DEMO={DEMO}, опрос {POLL_SEC} с)")
    tg_send(f"🤖 Ассистент запущен (опрос раз в {POLL_SEC} с)")
    state = {} if DRY_RUN else load_state()
    from ath_alerts import AthWatcher
    ath = AthWatcher(tg_send)
    from daily_report import DailyReporter
    report = DailyReporter(tg_send, open_positions)
    while True:
        try:
            state = cycle(session, state)
            if not DRY_RUN:          # в DRY_RUN не запоминаем позиции: после переключения они обработаются заново
                save_state(state)
        except Exception as e:
            log.error(f"Цикл: {e}")
        try:                         # алерты ATH — после защиты позиций и независимо от неё
            ath.step(session)
        except Exception as e:
            log.error(f"ATH: {e}")
        try:                         # ежедневный отчёт (по умолчанию 10:00 МСК)
            report.step(session)
        except Exception as e:
            log.error(f"Отчёт: {e}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
