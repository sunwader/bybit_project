import requests, json, time, sys
from datetime import datetime, timezone
sys.stdout.reconfigure(encoding="utf-8")
B="https://api.bybit.com"
start=int(datetime(2026,7,20,tzinfo=timezone.utc).timestamp()*1000)
now=int(time.time()*1000)
def get(url,params):
    for k in range(8):
        try:
            r=requests.get(B+url,params=params,timeout=25).json()
            if r.get("retCode")==0: return r
        except Exception: pass
        time.sleep(1.5*(k+1))
    return None
tk=get("/v5/market/tickers",{"category":"linear"})["result"]["list"]
uni=[t["symbol"] for t in tk if t["symbol"].endswith("USDT") and float(t["turnover24h"])>=20e6 and float(t.get("openInterestValue") or 0)>=20e6]
if "BTCUSDT" not in uni: uni.append("BTCUSDT")
print("universe",len(uni),flush=True)
out={}
for i,s in enumerate(uni):
    rows={}; end=now
    while end>start:
        r=get("/v5/market/kline",{"category":"linear","symbol":s,"interval":"5","end":end,"limit":1000})
        if not r or not r["result"]["list"]: break
        l=r["result"]["list"]
        for x in l: rows[int(x[0])]=[int(x[0])]+[float(v) for v in x[1:6]]
        end=int(l[-1][0])-1
        time.sleep(0.04)
    out[s]=[rows[k] for k in sorted(rows) if k>=start]
    print(i,s,len(out[s]),flush=True)
json.dump(out,open("k5m_long.json","w"))
print("DONE",flush=True)
