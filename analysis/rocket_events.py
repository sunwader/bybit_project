"""Шаг 1: исследование «ракет» и пробоев на всех USDT-перпетуалах Bybit (часовые свечи, 12 мес.).
Правила заданы ДО просмотра результатов:
  сигнал  = закрытие часа выше максимума за 7 дней (168 ч), оборот часа >= 3× медианы за 7 дней
            и >= $200k; история монеты >= 14 дней; после сигнала по монете пауза 24 ч
  вход    = открытие следующего часа; издержки 0.2% на сделку (комиссии taker + проскальзывание)
  ракета  = максимум за следующие 14 дней >= 2× цены входа
Варианты выхода (внутри свечи сначала проверяется стоп — консервативно):
  A «1 час»        — выход по закрытию первого часа
  B «правило 1 ч»  — если через час цена не выше входа, выход; иначе стоп −10%, трейлинг 20% от максимума, до 14 дней
  B3               — то же, но требуется +3% через час (проверка устойчивости)
  C «хвост»        — стоп −10%, трейлинг 25%, до 14 дней, без тайм-стопа
"""
import os, sys, glob, numpy as np
from datetime import datetime, timezone
sys.stdout.reconfigure(encoding="utf-8")
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
LB, VOLX, MINTURN, COOL, HOLD, COST = 168, 3.0, 200_000, 24, 336, 0.002


def run_exit(o, h, l, c, i, mode):
    e = o[i + 1]; stop = e * 0.90; mx = e
    trail = {"B": 0.20, "B3": 0.20, "C": 0.25}.get(mode)
    end = min(i + 1 + HOLD, len(c))
    for k in range(i + 1, end):
        if mode != "A" and l[k] <= stop:
            return stop / e - 1 - COST, k - i
        if k == i + 1:
            if mode == "A": return c[k] / e - 1 - COST, 1
            if mode == "B" and c[k] <= e: return c[k] / e - 1 - COST, 1
            if mode == "B3" and c[k] < e * 1.03: return c[k] / e - 1 - COST, 1
        mx = max(mx, h[k]); stop = max(stop, mx * (1 - trail))
    return c[end - 1] / e - 1 - COST, end - 1 - i


sig, rockets = [], []
for f in sorted(glob.glob(os.path.join(D, "*.npz"))):
    s = os.path.basename(f)[:-4]; z = np.load(f)
    ts, o, h, l, c, tv = z["ts"], z["o"], z["h"], z["l"], z["c"], z["turn"]
    n = len(c)
    if n < 400: continue
    last = -10 ** 9
    hh = np.array([h[max(0, i - LB):i].max() if i >= LB else np.inf for i in range(n)])
    for i in range(336, n - 2):
        if i - last < COOL: continue
        if c[i] <= hh[i] or tv[i] < MINTURN: continue
        med = np.median(tv[i - LB:i])
        if med <= 0 or tv[i] < VOLX * med: continue
        last = i; e = o[i + 1]
        fmax = h[i + 1:min(i + 1 + HOLD, n)].max() / e
        r = {m: run_exit(o, h, l, c, i, m) for m in ("A", "B", "B3", "C")}
        sig.append(dict(t=int(ts[i]), s=s, fmax=fmax, full=(n - 1 - i) >= HOLD,
                        **{m: r[m][0] for m in r}, **{m + "h": r[m][1] for m in r}))
    # эпизоды ракет: первый час, с которого цена удвоилась в течение 14 дней; дальше 14 дней пропускаем
    fwd = np.array([h[i + 1:i + 1 + HOLD].max() if i + HOLD < n else 0 for i in range(n)])
    i = 336
    while i < n - HOLD:
        if fwd[i] >= 2 * c[i] and tv[i - 24:i].sum() >= 24 * 50_000:
            rockets.append((s, int(ts[i]), i)); i += HOLD
        else:
            i += 1

S = sig
full = [x for x in S if x["full"]]
print(f"монет с данными: {len(glob.glob(os.path.join(D, '*.npz')))}, сигналов: {len(S)} (с полными 14 днями после: {len(full)})")
t0 = min(x["t"] for x in S); t1 = max(x["t"] for x in S)
fd = lambda t: datetime.fromtimestamp(t / 1000, timezone.utc).date()
print(f"период сигналов: {fd(t0)} → {fd(t1)}\n")

fm = np.array([x["fmax"] for x in full])
print("ЧТО БЫВАЕТ ПОСЛЕ СИГНАЛА (максимум за 14 дней от цены входа):")
for th in (1.1, 1.2, 1.5, 2.0, 3.0):
    print(f"  дошло до +{(th-1)*100:.0f}%: {np.mean(fm >= th)*100:5.1f}% сигналов")

# охват ракет: был ли сигнал за 24 ч до / 48 ч после старта эпизода, и вход не выше +30% от старта
byS = {}
for x in S: byS.setdefault(x["s"], []).append(x["t"])
caught = 0
for s, t, i in rockets:
    if any(-24 * 3600e3 <= tt - t <= 48 * 3600e3 for tt in byS.get(s, [])): caught += 1
print(f"\nЭПИЗОДОВ РАКЕТ (удвоение за 14 дней, монета хоть немного ликвидна): {len(rockets)}"
      f" — примерно {len(rockets)/ ((t1-t0)/86400e3):.2f} в день")
print(f"  из них сигнал сработал рядом со стартом (−24…+48 ч): {caught} ({caught/max(len(rockets),1)*100:.0f}%)")

print("\nВАРИАНТЫ ВЫХОДА (на сделку, после издержек 0.2%; равный размер позиции):")
print(f"{'вариант':22s} {'сред.':>7s} {'медиана':>8s} {'в плюсе':>8s} {'≥+50%':>6s} {'без топ-10':>11s} {'ср.часов':>9s}  трети (сред. на сделку)")
thirds = np.array_split(np.argsort([x["t"] for x in S]), 3)
for m, name in (("A", "A: выход через 1 час"), ("B", "B: правило 1 часа"), ("B3", "B3: +3% через час"), ("C", "C: держать хвост")):
    r = np.array([x[m] for x in S]); hrs = np.array([x[m + "h"] for x in S])
    top = np.sort(r)[::-1]
    th = [r[ix].mean() * 100 for ix in thirds]
    print(f"{name:22s} {r.mean()*100:+6.2f}% {np.median(r)*100:+7.2f}% {np.mean(r>0)*100:7.0f}% {np.sum(r>=0.5):6d}"
          f" {top[10:].mean()*100:+10.2f}% {hrs.mean():9.1f}  " + "  ".join(f"{v:+.2f}%" for v in th))

r = np.array([x["B"] for x in S]); srt = np.sort(r)[::-1]
print(f"\nB: доля суммарной прибыли от 10 лучших сделок: {srt[:10].sum()/max(r.sum(),1e-9)*100:.0f}% (если сумма > 0)")
print("B: 10 лучших:", ", ".join(f"{x['s']} {fd(x['t'])} {x['B']*100:+.0f}%" for x in sorted(S, key=lambda x: -x['B'])[:10]))
print(f"B: сигналов в день в среднем {len(S)/((t1-t0)/86400e3):.1f}; доля выходов через 1 час: {np.mean([x['Bh']==1 for x in S])*100:.0f}%")
