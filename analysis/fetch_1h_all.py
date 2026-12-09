"""Часовые свечи всех торгуемых USDT-перпетуалов Bybit за последние 12 месяцев -> data/<SYM>.npz"""
import os, sys, time, requests, numpy as np
sys.stdout.reconfigure(encoding="utf-8")
B = "https://api.bybit.com"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(OUT, exist_ok=True)
DAYS = 380


def get(url, params):
    for k in range(8):
        try:
            r = requests.get(B + url, params=params, timeout=25).json()
            if r.get("retCode") == 0: return r["result"]
        except Exception:
            pass
        time.sleep(1.5 * (k + 1))
    return None


syms, cur = [], None
while True:
    p = {"category": "linear", "limit": 1000}
    if cur: p["cursor"] = cur
    r = get("/v5/market/instruments-info", p)
    for x in r["list"]:
        if x["quoteCoin"] == "USDT" and x["contractType"] == "LinearPerpetual" and x["status"] == "Trading":
            syms.append(x["symbol"])
    cur = r.get("nextPageCursor")
    if not cur: break
print("символов:", len(syms), flush=True)

now = int(time.time() * 1000); start = now - DAYS * 86400000


def one(s):
    f = os.path.join(OUT, s + ".npz")
    if os.path.exists(f): return
    rows, end = {}, now
    while end > start:
        r = get("/v5/market/kline", {"category": "linear", "symbol": s, "interval": "60", "end": end, "limit": 1000})
        if not r or not r["list"]: break
        for x in r["list"]: rows[int(x[0])] = [float(v) for v in x[1:7]]
        end = int(r["list"][-1][0]) - 1
        if len(r["list"]) < 1000: break
    if rows:
        ts = np.array(sorted(rows)); a = np.array([rows[t] for t in ts])
        np.savez_compressed(f + ".tmp.npz", ts=ts, o=a[:, 0], h=a[:, 1], l=a[:, 2], c=a[:, 3], turn=a[:, 5])
        os.replace(f + ".tmp.npz", f)


from concurrent.futures import ThreadPoolExecutor
with ThreadPoolExecutor(6) as ex:
    for n, _ in enumerate(ex.map(one, syms)):
        if n % 100 == 0: print(n, flush=True)
print("DONE", flush=True)
