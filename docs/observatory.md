# Mila Observatory

**Директория:** `Mila_observatory/`

Веб-панель для мониторинга и управления Милой. FastAPI-бэкенд + React SPA.

## Архитектура

```
Mila_observatory/
├── server.py            # FastAPI, CORS, Basic Auth, SPA-fallback, health
├── auth.py              # HTTP Basic Auth + маскировка секретов
├── runtime.py           # RuntimeConfig (singleton, ./runtime_config.json)
├── llm_manager.py       # LLMManager (main/night LLM)
├── models.py            # Pydantic-модели API
├── api/
│   ├── config.py        # runtime config
│   ├── dashboard.py     # статус, события, presence, dashboard
│   ├── diary.py         # дневник (daily reports)
│   ├── memory.py        # CRUD памяти + FAISS rebuild
│   ├── model.py         # main/night LLM + playground
│   ├── needs.py         # State Agent + proactive trigger
│   ├── personality.py   # персона
│   ├── pipeline.py      # логи пайплайна + чаты
│   ├── sleep.py         # сон
│   ├── tools.py         # тумблеры тулзов
│   └── users.py         # пользователи, отношение, память, портрет
└── frontend/            # React + TypeScript + Vite
    └── src/
        ├── App.tsx      # 12 маршрутов
        ├── api/client.ts
        ├── components/Layout.tsx
        └── pages/
```

## Запуск

```bash
# Standalone из корня проекта
.venv/bin/python -m Mila_observatory.server

# Windows-лаунчер (venv + сервер + браузер)
Mila_Observatory.bat

# Linux/macOS-лаунчер (сервер в фоне + браузер; --stop, --foreground)
./Mila_Observatory.sh

# Docker (рекомендуется)
./start/docker.sh

# Только Observatory
docker compose up -d observatory
```

Хост и порт берутся только из `.env` и не хардкодятся в образе/compose.
Для Docker:

- `OBSERVATORY_PORT` — порт внутри контейнера и на хосте (по умолчанию `8080`);
- `OBSERVATORY_PUBLISH_HOST` — интерфейс хоста (по умолчанию `127.0.0.1`);
- `OBSERVATORY_BIND_HOST` — адрес внутри контейнера (по умолчанию `0.0.0.0`).

Для доступа по LAN задайте `OBSERVATORY_PUBLISH_HOST=0.0.0.0` и включите
`OBSERVATORY_PASSWORD`. Runtime config (`system.observatory_port`) не
используется. При прямом запуске (без Docker) адрес прослушивания задаёт
`OBSERVATORY_HOST` (по умолчанию `127.0.0.1`).

## Авторизация и безопасность

- HTTP Basic Auth, если задан `OBSERVATORY_PASSWORD`; логин —
  `OBSERVATORY_USERNAME` (по умолчанию `admin`).
- `/api/health` публичен; все остальные роутеры и SPA-fallback требуют auth.
- Сравнение учётных данных — `secrets.compare_digest`.
- Если пароль пуст, панель открыта; в консоль печатается предупреждение.
- API не отдаёт и не принимает API-ключи: `llm.api_key`/`night_llm.api_key`
  в runtime config отсутствуют, ключи берутся только из `.env`. Старые
  значения с `...` и любые попытки записи `api_key` игнорируются.
- CORS: не wildcard; разрешён regex
  `https?://(localhost|127.0.0.1)(:\d+)?`, методы
  `GET/POST/PUT/DELETE`, заголовки `Authorization/Content-Type`.

## API Эндпоинты

### Health / Dashboard

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/health` | Публичный health check |
| GET | `/api/status` | Uptime, счётчики, модель, сон, presence |
| GET | `/api/events?limit=` | Последние in-memory события (макс 50) |
| GET | `/api/dashboard` | Статус, последние 10 событий панели, последние 5 ходов (`recent_turns`) и длительность ходов (`turn_latency`) |
| GET | `/api/presence` | `state/focus_chat_id/focus_user_name/note/updated_at` |

Dashboard считает p50 (медиану) и p95 в секундах по последним 200 файлам
`pipeline_*.json` в порядке сохранения. В выборку входят все ходы с конечной
неотрицательной длительностью, включая сбои и проактивные ходы без LLM.
Для проактивного хода берётся `timing.proactive_total_ms`, для обычного —
`timing.total_ms` или прежнее поле `timing.total` в секундах.
Между соседними наблюдениями используется линейная интерполяция.
API возвращает `count`, `p50_seconds` и `p95_seconds`. При пустой выборке
счётчик равен нулю, оба перцентиля равны `null`.

### Модель

Во вкладке «Модели» четыре карточки. У каждого переключателя нативного медиа указан входной формат для основной модели. Карточка «Медиа-модель» открывает список анализаторов. У каждого свои температура, лимит токенов, глубина рассуждений, дополнительные параметры запроса и набор типов медиа. Тип закрепляется за одной моделью. Чтобы добавить анализатор, нужен хотя бы один свободный тип. Ключи берутся из окружения.

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/model` | main, media, night и decision |
| PUT | `/api/model/main` | model/api_base/temperature/max_tokens/top_p/.../tool_choice/reasoning_effort/extra_body/native_media |
| PUT | `/api/model/night` | параметры ночной генерации |
| POST | `/api/model/media` | добавить анализатор со свободными типами медиа |
| PUT | `/api/model/media/{model_id}` | обновить параметры и назначения анализатора |
| PUT | `/api/model/media` | совместимость со старой настройкой общей, визуальной и аудиомодели |
| PUT | `/api/model/decision` | model/api_base для OpenRouter Decisions |
| POST | `/api/model/test` | Playground: всегда main-клиент, `max_retries=1` |

Для дневной модели можно выбрать `auto` или `none`. Если в конфигурации осталось
`required`, дневной пайплайн применяет `auto`. Для ночной модели доступны все три
значения `night_llm.tool_choice`, включая обязательный вызов инструмента.

`reasoning_effort` — «think effort» (`none/minimal/low/medium/high/xhigh/max`,
по умолчанию `none`); `extra_body` — JSON-объект провайдерских полей. Оба
применяются к main и night LLM; для OpenRouter effort автоматически уходит в
`extra_body.reasoning.effort`.

### Память

Список сгруппирован по пользователям. Выбор пользователя ограничивает поиск
и страницы его записями. Новое воспоминание добавляется выбранному пользователю
или в общую память, если открыт общий список.

Кнопка «Запустить ревизию фактов» запускает фоновую проверку всей базы фактов
ночной моделью по критерию «Нужно ли знать это через неделю?». Ночная модель
может убрать подробности или целую запись. Ревизия сравнивает записи внутри
памяти каждого пользователя и охватывает все страницы. Статус и количество
правок видны на странице. Ревизия запускается между сеансами сна.

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/memory` | Список/поиск (`query`, `category`, `user_id`, пагинация) |
| GET | `/api/memory/users` | Пользователи с сохранёнными воспоминаниями и число записей |
| POST | `/api/memory/review` | Запускает фоновую ревизию всех сохранённых фактов. Возвращает 202, либо 409 во время сна или ревизии |
| GET | `/api/memory/review` | Состояние и итог последней ревизии в текущем процессе Observatory |
| GET | `/api/memory/health` | `ntotal`/`db_total`/`db_indexed`/`pending` по обоим индексам |
| POST | `/api/memory` | Создаёт факт и возвращает состояние индексации. Повтор для того же пользователя возвращает существующую запись. То же правило действует в карточке пользователя |
| GET | `/api/memory/{mem_id}` | Детали (`faiss_id`, `indexed`) |
| PUT | `/api/memory/{mem_id}` | Обновление; смена `content` переэмбеддится |
| DELETE | `/api/memory/{mem_id}` | Удаляет факт и его вектор. Если строка уже удалена, возвращает 404, в том числе при одновременных запросах |
| POST | `/api/memory/rebuild-faiss` | Перестроение индекса с переэмбеддингом |

### Пользователи

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/users?search=&sort=` | Список с агрегатами; sort: `last_activity/messages/memories/name` |
| GET | `/api/users/{user_id}` | Профиль, отношение, чаты, память, сообщения |
| PUT | `/api/users/{user_id}` | `user_name`, `preferred_name`, `relationship_type`, `sentiment`, `appearance_description` |
| GET | `/api/users/{user_id}/memories` | Память пользователя (пагинация, поиск) |
| POST | `/api/users/{user_id}/memories` | Добавить память |
| GET | `/api/users/{user_id}/messages` | История `chunks` (пагинация) |
| GET | `/api/users/{user_id}/attitude-history` | История sentiment/relationship |
| POST | `/api/users/{user_id}/portrait` | LLM-портрет по памяти и сообщениям |

На карточке пользователя «Авто» выбирает уровень по оценке и объёму переписки. Ручной тип закрепляет уровень. График показывает последние изменения в хронологическом порядке, подсказка точки указывает источник изменения. Подробности в [описании персоны](persona.md#выбор-отношений).

Список `/api/users` не показывает саму Милу: её исходящие сообщения лежат в
`chunks` с `user_id` аккаунта, но это не собеседник. Id берётся из
`bot_identity.telegram_user_id` (записывается ботом при старте). Заодно
скрываются пустые строки `users` без сообщений, памяти и имени — следы старых
откатов. `GET /api/users/{id}` для аккаунта Милы возвращает 404.
`sentiment` ограничен `[-1, 1]`.

### Тулзы

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/tools` | 7 ключей с состояниями |
| PUT | `/api/tools/{tool_name}` | `{enabled: bool}` |

Допустимые имена: `search_memory`, `send_message`, `silence`, `write_diary`,
`update_diary`, `presence`, `peek_recent`.

### Персона

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/persona` | `custom_text`, `parameters`, `using_custom` |
| PUT | `/api/persona` | Обновление |
| POST | `/api/persona/reset` | `custom_text = ""` |

### Пайплайн

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/pipeline/logs` | Пагинация, `success_only`, `chat_id`; display_name из `chats/users` |
| GET | `/api/pipeline/chats` | Чаты с логами для фильтра |
| GET | `/api/pipeline/logs/{filename}` | Детали хода, метки вложений и полный системный промпт каждой записанной итерации |

### Конфиг

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/config` | Публичная копия runtime config |
| PUT | `/api/config` | Merge; маскированные секреты игнорируются |
| POST | `/api/config/reload` | Перечитать `runtime_config.json` |
| GET | `/api/runtime-state` | Config + `_live` (путь/наличие файла) |

### Дневник

Читает файлы `data/daily reports/*.md`:

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/diary` | Список отчётов по дате, новые сначала |
| GET | `/api/diary/today` | Отчёт за текущий день в `LOCAL_TIMEZONE` |
| GET | `/api/diary/{date}` | По дате `ДД.ММ.ГГГГ` |

### Сон

На странице «Сон» задаются длительность ручного сна, время начала и пробуждения
по ежедневному расписанию и плановое пробуждение текущего сеанса. Расписание
и дата пробуждения вводятся в местном времени Милы (`LOCAL_TIMEZONE`). Изменения
расписания применяются к следующим запускам сна. Чтобы изменить текущий сеанс,
сохраните новое плановое время или выберите **Спать до ручного пробуждения**.

| Метод | Путь | Описание |
|-------|------|----------|
| POST | `/api/sleep/start` | `duration_minutes?`, `triggered_by` |
| POST | `/api/sleep/wake` | Запрос пробуждения для указанного сеанса. `keep` сохраняет результаты после рефлексии, `rollback` прерывает рефлексию с откатом |
| PUT | `/api/sleep/deadline` | Новое плановое пробуждение для `session_id`. `scheduled_end_at` принимает локальную дату и время без смещения или `null` для ручного пробуждения |
| GET | `/api/sleep/status` | Состояние, фаза, статусы задач рефлексии, время и очередь |
| GET | `/api/sleep/estimate` | Оценка по объёму данных |
| GET | `/api/sleep/config` | `start_hour/start_minute/end_hour/end_minute/forced_awake/save_processed` |
| POST | `/api/sleep/config` | Обновление конфигурации |
| GET | `/api/sleep/queue-count` | Очередь сообщений |

### State Agent / Proactive

На «Обзоре» ссылка **Изменить потребности** открывает страницу «Потребности».
Там можно задать уровни усталости, потребности в общении и скуки, которые будет
использовать бот. Действие **Вернуть авто** возвращает выбранному уровню
автоматический расчёт после сохранения.

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/state-agent` | Модель, текущие потребности, их ручные значения (`manual_needs`) и прогноз |
| POST | `/api/state-agent/run` | Принудительный инференс |
| POST | `/api/state-agent/needs` | Разовый прогноз с заданными параметрами |
| PUT | `/api/state-agent/needs` | Сохранение выбранных ручных уровней `fatigue`, `need_social`, `boredom`. `null` включает автоматический расчёт для поля |
| POST | `/api/state-agent/trigger` | Одноразовый проактивный запуск (dry-run/force_action) |
| GET | `/api/state-agent/trigger` | Статус команды и `last_run` |

Подробности про trigger — [proactive.md](proactive.md).

### Тест-чат (sandbox)

Изолированный диалог из панели: реальная персона, промпт и tool-loop, но
`presence` берётся из состояния **сессии** и не трогает глобальный
`presence_state`. Ничего не пишется в `chunks`, контекст реальных чатов,
`memories`, реальный дневник, `presence_state` или `action_journal`;
JSON-лог пайплайна тоже не создаётся. История, тестовый дневник и debug
живут в `test_chat_*` (`context_buffer.db`) и удаляются вместе с сессией.

Сессия задаёт:
- **имя собеседника** → из него выводятся `user_id` (`test-user:<slug>`) и
  алиас чата (`<slug>`). Две сессии с одним именем делят память; смена имени
  переключает `user_id`;
- **состояние** Милы: `dialog` / `rest` / `working`. Оно стартовое и может
  меняться её же тулами `enter_dialog` / `enter_rest` / `enter_working`
  (только внутри сессии);
- **тестовый дневник**: `write_diary` / `update_diary` пишут в него, в промпте
  показывается только он (реальный дневник скрыт). Записи можно править и
  удалять из панели.

Мила не получает специального «тестового» промпта: тулы те же, что в реальном
диалоге. `send_message` в тестовый чат становится её репликой; `send_message`
в другие чаты, `start_sleep`, `peek_recent_chats` и неизвестные действия тихо
игнорируются. Память собеседника можно пополнять вручную (вкладка Test Chat
или `/api/users/{user_id}/memories`); она переживает удаление диалога и не
видна другим пользователям.

При открытии тестового чата видны последние 100 сообщений. Кнопка **Загрузить раньше**
добавляет предыдущую страницу в начало истории. Переключение чатов доступно во время
генерации. Ответ, состояние Милы и дневник обновляются в исходной сессии.
Очистка и удаление ждут окончания активного хода этой сессии.

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/test-chat/meta` | Имя по умолчанию, состояния, тулы |
| GET | `/api/test-chat/sessions` | Список сессий (новые сверху) |
| POST | `/api/test-chat/sessions` | Создать сессию (`title?`, `user_name?`, `state?`) |
| GET | `/api/test-chat/sessions/{id}` | Последние 100 сообщений с debug. Для предыдущей страницы передать `before_id` первой строки. `has_earlier` указывает, есть ли ещё сообщения |
| PUT | `/api/test-chat/sessions/{id}` | Переименовать / сменить состояние |
| DELETE | `/api/test-chat/sessions/{id}` | Удалить диалог, дневник и все строки |
| DELETE | `/api/test-chat/sessions/{id}/messages` | Очистить сообщения, оставить сессию и дневник |
| POST | `/api/test-chat/sessions/{id}/messages` | Один ход пайплайна (`text`) |
| GET/POST | `/api/test-chat/sessions/{id}/diary` | Список / добавить запись тестового дневника |
| PUT/DELETE | `/api/test-chat/sessions/{id}/diary/{entry_id}` | Изменить / удалить запись |

## Фронтенд

React SPA на TypeScript + Vite. В dev-режиме проксирует API на
`OBSERVATORY_PUBLISH_HOST:OBSERVATORY_PORT` (если задан) либо
`OBSERVATORY_HOST:OBSERVATORY_PORT`; по умолчанию `127.0.0.1:8080`.
В проде сервится FastAPI из `frontend/dist/`.

В меню три группы: «Наблюдение», «Общение» и «Настройки». На телефоне разделы
открываются кнопкой «Меню». Журнал переключается на карточки с кнопкой
«Открыть», когда таблице не хватает места. В таблице у служебных колонок
фиксированная ширина, превью сообщения занимает до двух строк.
Остальные широкие таблицы прокручиваются внутри страницы.

Обзор опрашивает сервер каждые 5 секунд. В карточке состояния видны фаза сна
или присутствие Милы, доступность и время работы сервера Observatory, модель
и версия конфигурации. При сбое обновления обзор сохраняет последние полученные
значения и время их получения до восстановления связи.

В «Последних ходах» можно открыть лог по времени, типу запуска и результату.
Сводка использует те же файлы, что и расчёт p50/p95. Ход без замера времени
тоже попадает в список. API возвращает только имя файла, время, тип, результат и
длительность. В «Событиях панели» отдельно показаны действия, зарегистрированные
самой Observatory с момента её запуска.

### Маршруты (12)

| Путь | Компонент | Описание |
|------|-----------|----------|
| `/` | Dashboard | Состояние Милы, счётчики, длительность и последние ходы, события панели |
| `/pipeline` | PipelineViewer | Журнал ходов, фильтры по чату и результату, подробности и прямая ссылка `?log=` |
| `/users` | UsersList | Список пользователей, поиск, сортировка, sentiment |
| `/users/:user_id` | UserDetail | Отношение, профиль, портрет, память, история, логи |
| `/model` | ModelControl | main/night формы, `tool_choice`, `reasoning_effort`, `extra_body`, playground |
| `/sleep` | SleepControl | Запуск, фаза сна, статусы задач рефлексии, пробуждение с сохранением результатов, настройки и очередь |
| `/memory` | MemoryEditor | CRUD, поиск по пользователям, ночная ревизия фактов, FAISS rebuild |
| `/config` | ConfigPage | Runtime State JSON + reload |
| `/tools` | ToolsControl | Список инструментов и переключатели доступности |
| `/personality` | PersonalityEditor | `custom_text` + слайдеры parameters |
| `/state-agent` | StateAgentControl | Потребности, инференс, trigger/dry-run |
| `/test-chat` | TestChat | Sandbox-диалог: имя/алиас, состояние, тестовый дневник, память, debug |

### Сборка

```bash
cd Mila_observatory/frontend
npm test         # компонентные проверки обзора, журнала и тестового чата
npm run build    # tsc -b && vite build → dist/
```

В Docker `dist` собирается в stage `frontend-builder` и копируется в образ; в
dev-режиме можно собирать локально. `dist/` не коммитится.

## SPA Fallback

Маршрут SPA проходит Basic Auth и отдаёт публичные файлы через `StaticFiles` из
`frontend/dist/`. Для клиентского маршрута он отдаёт `index.html` из той же сборки.
Неизвестный путь API возвращает 404. Статика `/assets` и `/icons` монтируется
отдельно, если каталоги существуют.
