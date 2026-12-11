"""Тесты алертов ATH (без сети)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ath_alerts as m

DAY = m.DAY_MS
NOW = 1_800_000_000_000


def tk(sym="XUSDT", last=10.0, high=None, turn=5e6, pct=0.2):
    return {"symbol": sym, "lastPrice": str(last), "highPrice24h": str(high or last),
            "turnover24h": str(turn), "price24hPcnt": str(pct)}


def cache(ath=9.0, age_days=100):
    return {"XUSDT": {"ath": ath, "ath_t": NOW - 50 * DAY, "first_t": NOW - age_days * DAY}}


def test_alert_on_new_ath_and_cache_updated():
    c = cache()
    a = m.check([tk(last=10.0)], c, NOW)
    assert len(a) == 1 and "XUSDT" in a[0] and "50 дн." in a[0]
    assert c["XUSDT"]["ath"] == 10.0 and c["XUSDT"]["alert_t"] == NOW


def test_no_alert_below_ath():
    assert m.check([tk(last=8.0)], cache(), NOW) == []


def test_high24h_counts_even_if_price_retreated():
    assert len(m.check([tk(last=8.5, high=9.5)], cache(), NOW)) == 1


def test_filters_young_and_illiquid_but_ath_still_tracked():
    c = cache(age_days=10)
    assert m.check([tk(last=10.0)], c, NOW) == [] and c["XUSDT"]["ath"] == 10.0
    c = cache()
    assert m.check([tk(last=10.0, turn=1e5)], c, NOW) == []


def test_realert_throttle():
    c = cache()
    assert len(m.check([tk(last=10.0)], c, NOW)) == 1
    assert m.check([tk(last=11.0)], c, NOW + 3600_000) == []          # через час — тишина
    assert len(m.check([tk(last=12.0)], c, NOW + 25 * 3600_000)) == 1  # через сутки — снова


class FakeSession:
    def __init__(self, n):
        self.n = n; self.calls = 0

    def get_kline(self, **k):
        self.calls += 1
        end = k.get("end")
        # newest first; при первой странице 1000 свечей, вторая — 500
        cnt = 1000 if end is None else 500
        return {"result": {"list": [[NOW - (i + (0 if end is None else 1000)) * DAY, "1", str(5.0 if i == 300 and end else 1.0), "0.5", "1"]
                                    for i in range(cnt)]}}


def test_fetch_history_paginates():
    s = FakeSession(1500)
    h = m.fetch_history(s, "XUSDT")
    assert s.calls == 2 and h["ath"] == 5.0
    assert h["first_t"] == NOW - 1499 * DAY
