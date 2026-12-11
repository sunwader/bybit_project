"""Тесты ежедневного отчёта (без сети)."""
import os, sys
from datetime import datetime, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_report as m

UTC = timezone.utc


def test_report_time_msk():
    # 06:59 UTC = 09:59 МСК -> ещё вчерашний отчёт
    assert m.report_time(datetime(2026, 12, 11, 6, 59, tzinfo=UTC), 10).date().isoformat() == "2026-12-10"
    # 07:00 UTC = 10:00 МСК -> сегодняшний
    t = m.report_time(datetime(2026, 12, 11, 7, 0, tzinfo=UTC), 10)
    assert t.date().isoformat() == "2026-12-11" and t.astimezone(UTC).hour == 7


def test_is_due_once_per_day():
    now = datetime(2026, 12, 11, 7, 0, 30, tzinfo=UTC)
    assert m.is_due(now, "2026-12-10", 10)
    assert not m.is_due(now, "2026-12-11", 10)
    assert not m.is_due(datetime(2026, 12, 12, 6, 0, tzinfo=UTC), "2026-12-11", 10)


def rec(sym, side, qty, entry, exit_, pnl):
    return {"symbol": sym, "side": side, "closedSize": str(qty), "avgEntryPrice": str(entry),
            "avgExitPrice": str(exit_), "closedPnl": str(pnl)}


def test_group_closed_merges_partials_and_reverses_side():
    g = m.group_closed([rec("AUSDT", "Sell", 1, 100, 110, 10), rec("AUSDT", "Sell", 1, 100, 120, 20),
                        rec("BUSDT", "Buy", 2, 50, 55, -10.5)])
    a, b = g
    assert a["symbol"] == "AUSDT" and a["side"] == "Buy" and a["pnl"] == 30 and a["parts"] == 2
    assert abs(a["exit"] - 115) < 1e-9 and abs(a["move_pct"] - 15) < 1e-9
    assert b["side"] == "Sell" and abs(b["move_pct"] + 10) < 1e-9      # шорт, цена выросла на 10%


def test_format_report():
    start = datetime(2026, 12, 10, 7, tzinfo=UTC); end = datetime(2026, 12, 11, 7, tzinfo=UTC)
    closed = m.group_closed([rec("AUSDT", "Sell", 1, 100, 110, 10), rec("BUSDT", "Buy", 2, 50, 55, -4)])
    pos = [{"symbol": "CUSDT", "side": "Buy", "avgPrice": "2", "markPrice": "2.2", "unrealisedPnl": "5",
            "stopLoss": "1.9"},
           {"symbol": "DUSDT", "side": "Sell", "avgPrice": "1", "markPrice": "1", "unrealisedPnl": "0",
            "stopLoss": ""}]
    t = m.format_report(start, end, closed, pos, 1000.0, 990.0)
    assert "10.12 10:00 → 11.12 10:00 МСК" in t
    assert "P&amp;L за сутки: +6.00 USDT" in t
    assert "Прибыльных: 1 из 2" in t and "CUSDT лонг" in t and "+10.0%" in t
    assert "без стопа" in t and "+10.00 с прошлого отчёта" in t and "P&L" not in t
    empty = m.format_report(start, end, [], [], None, None)
    assert "Закрытых позиций не было" in empty and "Открытых позиций нет" in empty and "+0.00" in empty
