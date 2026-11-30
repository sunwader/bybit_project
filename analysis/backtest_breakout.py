"""Бэктест пробоя 1H (лонг и зеркальный шорт) на 5m-свечах Bybit, правила выхода как у бота."""
import json, sys, numpy as np
from datetime import datetime, timezone, date
from collections import defaultdict
sys.stdout.reconfigure(encoding="utf-8")

K = json.load(open("k5m_long.json"))
ARR = {s: np.array(r, dtype=float) for s, r in K.items() if len(r) > 3000}
LADDER = ((4, 3), (3, 2), (2, 1), (1.5, .5), (1.25, .25), (1, 0.0167))
EVAL_EVERY = 6          # скан каждые 30 мин
COOL = 72               # 6 ч кулдаун по символу (в 5m-барах)
MAXBARS = 4032          # 14 суток
LOOK = 20
T0 = int(datetime(2026, 8, 3, tzinfo=timezone.utc).timestamp() * 1000)


def ema_last(a, span):
    al = 2 / (span + 1); e = a[0]
    for x in a[1:]:
        e = al * x + (1 - al) * e
    return e


def atr_last(h, l, c):
    prev = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(abs(h - prev), abs(l - prev)))
    a = tr[0]
    for x in tr[1:]:
        a = x / 14 + (1 - 1 / 14) * a
    return a


# ---------- BTC 4H режим ----------
def btc_4h_state():
    a = ARR["BTCUSDT"]; ts = a[:, 0].astype(np.int64); c = a[:, 4]
    blk = ts // (4 * 3600000)
    ub = np.unique(blk)
    closes = np.array([c[blk == b][-1] for b in ub])
    hi = np.array([a[blk == b][:, 2].max() for b in ub]); lo = np.array([a[blk == b][:, 3].min() for b in ub])
    e50 = np.zeros(len(ub)); e200 = np.zeros(len(ub))
    al50, al200 = 2 / 51, 2 / 201; e50[0] = e200[0] = closes[0]
    for i in range(1, len(ub)):
        e50[i] = al50 * closes[i] + (1 - al50) * e50[i - 1]; e200[i] = al200 * closes[i] + (1 - al200) * e200[i - 1]
    # lows/highs "higher lows"/"lower highs": последние 2 свинга упрощённо — по 4H-экстремумам окна 12 и 12 назад
    return dict(blk=ub, close=closes, e50=e50, e200=e200, hi=hi, lo=lo)


BS = btc_4h_state()
BTS = ARR["BTCUSDT"][:, 0].astype(np.int64); BC = ARR["BTCUSDT"][:, 4]
BIDX = {int(t): i for i, t in enumerate(BTS)}


def btc_ctx(t):
    """контекст BTC на момент t (по закрытым 4H-свечам + 4ч доходность)."""
    k = BIDX.get(int(t))
    if k is None or k < 60: return None
    b = int(t) // (4 * 3600000)
    j = int(np.searchsorted(BS["blk"], b)) - 1       # последняя закрытая 4H
    if j < 5: return None
    c4, e50, e200 = BS["close"][j], BS["e50"][j], BS["e200"][j]
    ret4 = (BC[k] / BC[k - 48] - 1) * 100
    return dict(bull=(c4 > e50 > e200), bear=(c4 < e50 < e200), ret4=ret4)


# ---------- сигналы ----------
def signals(sym):
    a = ARR[sym]; ts = a[:, 0].astype(np.int64); h, l, c = a[:, 2], a[:, 3], a[:, 4]
    hour = ts // 3600000
    uh, first = np.unique(hour, return_index=True)
    last = np.r_[first[1:], len(ts)] - 1
    H = np.array([h[f:e + 1].max() for f, e in zip(first, last)])
    L = np.array([l[f:e + 1].min() for f, e in zip(first, last)])
    C = c[last]
    hidx = {int(x): i for i, x in enumerate(uh)}
    out = []
    for i in range(len(ts)):
        if ts[i] < T0 or (ts[i] // 300000) % EVAL_EVERY != 0: continue
        hh = hidx[int(hour[i])]
        if hh < 60: continue
        price = c[i]
        hi_lvl = H[hh - LOOK:hh].max(); lo_lvl = L[hh - LOOK:hh].min()
        side = 0
        if price > hi_lvl: side, lvl = 1, hi_lvl
        elif price < lo_lvl: side, lvl = -1, lo_lvl
        if side == 0: continue
        f0 = first[hh]
        fh, fl = h[f0:i + 1].max(), l[f0:i + 1].min()
        hs = np.r_[H[hh - 59:hh], fh]; ls = np.r_[L[hh - 59:hh], fl]; cs = np.r_[C[hh - 59:hh], price]
        atr = atr_last(hs, ls, cs)
        if abs(price - lvl) > atr: continue
        e20, e50 = ema_last(cs, 20), ema_last(cs, 50)
        if side == 1 and not (price > e50 and e20 > e50): continue
        if side == -1 and not (price < e50 and e20 < e50): continue
        E = max(price, lvl + 0.1 * atr) if side == 1 else min(price, lvl - 0.1 * atr)
        out.append((i, side, E, atr))
    return out


# ---------- симуляция выхода ----------
def sim(sym, j, side, E, stop_pct=0.06, ladder=LADDER, trail_pct=0.10):
    a = ARR[sym]; n = len(a)
    R = stop_pct * E
    stop_r = -1.0; tp1 = False; fav = 0.0; trail_on = False
    for k in range(j + 1, min(j + 1 + MAXBARS, n)):
        hi, lo, cl = a[k, 2], a[k, 3], a[k, 4]
        adv = side * ((lo if side == 1 else hi) - E) / R
        eff = stop_r
        if trail_on: eff = max(eff, fav - trail_pct / stop_pct)
        if adv <= eff:
            return (0.4 + 0.8 * eff if tp1 else eff), (k - j) / 12, True
        favx = side * ((hi if side == 1 else lo) - E) / R
        if favx >= 2: tp1 = True
        fav = max(fav, favx)
        pr = side * (cl - E) / R
        for th, sr in ladder:
            if pr >= th:
                if sr > stop_r: stop_r = sr
                trail_on = True
                break
    ex = side * (a[min(j + MAXBARS, n) - 1, 4] - E) / R
    return (0.4 + 0.8 * ex if tp1 else ex), MAXBARS / 12, False


def collect(stop_pct=0.06):
    rows = []
    for s in ARR:
        if s == "BTCUSDT": continue
        last = {1: -10**9, -1: -10**9}
        for (i, side, E, atr) in signals(s):
            if i - last[side] < COOL: continue
            if len(ARR[s]) - i < 288: continue            # нет прогноза вперёд
            last[side] = i
            r, hold, closed = sim(s, i, side, E, stop_pct)
            t = int(ARR[s][i, 0]); ctx = btc_ctx(t)
            if ctx is None: continue
            rows.append(dict(t=t, s=s, side=side, r=r, hold=hold, closed=closed, **ctx))
    rows.sort(key=lambda x: x["t"])
    return rows


if __name__ == "__main__":
    rows = collect()
    json.dump(rows, open("bt_rows.json", "w"), default=lambda o: o.item() if hasattr(o, "item") else str(o))
    print("signals:", len(rows), "long:", sum(1 for r in rows if r["side"] == 1), "short:", sum(1 for r in rows if r["side"] == -1))
