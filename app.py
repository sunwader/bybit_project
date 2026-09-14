"""
app.py — веб-журнал сделок.
Bull Market Breakout System.

Flask + SQLite + тёмный HTML/CSS фронтенд.

Запуск:
    python app.py
    Открыть: http://localhost:5000
"""

import os
import math
from datetime import datetime
from flask import Flask, render_template, request, jsonify, redirect, url_for

from dotenv import load_dotenv
from pybit.unified_trading import HTTP

from db import (
    init_db, get_all_trades, get_trade_by_id, update_trade,
    save_cashflow, get_all_cashflow, delete_cashflow, get_net_deposited,
    get_all_account_pnl,
)

# ──────────────────────────────────────────────
# Конфигурация
# ──────────────────────────────────────────────

load_dotenv()

API_KEY    = os.getenv("BYBIT_API_KEY", "")
API_SECRET = os.getenv("BYBIT_API_SECRET", "")
TESTNET    = os.getenv("TESTNET", "false").lower() == "true"
PORT       = int(os.getenv("FLASK_PORT", "5000"))

# ──────────────────────────────────────────────
# Flask приложение
# ──────────────────────────────────────────────

app = Flask(__name__)

# Инициализировать Bybit-сессию (публичная, без auth — для получения цен)
try:
    _bybit = HTTP(testnet=TESTNET)
except Exception:
    _bybit = None

# Создать таблицу БД при старте если ещё не существует
init_db()


# ══════════════════════════════════════════════
# Фильтры Jinja2 — форматирование значений
# ══════════════════════════════════════════════

@app.template_filter("usd")
def fmt_usd(v) -> str:
    """Число → строка '$1,234.56' или '—'."""
    if v is None:
        return "—"
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return "—"


@app.template_filter("pct")
def fmt_pct(v) -> str:
    """Доля (0.085) → '8.5%' или '—'."""
    if v is None:
        return "—"
    try:
        return f"{float(v) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


@app.template_filter("r_fmt")
def fmt_r(v) -> str:
    """R-результат → '+1.23R' или '—'."""
    if v is None:
        return "—"
    try:
        return f"{float(v):+.2f}R"
    except (TypeError, ValueError):
        return "—"


@app.template_filter("sign_class")
def sign_class(v) -> str:
    """Определить CSS-класс 'green'/'red' по знаку значения."""
    try:
        return "green" if float(v) > 0 else ("red" if float(v) < 0 else "")
    except (TypeError, ValueError):
        return ""


@app.template_filter("position_side")
def position_side(closing_side: str) -> str:
    """
    Bybit в get_closed_pnl отдаёт сторону ЗАКРЫВАЮЩЕГО ордера, а не
    направление позиции — закрытие лонга всегда идёт через Sell, шорта —
    через Buy. Разворачиваем в понятное направление позиции.
    """
    if closing_side == "Sell":
        return "Long"
    if closing_side == "Buy":
        return "Short"
    return closing_side or "—"


# ══════════════════════════════════════════════
# Статистика
# ══════════════════════════════════════════════

def calculate_account_stats(account_pnl: list[dict], net_deposited: float = 0.0) -> dict:
    """
    Рассчитать статистику по ВСЕЙ истории закрытого P&L аккаунта (таблица
    account_pnl, синхронизируется с Bybit целиком через sync_account_pnl.py) —
    win rate, profit factor, итоговый P&L ($ и %).

    total_pnl_pct считается относительно чистой суммы внесённого капитала
    (пополнения минус выводы, см. вкладку «Капитал»).

    Avg R и разбивка по типу выхода здесь не считаются: R и exit_type
    определены только для сделок бота с сохранённым risk_amount/стопами
    (таблица trades), а не для всей истории аккаунта.
    """
    empty = {
        "total_closed":      0,
        "wins":              0,
        "losses":            0,
        "win_rate":          0.0,
        "profit_factor":     0.0,
        "profit_factor_str": "—",
        "total_pnl":         0.0,
        "total_pnl_pct":     None,
    }
    if not account_pnl:
        return empty

    wins   = [r for r in account_pnl if float(r["closed_pnl"]) > 0]
    losses = [r for r in account_pnl if float(r["closed_pnl"]) <= 0]

    win_rate = len(wins) / len(account_pnl) * 100

    gross_profit = sum(float(r["closed_pnl"]) for r in wins)
    gross_loss   = abs(sum(float(r["closed_pnl"]) for r in losses))

    if gross_loss > 0:
        profit_factor     = gross_profit / gross_loss
        profit_factor_str = f"{profit_factor:.2f}"
    elif gross_profit > 0:
        profit_factor     = float("inf")
        profit_factor_str = "∞"
    else:
        profit_factor     = 0.0
        profit_factor_str = "0.00"

    total_pnl = sum(float(r["closed_pnl"]) for r in account_pnl)
    total_pnl_pct = (total_pnl / net_deposited * 100) if net_deposited > 0 else None

    return {
        "total_closed":      len(account_pnl),
        "wins":              len(wins),
        "losses":            len(losses),
        "win_rate":          win_rate,
        "profit_factor":     profit_factor if not math.isinf(profit_factor) else 999,
        "profit_factor_str": profit_factor_str,
        "total_pnl":         total_pnl,
        "total_pnl_pct":     total_pnl_pct,
    }


def classify_regime(btc_regime: str | None) -> str:
    """
    Определить, прошла ли сделка честный BTC-фильтр или пошла в обход через
    RS-override — по тексту, который trade_entry.py/scanner.py пишут в
    btc_regime при входе (см. check_btc_filter/check_relative_strength).
    """
    if not btc_regime:
        return "unknown"
    r = btc_regime.lower()
    if "rs-override" in r or "пропущен" in r:
        return "rs_override"
    if "btc ok" in r:
        return "btc_ok"
    return "unknown"


def _regime_group_stats(trades: list[dict]) -> dict:
    """Win rate/PF/avg R/итог для одной группы сделок (btc_ok или rs_override)."""
    if not trades:
        return {
            "n": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
            "profit_factor": 0.0, "profit_factor_str": "—",
            "avg_r": 0.0, "total_usd": 0.0,
        }
    wins   = [t for t in trades if float(t["result_r"]) > 0]
    losses = [t for t in trades if float(t["result_r"]) <= 0]
    gp = sum(float(t["result_usd"]) for t in wins)
    gl = abs(sum(float(t["result_usd"]) for t in losses))
    if gl > 0:
        pf, pf_str = gp / gl, f"{gp / gl:.2f}"
    elif gp > 0:
        pf, pf_str = 999, "∞"
    else:
        pf, pf_str = 0.0, "0.00"
    return {
        "n":                 len(trades),
        "wins":              len(wins),
        "losses":            len(losses),
        "win_rate":          len(wins) / len(trades) * 100,
        "profit_factor":     pf,
        "profit_factor_str": pf_str,
        "avg_r":             sum(float(t["result_r"]) for t in trades) / len(trades),
        "total_usd":         sum(float(t["result_usd"]) for t in trades),
    }


def calculate_regime_stats(trades: list[dict]) -> dict:
    """
    Разбить закрытые сделки БОТА (таблица trades, не весь аккаунт) на честно
    прошедшие BTC-фильтр и прошедшие через RS-override, посчитать статистику
    по каждой группе плюс помесячное распределение — чтобы видеть, в каком
    режиме сейчас находится рынок и как это отражается на качестве сделок.
    """
    closed = [
        t for t in trades
        if t.get("status") == "closed"
        and t.get("result_r") is not None
        and t.get("result_usd") is not None
    ]
    for t in closed:
        t["_regime"] = classify_regime(t.get("btc_regime"))

    btc_ok      = [t for t in closed if t["_regime"] == "btc_ok"]
    rs_override = [t for t in closed if t["_regime"] == "rs_override"]

    by_month: dict[str, dict] = {}
    for t in closed:
        month = (t.get("date") or "")[:7]
        if not month:
            continue
        row = by_month.setdefault(month, {"btc_ok": 0, "rs_override": 0, "unknown": 0})
        row[t["_regime"]] += 1

    return {
        "btc_ok":      _regime_group_stats(btc_ok),
        "rs_override": _regime_group_stats(rs_override),
        "by_month":    dict(sorted(by_month.items())),
        "total_closed": len(closed),
        "unclassified": len(closed) - len(btc_ok) - len(rs_override),
    }


# ══════════════════════════════════════════════
# Маршруты
# ══════════════════════════════════════════════

@app.route("/")
def index():
    """
    Главная страница: весь аккаунт целиком, а не только сделки бота.
    Открытые позиции подгружаются на клиенте через /api/open-positions
    (текущие позиции на Bybit — по всем инструментам). Закрытые сделки и
    статистика — из account_pnl, синхронизируемой sync_account_pnl.py со
    всей историей closed P&L аккаунта.
    """
    account_pnl = get_all_account_pnl()
    net_deposited = get_net_deposited()
    stats = calculate_account_stats(account_pnl, net_deposited=net_deposited)

    return render_template(
        "index.html",
        closed_trades=account_pnl[:300],
        stats=stats,
    )


@app.route("/trade/<int:trade_id>")
def trade_detail(trade_id: int):
    """
    Детальная страница сделки с полными параметрами и полем заметок.
    """
    trade = get_trade_by_id(trade_id)
    if not trade:
        return "Сделка не найдена", 404
    return render_template("trade.html", trade=trade)


@app.route("/trade/<int:trade_id>/notes", methods=["POST"])
def save_notes(trade_id: int):
    """
    Сохранить заметку к сделке (POST из формы на странице детали).
    Перенаправляет обратно на страницу сделки.
    """
    notes = request.form.get("notes", "").strip()
    update_trade(trade_id, {"notes": notes})
    return redirect(url_for("trade_detail", trade_id=trade_id))


@app.route("/regime")
def regime():
    """
    Вкладка «Режим»: сравнение сделок бота, честно прошедших BTC-фильтр,
    против прошедших в обход через RS-override, плюс помесячная динамика.
    Считается только по сделкам бота (таблица trades) — R и risk_amount
    для остальной истории аккаунта не определены.
    """
    trades = get_all_trades()
    stats = calculate_regime_stats(trades)
    return render_template("regime.html", stats=stats)


@app.route("/capital")
def capital():
    """
    Вкладка «Капитал»: журнал пополнений и выводов средств.
    """
    entries = get_all_cashflow()
    net_deposited = get_net_deposited()
    total_deposits    = sum(float(e["amount"]) for e in entries if e["type"] == "deposit")
    total_withdrawals = sum(float(e["amount"]) for e in entries if e["type"] == "withdrawal")
    return render_template(
        "capital.html",
        entries=entries,
        net_deposited=net_deposited,
        total_deposits=total_deposits,
        total_withdrawals=total_withdrawals,
    )


@app.route("/capital/add", methods=["POST"])
def capital_add():
    """
    Добавить запись о пополнении/выводе средств (POST из формы на /capital).
    """
    cf_type = request.form.get("type", "").strip()
    amount_raw = request.form.get("amount", "").strip()
    note = request.form.get("note", "").strip()

    if cf_type not in ("deposit", "withdrawal"):
        return redirect(url_for("capital"))

    try:
        amount = abs(float(amount_raw))
    except ValueError:
        return redirect(url_for("capital"))

    if amount <= 0:
        return redirect(url_for("capital"))

    now = datetime.now()
    save_cashflow({
        "date":       now.strftime("%Y-%m-%d"),
        "time":       now.strftime("%H:%M:%S"),
        "type":       cf_type,
        "amount":     amount,
        "note":       note,
        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
    })
    return redirect(url_for("capital"))


@app.route("/capital/<int:cashflow_id>/delete", methods=["POST"])
def capital_delete(cashflow_id: int):
    """
    Удалить запись о пополнении/выводе средств.
    """
    delete_cashflow(cashflow_id)
    return redirect(url_for("capital"))


@app.route("/api/open-positions")
def api_open_positions():
    """
    JSON-эндпоинт: ВСЕ текущие открытые позиции на Bybit (по всем
    инструментам, не только те, что отслеживает таблица trades бота).
    Опрашивается JavaScript на главной странице для блока «Открытые позиции».
    """
    try:
        _bybit_auth = HTTP(
            testnet=TESTNET,
            api_key=API_KEY,
            api_secret=API_SECRET,
        )
        resp = _bybit_auth.get_positions(category="linear", settleCoin="USDT")
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "positions": []})

    positions = []
    for pos in resp.get("result", {}).get("list", []):
        size = float(pos.get("size", 0) or 0)
        if size <= 0:
            continue
        positions.append({
            "symbol":     pos.get("symbol"),
            "side":       pos.get("side"),
            "qty":        size,
            "entry":      float(pos.get("avgPrice", 0) or 0),
            "mark_price": float(pos.get("markPrice", 0) or 0),
            "unrealized": float(pos.get("unrealisedPnl", 0) or 0),
            "leverage":   pos.get("leverage"),
        })

    return jsonify({"ok": True, "positions": positions})


@app.route("/api/live")
def api_live():
    """
    JSON-эндпоинт для автоматического обновления открытых сделок.
    Возвращает текущую цену и unrealized PnL (реальный с Bybit) для каждой открытой сделки.
    Опрашивается JavaScript каждые 30 секунд.
    """
    if _bybit is None:
        return jsonify([])

    open_trades = [t for t in get_all_trades() if t.get("status") == "open"]
    if not open_trades:
        return jsonify([])

    # Получаем реальный unrealized PnL с Bybit через приватный API
    real_pnl: dict[str, float] = {}
    real_price: dict[str, float] = {}
    try:
        _bybit_auth = HTTP(
            testnet=TESTNET,
            api_key=API_KEY,
            api_secret=API_SECRET,
        )
        pos_resp = _bybit_auth.get_positions(category="linear", settleCoin="USDT")
        for pos in pos_resp.get("result", {}).get("list", []):
            sym = pos.get("symbol", "")
            size = float(pos.get("size", 0))
            if size > 0:
                real_pnl[sym]   = float(pos.get("unrealisedPnl", 0))
                real_price[sym] = float(pos.get("markPrice", 0))
    except Exception:
        pass

    # Группируем по символу
    by_symbol: dict[str, list[dict]] = {}
    for t in open_trades:
        sym = t["symbol"]
        by_symbol.setdefault(sym, []).append(t)

    result = []
    for sym, sym_trades in by_symbol.items():
        try:
            # Берём цену из позиций Bybit, или fallback через публичный тикер
            if sym in real_price and real_price[sym] > 0:
                price = real_price[sym]
            else:
                resp = _bybit.get_tickers(category="linear", symbol=sym)
                if resp["retCode"] != 0:
                    continue
                price = float(resp["result"]["list"][0]["lastPrice"])

            for i, t in enumerate(sym_trades):
                entry = float(t["entry_price"])
                qty   = float(t["qty_total"])
                # Если есть реальный PnL с Bybit — используем его (для первой записи по символу)
                # для дублей считаем расчётно
                if sym in real_pnl and i == 0:
                    unrealized = real_pnl[sym]
                else:
                    unrealized = (price - entry) * qty

                result.append({
                    "id":         t["id"],
                    "symbol":     sym,
                    "price":      price,
                    "unrealized": unrealized,
                })
        except Exception:
            continue

    return jsonify(result)


@app.route("/api/balance")
def api_balance():
    """
    JSON-эндпоинт: баланс кошелька и суммарный unrealized PnL открытых позиций.
    """
    try:
        _bybit_auth = HTTP(
            testnet=TESTNET,
            api_key=API_KEY,
            api_secret=API_SECRET,
        )
        resp = _bybit_auth.get_wallet_balance(accountType="UNIFIED")
        acc  = resp.get("result", {}).get("list", [{}])[0]

        def _f(v):
            try: return float(v) if v != '' else 0.0
            except: return 0.0

        total_equity   = _f(acc.get("totalEquity", 0))
        unrealized_pnl = _f(acc.get("totalPerpUPL", 0))

        # Для Unified берём данные из монеты USDT
        coin_list = acc.get("coin", [])
        usdt = next((c for c in coin_list if c.get("coin") == "USDT"), {})
        used_margin       = _f(usdt.get("totalPositionIM", 0))
        available_balance = _f(usdt.get("availableToWithdraw") or usdt.get("equity", 0)) - used_margin
        if available_balance < 0:
            available_balance = _f(usdt.get("walletBalance", 0)) - used_margin

        return jsonify({
            "equity":      total_equity,
            "available":   available_balance,
            "unrealized":  unrealized_pnl,
            "used_margin": used_margin,
            "ok":          True,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ══════════════════════════════════════════════
# Запуск
# ══════════════════════════════════════════════

if __name__ == "__main__":
    # threaded=True нужен для /api/live при параллельных запросах
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
