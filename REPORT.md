# REPORT — форк Swing Music

Дата: 2026-12-04. Песочница `/opt/musicapp`. Живой стек (`docker`, `systemctl`,
`/opt/stack/**`, порт 1970) не трогался. Локальные проверки — только порт **1971**,
данные в `/tmp/musicapp-test`, тестовый Yandex — локальная заглушка из `/tmp`
(сеть не использовалась, реальный `YM_TOKEN` не читался).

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
