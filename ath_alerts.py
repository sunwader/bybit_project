"""
ath_alerts.py — алерты о новых исторических максимумах (ATH) USDT-перпетуалов Bybit.

ATH считается по дневным свечам Bybit с момента листинга фьючерса на Bybit (на других
биржах монета могла стоить дороже). Ничего не торгует, только шлёт уведомления.

Работа по шагам (вызывается из цикла assistant.py, не задерживает защиту позиций):
  - история загружается постепенно: ATH_BOOTSTRAP_PER_STEP монет за вызов;
  - раз в ATH_POLL_SEC секунд один запрос тикеров: если максимум за 24 ч выше ATH — алерт;
  - фильтры: монета на Bybit >= ATH_MIN_AGE_DAYS дней, оборот за 24 ч >= ATH_MIN_TURNOVER,
    по одной монете не чаще раза в ATH_REALERT_H часов.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone

log = logging.getLogger("assistant")

ATH_ENABLED            = os.getenv("ATH_ENABLED", "true").lower() == "true"
ATH_POLL_SEC           = int(os.getenv("ATH_POLL_SEC", "60"))
ATH_MIN_AGE_DAYS       = int(os.getenv("ATH_MIN_AGE_DAYS", "30"))
ATH_MIN_TURNOVER       = float(os.getenv("ATH_MIN_TURNOVER", "2000000"))
ATH_REALERT_H          = float(os.getenv("ATH_REALERT_H", "24"))
ATH_BOOTSTRAP_PER_STEP = int(os.getenv("ATH_BOOTSTRAP_PER_STEP", "20"))
ATH_REFRESH_DAYS       = 7      # раз в неделю перечитываем историю монеты целиком (страховка)

CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ath_cache.json")
DAY_MS = 86_400_000


def load_cache() -> dict:
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cache(cache: dict) -> None:
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    os.replace(tmp, CACHE_FILE)


def fetch_history(session, symbol: str) -> dict | None:
    """ATH, дата ATH и дата первой свечи по дневной истории Bybit."""
    best, best_t, first_t, end = 0.0, 0, None, None
    while True:
        p = {"category": "linear", "symbol": symbol, "interval": "D", "limit": 1000}
        if end:
            p["end"] = end
        lst = session.get_kline(**p)["result"]["list"]      # свежие первыми
        if not lst:
            break
        for x in lst:
            h = float(x[2])
            if h > best:
                best, best_t = h, int(x[0])
        first_t = int(lst[-1][0])
        if len(lst) < 1000:
            break
        end = first_t - 1
    if not best:
        return None
    return {"ath": best, "ath_t": best_t, "first_t": first_t, "loaded_t": int(time.time() * 1000)}


def fmt_date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%d.%m.%Y")


def fmt_money(x: float) -> str:
    return f"${x / 1e6:.1f}M" if x >= 1e6 else f"${x / 1e3:.0f}K"


def check(tickers: list[dict], cache: dict, now_ms: int) -> list[str]:
    """Сравнить тикеры с кэшем ATH; обновить кэш; вернуть тексты алертов."""
    alerts = []
    for t in tickers:
        sym = t.get("symbol", "")
        c = cache.get(sym)
        if not c:
            continue
        try:
            last = float(t.get("lastPrice") or 0)
            high = max(float(t.get("highPrice24h") or 0), last)
            turn = float(t.get("turnover24h") or 0)
            chg = float(t.get("price24hPcnt") or 0) * 100
        except ValueError:
            continue
        if high <= c["ath"]:
            continue
        prev, prev_t = c["ath"], c["ath_t"]
        c["ath"], c["ath_t"] = high, now_ms
        old_enough = (now_ms - c["first_t"]) >= ATH_MIN_AGE_DAYS * DAY_MS
        quiet = (now_ms - c.get("alert_t", 0)) >= ATH_REALERT_H * 3_600_000
        if not (old_enough and quiet and turn >= ATH_MIN_TURNOVER):
            continue
        c["alert_t"] = now_ms
        days_ago = (now_ms - prev_t) / DAY_MS
        alerts.append(
            f"🚀 <b>{sym}</b> — новый исторический максимум (по истории Bybit)\n"
            f"   Цена: <code>{last:g}</code>, максимум <code>{high:g}</code>\n"
            f"   Прежний ATH: <code>{prev:g}</code> от {fmt_date(prev_t)}"
            f" ({days_ago:.0f} дн. назад), +{(high / prev - 1) * 100:.1f}%\n"
            f"   За 24 ч: {chg:+.1f}%, оборот {fmt_money(turn)}"
        )
    return alerts


class AthWatcher:
    def __init__(self, notify):
        self.notify = notify
        self.cache = load_cache()
        self.last_poll = 0.0
        self.queue: list[str] = []

    def step(self, session, tickers: list[dict] | None = None) -> None:
        if not ATH_ENABLED or time.time() - self.last_poll < ATH_POLL_SEC:
            return
        self.last_poll = time.time()
        now_ms = int(time.time() * 1000)
        if tickers is None:
            tickers = session.get_tickers(category="linear")["result"]["list"]
        usdt = [t for t in tickers if t.get("symbol", "").endswith("USDT")]

        # постепенная загрузка истории: новые монеты и устаревшие записи
        if not self.queue:
            self.queue = [t["symbol"] for t in usdt
                          if t["symbol"] not in self.cache
                          or now_ms - self.cache[t["symbol"]].get("loaded_t", 0) > ATH_REFRESH_DAYS * DAY_MS]
        done = 0
        while self.queue and done < ATH_BOOTSTRAP_PER_STEP:
            sym = self.queue.pop()
            try:
                h = fetch_history(session, sym)
                if h:
                    old = self.cache.get(sym, {})
                    h["ath"] = max(h["ath"], old.get("ath", 0))
                    if old.get("ath", 0) >= h["ath"] and old.get("ath_t"):
                        h["ath_t"] = old["ath_t"]
                    if "alert_t" in old:
                        h["alert_t"] = old["alert_t"]
                    self.cache[sym] = h
            except Exception as e:
                log.warning(f"ATH: история {sym} — {e}")
            done += 1
        if done:
            log.info(f"ATH: загружено {done}, в очереди {len(self.queue)}, в кэше {len(self.cache)}")

        for text in check(usdt, self.cache, now_ms):
            log.info("ATH: " + text.splitlines()[0])
            self.notify(text)
        save_cache(self.cache)
