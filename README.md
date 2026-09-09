# Bull Market Breakout System — Bybit Futures

Полуавтоматическая торговая система для линейных (USDT-маржинальных) фьючерсов Bybit.

---

## Архитектура

| Файл | Назначение |
|---|---|
| `trade_entry.py` | Компонент 1: вход в сделку |
| `position_monitor.py` | Компонент 2: мониторинг позиции через WebSocket |
| `app.py` | Компонент 3: веб-журнал (Flask) |
| `db.py` | Общий модуль SQLite |
| `.env` | Конфигурация (API-ключи, параметры риска) |

---

## Быстрый старт (локально)

```bash
# 1. Установить зависимости
pip install -r requirements.txt

# 2. Создать .env из шаблона
cp .env.example .env
# Отредактировать .env — вписать API-ключи

# 3. Запустить вход в сделку
python trade_entry.py SOLUSDT 185.50

# 4. После открытия сделки запустить мониторинг
python position_monitor.py <trade_id>

# 5. Веб-журнал
python app.py
# Открыть http://localhost:5000
```

---

## Параметры .env

| Переменная | По умолчанию | Описание |
|---|---|---|
| `BYBIT_API_KEY` | — | API-ключ Bybit |
| `BYBIT_API_SECRET` | — | API-секрет Bybit |
| `TESTNET` | `false` | `true` для тестовой сети |
| `RISK_PCT` | `0.0075` | Риск на сделку (0.75%) |
| `MAX_MARGIN_PCT` | `0.10` | Макс. доля баланса под маржу (10%) |
| `LEVERAGE` | `2` | Плечо |
| `DB_PATH` | `trades.db` | Путь к SQLite-файлу |

---

## Логика торговли (Компонент 1)

1. Получить баланс и текущую цену
2. Рассчитать ATR(14) на 1H
3. Проверить BTC-фильтр (EMA50/200 на 4H, higher lows, нет обвала 1H)
4. Проверить ликвидность (объём >$50M, OI >$20M, спред <0.1%)
5. Проверить funding rate (≤0.05% / 8 часов)
6. Рассчитать стоп = min(breakout − 0.5·ATR, entry − 2·ATR, entry × 0.94)
7. Проверить ширину стопа (6–15%)
8. Рассчитать размер позиции от риска 0.75% баланса
9. Проверить маржу ≤ 10% баланса при плече ×2
10. Показать план, запросить подтверждение y/n
11. При подтверждении: разместить лимитный ордер, ждать исполнения 5 мин
12. Выставить стоп-лосс, TP1 (+2R, 30%), TP2 (+4R, 30%)
13. Записать сделку в SQLite

---

## Деплой на Ubuntu VPS (Hetzner CX11)

```bash
# На сервере
sudo apt update && sudo apt install -y python3.10 python3-pip git

git clone <repo> /opt/bmbsystem
cd /opt/bmbsystem
pip3 install -r requirements.txt
cp .env.example .env
nano .env  # вписать ключи

# Systemd-сервис для мониторинга позиции
sudo tee /etc/systemd/system/position-monitor.service > /dev/null <<EOF
[Unit]
Description=Bull Market Breakout — Position Monitor
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/opt/bmbsystem
ExecStart=/usr/bin/python3 position_monitor.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

# Systemd-сервис для Flask-журнала
sudo tee /etc/systemd/system/trade-journal.service > /dev/null <<EOF
[Unit]
Description=Bull Market Breakout — Trade Journal (Flask)
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/opt/bmbsystem
ExecStart=/usr/bin/python3 app.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable position-monitor trade-journal
sudo systemctl start trade-journal
```

---

## API-права для Bybit API-ключа

Необходимые разрешения:
- **Read** — чтение баланса, позиций, ордеров
- **Trade** — размещение и отмена ордеров

Рекомендуется ограничить ключ по IP-адресу VPS.
