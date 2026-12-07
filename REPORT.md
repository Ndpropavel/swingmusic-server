# REPORT — форк Swing Music

Дата: 2026-12-04. Песочница `/opt/musicapp`. Живой стек (`docker`, `systemctl`,
`/opt/stack/**`, порт 1970) не трогался. Локальные проверки — только порт **1971**,
данные в `/tmp/musicapp-test`, тестовый Yandex — локальная заглушка из `/tmp`
(сеть не использовалась, реальный `YM_TOKEN` не читался).

## Обновление 2026-12-07 (3): баны аккаунтов, жалобы, апелляции (коммиты `f04b694`, `d7d4886`)

| Проверка | Команда | Результат |
|---|---|---|
| Backend-тесты | `/opt/musicapp/.venv312/bin/python -m pytest tests -q -o addopts=""` | **277 passed** in 105.99s (+63: `test_api_bans.py` 33, `test_api_complaints.py` 30; было 214) |
| Python-линтер | `/opt/musicapp/.venv312/bin/ruff check src tests` | `All checks passed!` |
| Живая проверка на :1971 | сервер из `src`, данные в `/tmp/mod-smoke`, curl | см. ниже; после проверки свой процесс остановлен (по `SWINGMUSIC_PORT=1971` в его окружении) |

Живой прогон (curl на :1971): register 201 ×2 → жалоба 201, дубль **409**, не-админ на
`/api/admin/complaints` **403** → resolve `ban` 200 → старый Bearer-токен bob **403 `banned`**
(`"Account is banned until 2999-01-01T00:00:00Z: rude"`), `/auth/login` bob 403 → `/api/admin/users/bans`
показывает бан → appeal по e-mail **202**, appeal несуществующего юзера **202** (тот же ответ) →
`?status=appeal` — одна апелляция → resolve `unban` 200 → старый токен bob снова 200 → бан себя
400 `cannot_ban_self` → аудит: `ban`, `complaint_ban`, `unban`, `complaint_unban` от `root`.
Почта в живом прогоне не проверялась (SMTP не поднимался) — она покрыта тестами с локальным
SMTP из `tests/helpers/smtp_server.py`.

Что сделано:

* **Баны** (`lib/bans.py`): состояние в `user.extra["banned"]` без изменения схемы; нормализация
  `extra` (NULL / dict / строка JSON / дважды закодированная строка / мусор). Отказ в логине в обеих
  ручках входа (после проверки пароля) и отказ **всем** токенам забаненного в `user_lookup_loader`
  + `user_lookup_error_loader` (403 `banned` вместо стандартного 401) — включая ручки с
  необязательным JWT (`/auth/users`) и `/auth/refresh`. Истечение по `until` — сам, запись удаляется
  лениво. Запрет бана себя и последнего активного админа (`active_admins` не считает забаненных).
* **Аудит**: логгер `swingmusic.moderation` (WARNING) + таблица `moderation_log`,
  `GET /api/admin/moderation/log`.
* **Жалобы** (`db/moderation.py: ComplaintTable`, таблица `complaints`): поля из ТЗ + `action`
  (какое решение принято). user и track — полностью (проверка существования, бан по жалобе);
  playlist — проверка существования по id; comment — принимается как есть (комментариев на сервере
  нет), бан по ним — 400. Дедуп открытой жалобы под замком (проверка + вставка атомарны в процессе).
* **Апелляции**: `POST /api/complaints/appeal` в списке ручек без JWT (`check_auth_need`),
  троттлинг — тот же класс `LoginThrottle` из `account.py`, отдельный экземпляр (5/час/IP, считается
  каждый запрос, чтобы не смешивать с неудачными логинами). Всегда 202 с одинаковым телом.
* **Резолв**: решение под замком, закрытие — `UPDATE … WHERE status=<прежний>`, повторное решение →
  409. Если бан по жалобе невозможен (себя/последний админ) — жалоба остаётся открытой.
* `api/account.user_email` теперь тоже понимает `extra`-строку (через `bans.normalize_extra`).

Ограничения / что осталось:

* Апелляцию может подать кто угодно от имени забаненного (пароль по ТЗ не нужен) — защищено
  троттлингом, «одна ожидающая на аккаунт» и тем, что ответ одинаков для всех. Апелляция не даёт
  доступа, только создаёт запись для админа.
* Токены, выданные до бана, после разбана (или истечения) снова действуют — по ТЗ они должны
  перестать работать на время бана; отзыв навсегда не делался.
* Троттлинг и замки — в памяти процесса (как и существующий `throttle` логина); при нескольких
  воркерах/процессах лимиты и атомарность дедупа — на процесс.
* Веб-клиент и iOS не менялись: UI для жалоб/банов/апелляций и обработка `error:"banned"` на
  экране входа — отдельная задача.

## Обновление 2026-12-07 (2): админ-управление пользователями и SMTP (коммиты `ae42a2b`, `7d90013`)

| Проверка | Команда | Результат |
|---|---|---|
| Backend-тесты | `/opt/musicapp/.venv312/bin/python -m pytest tests -q -o addopts=""` | **214 passed** in 62.65s (+26: `test_api_admin_users.py` 18, `test_api_notify_admin.py` 8) |
| Python-линтер | `/opt/musicapp/.venv312/bin/ruff check src tests` | `All checks passed!` |
| Живая проверка на :1971 | — | **не выполнялась**: порт 1971 уже был занят чужим процессом `swingmusic 0.0.0.0:1971` (cwd `/tmp/sm-admin-sbx`, запущен не мной за ~20 с до проверки). Не останавливал его и не поднимал сервер на другом порту. HTTP-поведение проверено только через Flask test client (тот же app, тот же JWT `before_request`) |
| Клиент | — | не менялся и не пересобирался: онбординг уже требует ≥ 8 символов, ошибки create/update показываются из `msg` ответа |

Найдено и исправлено в `api/auth.py` / `models/user.py`:

* `GET /auth/users` для вошедшего **не-админа** отдавал 200 с пустым списком → теперь **403**.
  Админ всегда получает всех (раньше при `usersOnLogin=false` админ видел только guest).
  Анонимный экран входа по-прежнему получает только `id/username/image/firstname`.
  Пароля в ответах не было и раньше (`todict` удаляет его); добавлен `public_user()`,
  который гарантирует это для всех ответов `/auth/*`, и тесты проверяют весь JSON рекурсивно.
* **500 на экране входа**: `User.todict_simplified()` падал с `KeyError: 'firstname'` для любого
  аккаунта, созданного через `/api/auth/register` (`extra = {"email": ...}`). Исправлено.
* `POST /auth/profile/create` принимал пароль любой длины (в т.ч. первый админ без проверки вообще) →
  общая политика 8–256 символов (`utils.auth.password_error`, та же, что в `/api/auth/register`),
  ошибка `400 {"error":"weak_password"}`. Пустой username → 400.
* `PUT /auth/profile/update`: новый пароль проходит ту же политику; ответ без хеша (тест сверяет,
  что хеш из БД не встречается в теле ответа). Защита «нельзя снять admin с последнего админа»
  уже работала — покрыта тестом, включая разрешённый случай при двух админах.
* `DELETE /auth/profile/delete`: удаление последнего админа запрещено (работало, теперь проверка
  опирается на роль цели, а не только на имя); неизвестный пользователь → **404** (было 200 «deleted»).

SMTP для админки (`api/account.py`):

* `GET /api/notify/status` → `{"configured", "host", "from"}` (+ `error` при неверных `SMTP_*`,
  например `SMTP_SECURITY=bogus`). `configured` сохранён — клиент (`config.ts`) читает только его.
  Тест проверяет, что значение `SMTP_PASSWORD` в ответ не попадает.
* `POST /api/notify/test` (только админ) → письмо на `extra.email` текущего пользователя через
  локальный SMTP из `tests/helpers/smtp_server.py`; 503 без/с битым SMTP, 502 при ошибке
  авторизации SMTP, 400 `no_recipient`, 403 не-админ, 401 без токена.

Изменения в существующих тестах: фикстуры логина в `test_api_drop.py`, `test_api_scan.py`,
`test_api_lyrics_covers.py`, `test_api_account.py` создавали пользователя с 6-символьным паролем
`secret` — заменён на `secret-pass`; `test_notify_status` проверяет ключ `configured`, а не точное
равенство словаря.

Осталось: в веб-клиенте управление пользователями уже есть (`views/ym/UsersPage.vue`,
настройки «Accounts»), но кнопки «отправить тестовое письмо» (`POST /api/notify/test`) и показа
host/from из `/api/notify/status` пока нет — клиент в этой задаче не менялся;
живой прогон на :1971, когда порт освободится.

## Обновление 2026-12-07: e-mail аккаунты и SMTP (коммит `21c60da`)

| Проверка | Команда | Результат |
|---|---|---|
| Backend-тесты | `.venv312/bin/python -m pytest repo/tests -q -o addopts=""` | **188 passed** (+35: `test_api_account.py`, `test_mailer.py`) |
| Python-линтер | `.venv312/bin/ruff check repo/src repo/tests` | `All checks passed!` |
| Клиент-тесты (master `a08f062`) | `vitest run` | **8 файлов / 30 тестов passed** |
| Сборка клиента | `vite build` | exit 0 |
| Живая проверка | сервер на :1971, данные в `/tmp/musicapp-auth-live`, локальный SMTP на :2526 | register 201, повтор 409, неверный пароль 401, Bearer 200, `/api/notify` 401 без токена / 200 с токеном, письма дошли |

Новое: `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/notify/status`, `POST /api/notify`,
`lib/mailer.py` (SMTP через `SMTP_*`), `SWINGMUSIC_REGISTRATION`. Подробности — в `README_FORK.md` и в
`/opt/musicapp/ios-clean/REPORT.md`. Таблица ниже относится к прошлому прогону (2026-12-04).

## Итог проверок (последний прогон)

| Проверка | Команда | Результат |
|---|---|---|
| Backend-тесты | `cd /opt/musicapp && .venv312/bin/python -m pytest repo/tests -q` | **150 passed**, exit 0 |
| Python-линтер | `.venv312/bin/ruff check repo/src repo/tests` | `All checks passed!` |
| Клиент-тесты | `cd webclient && ./node_modules/.bin/vitest run` | **7 файлов / 26 тестов passed** |
| ESLint | `cd webclient && ./node_modules/.bin/eslint --ext .ts,.vue src` | **0 errors** (10 warnings в унаследованных компонентах) |
| Сборка клиента | `cd webclient && ./node_modules/.bin/vite build` | **EXIT=0** |

(Pytest запускался с `-o addopts=""`, потому что в `pyproject.toml` стоит `addopts = "-q"`,
который глушит итоговую строку со счётом.)

## Два бага из задания

* `GET /api/lyrics/<id>` отдавал 404 — роут подключён (`api/lyrics.py`), проверено live:
  `{"status":"ok","format":"lrc","synced":true,...}` (200), для несуществующего трека —
  `{"status":"not_found",...}` (200, не 500).
* Дропбокс-очередь падала на `JSONDecodeError` истории — `DropQueue.load_history()`
  теперь ловит битый файл и битые записи по отдельности (`library/drop/queue.py`),
  покрыто `tests/test_drop_queue.py`.

## 1. Сканирование — сделано

`library/scanner.py`, `api/scan.py`, `periodic_scan.py`, `library/sqlbatch.py`,
`lib/tagger.py`, `utils/filesystem.py`, `setup/sqlite.py`, `store/tracks.py`.

* Периодический скан: `run_periodic_scans()` восстановлен. Интервал — `scanInterval`
  в минутах (по умолчанию 10) или `SWINGMUSIC_SCAN_INTERVAL` (тоже минуты; значения
  < 1 откатываются к 10). Выключение: `enablePeriodicScans=false` или
  `SWINGMUSIC_PERIODIC_SCAN=0`.
* Инкрементальный по mtime: новые файлы добавляются, изменённые перечитываются,
  исчезнувшие удаляются; если корень недоступен (не смонтирован) — удаление пропускается.
* `POST /api/scan` (необязательное тело `{"full_scan": true}`) и `GET /api/scan/status`;
  кнопка «Сканировать» в сайдбаре клиента.
* Дубли: `UNIQUE INDEX ix_track_filepath`; дубли строк чистятся сканом.
* Read-only библиотека: кэш обложек/текстов — в `CONFIG_DIR`, в `MUSIC_DIR` скан не пишет.
  Батчевые INSERT/DELETE (`sqlbatch.py`) — без `too many SQL variables` на больших
  библиотеках (раньше первый полный индекс ~2000 файлов падал).

Live (порт 1971, `/tmp/musicapp-test/music`):

```
scan при старте:   added:2 unchanged:0
новый файл при chmod -R a-w на библиотеке:
  POST /api/scan -> {"force":false,"status":"started"}
  status -> {"last":{"added":1,"unchanged":1,...},"state":"idle"}
  обложка нового альбома из CONFIG_DIR: 200
```

Ранние live-прогоны (см. § примечания) подтвердили переименование (фантом старого
пути исчезает) и удаление.

## 2. Обложки — сделано

`library/covers.py`, `library/album_files.py`, `api/imgserver.py`.

Порядок: встроенная в тег → `cover.jpg`/`folder.jpg` в папке → провайдер (Yandex,
если задан токен) → заглушка (200 + заголовок `X-Cover-Fallback: 1`).
Кэш — `CONFIG_DIR/swingmusic/covers`, инвалидация по mtime/размеру исходного файла и по
дате записи тега (`tag_image_modified`). Скан перепроверяет обложки затронутых альбомов
(`recheck`). `imgserver` отдаёт свежеразрешённую обложку, запрос к провайдеру — один
фоновый на альбом в окне повтора, а не на каждую плитку.

Live (фейковый провайдер, локальный, с картинкой 300×300 красной):

```
/img/thumbnail/<album>.webp -> 200 image/webp 300x300, центр (200,29,30)  # от провайдера
```

## 3. Лирика с сервера — сделано

`library/lyrics.py`, `api/lyrics.py`, `library/yandex.py`, таблица `lyrics_cache`.

`GET /api/lyrics/<track_id>`: `.lrc` рядом с треком → теги → .lrc дубликата →
Yandex Music (`supplement_lyrics`, как описано в `YANDEX_INTEGRATION.md`) →
`not_found` (200). Скачанное кэшируется как `.lrc` в папке трека, а если папка
read-only — в `CONFIG_DIR/swingmusic/lyrics` и в БД (`lyrics_cache`).
`track_id` — либо `trackhash`, либо `pathhash/filename` (последний формат шлёт клиент).

Live:

```
.lrc рядом с треком:  {"format":"lrc","lines":[{hello,1000},{world,5050}],"source":"file","status":"ok","synced":true}
нет .lrc, нет токена: {"status":"not_found","lines":[]}                      200
фейковый Yandex, 1-й запрос: {"source":"yandex",...} -> создан 01.lrc
                   2-й запрос: {"source":"file",...}                          # из кэша
```

Клиент ходит только в `/api/lyrics/*` (`requests/serverLyrics.ts`, `stores/lyrics.ts`);
старый клиентский плагин поиска лирики больше не вызывается. Полноэкранный
«Сейчас играет» (`src/ym/NowPlayingOverlay.vue`) подсвечивает строку по времени.

## 4. Интерфейс в стиле Яндекс Музыки — сделано

`src/views/ym/` (AppShell, HomePage, LibraryPage, ArtistPage, DownloadsPage),
`src/ym/` (PlayerBar, NowPlayingOverlay, QueueDrawer, TrackRow, TrackTile),
`src/assets/scss/_ym.scss`. Тёмная тема по умолчанию, крупные постеры, боковая навигация
(Главная / Поиск / Мои треки / Альбомы / Артисты / Плейлисты / Загрузки), нижний плеер-бар
с обложкой, лайком и очередью, адаптив под телефон. Все данные — через существующие
JSON-ручки (`/search/`, `/album/`, `/artist/`, `/playlist/`, ...). Старые страницы
(альбом, плейлист, настройки, статистика) остаются доступны по своим маршрутам.

Ограничение проверки: **визуально в браузере UI не просматривался** (в песочнице нет
браузера). Проверено: сборка Vite (EXIT=0), сборка раздаётся сервером (`/` → 200,
`assets/index.*.js|css` → 200), vitest на плеере/лирике/загрузках проходит.

## 5. Загрузки по ссылке — сделано

`library/drop/` (resolver, dedupe, fetcher, queue), `api/drop.py`, клиентская
`src/views/ym/DownloadsPage.vue` + `src/requests/drop.ts`.

`POST /api/drop` (URL SoundCloud/Yandex) ставит задачу в фоновую очередь, `GET /api/drop`
— история задач с прогрессом по трекам, `GET /api/drop/<job_id>` — одна задача.
Дедуп по `(artist, title)` (в т.ч. по уже скачанному в БД), после скачивания пишутся
теги, обложка и `.lrc`. История переживает рестарт и битый файл.

Live: невалидный URL → `{"state":"error"}` (202), запрос несуществующей задачи → 404.
**Реальное скачивание SoundCloud не проверено**: в окружении нет `yt-dlp` и нет сети;
путь покрыт тестами с фейковым загрузчиком и локальным HTTP-стабом.

## Примечания / что осталось человеку

* `/client/...` в бриф сказан как путь статики, но сервер исторически (и в этом форке)
  раздаёт клиента с корня ( `/`, `/assets/...`, `/favicon.ico`, `/swingmusic/api/...`).
  `/client/...` — 404. Это не ломалось и не менялось; если нужен именно префикс
  `/client`, это отдельное решение по деплою (например, в reverse-proxy).
* Список всех треков в клиенте берётся через поиск/альбомы — отдельных `/api/tracks`
  и `/api/getall/tracks` нет (как и до форка).
* Проверить на живой сети Yandex Music (лирика/обложки/скачивание) и SoundCloud —
  нужны `YM_TOKEN` и сеть; в песочнице запрещено/недоступно, провайдеры замоканы.
* Визуальная проверка UI в браузере — если нужно, поднять на 1971:
  `SWINGMUSIC_PORT=1971 MUSIC_DIR=/opt/stack/music CONFIG_DIR=/tmp/musicapp-test/config
  PYTHONPATH=src .venv312/bin/python -m swingmusic` и открыть `http://localhost:1971`.

## Коммиты

repo (ветка `fork/own-server`): `aba508d` db: lyrics_cache → `e6572db` fix playlist image
upload → `152db9c` scan → `2d8a8cd` covers → `a36f046` lyrics → `5158c82` drop →
`45eb5eb` tests → `c169146` docs (README_FORK) → `6e5b2a6` db: batching → `9959882`
covers: imgserver → `fe8e1f8` covers: recheck/tag mtime → `9b86b8c` scan: recheck covers.

webclient (локальная ветка `master`, в `origin` не пушил): один коммит `c5f5916`
client: Yandex-style dark shell … — включает серверную лирику, страницу загрузок,
тесты vitest и lint-конфиг. Рабочие деревья обоих репозиториев чистые
(кроме неотслеживаемых `repo/CLAUDE.md` и `webclient/.e2e-tmp/`).
