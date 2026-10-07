"""
db.py — модуль работы с базой данных SQLite.
Инициализация схемы, сохранение и обновление записей сделок.
"""

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

# Путь к файлу базы данных — всегда рядом с db.py, независимо от cwd
_BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DB_PATH", str(_BASE_DIR / "trades.db")))


def get_connection() -> sqlite3.Connection:
    """Открыть соединение с SQLite, вернуть объекты через Row-фабрику."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """
    Создать таблицу trades если она ещё не существует.
    Вызывается при каждом запуске — безопасно (IF NOT EXISTS).
    """
    conn = get_connection()
    try:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,

            -- Дата и время входа
            date                TEXT,
            time                TEXT,

            -- Основные параметры сделки
            symbol              TEXT NOT NULL,
            entry_price         REAL,
            breakout_level      REAL,
            atr                 REAL,

            -- Стоп
            stop_price          REAL,
            stop_distance_pct   REAL,

            -- Позиция и маржа
            position_notional   REAL,
            leverage            INTEGER,
            required_margin     REAL,

            -- Риск
            risk_amount         REAL,
            risk_pct            REAL,

            -- Тейк-профиты
            tp1                 REAL,
            tp2                 REAL,
            trailing_pct        REAL,

            -- Объёмы
            qty_total           REAL,
            qty_tp1             REAL,
            qty_tp2             REAL,
            qty_runner          REAL,

            -- Фильтры входа
            btc_regime          TEXT,
            volume_24h          REAL,
            open_interest       REAL,
            spread              REAL,
            funding_rate        REAL,

            -- Ордера
            entry_order_id      TEXT,

            -- Статус и результат
            status              TEXT DEFAULT 'open',
            exit_price          REAL,
            exit_type           TEXT,
            result_usd          REAL,
            result_r            REAL,

            -- Заметки (для веб-журнала)
            notes               TEXT,

            -- Временны́е метки
            created_at          TEXT,
            updated_at          TEXT
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS cashflow (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,

            date                TEXT,
            time                TEXT,

            -- 'deposit' | 'withdrawal'
            type                TEXT NOT NULL,
            amount              REAL NOT NULL,
            note                TEXT,

            created_at          TEXT
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS account_pnl (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,

            order_id            TEXT UNIQUE,
            symbol              TEXT,
            side                TEXT,
            qty                 REAL,
            avg_entry_price     REAL,
            avg_exit_price      REAL,
            closed_pnl          REAL,
            opened_time         TEXT,
            closed_time         TEXT,

            created_at          TEXT
        )
        """)
        conn.commit()
    finally:
        conn.close()


def save_trade(trade_data: dict) -> int:
    """
    Сохранить новую сделку в базу данных.
    Возвращает id созданной записи.
    """
    conn = get_connection()
    try:
        columns = ", ".join(trade_data.keys())
        placeholders = ", ".join(["?" for _ in trade_data])
        values = list(trade_data.values())

        cursor = conn.execute(
            f"INSERT INTO trades ({columns}) VALUES ({placeholders})",
            values,
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def update_trade(trade_id: int, updates: dict) -> None:
    """
    Обновить поля существующей сделки по id.
    Автоматически проставляет updated_at = текущее время.
    """
    conn = get_connection()
    try:
        set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
        values = list(updates.values()) + [trade_id]

        conn.execute(
            f"UPDATE trades SET {set_clause}, updated_at = datetime('now') WHERE id = ?",
            values,
        )
        conn.commit()
    finally:
        conn.close()


def get_open_trade(symbol: Optional[str] = None) -> Optional[dict]:
    """
    Получить последнюю открытую сделку из БД.
    Если задан symbol — фильтровать по нему.
    """
    conn = get_connection()
    try:
        if symbol:
            row = conn.execute(
                "SELECT * FROM trades WHERE status = 'open' AND symbol = ? ORDER BY id DESC LIMIT 1",
                (symbol,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM trades WHERE status = 'open' ORDER BY id DESC LIMIT 1"
            ).fetchone()

        return dict(row) if row else None
    finally:
        conn.close()


def get_trade_by_id(trade_id: int) -> Optional[dict]:
    """Получить сделку по id."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM trades WHERE id = ?", (trade_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_all_trades() -> list[dict]:
    """Получить все сделки (для веб-журнала), отсортированные по дате."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM trades ORDER BY id DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ══════════════════════════════════════════════
# Движение капитала (пополнения / выводы)
# ══════════════════════════════════════════════

def save_cashflow(data: dict) -> int:
    """
    Сохранить запись о пополнении/выводе средств.
    Возвращает id созданной записи.
    """
    conn = get_connection()
    try:
        columns = ", ".join(data.keys())
        placeholders = ", ".join(["?" for _ in data])
        values = list(data.values())

        cursor = conn.execute(
            f"INSERT INTO cashflow ({columns}) VALUES ({placeholders})",
            values,
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def get_all_cashflow() -> list[dict]:
    """Получить все записи движения капитала, отсортированные по дате (новые сверху)."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM cashflow ORDER BY id DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def delete_cashflow(cashflow_id: int) -> None:
    """Удалить запись движения капитала по id."""
    conn = get_connection()
    try:
        conn.execute("DELETE FROM cashflow WHERE id = ?", (cashflow_id,))
        conn.commit()
    finally:
        conn.close()


def get_net_deposited() -> float:
    """Чистая сумма внесённого капитала: пополнения минус выводы."""
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN type = 'deposit'    THEN amount ELSE 0 END), 0) -
                COALESCE(SUM(CASE WHEN type = 'withdrawal' THEN amount ELSE 0 END), 0) AS net
            FROM cashflow
            """
        ).fetchone()
        return float(row["net"]) if row and row["net"] is not None else 0.0
    finally:
        conn.close()


# ══════════════════════════════════════════════
# P&L всего аккаунта (синхронизируется с Bybit целиком, не только сделки бота)
# ══════════════════════════════════════════════

def save_account_pnl_rows(rows: list[dict]) -> int:
    """
    Сохранить записи закрытого P&L с Bybit. Дубликаты (по order_id)
    игнорируются — можно безопасно вызывать повторно для одних и тех же
    данных (бэкфилл, повторный инкрементальный синк).
    Возвращает количество реально вставленных новых строк.
    """
    if not rows:
        return 0
    conn = get_connection()
    try:
        inserted = 0
        for row in rows:
            columns = ", ".join(row.keys())
            placeholders = ", ".join(["?" for _ in row])
            cursor = conn.execute(
                f"INSERT OR IGNORE INTO account_pnl ({columns}) VALUES ({placeholders})",
                list(row.values()),
            )
            inserted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        conn.commit()
        return inserted
    finally:
        conn.close()


def get_realized_drawdown(lookback_days: int = 30, now: Optional[datetime] = None) -> tuple[float, float, float]:
    """
    Просадка реализованного P&L аккаунта от максимума за последние lookback_days.
    Пополнения/выводы не искажают кривую: считается накопленный closed_pnl,
    а относительная просадка — к капиталу на момент пика (внесено + пик P&L).
    Возвращает (доля просадки, пик P&L $, текущий P&L $). (0, 0, 0) если данных нет.
    """
    now = now or datetime.now()
    conn = get_connection()
    try:
        pnl_rows = conn.execute(
            "SELECT closed_time, closed_pnl FROM account_pnl "
            "WHERE closed_time IS NOT NULL ORDER BY closed_time, id"
        ).fetchall()
    finally:
        conn.close()
    if not pnl_rows:
        return 0.0, 0.0, 0.0

    cutoff = (now - timedelta(days=lookback_days)).strftime("%Y-%m-%d %H:%M:%S")
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")
    pnl_rows = [r for r in pnl_rows if str(r["closed_time"])[:19] <= now_s]
    if not pnl_rows:
        return 0.0, 0.0, 0.0
    cum = 0.0
    peak = None
    for r in pnl_rows:
        cum += float(r["closed_pnl"] or 0)
        if str(r["closed_time"])[:19] >= cutoff:
            peak = cum if peak is None else max(peak, cum)
    if peak is None:  # за окно закрытий не было — просадки нет
        return 0.0, cum, cum
    # точка отсчёта окна: накопленный P&L прямо перед ним
    before = 0.0
    for r in pnl_rows:
        if str(r["closed_time"])[:19] >= cutoff:
            break
        before += float(r["closed_pnl"] or 0)
    peak = max(peak, before)

    equity_at_peak = get_net_deposited() + peak
    if equity_at_peak <= 0:
        return 0.0, peak, cum
    return max(0.0, (peak - cum) / equity_at_peak), peak, cum


def get_all_account_pnl() -> list[dict]:
    """Получить всю историю P&L по аккаунту, новые сверху."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM account_pnl ORDER BY closed_time DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
