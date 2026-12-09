"""Кросс-секционный моментум и фандинг-арбитраж на тех же 15 монетах (данные trend_daily.py).
Параметры заданы до теста, вердикт по основным вариантам; остальные — проверка устойчивости."""
import os, sys, numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trend_daily as td
sys.stdout.reconfigure(encoding="utf-8")

COST = 0.001
TARGET_VOL, MAX_GROSS, VOL_N = 0.20, 2.0, 30


def xs_momentum(P, F, looks=(14, 30, 60), k=5, rebal=7):
    n, m = P.shape
    R = np.full((n, m), np.nan); R[1:] = P[1:] / P[:-1] - 1
    W = np.zeros((n, m)); start = max(looks) + VOL_N
    for t in range(start, n):
        if (t - start) % rebal:
            W[t] = W[t - 1]; continue
        ok = ~np.isnan(P[t - max(looks):t + 1]).any(axis=0)
        if ok.sum() < 2 * k:
            continue
        vol = np.nanstd(R[t - VOL_N + 1:t + 1], axis=0) * np.sqrt(365)
        w = np.zeros(m)
        for L in looks:
            sc = np.where(ok, P[t] / P[t - L] - 1, np.nan)
            order = np.argsort(np.where(ok, sc, np.inf)); valid = order[:ok.sum()]
            lo, hi = valid[:k], valid[-k:]
            wl = np.zeros(m)
            wl[hi] = 1 / vol[hi]; wl[lo] = -1 / vol[lo]
            wl[hi] /= wl[hi].sum(); wl[lo] /= -wl[lo].sum()      # каждая сторона = 1 по брутто
            w += wl / len(looks)
        pv = (np.nan_to_num(R[t - VOL_N + 1:t + 1]) @ w).std() * np.sqrt(365)
        if pv > 0: w *= TARGET_VOL / pv
        g = np.abs(w).sum()
        if g > MAX_GROSS: w *= MAX_GROSS / g
        W[t] = w
    pnl = np.zeros(n)
    for t in range(1, n):
        w = W[t - 1]
        pnl[t] = (w * np.nan_to_num(R[t])).sum() - (w * F[t]).sum() - COST * np.abs(W[t - 1] - W[t - 2]).sum()
    return pnl


def carry(P, F, thr_ann=0.10, avg_n=7, leg_cost=0.002, margin=1 / 3):
    """Спот-лонг + перп-шорт на равные суммы по монетам с фандингом выше порога.
    Цена захеджирована (базис не моделируется), доход = полученный фандинг − издержки.
    Капитал на 1 условную единицу позиции = 1 (спот) + margin (маржа перпа)."""
    n, m = P.shape
    daily_thr = thr_ann / 365
    on = np.zeros((n, m))
    for t in range(avg_n, n):
        avg = F[t - avg_n + 1:t + 1].mean(axis=0)
        has = ~np.isnan(P[t])
        on[t] = (avg > daily_thr) & has
    pnl = np.zeros(n)
    slot = 1.0 / m                                     # фиксированная доля капитала на монету
    for t in range(1, n):
        income = slot * (on[t - 1] * F[t]).sum()       # шорт перпа получает положительный фандинг
        prev = on[t - 2] if t >= 2 else np.zeros(m)
        trade = slot * np.abs(on[t - 1] - prev).sum() * 2 * leg_cost   # вход/выход, обе ноги
        pnl[t] = (income - trade) / (1 + margin)
    return pnl, on


if __name__ == "__main__":
    days, P, F = td.build(td.fetch())
    start = 60 + VOL_N + 1
    sl = slice(start, len(days)); thirds = np.array_split(np.arange(start, len(days)), 3)

    def row(name, p):
        tot, ann, sh, dd = td.stats(p[sl]); th = [td.stats(p[i])[0] for i in thirds]
        print(f"{name:40s} {tot*100:+7.0f}% {ann*100:+6.1f}% {sh:7.2f} {dd*100:7.0f}%  " + "  ".join(f"{x*100:+5.0f}%" for x in th))
        return sh, dd, th

    def verdict(sh, dd, th, robust):
        print(f"  КРИТЕРИИ: трети {'ДА' if all(x > 0 for x in th) else 'НЕТ'} | Sharpe≥0.7 {'ДА' if sh >= 0.7 else 'НЕТ'} ({sh:.2f})"
              f" | DD≤30% {'ДА' if dd <= 0.30 else 'НЕТ'} ({dd*100:.0f}%) | устойчивость {'ДА' if robust else 'НЕТ'}")

    hdr = f"{'вариант':40s} {'итог':>8s} {'в год':>7s} {'Sharpe':>7s} {'макс.DD':>8s}  трети"
    print("\n=== КРОСС-СЕКЦИОННЫЙ МОМЕНТУМ (лонг 5 сильных / шорт 5 слабых, раз в неделю) ===")
    print(hdr)
    main = row("основной: 14/30/60 дней", xs_momentum(P, F))
    rob = [row(f"  только {L} дней", xs_momentum(P, F, looks=(L,)))[0] for L in (14, 30, 60)]
    row("  топ/низ по 3 монеты", xs_momentum(P, F, k=3))
    verdict(*main, all(s > 0 for s in rob))

    print("\n=== ФАНДИНГ-АРБИТРАЖ (спот-лонг + перп-шорт, доход на весь капитал) ===")
    print(hdr)
    p, on = carry(P, F)
    main = row("основной: порог 10% годовых", p)
    rob = [row(f"  порог {int(t*100)}%", carry(P, F, thr_ann=t)[0])[0] for t in (0.0, 0.20)]
    print(f"  в позиции в среднем {on[sl].sum(1).mean():.1f} монет; дней хоть с одной позицией: {(on[sl].sum(1) > 0).mean()*100:.0f}%")
    yrs = sorted({td.yr(d) for d in days[start:]})
    print("  по годам: " + "  ".join(f"{y}: {td.stats(p, np.array([td.yr(d) == y for d in days]) & (np.arange(len(days)) >= start))[0]*100:+.1f}%" for y in yrs))
    verdict(*main, all(s > 0 for s in rob))
    print("  (оговорка: базис спот/перп и риск ликвидации шорт-ноги при резком росте не моделируются)")
