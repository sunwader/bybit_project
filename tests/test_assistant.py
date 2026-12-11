"""Тесты ассистента: чистая логика и полный цикл на фейковой бирже (без сети)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DRY_RUN"] = "false"
os.environ["TELEGRAM_TOKEN"] = ""
import assistant as a


def test_atr_constant_range():
    h = [11.0] * 30; l = [9.0] * 30; c = [10.0] * 30
    assert abs(a.atr_wilder(h, l, c) - 2.0) < 1e-12


def test_initial_stop_limits():
    assert a.initial_stop("Buy", 100, 2.0) == 96            # 2×ATR = 4%
    assert a.initial_stop("Buy", 100, 0.1) == 99            # минимум 1%
    assert a.initial_stop("Buy", 100, 20) == 85             # максимум 15%
    assert a.initial_stop("Sell", 100, 2.0) == 104


def test_ladder_long_short():
    assert a.ladder_stop("Buy", 100, 5, 0.9) is None
    assert abs(a.ladder_stop("Buy", 100, 5, 1.0)[0] - 100.1) < 1e-9
    assert a.ladder_stop("Buy", 100, 5, 2.2)[0] == 105
    assert a.ladder_stop("Sell", 100, 5, 2.2)[0] == 95
    assert a.ladder_stop("Buy", 100, 5, 9)[0] == 115


def test_tighter_and_rounding():
    assert a.is_tighter("Buy", 101, 100) and not a.is_tighter("Buy", 99, 100)
    assert a.is_tighter("Sell", 99, 100) and not a.is_tighter("Sell", 101, 100)
    assert a.is_tighter("Buy", 50, 0)
    assert a.round_stop("Buy", 1.23456, 0.001) == 1.234
    assert a.round_stop("Sell", 1.23456, 0.001) == 1.235


class FakeSession:
    def __init__(self):
        self.pos = []; self.price = {}; self.calls = []

    def get_positions(self, **k):
        return {"result": {"list": self.pos, "nextPageCursor": ""}}

    def get_tickers(self, **k):
        return {"result": {"list": [{"symbol": s, "lastPrice": str(p)} for s, p in self.price.items()]}}

    def get_instruments_info(self, **k):
        return {"result": {"list": [{"priceFilter": {"tickSize": "0.01"}}]}}

    def get_kline(self, **k):   # свежие первыми; диапазон 2 -> ATR 2
        return {"result": {"list": [[0, "100", "101", "99", "100", "0", "0"]] * 100}}

    def set_trading_stop(self, **k):
        self.calls.append(k)
        for p in self.pos:
            if p["symbol"] == k["symbol"]:
                if "stopLoss" in k: p["stopLoss"] = k["stopLoss"]
                if "trailingStop" in k: p["trailingStop"] = k["trailingStop"]

    def get_closed_pnl(self, **k):
        return {"result": {"list": [{"closedPnl": "12.5"}]}}


def pos(sym="XUSDT", side="Buy", entry=100.0, stop="0", trail="0"):
    return {"symbol": sym, "side": side, "avgPrice": str(entry), "size": "1", "markPrice": str(entry),
            "stopLoss": stop, "trailingStop": trail, "positionIdx": 0}


def test_new_long_without_stop_gets_atr_stop_and_trailing():
    s = FakeSession(); s.pos = [pos()]; s.price = {"XUSDT": 100}
    st = a.cycle(s, {})
    c = s.calls[0]
    assert c["stopLoss"] == "96.0"                    # 2×ATR(2) = 4
    assert c["trailingStop"] == "10.0" and c["activePrice"] == "104.0"
    assert st["XUSDT:Buy:0"]["risk"] == 4


def test_existing_stop_never_replaced_or_widened():
    s = FakeSession(); s.pos = [pos(stop="98")]; s.price = {"XUSDT": 100}
    st = a.cycle(s, {})
    assert "stopLoss" not in s.calls[0]               # только трейлинг
    assert st["XUSDT:Buy:0"]["risk"] == 2             # 1R = ваш стоп
    # стоп в зоне прибыли (после перезапуска) не отодвигается назад
    s2 = FakeSession(); s2.pos = [pos(stop="103")]; s2.price = {"XUSDT": 106}
    a.cycle(s2, {})
    assert all("stopLoss" not in c for c in s2.calls)


def test_ladder_moves_only_forward_and_close_notified_after_two_misses():
    s = FakeSession(); s.pos = [pos(side="Sell")]; s.price = {"XUSDT": 100}
    st = a.cycle(s, {})                               # стоп 104, 1R = 4
    s.price["XUSDT"] = 91.0                           # +2.25R
    st = a.cycle(s, st)
    assert s.calls[-1]["stopLoss"] == "96.0"          # +1R для шорта
    n = len(s.calls)
    s.price["XUSDT"] = 95.0                           # откат — стоп не двигается
    st = a.cycle(s, st)
    assert len(s.calls) == n
    s.pos = []
    st = a.cycle(s, st); assert "XUSDT:Sell:0" in st  # один пропуск — ещё не закрыта
    st = a.cycle(s, st); assert st == {}


def test_stop_beyond_market_only_alerts():
    s = FakeSession(); p = pos(entry=100.0); p["markPrice"] = "95"; s.pos = [p]; s.price = {"XUSDT": 95}
    st = a.cycle(s, {})
    assert s.calls == [] and st == {}


def test_add_on_keeps_dollar_risk_long():
    s = FakeSession(); s.pos = [pos(entry=100.0)]; s.price = {"XUSDT": 100}
    st = a.cycle(s, {})                                # стоп 96, размер 1, риск $4
    s.pos[0].update(size="2", avgPrice="105", markPrice="106"); s.price["XUSDT"] = 106
    st = a.cycle(s, st)
    assert s.calls[-1]["stopLoss"] == "103.0"          # 105 − 4/2
    t = st["XUSDT:Buy:0"]
    assert t["risk"] == 2 and t["risk_usd"] == 4 and t["size"] == "2"


def test_add_on_short_and_no_widening():
    s = FakeSession(); s.pos = [pos(side="Sell", entry=100.0)]; s.price = {"XUSDT": 100}
    st = a.cycle(s, {})                                # стоп 104, риск $4
    s.pos[0].update(size="2", avgPrice="98", markPrice="97.5"); s.price["XUSDT"] = 97.5
    st = a.cycle(s, st)
    assert s.calls[-1]["stopLoss"] == "100.0"          # 98 + 4/2
    # ручной стоп ближе нужного — не трогаем
    s2 = FakeSession(); s2.pos = [pos(entry=100.0, stop="97")]; s2.price = {"XUSDT": 100}
    st2 = a.cycle(s2, {})                              # риск $3
    s2.pos[0].update(size="2", avgPrice="100.5", stopLoss="99.5", markPrice="101"); s2.price["XUSDT"] = 101
    n = len(s2.calls); a.cycle(s2, st2)
    assert len(s2.calls) == n                          # 100.5 − 1.5 = 99.0 < 99.5 — не ближе


def test_add_on_stop_beyond_market_only_alerts():
    s = FakeSession(); s.pos = [pos(entry=100.0)]; s.price = {"XUSDT": 100}
    st = a.cycle(s, {})                                # риск $4
    s.pos[0].update(size="4", avgPrice="101", markPrice="99.5"); s.price["XUSDT"] = 99.5
    n = len(s.calls); a.cycle(s, st)                   # нужен стоп 100 > цены 99.5
    assert len(s.calls) == n
