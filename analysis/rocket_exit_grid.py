import os, sys, glob, numpy as np
from datetime import datetime, timezone
sys.stdout.reconfigure(encoding="utf-8")
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"); LB, VOLX, MINTURN, COOL, COST, HOLD = 168, 3.0, 200_000, 24, 0.002, 720
STOPS = (0.10, 0.20, 0.30, 0.50); TRAILS = (0.20, 0.35, 0.50, 0.60)
res = {(s, t): [] for s in STOPS for t in TRAILS}; when = []; fight = {}
for f in sorted(glob.glob(D + "/*.npz")):
    sym = os.path.basename(f)[:-4]; z = np.load(f)
    ts, o, h, l, c, tv = z["ts"], z["o"], z["h"], z["l"], z["c"], z["turn"]; n = len(c)
    if n < 400: continue
    last = -10**9
    for i in range(336, n - 2):
        if i - last < COOL or tv[i] < MINTURN: continue
        if c[i] <= h[i - LB:i].max(): continue
        med = np.median(tv[i - LB:i])
        if med <= 0 or tv[i] < VOLX * med: continue
        last = i; e = o[i + 1]; end = min(i + 1 + HOLD, n)
        hh = h[i + 1:end]; ll = l[i + 1:end]
        mxp = np.maximum.accumulate(np.r_[e, hh])[:-1]          # максимум до начала бара
        when.append(ts[i])
        for s in STOPS:
            for t in TRAILS:
                lvl = np.maximum(e * (1 - s), mxp * (1 - t))
                hit = np.nonzero(ll <= lvl)[0]
                r = (lvl[hit[0]] if len(hit) else c[end - 1]) / e - 1 - COST
                res[(s, t)].append(r)
                if sym == "FIGHTUSDT" and ts[i] >= 1796000000000: fight.setdefault(datetime.fromtimestamp(ts[i]/1000, timezone.utc).strftime("%m-%d %H:00"), {})[(s, t)] = r
when = np.array(when); thirds = np.array_split(np.argsort(when), 3)
print(f"сигналов: {len(when)}; удержание до 30 дней; издержки 0.2%\n")
print("Средний результат на сделку (в скобках — трети года):")
print("стоп | трейл " + "".join(f"{t:>26.0%}" for t in TRAILS))
for s in STOPS:
    row = f"   −{s:.0%}      "
    for t in TRAILS:
        r = np.array(res[(s, t)]); th = "/".join(f"{r[ix].mean()*100:+.1f}" for ix in thirds)
        row += f"{r.mean()*100:+6.2f}% ({th})".rjust(26)
    print(row)
print("\nВ плюсе / доля прибыли от 1% лучших сделок / результат без 1% лучших:")
for s in STOPS:
    row = f"   −{s:.0%}      "
    for t in TRAILS:
        r = np.sort(np.array(res[(s, t)]))[::-1]; k = len(r) // 100
        row += f"{np.mean(r>0)*100:4.0f}% / {r[:k].sum()/max(r[r>0].sum(),1e-9)*100:3.0f}% / {r[k:].mean()*100:+.2f}%".rjust(26)
    print(row)
print("\nFIGHTUSDT (сигналы с конца ноября):")
for d, v in sorted(fight.items()):
    print(f"  {d}: " + "  ".join(f"−{s:.0%}/{t:.0%}: {v[(s,t)]*100:+.0f}%" for s, t in [(0.1,0.2),(0.3,0.5),(0.5,0.6)]))
