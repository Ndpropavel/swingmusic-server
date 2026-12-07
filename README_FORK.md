# Swing Music — форк: локальный запуск, тесты, конфигурация

Этот документ описывает, как поднять сервер и клиент, запустить тесты и линтеры
и какие переменные окружения используются. Что сделано/не сделано — см. `REPORT.md`.

## Что нужно

| Компонент | Версия | Зачем |
|---|---|---|
| Python | ≥ 3.11 | сервер |
| Node.js | ≥ 18 (проверено на 24) | сборка и тесты клиента |
| ffmpeg | любой свежий | только для скачивания SoundCloud (yt-dlp конвертирует в mp3) |
| yt-dlp | ставится как зависимость (`pip install -e .`) | скачивание SoundCloud |

Yandex Music (тексты, обложки, скачивание) требует OAuth-токен в `YM_TOKEN`;
без него эти функции просто отключены, остальное работает.

## Установка

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e .            # сервер + yt-dlp
pip install pytest ruff     # для тестов/линтера

cd webclient
npm ci                      # или npm install
```

## Конфигурация (переменные окружения)

Пути и токены не захардкожены — всё через окружение:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `MUSIC_DIR` | — | корень музыкальной библиотеки (первый старт пишет его в настройки) |
| `CONFIG_DIR` | `~/.config/swingmusic` (системный config-каталог) | данные: БД, настройки, кэш обложек, кэш текстов |
| `SWINGMUSIC_PORT` | `1970` | порт |
| `SWINGMUSIC_CLIENT_DIR` | встроенный `client.zip` | каталог со собранным клиентом (`webclient/dist`) |
| `SWINGMUSIC_PERIODIC_SCAN` | из настроек (по умолчанию `true`) | `0`/`false` — выключить периодический скан |
| `SWINGMUSIC_SCAN_INTERVAL` | из настроек, 10 | интервал периодического скана в **минутах** |
| `YM_TOKEN` | — | OAuth-токен Yandex Music |
| `SWINGMUSIC_DROP_DIR` | `MUSIC_DIR` → первый корень библиотеки | каталог, куда скачиваются файлы по ссылке (ставится перед MUSIC_DIR) |
| `SWINGMUSIC_REGISTRATION` | `open` | `closed` — самостоятельная регистрация запрещена (первый аккаунт-админ создаётся всегда) |
| `SMTP_HOST` | — | SMTP-сервер; не задан — почта выключена (`/api/notify` → 503) |
| `SMTP_PORT` | `587` (`465` при `ssl`) | порт SMTP |
| `SMTP_SECURITY` | `starttls` | `starttls`, `ssl` или `none` |
| `SMTP_USER` / `SMTP_PASSWORD` | — | логин SMTP (пусто — без AUTH) |
| `SMTP_FROM` | `SMTP_USER` | адрес отправителя |
| `SMTP_TIMEOUT` | `15` | таймаут соединения, секунды |

`CONFIG_DIR` — каталог верхнего уровня: приложение работает в `<CONFIG_DIR>/swingmusic/`.

## Запуск локально

```bash
# 1. собрать клиент (сервер отдаёт его из /)
cd webclient && ./node_modules/.bin/vite build && cd ..

# 2. поднять сервер
MUSIC_DIR=/path/to/music \
CONFIG_DIR=/tmp/swingmusic-config \
SWINGMUSIC_CLIENT_DIR=$PWD/webclient/dist \
SWINGMUSIC_PORT=1970 \
python -m swingmusic
```

Откройте `http://localhost:1970`. При первом запуске (`usersOnLogin`) создаётся
администратор: `POST /auth/profile/create {"username": "...", "password": "..."}`,
затем `POST /auth/login` ставит cookie, с которой клиент работает.

В режиме разработки клиента: `cd webclient && npm run dev` (Vite проксирует API).

## Тесты

```bash
# сервер: юнит + интеграционные на временной SQLite и временной папке
# (сеть не используется: Yandex/yt-dlp/провайдеры замоканы)
python -m pytest tests -q

# клиент
cd webclient && ./node_modules/.bin/vitest run
```

## Линтеры и сборка

```bash
ruff check src tests          # Python
cd webclient
./node_modules/.bin/eslint --ext .ts,.vue src
./node_modules/.bin/vite build
```

> Собирать именно `./node_modules/.bin/vite` (не `npx vite`): `npx` может взять
> другую версию vite, которая падает на sass.

## API, добавленное/изменённое форком

| Метод | Путь | Назначение |
|---|---|---|
| `POST` | `/api/scan` | запустить скан; тело необязательно, `{"full_scan": true}` — перечитать все файлы |
| `GET` | `/api/scan/status` | состояние и результат последнего скана |
| `GET` | `/api/lyrics/<track_id>` | тексты с сервера: `.lrc` → теги → дубль → Yandex (кэш) → `not_found` (HTTP 200) |
| `GET` | `/api/covers/<albumhash>?size=…` | квадратная обложка (тег → файл в папке → провайдер → заглушка) |
| `GET` | `/api/covers/<albumhash>/thumb?size=…` | обложка с сохранением пропорций |
| `POST` | `/api/drop` | поставить ссылку SoundCloud/Yandex в очередь: `{"url": "..."}` → `{"job_id": "..."}` |
| `GET` | `/api/drop` | последние задания |
| `GET` | `/api/drop/<job_id>` | задание: состояние, прогресс, статус каждого трека |
| `POST` | `/api/auth/register` | регистрация `{"email","password","username"?}` → 201 + `accesstoken`/`refreshtoken`/`user` и cookie; первый аккаунт — админ |
| `POST` | `/api/auth/login` | вход `{"email","password"}` (в `email` можно передать и username) → 200 с токенами; 401 при ошибке, 429 после 10 неудач за 5 мин |
| `GET` | `/api/notify/status` | `{"configured": bool, "host": str\|null, "from": str\|null}` (+ `"error"`, если `SMTP_*` заданы неверно); логин/пароль SMTP не отдаются. Ключ `configured` — как раньше |
| `POST` | `/api/notify` | письмо `{"subject","message","to"?}`; без `to` — себе; чужие адреса — только админ; 503 без SMTP, 502 при ошибке SMTP |
| `POST` | `/api/notify/test` | **админ**: тестовое письмо на e-mail текущего пользователя → `{"sent","recipients","host","from"}`; 403 не-админ, 400 `no_recipient` (у аккаунта нет e-mail), 503 SMTP не настроен/настроен неверно, 502 ошибка SMTP |

### Управление пользователями (upstream-ручки `/auth/*`, поведение уточнено форком)

| Метод | Путь | Кто | Поведение |
|---|---|---|---|
| `GET` | `/auth/users[?simplified=true]` | админ | все аккаунты (`id, username, image, roles, extra`), всегда без `password`; фильтр `usersOnLogin` на админа не действует; `settings: {enableGuest, usersOnLogin}` |
| `GET` | `/auth/users` | аноним | только для экрана входа: `id, username, image, firstname`, и только если включён `usersOnLogin` (иначе — лишь guest) |
| `GET` | `/auth/users` | вошедший не-админ | **403** `{"error":"forbidden"}` |
| `POST` | `/auth/profile/create` | админ (первый — без токена, станет админом) | `{"username","password"}`; пароль 8–256 символов, иначе 400 `weak_password`; пустой username — 400; ответ без хеша |
| `PUT` | `/auth/profile/update` | сам себе / админ любому | `{"id"?, "username"?, "password"?, "roles"?}`; новый пароль — та же политика; роли меняет только админ; снять `admin` с последнего админа нельзя (400); ответ без хеша |
| `DELETE` | `/auth/profile/delete` | админ | `{"username"}`; себя — 400, последнего админа — 400, неизвестного — 404 |

Коды ошибок регистрации/входа (`error` в теле): `invalid_email`, `weak_password` (пароль 8–256
символов), `username_reserved`, `email_taken` (409), `username_taken` (409), `registration_closed` (403),
`invalid_credentials` (401), `throttled` (429, заголовок `Retry-After`). Email хранится в
`user.extra.email` — схема БД не меняется, старые аккаунты (только username) продолжают работать
через `/auth/login` и `/api/auth/login`. Если SMTP настроен, после регистрации уходит приветственное письмо.

Формат `GET /api/lyrics/<track_id>`:

```json
{"status": "ok|not_found", "format": "lrc|plain", "synced": true,
 "source": "file|tags|duplicate|cache|yandex",
 "lines": [{"index": 0, "time": 1050, "text": "..."}]}
```

`track_id` может быть trackhash, `image`-значением клиента (`<pathhash>/<файл>`),
числовым id или абсолютным путём внутри корней библиотеки.

## Сканер

* периодический скан каждые `scanInterval` минут (по умолчанию 10), инкрементальный по mtime;
* `POST /api/scan` и кнопка «Сканировать» в боковой панели — скан сразу;
* исчезнувшие файлы удаляются, переименованные не оставляют фантомов;
* база с `UNIQUE(filepath)` — дублей строк для одного файла нет;
* библиотека только для чтения (`0555`/`ro`-монтирование) индексируется: обложки и
  тексты кэшируются в `CONFIG_DIR`, а не в `MUSIC_DIR`.
