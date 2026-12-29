# Архитектура проекта

## Компоненты

### 1. Ядро бота (`core/`)

| Модуль | Назначение |
|--------|------------|
| `bot.py` | `MilaUserbot` — pytdbot/TDLib-клиент, маршрутизация по типу чата, сжатие контекста, сборка историй, остановка фоновых задач |
| `groups/` | Приём и версии событий, политика темы, отбор Liquid, фокус, групповая память и восстановление |
| `delivery.py` | Проверка разрешения на отправку в выбранную беседу. Групповой план связан с темой и версиями сообщений |
| `queue.py` | `MessageCoordinate` — per-chat воркер: wake-on-every, typing-aware ожидание/отмена, отправка «пузырями», защита от ответа во сне |
| `tg_adapter.py` | Изоляция pytdbot: нормализация сообщений, идентификаторы вложений, скачивание и отправка |
| `events.py` | `Notification` — единый формат входящего (kind/text/caption/file/local_path) + плейсхолдеры |
| `presence.py` | `PresenceManager` — состояния `rest/dialog/working/sleep`, авто-выход из диалога в rest |
| `action_journal.py` | Глобальный журнал действий: состояния, сон, подтверждённые отправки и осмысленные успешные действия; компактный системный блок |
| `media.py`, `media_context.py` | Кодирование вложений, привязка к сообщению, анализ, квоты, кэш и повторный просмотр |
| `tg_auth.py` | Интерактивный auth TDLib (телефон/код/2FA/email/QR, предупреждения для Docker без TTY) |
| `pipeline.py` | `ThinkPipeline` — direct-tools цикл: LLM → tool calls или текстовый ответ, до 7 итераций |
| `proactive.py` | Проактивный планировщик: State Agent после глобальной тишины, ручной trigger, `peek_recent_chats` |
| `llm/client.py` | `LLMClient` — OpenAI-совместимая обёртка, ретраи, fallback без аудио |
| `llm/persona.py` | Сборка system prompt из `llm/prompts/*/*.md` + presence/needs/дневник |
| `llm/prompts/` | Инструкции для персоны, отношений, контекста, дневника, состояний и групп |
| `llm/embeddings.py` | Эмбеддинг-клиент (Ollama native / OpenAI-compatible, взаимный fallback) |
| `llm/reranker.py` | BGE-Reranker-v2-m3 для переранжирования результатов памяти |
| `llm/counter.py` | Подсчёт токенов через tiktoken (`cl100k_base`) |
| `tools/executor.py` | `ToolExecutor` + `get_tool_definitions(presence_state, include_proactive)` |
| `memory/vector.py` | `VectorMemory` — FAISS `IndexFlatL2` + `IndexIDMap`, атомарное сохранение |
| `memory/message_archive.py` | Общий поиск по исходным сообщениям в SQLite и индексе чанков FAISS |
| `memory/eternal.py` | Автобиографическая память `mila_memory_chunks` (ленивая таблица) |
| `context/buffer.py` | Per-chat буфер контекста, токен-аварная выборка и сжатие |
| `diary/manager.py` | Дневник (`diary_entries` + `data/daily reports/ДД.ММ.ГГГГ.md`) |
| `needs/tracker.py` | `NeedsTracker` — потребности + MLP/rule-based инференс |
| `sleep/manager.py` | Оркестратор ночного цикла (start/wake/commit/rollback/recover/scheduler) |
| `sleep/processes.py` | Четыре параллельных процесса ночи |
| `sleep/state.py` | Машина состояний сна + SQLite (одна строка `sleep_state id=1`) |
| `sleep/tools.py` | Тулзы для LLM во сне |
| `db.py` | Основная БД `mila.db` (TEXT UUID-идентификаторы) |

### 2. Веб-панель (`Mila_observatory/`)

| Модуль | Назначение |
|--------|------------|
| `server.py` | FastAPI-приложение, CORS, Basic Auth, SPA-fallback, healthcheck |
| `auth.py` | HTTP Basic Auth, маскировка и защита секретов в API |
| `runtime.py` | `RuntimeConfig` — динамический конфиг (`./runtime_config.json`) |
| `llm_manager.py` | `LLMManager` — main/night LLM, runtime-overrides, playground |
| `models.py` | Pydantic-модели API |
| `api/config.py` | Просмотр/merge/reload runtime config |
| `api/dashboard.py` | Статус, события, presence, дашборд |
| `api/groups.py`, `api/group_memory.py` | Доступ по группе и теме, диагностика, источники, предпросмотр, забывание |
| `api/diary.py` | Просмотр дневника (файлы daily reports) |
| `api/memory.py` | CRUD памяти + перестроение FAISS |
| `api/model.py` | Настройки main/night LLM + тестовый запрос |
| `api/needs.py` | State Agent + проактивный trigger (`/api/state-agent*`) |
| `api/personality.py` | Редактор персоны |
| `api/pipeline.py` | Логи пайплайна, группировка по чатам, sanitize мультимодальных сообщений |
| `api/sleep.py` | Управление сном |
| `api/tools.py` | Включение/выключение тулзов |
| `api/users.py` | Пользователи: отношение, память, сообщения, портрет |
| `frontend/` | React+TS+Vite SPA, включая [управление группами](observatory.md) |

### 3. State Agent

| Модуль | Назначение |
|--------|------------|
| `core/needs/tracker.py` | `NeedsTracker` — трекер потребностей (ML + rule-based), офсеты действий, кэш 2с |
| `state_agent/train_state_agent.py` | Обучение MLP 6→128→64→4 |
| `state_agent/infer.py` | CLI-инференс |
| `state_agent/dataset.json` | Тренировочные сэмплы |
| `state_agent/state_agent.pt` | Обученные веса `{state_dict, mean, std, config}` |
| `Mila_observatory/api/needs.py` | FastAPI-роутер для веб-панели |

### 4. Скрипты и запуск (корень)

| Файл | Назначение |
|------|------------|
| `main.py` | Точка входа: logging + `makedirs` + `init_db()` + `MilaUserbot.start()` + graceful stop |
| `create_session.py` | One-shot TDLib-логин (300с ожидание `AuthorizationStateReady`, `--qr`) |
| `start/create_session.sh` / `.bat` | Обёртки: временный venv + зависимости + `create_session.py` |
| `install_reranker.py` | Скачивание `BAAI/bge-reranker-v2-m3` → `models/rerankers/BGE-Reranker-v2-m3` |
| `test_tg_bot_dialogue.py` | E2E-тест диалога: LLM-агент ↔ Мила через тестового Telegram-бота, стенограмма + оценка в `logs/` |
| `Mila_Observatory.bat` | Windows-лаунчер Observatory (venv + `server.py` + браузер) |
| `runtime_config.json` | Живой динамический конфиг (gitignored, может содержать секреты) |

## Как выбирается беседа

Клиент TDLib проверяет тип чата. Личные сообщения обслуживает
`MessageCoordinate`. Для групп и форумов используется `GroupController`.
Допуск ограничен общим режимом, списком групп, разрешёнными темами
и отдельными правами на внешние вызовы. По умолчанию групповой режим
выключен. Каналы и неопределённые направления не участвуют.

1. Сообщение попадает в ограниченную ленту своего чата и темы.
   Явное обращение сразу предлагает Миле выбор. Остальные реплики
   вне фокуса оценивает Liquid. Закладка `look` удерживает историю без вызова
   основной модели.
2. По отдельному уведомлению Мила может промолчать, оставить записку
   или открыть беседу. В режиме `shadow` выбор завершается до любого
   из этих внешних действий. Ключ беседы и поколение хранятся в общем
   состоянии присутствия для групп и личных диалогов.
3. В открытой теме `groups/dialog.py` читает порции напрямую. Материалы
   отбираются по аудитории. Перед отправкой шлюз сверяет доступ, фокус,
   версии показанных источников и адресата. Неопределённые отправки
   сверяются с TDLib без автоматического повтора.
4. Ночью обработанные эпизоды проходят проверку источников и общую
   транзакцию сна. Просмотр другой темы или лички не переносит в неё
   историю, результаты поиска или черновики группового диалога.

См. [управление и остановку](group-chats.md), [путь сообщения](messaging.md#получение-групповых-сообщений)
и [синтетическое сравнение](../experiments/group_decisions/evaluation/REPORT.md).

## Поток личного сообщения

```
1. Telegram (TDLib) → MilaUserbot → личный чат. Подтверждённые свои сообщения
   поступают в архив без ответного хода.
2. MessageCoordinate.handle(): normalize_event → ensure_user/chat →
   add_chunk + register_media → push placeholder в context_buffer →
   подготовка вложений и описаний при построении хода.
3. Если Мила спит: сообщение всё равно сохраняется в chunks/buffer,
   затем queue_incoming_message() — ответа нет.
4. Воркер чата: wake-on-every (без debounce) → typing-wait
   (ждёт конца печати + grace 2с, максимум 8с) → генерация.
5. _compress_context(): при > 30K токенов сообщений старые сообщения
   сначала суммаризируются, затем удаляются (постфактум, без потери при сбое).
6. _build_histories(): сводки и свежие реплики в лимите, время у собеседника, системные подсказки о паузах и смене дня.
7. ThinkPipeline.process_message_stream():
   ├── system prompt и тулзы — из снимка presence на старте хода (TurnContext);
   ├── journal_context — свежая проекция глобального журнала в системном блоке каждого запроса;
   ├── набор тулзов зависит от состояния (rest/dialog/working/proactive);
   ├── LLM.generate(...) с tool_choice="auto";
   ├── dialog: модель возвращает обычный текст, пузыри через пустую строку;
   ├── rest/working: только enter_dialog / send_message / смена состояния;
   ├── search_memory / peek_recent_chats / diary → инъекция результата → повтор;
   ├── enter_* → снимок обновляется ТОЛЬКО этим ходом, LLM вызывается заново;
   └── start_sleep / пустой ответ → завершение без отправки.
8. queue.py: reply-событие (без chat_id) → проверки прерывания и сна →
   получатель из TurnContext (глобальный фокус диалога / явная разовая записка) →
   core.delivery.deliver_messages: send_typing → пауза 0.3–1.0с → send_text
   для каждого пузыря → chunks + context_buffer в тот же чат.
   Текст в rest без enter_dialog игнорируется; fallback-отправки больше нет.
9. Фоновые циклы:
   ├── auto-rest: dialog без активности 5 мин → rest;
   ├── proactive: глобальная тишина 27 мин → State Agent → write_to_user /
   │   sleep / wait / plan_day (см. proactive.md);
   └── sleep: ночной цикл по расписанию, вручную или тулом start_sleep.
10. Ночью: sleep-процессы читают дневник/диалоги/память → staging →
    commit или rollback.
```

Подробно про шаги 2–4 и 8 — [messaging.md](messaging.md); про шаг 7 — [pipeline.md](pipeline.md); про 9 — [proactive.md](proactive.md); про 10 — [sleep-system.md](sleep-system.md).

## Ключевые паттерны

- **Direct tools вместо `think()`-обёртки**: LLM вызывает настоящие функции (`enter_dialog`, `send_message`, `search_memory`, ...). В диалоге ответ — обычный текст, а не tool call.
- **`tool_choice` всегда `auto`**: runtime-значение `required` принудительно переопределяется в пайплайне; иначе модель не смогла бы просто ответить или промолчать.
- **Состояние определяет инструменты**: `get_tool_definitions(presence_state=...)` отдаёт только релевантный набор; после `enter_*` prompt и tools пересобираются.
- **Глобальный журнал действий**: `self_activity` собирает смены состояния, подтверждённые личные/групповые отправки и значимые успешные действия в одну временную ось с существующими разрешёнными алиасами, без текстов сообщений.
- **Текстовые ответы в диалоге**: модель пишет обычный текст, пузыри разделяются пустой строкой (или `\n` перед timestamp-меткой); пустой ответ = молчание. `response_format` не используется.
- **Пузыри**: число абзацев не ограничено, персона просит 1–3 коротких сообщения; отправка последовательная, с typing и паузами.
- **Прерывание**: новое сообщение или печать собеседника отменяют генерацию/отправку; недоставленный батч возвращается в очередь.
- **Проактивность через JSON-мост**: Observatory пишет команду в `runtime_config`, bot-процесс подхватывает её в течение ~10с и пишет `last_run`.
- **Транзакционный сон**: изменения стейджатся в `sleep_transaction_staging` → атомарный commit или rollback; состояние переживает рестарт через wall-clock deadline в БД.
- **Двухстадийный LLM ночью**: генерация (t=0.3) → верификация (t=0.1) на одном `night_llm`.
- **Токен-аварный контекст**: подсчёт при вставке (tiktoken), сжатие чанками по ~5K при 30K.
- **Двойной эмбеддинг**: автоопределение Ollama (`:11434`/`ollama` в хосте → `/api/embed`) vs OpenAI-совместимый, взаимный fallback.
- **Файловые промпты**: весь текст персоны — в `core/llm/prompts/*.md`, код только склеивает.
- **TEXT-идентификаторы**: `users/chats/chunks/memories` на UUID-строках, не INTEGER.
- **Секреты не покидают API**: ключи маскируются (`abcd1234...wxyz`), значения с `...` не перезаписываются.
