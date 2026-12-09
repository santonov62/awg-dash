# awg-dash — Read-only AmneziaWG Dashboard

Минималистичный дашборд для мониторинга AmneziaWG в реальном времени. Только чтение — конфиг VPN не трогает.

## Возможности

- 📊 Таблица клиентов: имя, IP, endpoint, текущая скорость ↓/↑, длительность сессии
- 🟢 Статусы: **active** (тrafфик > 4 Мбит/с, зелёная строка), **online** (подключён, нет трафика), **offline**
- 📈 Спарклайн 30 минут для каждого клиента
- 📅 Суточная панель: объём скачанного/отданного трафика за 24 ч, сортировка по убыванию
- 🔁 Переключатель единиц: **Мбит/с ↔ МБ/с** (работает и для скоростей, и для объёмов)
- 🔒 Basic Auth + HTTPS через Caddy (или SSH-туннель)
- 💾 SQLite с автоочисткой старше 2 дней
- ⚡ Только Python stdlib, никаких pip-зависимостей

## Архитектура

```
Docker (amnezia-awg) → awg show awg0 dump → Python collector (2s) → SQLite + SSE → Browser
                                                              ↓
                                                        Caddy (HTTPS, Basic Auth)
```

## Требования

- Linux сервер с Docker (где крутится AmneziaWG)
- Python 3.10+ (в Ubuntu 22.04+ есть из коробки)
- Caddy (для HTTPS) — опционально, можно использовать SSH-туннель

## Быстрый деплой

### 1. Клонирование

```bash
git clone https://github.com/santonov62/awg-dash.git /opt/awg-dash
cd /opt/awg-dash
```

### 2. Systemd-юнит

Создайте `/etc/systemd/system/awg-dash.service`:

```ini
[Unit]
Description=AmneziaWG read-only dashboard
After=docker.service
Requires=docker.service

[Service]
Type=simple
WorkingDirectory=/opt/awg-dash
ExecStart=/usr/bin/python3 /opt/awg-dash/app.py
Restart=always
RestartSec=5
Environment=AWG_CONTAINER=amnezia-awg2
Environment=AWG_IFACE=awg0
Environment=AWG_DASH_BIND=127.0.0.1
Environment=AWG_DASH_PORT=8099
Environment=AWG_DASH_DB=/opt/awg-dash/history.db
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
```

> **Важно:** поправьте `AWG_CONTAINER` (имя вашего Docker-контейнера с AmneziaWG) и `AWG_IFACE` (обычно `awg0`).

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now awg-dash
```

### 3. HTTPS через Caddy (рекомендуется)

Установка Caddy:
```bash
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install caddy
```

Caddyfile (`/etc/caddy/Caddyfile`):
```
your-domain.com {
    basicauth / {
        admin $2b$14$...ваш_хеш...
    }
    reverse_proxy 127.0.0.1:8099
    encode gzip
}
```

Пароль в bcrypt-хеше:
```bash
python3 -c 'import bcrypt; print(bcrypt.hashpw(b"ваш_пароль", bcrypt.gensalt(14)).decode())'
```

```bash
sudo systemctl reload caddy
```

### 4. Без домена — SSH-туннель

```bash
ssh -N -L 8099:127.0.0.1:8099 user@your-server
```
Открывайте `http://localhost:8099` в браузере.

## Переменные окружения (app.py)

| Переменная | По умолчанию | Описание |
|---|---|---|
| `AWG_CONTAINER` | `amnezia-awg2` | Имя Docker-контейнера |
| `AWG_IFACE` | `awg0` | Имя интерфейса |
| `AWG_DASH_BIND` | `127.0.0.1` | Адрес прослушивания |
| `AWG_DASH_PORT` | `8099` | Порт |
| `AWG_DASH_SAMPLE` | `2` | Интервал опроса (сек) |
| `AWG_DASH_DB` | `/opt/awg-dash/history.db` | Путь к SQLite |
| `AWG_DASH_FULL_ENDPOINT` | `0` | `1` = показывать полные IP endpoint'ов |

Можно задать в systemd через `Environment=` или в `.env` файле.

## Структура БД

`history.db` — две таблицы:
- `peer_history(peer_key, bucket_ts, up_bps, down_bps, up_total, down_total, state, valid)` — минутные агрегаты, автоочистка старше 2 дней
- `peer_names(peer_key, name)` — кэш имён из clientsTable

## Безопасность

- Дашборд **только читает** `awg show` — конфиг VPN не меняется
- Слушает только `127.0.0.1` (доступ через Caddy/SSH)
- Basic Auth обязателен при публичном доступе
- Endpoint'ы маскируются (`95.78.199.x`) — полные IP не светятся

## Обновление

```bash
cd /opt/awg-dash
git pull
sudo systemctl restart awg-dash
```

## Удаление

```bash
sudo systemctl disable --now awg-dash
sudo rm /etc/systemd/system/awg-dash.service
sudo rm -rf /opt/awg-dash
sudo systemctl daemon-reload
```

## Лицензия

MIT — делайте что хотите.
