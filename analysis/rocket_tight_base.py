"""Гипотеза узкой базы (задана до теста): пробой 7-дневного максимума с объёмом ≥3× медианы,
и за 14 дней до пробоя диапазон (max high / min low − 1) ≤ 25%. Проверка устойчивости: 15% и 35%.
Сравнение с остальными пробоями по тем же выходам; издержки 0.2%."""
import os, sys, glob, numpy as np
from datetime import datetime, timezone
sys.stdout.reconfigure(encoding="utf-8")
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
LB, VOLX, MINTURN, COOL, COST, HOLD, BASE = 168, 3.0, 200_000, 24, 0.002, 720, 336
EXITS = {"A: 1 час": None, "B: правило часа, трейл 20%": (0.10, 0.20, 0.0), "B3: +3% за час": (0.10, 0.20, 0.03),
         "C: стоп 10%, трейл 25%": (0.10, 0.25, None), "стоп 10%, трейл 50%": (0.10, 0.50, None), "стоп 30%, трейл 50%": (0.30, 0.50, None)}


def ex(o, h, l, c, i, p, n):
    e = o[i + 1]
    if p is None: return c[i + 1] / e - 1 - COST
    s, t, need = p
    if need is not None and c[i + 1] < e * (1 + need) + (1e-12 if need == 0 else 0) * 0:
        if l[i + 1] > e * (1 - s) and (need > 0 or c[i + 1] <= e): return c[i + 1] / e - 1 - COST
    end = min(i + 1 + HOLD, n); hh = h[i + 1:end]; ll = l[i + 1:end]
    mxp = np.maximum.accumulate(np.r_[e, hh])[:-1]
    lvl = np.maximum(e * (1 - s), mxp * (1 - t)); hit = np.nonzero(ll <= lvl)[0]
    return (lvl[hit[0]] if len(hit) else c[end - 1]) / e - 1 - COST


rows = []
for f in sorted(glob.glob(D + "/*.npz")):
    sym = os.path.basename(f)[:-4]; z = np.load(f)
    ts, o, h, l, c, tv = z["ts"], z["o"], z["h"], z["l"], z["c"], z["turn"]; n = len(c)
    if n < 400: continue
    last = -10**9
    for i in range(BASE, n - 2):
        if i - last < COOL or tv[i] < MINTURN or c[i] <= h[i - LB:i].max(): continue
        med = np.median(tv[i - LB:i])
        if med <= 0 or tv[i] < VOLX * med: continue
        last = i
        rng = h[i - BASE:i].max() / l[i - BASE:i].min() - 1
        e = o[i + 1]; fmax = h[i + 1:min(i + 1 + 336, n)].max() / e
        rows.append(dict(t=ts[i], s=sym, rng=rng, fmax=fmax, **{k: ex(o, h, l, c, i, p, n) for k, p in EXITS.items()}))

T = np.array([r["t"] for r in rows]); RNG = np.array([r["rng"] for r in rows]); FM = np.array([r["fmax"] for r in rows])
cut = np.quantile(T, [1/3, 2/3])
part = np.digitize(T, cut)
print(f"всего пробоев: {len(rows)}; медианный диапазон базы за 14 дней: {np.median(RNG)*100:.0f}%\n")
for th in (0.25, 0.15, 0.35):
    m = RNG <= th
    tag = "ОСНОВНАЯ" if th == 0.25 else "проверка"
    print(f"=== {tag}: база ≤ {th:.0%}  —  {m.sum()} сигналов ({m.sum()/((T.max()-T.min())/86400e3):.1f} в день) против {(~m).sum()} остальных ===")
    print(f"  дошло до +50% за 14 дн: {np.mean(FM[m]>=1.5)*100:.1f}% против {np.mean(FM[~m]>=1.5)*100:.1f}%;"
          f"  до +100%: {np.mean(FM[m]>=2)*100:.1f}% против {np.mean(FM[~m]>=2)*100:.1f}%")
    print(f"  {'выход':28s} {'узкая база':>11s}  трети (узкая)          {'остальные':>10s}")
    for k in EXITS:
        r = np.array([x[k] for x in rows])
        th3 = " / ".join(f"{r[m & (part == j)].mean()*100:+.2f}" for j in range(3))
        print(f"  {k:28s} {r[m].mean()*100:+10.2f}%  ({th3})   {r[~m].mean()*100:+9.2f}%")
    print()
fi = [r for r in rows if r["s"] == "FIGHTUSDT" and r["t"] > 1796000000000 - 3 * 86400e3]
for r in fi:
    print("FIGHTUSDT", datetime.fromtimestamp(r["t"]/1000, timezone.utc).strftime("%m-%d %H:00"), f"база {r['rng']*100:.0f}%",
          "  ".join(f"{k.split(':')[0]}: {r[k]*100:+.0f}%" for k in EXITS))
