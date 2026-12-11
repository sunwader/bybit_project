"""
daily_report.py — ежедневный отчёт в Telegram: итоги торгов за сутки (по умолчанию в 10:00 МСК).

Окно отчёта — 24 часа до момента отчёта (вчера 10:00 → сегодня 10:00 МСК).
  - Закрытые позиции: из истории Closed P&L Bybit; частичные закрытия одной монеты
    в одну сторону складываются в одну строку. P&L Bybit — уже за вычетом комиссий.
  - Открытые позиции: вход, цена, нереализованный P&L, стоп.
  - P&L за сутки = сумма закрытых. Баланс (equity) и его изменение с прошлого отчёта.

Ничего не торгует. Вызывается из цикла assistant.py (DailyReporter.step).
Отправить отчёт прямо сейчас (проверка): python daily_report.py
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone

log = logging.getLogger("assistant")

REPORT_ENABLED = os.getenv("REPORT_ENABLED", "true").lower() == "true"
REPORT_HOUR    = int(os.getenv("REPORT_HOUR_MSK", "10"))
MSK = timezone(timedelta(hours=3))
MAX_LINES = 40                      # лимит строк в списке (сообщение Telegram ≤ 4096 символов)

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "report_state.json")


# ──────────────────────────────────────────────
# Чистая логика (покрыта тестами)
# ──────────────────────────────────────────────

def report_time(now: datetime, hour: int = REPORT_HOUR) -> datetime:
    """Последний наступивший момент отчёта (МСК) не позже now."""
    t = now.astimezone(MSK).replace(hour=hour, minute=0, second=0, microsecond=0)
    return t if t <= now else t - timedelta(days=1)


def is_due(now: datetime, last_sent: str | None, hour: int = REPORT_HOUR) -> bool:
    """Пора ли слать: отчёт за последний наступивший момент ещё не отправлен."""
    return last_sent != report_time(now, hour).date().isoformat()


def group_closed(records: list[dict]) -> list[dict]:
    """Склеить частичные закрытия: одна строка на (монета, направление позиции)."""
    out: dict[tuple, dict] = {}
    for r in records:
        # Bybit отдаёт сторону ЗАКРЫВАЮЩЕГО ордера: лонг закрывается через Sell
        side = "Buy" if r.get("side") == "Sell" else "Sell"
        k = (r["symbol"], side)
        g = out.setdefault(k, {"symbol": r["symbol"], "side": side, "pnl": 0.0, "qty": 0.0,
                               "entry_x_qty": 0.0, "exit_x_qty": 0.0, "n": 0})
        q = float(r.get("closedSize") or r.get("qty") or 0)
        g["pnl"] += float(r.get("closedPnl") or 0)
        g["qty"] += q
        g["entry_x_qty"] += q * float(r.get("avgEntryPrice") or 0)
        g["exit_x_qty"] += q * float(r.get("avgExitPrice") or 0)
        g["n"] += 1
    res = []
    for g in out.values():
        entry = g["entry_x_qty"] / g["qty"] if g["qty"] else 0.0
        exit_ = g["exit_x_qty"] / g["qty"] if g["qty"] else 0.0
        sign = 1 if g["side"] == "Buy" else -1
        move = sign * (exit_ / entry - 1) * 100 if entry else 0.0
        res.append({"symbol": g["symbol"], "side": g["side"], "pnl": g["pnl"], "entry": entry,
                    "exit": exit_, "move_pct": move, "parts": g["n"]})
    return sorted(res, key=lambda x: x["pnl"], reverse=True)


def side_ru(side: str) -> str:
    return "лонг" if side == "Buy" else "шорт"


def money(x: float) -> str:
    return f"{x:+,.2f}".replace(",", " ")


def format_report(start: datetime, end: datetime, closed: list[dict], positions: list[dict],
                  equity: float | None, prev_equity: float | None) -> str:
    s, e = start.astimezone(MSK), end.astimezone(MSK)
    lines = [f"📊 <b>Итоги торгов</b>  {s:%d.%m %H:%M} → {e:%d.%m %H:%M} МСК", ""]

    realized = sum(c["pnl"] for c in closed)
    if closed:
        wins = sum(1 for c in closed if c["pnl"] > 0)
        lines.append(f"<b>Закрытые ({len(closed)}):</b>")
        for c in closed[:MAX_LINES]:
            mark = "✅" if c["pnl"] > 0 else "❌"
            parts = f", {c['parts']} закр." if c["parts"] > 1 else ""
            lines.append(f"{mark} {c['symbol']} {side_ru(c['side'])} {c['move_pct']:+.1f}%{parts} "
                         f"<code>{money(c['pnl'])}</code>")
        if len(closed) > MAX_LINES:
            lines.append(f"   … и ещё {len(closed) - MAX_LINES}")
        lines.append(f"Прибыльных: {wins} из {len(closed)}")
    else:
        lines.append("<b>Закрытых позиций не было</b>")
    lines.append("")

    unreal = sum(float(p.get("unrealisedPnl") or 0) for p in positions)
    if positions:
        lines.append(f"<b>Открытые ({len(positions)}):</b>")
        for p in positions[:MAX_LINES]:
            entry = float(p.get("avgPrice") or 0); mark_p = float(p.get("markPrice") or 0)
            sign = 1 if p["side"] == "Buy" else -1
            move = sign * (mark_p / entry - 1) * 100 if entry else 0.0
            stop = float(p.get("stopLoss") or 0)
            stop_s = f", стоп {p['stopLoss']}" if stop > 0 else ", ⚠️ без стопа"
            lines.append(f"• {p['symbol']} {side_ru(p['side'])}: {p.get('avgPrice')} → {p.get('markPrice')} "
                         f"({move:+.1f}%) <code>{money(float(p.get('unrealisedPnl') or 0))}</code>{stop_s}")
        if len(positions) > MAX_LINES:
            lines.append(f"   … и ещё {len(positions) - MAX_LINES}")
        lines.append(f"Нереализованный P&L: <code>{money(unreal)}</code>")
    else:
        lines.append("<b>Открытых позиций нет</b>")
    lines.append("")

    lines.append(f"💰 <b>P&L за сутки: {money(realized)} USDT</b> (закрытые сделки, после комиссий)")
    if equity is not None:
        eq = f"Баланс: <code>{equity:,.2f}</code> USDT".replace(",", " ")
        if prev_equity is not None:
            eq += f" ({money(equity - prev_equity)} с прошлого отчёта, вкл. пополнения/выводы)"
        lines.append(eq)
    return "\n".join(lines).replace("P&L", "P&amp;L")


# ──────────────────────────────────────────────
# Биржа и состояние
# ──────────────────────────────────────────────

def closed_pnl(session, start_ms: int, end_ms: int) -> list[dict]:
    out, cursor = [], ""
    while True:
        p = {"category": "linear", "startTime": start_ms, "endTime": end_ms, "limit": 100}
        if cursor:
            p["cursor"] = cursor
        r = session.get_closed_pnl(**p)["result"]
        out += r.get("list") or []
        cursor = r.get("nextPageCursor") or ""
        if not cursor or not r.get("list"):
            return out


def wallet_equity(session) -> float | None:
    try:
        return float(session.get_wallet_balance(accountType="UNIFIED")["result"]["list"][0]["totalEquity"])
    except Exception as e:
        log.warning(f"Отчёт: баланс недоступен — {e}")
        return None


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_FILE)


def build(session, fetch_positions, end: datetime, prev_equity: float | None) -> tuple[str, float | None]:
    start = end - timedelta(days=1)
    recs = closed_pnl(session, int(start.timestamp() * 1000), int(end.timestamp() * 1000))
    equity = wallet_equity(session)
    text = format_report(start, end, group_closed(recs), fetch_positions(session), equity, prev_equity)
    return text, equity


class DailyReporter:
    def __init__(self, notify, fetch_positions):
        self.notify, self.fetch_positions = notify, fetch_positions
        self.state = load_state()
        now = datetime.now(timezone.utc)
        if "last_sent" not in self.state:
            # первый запуск: не слать отчёт задним числом, начать со следующего 10:00
            self.state["last_sent"] = report_time(now).date().isoformat()
            save_state(self.state)

    def step(self, session) -> None:
        if not REPORT_ENABLED:
            return
        now = datetime.now(timezone.utc)
        if not is_due(now, self.state.get("last_sent")):
            return
        end = report_time(now)
        text, equity = build(session, self.fetch_positions, end, self.state.get("equity"))
        self.notify(text)
        self.state["last_sent"] = end.date().isoformat()
        if equity is not None:
            self.state["equity"] = equity
        save_state(self.state)
        log.info("Отчёт за сутки отправлен")


if __name__ == "__main__":
    # ручная проверка: отчёт за последние 24 часа прямо сейчас (состояние не меняется)
    from pybit.unified_trading import HTTP
    import assistant as a
    session = HTTP(testnet=a.TESTNET, demo=a.DEMO, api_key=a.API_KEY, api_secret=a.API_SECRET)
    text, _ = build(session, a.open_positions, datetime.now(timezone.utc), load_state().get("equity"))
    print(text)
    a.tg_send(text)
