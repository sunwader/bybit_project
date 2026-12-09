"""Дневной трендовый (time-series momentum) на USDT-перпетуалах Bybit, с комиссиями и фандингом.

Параметры заданы заранее и не подбираются:
- сигнал: среднее знаков доходности за 20, 60 и 120 дней (от -1 до +1);
- размер: таргет волатильности 20% годовых на портфель, по монете — обратно волатильности за 30 дней;
- ребалансировка раз в день по закрытию, позиция действует со следующего дня;
- издержки 0.1% от оборота (комиссия taker + проскальзывание), фандинг Bybit по факту.
"""
import json, os, sys, time, requests, numpy as np
from datetime import datetime, timezone
sys.stdout.reconfigure(encoding="utf-8")

B = "https://api.bybit.com"
UNIVERSE = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT", "LTCUSDT",
            "BNBUSDT", "AVAXUSDT", "DOTUSDT", "BCHUSDT", "ATOMUSDT", "ETCUSDT", "XLMUSDT"]
START = int(datetime(2020, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
COST = 0.001
LOOKS = (20, 60, 120)
VOL_N = 30
TARGET_VOL = 0.20
MAX_GROSS = 2.0
CACHE = "daily_cache.json"


def get(url, params):
    for k in range(8):
        try:
            r = requests.get(B + url, params=params, timeout=25).json()
            if r.get("retCode") == 0: return r["result"]["list"]
        except Exception:
            pass
        time.sleep(1.5 * (k + 1))
    return []


def fetch():
    if os.path.exists(CACHE): return json.load(open(CACHE))
    now = int(time.time() * 1000); out = {}
    for s in UNIVERSE:
        kl, end = {}, now
        while end > START:
            l = get("/v5/market/kline", {"category": "linear", "symbol": s, "interval": "D", "end": end, "limit": 1000})
            if not l: break
            for x in l: kl[int(x[0])] = float(x[4])
            end = int(l[-1][0]) - 1
        fd, end = {}, now
        while end > START:
            l = get("/v5/market/funding/history", {"category": "linear", "symbol": s, "endTime": end, "limit": 200})
            if not l: break
            for x in l:
                day = int(x["fundingRateTimestamp"]) // 86400000 * 86400000
                fd[day] = fd.get(day, 0.0) + float(x["fundingRate"])
            end = int(l[-1]["fundingRateTimestamp"]) - 1
            time.sleep(0.05)
        out[s] = {"close": kl, "funding": fd}
        print(s, len(kl), "дней,", len(fd), "дней фандинга", flush=True)
    json.dump(out, open(CACHE, "w"))
    return out


def build(data):
    days = sorted({int(d) for s in data for d in data[s]["close"]})
    idx = {d: i for i, d in enumerate(days)}
    n, m = len(days), len(UNIVERSE)
    P = np.full((n, m), np.nan); F = np.zeros((n, m))
    for j, s in enumerate(UNIVERSE):
        for d, c in data[s]["close"].items(): P[idx[int(d)], j] = c
        for d, f in data[s]["funding"].items():
            if int(d) in idx: F[idx[int(d)], j] = f
    return np.array(days), P, F


def backtest(days, P, F, looks=LOOKS, long_only=False, band=0.0):
    n, m = P.shape
    R = np.full((n, m), np.nan); R[1:] = P[1:] / P[:-1] - 1
    W = np.zeros((n, m))
    for t in range(max(looks) + VOL_N, n):
        sig = np.zeros(m); ok = np.zeros(m, bool)
        for j in range(m):
            past = P[t - max(looks):t + 1, j]
            if np.isnan(past).any(): continue
            ok[j] = True
            sig[j] = np.mean([np.sign(P[t, j] / P[t - L, j] - 1) for L in looks])
        if long_only: sig = np.maximum(sig, 0)
        vol = np.nanstd(R[t - VOL_N + 1:t + 1], axis=0) * np.sqrt(365)
        k = ok.sum()
        if k == 0: continue
        w = np.where(ok & (vol > 0), sig / np.where(vol > 0, vol, 1), 0) * TARGET_VOL / np.sqrt(k)
        # таргет волатильности на уровне портфеля (монеты сильно коррелированы)
        pr = np.nan_to_num(R[t - VOL_N + 1:t + 1]) @ w
        pv = pr.std() * np.sqrt(365)
        if pv > 0: w = w * TARGET_VOL / pv
        g = np.abs(w).sum()
        if g > MAX_GROSS: w *= MAX_GROSS / g
        W[t] = w
    if band > 0:   # полоса ребаланса: торговать монету, только если вес сдвинулся > band или сменился знак
        H = np.zeros_like(W)
        for t in range(1, n):
            d = np.abs(W[t] - H[t - 1]) > band
            flip = np.sign(W[t]) != np.sign(H[t - 1])
            H[t] = np.where(d | flip, W[t], H[t - 1])
        W = H
    pnl = np.zeros(n)
    for t in range(1, n):
        r = np.nan_to_num(R[t]); w = W[t - 1]
        pnl[t] = (w * r).sum() - (w * F[t]).sum() - COST * np.abs(W[t - 1] - W[t - 2] if t >= 2 else W[t - 1]).sum()
    return pnl, W


def stats(pnl, mask=None):
    p = pnl if mask is None else pnl[mask]
    eq = np.cumprod(1 + p)
    sh = p.mean() / p.std() * np.sqrt(365) if p.std() > 0 else 0
    dd = np.max(1 - eq / np.maximum.accumulate(eq))
    return eq[-1] - 1, (eq[-1] ** (365 / len(p)) - 1), sh, dd


def yr(d): return datetime.fromtimestamp(d / 1000, timezone.utc).year


if __name__ == "__main__":
    days, P, F = build(fetch())
    start = max(LOOKS) + VOL_N + 1
    days, P, F = days, P, F
    res = {}
    BAND = float(os.environ.get("BAND", "0.02"))
    res["без полосы (прежний)"] = backtest(days, P, F)[0]
    res["ансамбль 20/60/120, лонг+шорт"] = backtest(days, P, F, band=BAND)[0]
    for b in (0.01, 0.04): res[f"  полоса {b:.0%} (проверка)"] = backtest(days, P, F, band=b)[0]
    res["ансамбль, только лонг"] = backtest(days, P, F, long_only=True, band=BAND)[0]
    for L in LOOKS: res[f"только {L} дней, лонг+шорт"] = backtest(days, P, F, looks=(L,), band=BAND)[0]
    rb = np.nan_to_num(P[1:, 0] / P[:-1, 0] - 1); res["бенчмарк: BTC купить и держать"] = np.r_[0, rb]
    sl = slice(start, len(days))
    d0 = datetime.fromtimestamp(days[start] / 1000, timezone.utc).date(); d1 = datetime.fromtimestamp(days[-1] / 1000, timezone.utc).date()
    print(f"\nПериод теста: {d0} → {d1} ({len(days) - start} дней), монет: {len(UNIVERSE)}\n")
    print(f"{'вариант':34s} {'итог':>8s} {'в год':>7s} {'Sharpe':>7s} {'макс.DD':>8s}  трети (итог каждой)")
    thirds = np.array_split(np.arange(start, len(days)), 3)
    for k, p in res.items():
        tot, ann, sh, dd = stats(p[sl])
        th = [stats(p[i])[0] for i in thirds]
        print(f"{k:34s} {tot*100:+7.0f}% {ann*100:+6.1f}% {sh:7.2f} {dd*100:7.0f}%  " + "  ".join(f"{x*100:+5.0f}%" for x in th))
    print("\nПо годам (ансамбль лонг+шорт | BTC):")
    p = res["ансамбль 20/60/120, лонг+шорт"]; b = res["бенчмарк: BTC купить и держать"]
    for y in sorted({yr(d) for d in days[start:]}):
        msk = np.array([yr(d) == y for d in days]); msk[:start] = False
        print(f"  {y}: {stats(p, msk)[0]*100:+6.1f}% (Sharpe {stats(p, msk)[2]:+.2f})   BTC {stats(b, msk)[0]*100:+6.0f}%")
    p = res["ансамбль 20/60/120, лонг+шорт"]
    tot, ann, sh, dd = stats(p[sl]); th = [stats(p[i])[0] for i in thirds]
    single = [stats(res[f"только {L} дней, лонг+шорт"][sl])[0] for L in LOOKS]
    print("\nКРИТЕРИИ (ансамбль лонг+шорт):")
    print(f"  плюс на каждой трети:        {'ДА' if all(x > 0 for x in th) else 'НЕТ'}")
    print(f"  Sharpe ≥ 0.7:                {'ДА' if sh >= 0.7 else 'НЕТ'} ({sh:.2f})")
    print(f"  макс. просадка ≤ 30%:        {'ДА' if dd <= 0.30 else 'НЕТ'} ({dd*100:.0f}%)")
    print(f"  каждый горизонт в плюсе:     {'ДА' if all(x > 0 for x in single) else 'НЕТ'}")
