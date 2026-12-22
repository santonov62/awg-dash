# awg-dash — Read-only AmneziaWG Dashboard

Минималистичный дашборд для мониторинга AmneziaWG в реальном времени. Только чтение — конфиг VPN не трогает.

## Возможности

- 📊 Таблица клиентов: имя, IP, endpoint, текущая скорость ↓/↑, длительность сессии
- 🟢 Статусы: **active** (трафик > 100 КиБ/с, около 0,8 Мбит/с, зелёная строка), **online** (подключён, нет трафика), **offline**
- 📈 Спарклайн 5 минут для каждого клиента
- 📅 Трафик клиентов за сегодня, вчера, 7 дней или месяц, сортировка по убыванию (сутки начинаются в 6:00 МСК)
- 🔁 Переключатель единиц: **Мбит/с ↔ МБ/с** (для скоростей; объёмы всегда в байтах)
- 🔒 Basic Auth + HTTPS через Caddy (или SSH-туннель)
- 💾 SQLite с автоочисткой: поминутная история 2 дня, суточный трафик 400 дней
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

### 1. Клонирование и установка файлов

Код хранится в отдельном клоне, а в `/opt/awg-dash` лежат только рабочие файлы и база.

```bash
git clone https://github.com/santonov62/awg-dash.git ~/awg-dash
cd ~/awg-dash
sudo install -D -m 644 -t /opt/awg-dash app.py index.html
```

### 2. Systemd-юнит

Создайте `/etc/systemd/system/awg-dash.service`:

```ini
[Unit]
Description=AmneziaWG read-only dashboard
After=docker.service
Wants=docker.service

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
    basicauth {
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

> **Важно:** пишите `basicauth {` без пути. Вариант `basicauth / {` защищает только главную страницу, а `/api/*` и `/events` остаются открытыми.

Проверка, что API закрыт (должно быть `401`):
```bash
curl -s -o /dev/null -w '%{http_code}\n' https://your-domain.com/api/state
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

Задаются в systemd через `Environment=` (файл `.env` приложение само не читает).

## Структура БД

`history.db` — три таблицы:
- `peer_history(peer_key, bucket_ts, up_bps, down_bps, up_total, down_total, state, valid)` — минутные агрегаты, автоочистка старше 2 дней
- `daily_traffic(peer_key, day, down, up)` — трафик клиента за сутки в байтах, `day` — начало суток (6:00 МСК), хранится 400 дней
- `peer_names(peer_key, name)` — кэш имён из clientsTable

## Безопасность

- Дашборд **только читает** `awg show` — конфиг VPN не меняется
- Слушает только `127.0.0.1` (доступ через Caddy/SSH)
- Basic Auth обязателен при публичном доступе
- Endpoint'ы маскируются (`95.78.199.x`, `2001:db8:1:x`) — полные IP не светятся

## Обновление

```bash
cd ~/awg-dash
git pull
sudo ./deploy.sh
```

`deploy.sh` запускает тесты, сохраняет текущие файлы в `/opt/awg-dash/backups` (последние 5 копий), ставит новые, перезапускает сервис и проверяет, что он отвечает. Если новая версия не заработала, прежняя возвращается автоматически. `history.db` не затрагивается.

Вернуть файлы из последней копии вручную:
```bash
sudo ./deploy.sh --rollback
```

Если раньше вы клонировали репозиторий прямо в `/opt/awg-dash`, сделайте отдельный клон в `~/awg-dash` и обновляйтесь из него.

## Разработка и автовыкладка

Разработка идёт в ветке `dev`, в `main` изменения попадают через пул-реквест `dev` → `main`. GitHub Actions запускает для него тесты. Сразу после Merge workflow `deploy` заходит на сервер по SSH и запускает `auto-deploy.sh`: он обновляет клон и вызывает `deploy.sh`.

Вливайте пул-реквест кнопкой **Create a merge commit** (не squash), чтобы ветки не расходились, и не удаляйте `dev`.

Настройка. Ключ создаётся только для выкладки:
```bash
ssh-keygen -t ed25519 -N '' -C awg-dash-deploy -f ~/.ssh/awg-dash-deploy
```

На сервере добавьте публичный ключ в `/root/.ssh/authorized_keys` одной строкой. С таким ограничением он умеет только выкладывать `main`, а не открывать терминал:
```
restrict,command="/root/awg-dash/auto-deploy.sh" ssh-ed25519 AAAA... awg-dash-deploy
```

В GitHub (**Settings → Secrets and variables → Actions**) добавьте секреты:

| Секрет | Значение |
|---|---|
| `SSH_PRIVATE_KEY` | приватный ключ `~/.ssh/awg-dash-deploy` |
| `SSH_HOST` | `root@адрес-сервера` |
| `SSH_KNOWN_HOSTS` | строки сервера из `~/.ssh/known_hosts` |

Журнал выкладок и ошибки видны на GitHub во вкладке **Actions**. Если новая версия не заработала, остаётся прежняя, а выкладка помечается красным. Повторить её: **Re-run jobs**.

## Тесты

```bash
python3 -m unittest discover -s tests
```

Нужен только Python. Если установлен Node.js, проверяется и скрипт страницы.

## Удаление

```bash
sudo systemctl disable --now awg-dash
sudo rm /etc/systemd/system/awg-dash.service
sudo rm -rf /opt/awg-dash
sudo systemctl daemon-reload
```

## Лицензия

MIT — делайте что хотите.
