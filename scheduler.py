"""
scheduler.py — автоматический планировщик сканера.
Bull Market Breakout System.

Запускает scanner.py каждые N минут, отправляет найденных кандидатов
в Telegram и автоматически открывает лучшую сделку через AUTO_DELAY секунд
если не пришла команда отмены.

Использование:
    python scheduler.py                  # запустить планировщик
    python scheduler.py --interval 15    # сканировать каждые 15 минут
    python scheduler.py --dry-run        # без открытия сделок (только уведомления)

Telegram-команды (пиши боту во время ожидания):
    /cancel   — отменить текущую сделку
    /status   — показать статус планировщика
    /stop     — остановить планировщик
"""

import argparse
import logging
import os
import subprocess
import sys
import time
import threading
import requests
from datetime import datetime, timedelta

from dotenv import load_dotenv
from pybit.unified_trading import HTTP

# ──────────────────────────────────────────────
# Конфигурация
# ──────────────────────────────────────────────

load_dotenv()

TELEGRAM_TOKEN   = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
BYBIT_API_KEY    = os.getenv("BYBIT_API_KEY", "")
BYBIT_API_SECRET = os.getenv("BYBIT_API_SECRET", "")
TESTNET          = os.getenv("TESTNET", "false").lower() == "true"

# Задержка перед автооткрытием сделки (секунды)
# За это время можно отправить /cancel боту
AUTO_DELAY = int(os.getenv("AUTO_DELAY_SEC", "300"))  # 5 минут

# ──────────────────────────────────────────────
# Логирование
# ──────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)


# ══════════════════════════════════════════════
# Telegram
# ══════════════════════════════════════════════

def tg_send(text: str) -> bool:
    """Отправить сообщение в Telegram. Возвращает True если успешно."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram не настроен — пропускаю уведомление")
        return False
    try:
        url  = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        resp = requests.post(url, json={
            "chat_id":    TELEGRAM_CHAT_ID,
            "text":       text,
            "parse_mode": "HTML",
        }, timeout=10)
        return resp.status_code == 200
    except Exception as e:
        log.warning(f"Telegram: {e}")
        return False


def tg_get_updates(offset: int = 0) -> list[dict]:
    """Получить новые сообщения от пользователя."""
    if not TELEGRAM_TOKEN:
        return []
    try:
        url  = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
        resp = requests.get(url, params={
            "offset":  offset,
            "timeout": 2,
            "limit":   10,
        }, timeout=5)
        if resp.status_code == 200:
            return resp.json().get("result", [])
    except Exception:
        pass
    return []


def tg_check_command(command: str, since_update_id: int) -> tuple[bool, int]:
    """
    Проверить, пришла ли команда от пользователя после since_update_id.
    Возвращает (найдена, последний update_id).
    """
    updates = tg_get_updates(offset=since_update_id)
    last_id = since_update_id
    found   = False

    for upd in updates:
        upd_id = upd.get("update_id", 0)
        if upd_id >= last_id:
            last_id = upd_id + 1
        msg = upd.get("message", {})
        text = msg.get("text", "").strip().lower()
        if text.startswith(command.lower()):
            found = True

    return found, last_id


def tg_check_all_commands(since_update_id):
    updates = tg_get_updates(offset=since_update_id)
    last_id = since_update_id
    found = {"/stop": False, "/status": False, "/scan": False}
    for upd in updates:
        uid = upd.get("update_id", 0)
        if uid + 1 > last_id:
            last_id = uid + 1
        text = upd.get("message", {}).get("text", "").strip().lower()
        for cmd in found:
            if text.startswith(cmd):
                found[cmd] = True
                log.info(f"Команда: {cmd}")
    return found, last_id


# ══════════════════════════════════════════════
# Запуск сканера
# ══════════════════════════════════════════════

def run_scanner_dry() -> list[dict]:
    """
    Запустить scanner.py --dry-run и распарсить вывод.
    Возвращает список кандидатов [{symbol, breakout_level, entry, stop, tp1, tp2, score}].
    """
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scanner.py")
    try:
        result = subprocess.run(
            [sys.executable, script, "--dry-run", "--top", "3"],
            capture_output=True,
            text=True,
            cwd=os.path.dirname(os.path.abspath(__file__)),
            timeout=300,
        )
        output = result.stdout
        log.debug(f"Scanner output:\n{output}")
        return parse_scanner_output(output)
    except subprocess.TimeoutExpired:
        log.error("Сканер завис — таймаут 5 минут")
        return []
    except Exception as e:
        log.error(f"Сканер: {e}")
        return []


def parse_scanner_output(output: str) -> list[dict]:
    """
    Распарсить вывод scanner.py и извлечь кандидатов.
    Ищет строки вида: ✓ SYMBOL  уровень=$X  вход=$Y  стоп=Z%  score=N
    """
    candidates = []
    for line in output.splitlines():
        if "✓" in line and "уровень=$" in line:
            try:
                parts  = line.strip().split()
                symbol = None
                data   = {}
                for i, p in enumerate(parts):
                    if p.startswith("✓") and i + 1 < len(parts):
                        symbol = parts[i + 1]
                    if p.startswith("уровень=$"):
                        data["breakout_level"] = float(p.split("$")[1])
                    if p.startswith("вход=$"):
                        data["entry_price"] = float(p.split("$")[1])
                    if p.startswith("стоп=") and "%" in p:
                        data["stop_pct"] = float(p.replace("стоп=", "").replace("%", ""))
                    if p.startswith("score="):
                        data["score"] = float(p.split("=")[1])
                if symbol and data:
                    data["symbol"] = symbol
                    data["rs_override"] = "RS(" in line
                    candidates.append(data)
            except Exception:
                continue
    # Сортируем по score — лучший первый
    candidates.sort(key=lambda x: x.get("score", 0), reverse=True)
    return candidates


def get_open_positions() -> set[str]:
    """
    Получить список символов с открытыми позициями на Bybit.
    Возвращает set символов, например {'XAUTUSDT', 'ONDOUSDT'}.
    """
    try:
        session = HTTP(
            testnet=TESTNET,
            api_key=BYBIT_API_KEY,
            api_secret=BYBIT_API_SECRET,
        )
        resp = session.get_positions(category="linear", settleCoin="USDT")
        positions = set()
        for pos in resp.get("result", {}).get("list", []):
            size = float(pos.get("size", 0))
            if size > 0:
                positions.add(pos["symbol"])
        log.info(f"Открытые позиции: {positions if positions else 'нет'}")
        return positions
    except Exception as e:
        log.warning(f"Не удалось получить позиции: {e}")
        return set()


def send_status(total_trades: int, interval: int, next_scan_time=None) -> None:
    """Отправить расширенный статус в Telegram."""
    try:
        session = HTTP(
            testnet=TESTNET,
            api_key=BYBIT_API_KEY,
            api_secret=BYBIT_API_SECRET,
        )

        # Баланс
        try:
            resp = session.get_wallet_balance(accountType="UNIFIED")
            acc  = resp.get("result", {}).get("list", [{}])[0]
            equity    = float(acc.get("totalEquity", 0) or 0)
            upnl      = float(acc.get("totalPerpUPL", 0) or 0)
            coin_list = acc.get("coin", [])
            usdt      = next((c for c in coin_list if c.get("coin") == "USDT"), {})
            margin    = float(usdt.get("totalPositionIM", 0) or 0)
            available = equity - margin
            balance_str = (
                f"💰 Баланс: <code>${equity:.2f}</code>\n"
                f"   Доступно: <code>${available:.2f}</code>  "
                f"Маржа: <code>${margin:.2f}</code>\n"
                f"   Нереализованный P&L: <code>{upnl:+.2f}$</code>"
            )
        except Exception as e:
            balance_str = f"💰 Баланс: ошибка ({e})"

        # Открытые позиции
        open_pos = get_open_positions()
        MAX_OPEN_POSITIONS = 5
        if open_pos:
            pos_lines = "\n".join(f"   • {s}" for s in sorted(open_pos))
            pos_str = (
                f"📊 Позиции: {len(open_pos)}/{MAX_OPEN_POSITIONS}\n"
                f"{pos_lines}"
            )
        else:
            pos_str = f"📊 Позиций нет (лимит: {MAX_OPEN_POSITIONS})"

        # Причина почему не открываются новые сделки
        if len(open_pos) >= MAX_OPEN_POSITIONS:
            reason = "⛔ Новые сделки: лимит позиций достигнут"
        elif available < 10:
            reason = "⛔ Новые сделки: недостаточно свободной маржи"
        else:
            reason = "✅ Новые сделки: система активна"

        # Время следующего скана
        if next_scan_time:
            next_str = f"⏱ Следующий скан: {next_scan_time.strftime('%H:%M:%S')}"
        else:
            next_str = f"⏱ Интервал сканирования: {interval} мин"

        tg_send(
            f"📈 <b>Статус системы</b> — {datetime.now().strftime('%H:%M:%S')}\n\n"
            f"{balance_str}\n\n"
            f"{pos_str}\n\n"
            f"{reason}\n"
            f"{next_str}\n"
            f"🔢 Открыто сделок за сессию: {total_trades}\n\n"
            f"<i>Команды: /status /scan /stop</i>"
        )
    except Exception as e:
        tg_send(f"⚠️ Статус: ошибка — {e}")


def open_trade(symbol: str, breakout_level: float, rs_override: bool = False) -> bool:
    """Запустить trade_entry.py для выбранного кандидата."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trade_entry.py")
    log.info(f"Открываю сделку: {symbol} @ {breakout_level} rs_override={rs_override}")
    try:
        cmd = [sys.executable, script, symbol, str(breakout_level), "--auto"]
        if rs_override:
            cmd.append("--rs-override")
        result = subprocess.run(
            cmd,
            cwd=os.path.dirname(os.path.abspath(__file__)),
            timeout=600,
        )
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        log.error("trade_entry.py завис — таймаут")
        return False
    except Exception as e:
        log.error(f"trade_entry.py: {e}")
        return False


# ══════════════════════════════════════════════
# Один цикл сканирования
# ══════════════════════════════════════════════

def scan_cycle(dry_run: bool, last_update_id: int, manual: bool = False) -> tuple[int, int]:
    """
    Один цикл: сканировать → уведомить → открыть.
    Возвращает (новый last_update_id, количество открытых сделок).
    """
    now = datetime.now().strftime("%H:%M")
    log.info(f"Начало сканирования [{now}]")

    candidates = run_scanner_dry()

    if not candidates:
        log.info("Кандидатов не найдено")
        if manual:
            tg_send("🔍 Кандидатов не найдено.")
        return last_update_id, 0

    # ── Проверяем уже открытые позиции на Bybit ──
    if not dry_run:
        open_positions = get_open_positions()
    else:
        open_positions = set()

    # ── Лимит одновременных позиций ──
    MAX_OPEN_POSITIONS = 5
    if not dry_run and len(open_positions) >= MAX_OPEN_POSITIONS:
        log.info(f"Лимит позиций достигнут ({len(open_positions)}/{MAX_OPEN_POSITIONS}) — пропускаю цикл")
        return last_update_id, 0

    best = candidates[0]
    sym  = best["symbol"]
    bl   = best.get("breakout_level", 0)
    ep   = best.get("entry_price", 0)
    sp   = best.get("stop_pct", 0)
    sc   = best.get("score", 0)
    rs   = best.get("rs_override", False)

    # Формируем сообщение
    lines = [
        f"📊 <b>[{now}] Найдено кандидатов: {len(candidates)}</b>",
        "",
    ]
    for i, c in enumerate(candidates, 1):
        already_open = " ⚠️ уже открыта" if c["symbol"] in open_positions else ""
        lines.append(
            f"#{i} <b>{c['symbol']}</b>  score={c.get('score', '?')}  "
            f"уровень=${c.get('breakout_level', '?')}  "
            f"стоп={c.get('stop_pct', '?')}%{already_open}"
        )

    lines += [
        "",
        f"🎯 <b>Лучший кандидат: {sym}</b>",
        f"   Уровень пробоя: <code>${bl}</code>",
        f"   Вход (лимит):   <code>${ep}</code>",
        f"   Стоп:           <code>{sp}%</code>",
        f"   Score:          <code>{sc}</code>",
    ]

    if dry_run:
        lines.append("\n🔕 Режим dry-run — сделки не открываются.")
        tg_send("\n".join(lines))
        return last_update_id, 0

    # ── Проверка на дубль ──
    if sym in open_positions:
        log.warning(f"Пропускаю {sym} — позиция уже открыта")
        lines.append(f"\n⏭ <b>{sym}</b> пропущен — позиция уже открыта.")
        # Ищем следующего кандидата без открытой позиции
        alt = next((c for c in candidates if c["symbol"] not in open_positions), None)
        if alt:
            sym = alt["symbol"]
            bl  = alt.get("breakout_level", 0)
            ep  = alt.get("entry_price", 0)
            sp  = alt.get("stop_pct", 0)
            sc  = alt.get("score", 0)
            rs  = alt.get("rs_override", False)
            lines.append(f"🔄 Альтернатива: <b>{sym}</b>  score={sc}")
        else:
            lines.append("❌ Все кандидаты уже в позиции — пропускаю цикл.")
            tg_send("\n".join(lines))
            return last_update_id, 0

    lines.append("")
    lines.append(f"🚀 Открываю сделку <b>{sym}</b> @ ${bl}...")
    tg_send("\n".join(lines))

    success = open_trade(sym, bl, rs_override=rs)

    if success:
        tg_send(
            f"✅ <b>{sym}</b> — ордер размещён!\n"
            f"Вход: ${ep}  |  Стоп: {sp}%"
        )
        return last_update_id, 1
    else:
        tg_send(f"⚠️ <b>{sym}</b> — ошибка при открытии. Смотри scheduler.log.")
        return last_update_id, 0


# ══════════════════════════════════════════════
# Главный цикл
# ══════════════════════════════════════════════

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Планировщик сканера — Bull Market Breakout"
    )
    parser.add_argument(
        "--interval", type=int, default=30,
        help="Интервал сканирования в минутах (default: 30)"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Только уведомления, без открытия сделок"
    )
    args = parser.parse_args()

    interval_sec = args.interval * 60

    log.info(f"Планировщик запущен | интервал={args.interval}м | "
             f"dry_run={args.dry_run} | auto_delay={AUTO_DELAY}с")

    # Проверка Telegram
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.error(
            "TELEGRAM_TOKEN и TELEGRAM_CHAT_ID не заданы в .env!\n"
            "Добавь их и перезапусти."
        )
        sys.exit(1)

    tg_send(
        f"🤖 <b>Bull Market Breakout Scanner запущен</b>\n"
        f"Интервал: каждые {args.interval} мин\n"
        f"Режим: {'dry-run (без сделок)' if args.dry_run else f'авто (задержка {AUTO_DELAY//60} мин)'}"
    )

    last_update_id = 0
    total_trades   = 0
    next_scan_time = datetime.now()

    # Получаем начальный offset чтобы не обрабатывать старые команды
    updates = tg_get_updates()
    if updates:
        last_update_id = updates[-1]["update_id"] + 1

    while True:
        cmds, last_update_id = tg_check_all_commands(last_update_id)
        if cmds["/stop"]:
            tg_send("🛑 Планировщик остановлен по команде /stop.")
            log.info("Остановлен по команде /stop")
            break
        if cmds["/status"]:
            send_status(total_trades, args.interval, next_scan_time)
           # Цикл сканирования
        cycle_start = time.time()
        last_update_id, opened = scan_cycle(args.dry_run, last_update_id)
        total_trades += opened

        # Ждём до следующего цикла
        elapsed  = time.time() - cycle_start
        sleep_for = max(0, interval_sec - elapsed)

        next_scan_time = datetime.now() + timedelta(seconds=sleep_for)
        next_time = next_scan_time
        log.info(f"Следующий скан в {next_time.strftime('%H:%M:%S')} "
                 f"(через {sleep_for/60:.1f} мин)")

        # Спим с проверкой команд каждые 30 секунд
        slept = 0
        while slept < sleep_for:
            time.sleep(min(30, sleep_for - slept))
            slept += 30

            cmds, last_update_id = tg_check_all_commands(last_update_id)
            if cmds["/stop"]:
                tg_send("🛑 Планировщик остановлен по команде /stop.")
                log.info("Остановлен по команде /stop")
                sys.exit(0)
            if cmds["/status"]:
                send_status(total_trades, args.interval, next_scan_time)
            if cmds["/scan"]:
                tg_send("🔍 Запускаю внеплановое сканирование...")
                last_update_id, opened = scan_cycle(args.dry_run, last_update_id, manual=True)
                total_trades += opened
                next_scan_time = datetime.now() + timedelta(seconds=interval_sec)
                break


if __name__ == "__main__":
    main()
