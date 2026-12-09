"""Портфельная симуляция версии из docs/strategy_spec_for_bybit_ai.md поверх сигналов backtest_breakout."""
import json, os, sys, random, numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from datetime import datetime, timezone
from collections import defaultdict
sys.stdout.reconfigure(encoding="utf-8")

if not os.path.exists("bt_rows.json"):
    import backtest_breakout as bb
    rows = bb.collect()
    json.dump(rows, open("bt_rows.json", "w"), default=lambda o: o.item() if hasattr(o, "item") else str(o))
R = json.load(open("bt_rows.json"))
COST = 0.03          # комиссии + проскальзывание, R на сделку


def month(t): return datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m")


def run(rows, cap=3, risk=0.005, stop_dd=0.15, seeds=300):
    by = defaultdict(list)
    for x in rows: by[x["t"]].append(x)
    times = sorted(by)
    fin, dds, ns, halted = [], [], [], 0
    per_month = defaultdict(list); per_side = defaultdict(list)
    for sd in range(seeds):
        rnd = random.Random(sd)
        eq = 100.0; peak = 100.0; mdd = 0.0; openp = []; n = 0; stopped = False
        pending = []                      # (t_close, pnl) — P&L реализуется при закрытии
        mm = defaultdict(float); ms = defaultdict(float)
        for t in times:
            for e in [p for p in pending if p[0] <= t]:
                eq += e[1]; peak = max(peak, eq); mdd = max(mdd, (peak - eq) / peak)
                pending.remove(e)
            openp = [p for p in openp if p[0] > t]
            if eq < 100 * (1 - stop_dd): stopped = True
            if stopped or len(openp) >= cap: continue
            c = by[t][:]; rnd.shuffle(c)
            for x in c:
                if any(s == x["s"] for _, s in openp): continue
                pnl = (x["r"] - COST) * eq * risk
                tc = t + x["hold"] * 3600000
                openp.append((tc, x["s"])); pending.append((tc, pnl)); n += 1
                mm[month(t)] += pnl; ms[x["side"]] += pnl
                break
        for e in pending: eq += e[1]
        fin.append(eq - 100); dds.append(mdd * 100); ns.append(n); halted += stopped
        for k, v in mm.items(): per_month[k].append(v)
        for k, v in ms.items(): per_side[k].append(v)
    f = np.array(fin)
    s = (f"сделок≈{np.mean(ns):4.0f}  итог {f.mean():+6.1f}% [10–90%: {np.percentile(f,10):+5.1f}…{np.percentile(f,90):+5.1f}]"
         f"  P(>0)={np.mean(f>0)*100:3.0f}%  макс.просадка≈{np.mean(dds):4.1f}%  стоп −15%: {halted/seeds*100:3.0f}%")
    return s, per_month, per_side


L = lambda x: x["side"] == 1
S = lambda x: x["side"] == -1
mom = lambda x: (x["ret4"] > -0.5) if x["side"] == 1 else (x["ret4"] < 0.5)
variants = {
    "СПЕЦИФИКАЦИЯ: лонг+шорт, импульс BTC": [x for x in R if mom(x)],
    "  только лонг, импульс BTC": [x for x in R if L(x) and mom(x)],
    "  только шорт, импульс BTC": [x for x in R if S(x) and mom(x)],
    "  лонг+шорт без фильтра": R,
    "СТАРЫЙ БОТ: лонг при BTC bull": [x for x in R if L(x) and x["bull"]],
    "  переключатель bull/bear (EMA50/200)": [x for x in R if (L(x) and x["bull"]) or (S(x) and x["bear"])],
}
print("сигналов:", len(R), "период:", datetime.fromtimestamp(R[0]["t"]/1000, timezone.utc).date(), "→",
      datetime.fromtimestamp(R[-1]["t"]/1000, timezone.utc).date())
print("Старт 100%, риск 0.5% от текущего депозита, лимит 3 позиции, издержки 0.03R/сделку, 300 прогонов\n")
detail = None
for k, v in variants.items():
    s, pm, ps = run(v)
    print(f"{k:42s} {s}")
    if detail is None: detail = (pm, ps)
pm, ps = detail
print("\nСпецификация по месяцам (средний вклад, % от стартового депозита):")
for k in sorted(pm): print("  ", k, f"{np.mean(pm[k]):+5.1f}%   [10–90%: {np.percentile(pm[k],10):+5.1f}…{np.percentile(pm[k],90):+5.1f}]")
print("по сторонам: лонг", f"{np.mean(ps[1]):+5.1f}%", " шорт", f"{np.mean(ps[-1]):+5.1f}%")
