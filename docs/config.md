# Система конфигурации

Mila использует **два слоя конфигурации**:

1. **Статичный** — `config.py` (pydantic-settings), читается из `.env`.
2. **Динамический** — `RuntimeConfig` (`Mila_observatory/runtime.py`), хранится в `./runtime_config.json`, редактируется через API без перезапуска.

Приоритет:

```
runtime_config.json (значение не null)  →  побеждает  →  config.py (.env)
```

`null` в runtime означает «используй значение из `.env`».

## 1. Статичная конфигурация (`config.py`)

Класс `Settings(BaseSettings)`, `env_file=".env"`, `extra="allow"` (лишние
переменные не ломают старт и доступны runtime-слою).

### Telegram / TDLib

| Поле | По умолчанию | Описание |
|------|--------------|----------|
| `API_ID` | обязателен | `my.telegram.org/apps` |
| `API_HASH` | обязателен | |
| `PHONE_NUMBER` | `""` | Подсказка для auth; можно не указывать |
| `DEVICE_MODEL` | `"PC 64bit"` | |
| `SYSTEM_VERSION` | `"Windows 11"` | |
| `APP_VERSION` | `"5.0.1"` | |
| `TD_FILES_DIRECTORY` | `"data/tdlib"` | База TDLib + скачанные файлы |
| `TD_DATABASE_ENCRYPTION_KEY` | `"mila-tdlib-key-change-me"` | Смена ключа делает существующую сессию нечитаемой |
| `TD_VERBOSITY` | `2` | |

### LLM (день)

| Поле | По умолчанию |
|------|--------------|
| `LLM_API_BASE` | обязателен |
| `LLM_API_KEY` | для своего API, при использовании подписки может быть пустым |
| `NIGHT_LLM_API_KEY` | пусто = `LLM_API_KEY` |
| `MAIN_LLM_MODEL` | обязателен |
| `MAIN_LLM_MAX_TOKENS` | `2048` |
| `MAIN_LLM_TEMPERATURE` | `0.7` |

### Подписка ChatGPT

Подключается [в разделе «Модели»](observatory.md#подключение-подписки-chatgpt).
В `llm`, `night_llm` и настройках каждого медиа-анализатора поле `provider`
принимает `api` (обычный API, по умолчанию) или `chatgpt`. Поле `model` хранит
идентификатор выбранной модели. Необязательное `fallback_id` ссылается на запись
в `saved_models`. Пустая строка отключает резерв.

Данные OAuth хранятся отдельно в каталоге `chatgpt` рядом с `SQLITE_PATH`
(по умолчанию `data/chatgpt/accounts.json`). Оба процесса должны видеть его
и иметь доступ на запись от одного системного пользователя. В Docker этот
путь входит в общий том данных. Файл содержит секреты, не публикуйте его.
Токены не нужно переносить в переменные окружения или настройки моделей.

### Модель оценки отношений

`DECISION_MODEL` и `DECISION_API_KEY` включают ночную оценку диалогов. `DECISION_API_BASE` указывает базовый URL Decisions API, по умолчанию `https://openrouter.ai/api/alpha`. Клиент добавляет путь `/decisions`. Модель и адрес можно переопределить в карточке Decision-модели. При пустом ключе или модели новые реплики остаются в локальной очереди до настройки подключения.

Та же Decision-модель ищет смысловые повторы при ночном извлечении фактов.
При частичном совпадении и при ручной ревизии в Observatory используется
настроенная ночная LLM.

### LLM реорганизации дневника

`DIARY_LLM_MODEL` — необязательный ID модели Chat Completions на
`LLM_API_BASE`. По умолчанию используется настроенная ночная LLM. Разбор
выполняется отдельным запросом каждый час при наличии новых записей
и перед ночным анализом. Подробности в [описании дневника](diary.md).

### Анализ медиа

`MEDIA_ANALYZERS` принимает JSON-массив. У каждой модели должны быть постоянный `id`, имя `model` и список `kinds` с уникальными типами. Доступны `photo`, `video`, `video_note`, `voice`, `audio`, `animation`, `sticker` и `document`. Можно указать `api_base`, `api_key`, `temperature`, `max_tokens`, `reasoning_effort` и `extra_body`. Пример есть в `.env.example`.

Настройки анализаторов, сохранённые в Observatory, имеют приоритет. Модели из окружения автоматически появляются для свободных типов. Прежние `MEDIA_LLM_*`, `MEDIA_VISUAL_*`, `MEDIA_AUDIO_*` и их значения в runtime используются для совместимости. Если адрес нового анализатора пуст, используется `LLM_API_BASE`. Если его ключ пуст, используются `MEDIA_LLM_API_KEY`, затем `LLM_API_KEY`. `llm.native_media` управляет прямой отправкой вложений основной модели. По умолчанию включены фото и голосовые.

### Эмбеддинги

| Поле | По умолчанию |
|------|--------------|
| `EMBED_API_BASE` | обязателен |
| `EMBED_API_KEY` | обязателен (может быть пустым для Ollama) |
| `EMBED_MODEL` | обязателен |
| `EMBED_DIM` | `384` (должна совпадать с моделью) |

### FAISS / память / реранкер

| Поле | По умолчанию |
|------|--------------|
| `FAISS_TEXT_PATH` | `data/faiss_text.index` (memories) |
| `FAISS_CHUNK_PATH` | `data/faiss_chunks.index` (chunks) |
| `FAISS_IMAGE_PATH` | `data/faiss_image.index` (резерв, не используется) |
| `FAISS_SAVE_INTERVAL_MIN` | `10` |
| `MEMORY_REINDEX_INTERVAL_SEC` | `120` (очередь `faiss_id IS NULL`) |
| `MEMORY_REINDEX_BATCH` | `200` |
| `RERANKER_MODEL_PATH` | `models/rerankers/BGE-Reranker-v2-m3` |
| `RERANKER_THRESHOLD` | `0.6` |
| `DECAY_LAMBDA` | `0.01` (сидирует runtime) |
| `FORGET_THRESHOLD` | `0.3` (сидирует runtime) |

Относительные пути `FAISS_TEXT_PATH` и `FAISS_CHUNK_PATH` отсчитываются от каталога `config.py`.
Бот и Observatory открывают одни и те же индексы при запуске из разных каталогов.

### Данные и контекст

| Поле | По умолчанию | Описание |
|------|--------------|----------|
| `SQLITE_PATH` | `data/mila.db` | |
| `PHOTOS_DIR` | `data/photos` | Legacy-каталог |
| `MEDIA_DIR` | `data/media` | Локальный кэш медиа |
| `MAX_MEDIA_MB` | `20` | Лимит скачивания одного файла |
| `DAILY_REPORTS` | `data/daily reports` | Относительно корня проекта. Путь с пробелом нужно квотировать |
| `MAX_CONTEXT_TOKENS` | `40000` | Единый бюджет: полный разговорный запрос (system + сообщения + инструменты + резерв ответа), выборка истории и порог дневного сжатия. Сидирует `pipeline.max_context_tokens`; меньший runtime-предел соблюдается. Старый `CONTEXT_MAX_TOKENS` принимается только как совместимый алиас, каноническое имя при конфликте в .env важнее. Для модели с меньшим окном явно уменьши этот лимит. |
| `MAX_STM_MESSAGES` | `30` | Лимит `get_context()` по умолчанию |
| `SIMILARITY_THRESHOLD_IMAGE` | `0.85` | Legacy |
| `MAIN_LLM_THOUGHT_SENTENCES` | `3` | Legacy |
| `LOG_DIR` | `logs` | Pipeline- и diary-логи. Относительно корня проекта |
| `CONTEXT_DB_PATH` | `data/context_buffer.db` | |
| `CONTEXT_SUMMARIZE_CHUNK_TOKENS` | `5000` | Сколько сжимать за раз |
| `CONTEXT_MAX_MESSAGES` | `40` | Legacy |
| `CONTEXT_SUMMARIZE_CHUNK` | `20` | Legacy |
| `LOCAL_TIMEZONE` | `""` | Часовой пояс Милы в формате IANA, например `Asia/Yekaterinburg` |

Промпты, дневник, часы State Agent, расписание сна, время логов и панель
используют этот пояс. При пустом или неизвестном имени берутся правила ОС
для отображаемой даты, включая переходы на летнее и зимнее время.

### Observatory

| Поле | По умолчанию | Описание |
|------|--------------|----------|
| `OBSERVATORY_USERNAME` | `admin` | Basic Auth |
| `OBSERVATORY_PASSWORD` | `""` | Пусто = auth выключен |
| `OBSERVATORY_HOST` | `127.0.0.1` | Адрес прослушивания при прямом запуске; читается только из `.env` |
| `OBSERVATORY_PORT` | `8080` | Порт; читается только из `.env` (не из runtime config) |

В Docker `OBSERVATORY_HOST` перекрывается compose-переменной
`OBSERVATORY_BIND_HOST` (по умолчанию `0.0.0.0`), а публикация на хосте
задаётся `OBSERVATORY_PUBLISH_HOST` (по умолчанию `127.0.0.1`). Подробнее —
[docker.md](docker.md).

### Сообщения / typing

| Поле | По умолчанию | Описание |
|------|--------------|----------|
| `MESSAGE_DEBOUNCE_SECONDS` | `2.0` | Legacy: wake-on-every игнорирует окно тишины |
| `ENABLE_TYPING_WAIT` | `true` | Мастер-выключатель typing-логики |
| `TYPING_WAIT_MAX_SECONDS` | `8.0` | Верхняя граница ожидания печати |
| `TYPING_FRESHNESS_SECONDS` | `6.0` | Сколько typing-событие считается свежим |
| `TYPING_POLL_INTERVAL` | `0.5` | Шаг опроса |
| `TYPING_GRACE_SECONDS` | `2.0` | Ожидание сообщения после конца печати |
| `TYPING_ABORT_GENERATION` | `true` | Отменять генерацию/отправку при печати |

### Presence: авто-выход из диалога

| Поле | По умолчанию | Описание |
|------|--------------|----------|
| `DIALOG_IDLE_TIMEOUT_SECONDS` | `300.0` | 5 минут тишины в focus-чате → rest |
| `DIALOG_IDLE_CHECK_INTERVAL_SECONDS` | `30.0` | Период проверки watcher-а |

### Локальные модели (задел)

`CLIP_MODEL_PATH`, `MOONDREAM_MODEL_PATH` — в текущем коде не используются.

### Использование

```python
from config import settings
settings.LLM_API_BASE
```

`normalize_api_base(url)` достраивает `/v1`, если его нет (LM Studio);
OpenRouter с `/v1` не меняется.

## 2. Динамическая конфигурация (`RuntimeConfig`)

**Файл:** `Mila_observatory/runtime.py`
**Хранилище:** `./runtime_config.json` в корне проекта (не в `data/`), gitignored.

При старте `RuntimeConfig` загружает JSON, затем `_seed_from_settings()` заполняет
оставшиеся `None` из `.env`. `night_llm.model/api_base` наследуются от
`llm.*`; `night_llm.temperature/max_tokens` по умолчанию `0.3/4096`.

Ключи основной, ночной, медиа- и Decision-моделей загружаются из окружения. Старые поля ключей игнорируются при чтении runtime config и при попытке записи через `set()` или `update()`.

### Актуальная структура

```json
{
  "llm": {
    "model": "...",
    "api_base": "https://openrouter.ai/api/v1",
    "temperature": 0.8,
    "max_tokens": 2048,
    "top_p": null,
    "frequency_penalty": null,
    "presence_penalty": null,
    "tool_choice": "auto",
    "reasoning_effort": "none",
    "extra_body": {}
  },
  "night_llm": {
    "model": "...",
    "api_base": "...",
    "temperature": 0.3,
    "max_tokens": 4096,
    "tool_choice": "required",
    "reasoning_effort": "none",
    "extra_body": {}
  },
  "tools": {
    "search_memory": true,
    "send_message": true,
    "silence": true,
    "write_diary": true,
    "update_diary": true,
    "presence": true,
    "peek_recent": true
  },
  "diary": { "save_processed": false },
  "persona": {
    "custom_text": "",
    "parameters": {
      "empathy": 0.8,
      "humor": 0.6,
      "formality": 0.2,
      "creativity": 0.7
    }
  },
  "pipeline": {
    "max_context_tokens": 40000,
    "max_think_iterations": 7,
    "decay_lambda": 0.01,
    "forget_threshold": 0.3,
    "similarity_threshold": 0.85
  },
  "sleep": {
    "start_hour": null,
    "start_minute": 0,
    "end_hour": null,
    "end_minute": 0,
    "forced_awake": false
  },
  "proactive": {
    "enabled": true,
    "idle_minutes": 27,
    "check_interval_seconds": 60,
    "sleep_minutes": 480,
    "cooldown_minutes": 27,
    "max_chats": 20,
    "default_peek_limit": 10,
    "command": {
      "run_now": false,
      "dry_run": false,
      "force_action": null,
      "needs_override": {},
      "requested_at": null
    },
    "last_run": null
  },
  "system": {
    "log_level": "INFO"
  },
  "_meta": {
    "version": 1,
    "last_updated": "...",
    "updated_by": "observatory"
  }
}
```

### Важные замечания

- **`llm.tool_choice`**: пайплайн всегда использует `auto`; `required` из runtime
  принудительно переопределяется (direct-tools схема). Значение хранится и
  отображается в Observatory, но не меняет поведение main-пайплайна.
- **`night_llm.tool_choice`** реально используется ночными процессами.
- **`llm.reasoning_effort` / `night_llm.reasoning_effort`** — «think effort»
  (`none/minimal/low/medium/high/xhigh/max`), по умолчанию `none` (модель не
  размышляет). Значение отправляется в каждом запросе. Транспорт выбирается по
  `api_base`: OpenRouter получает `extra_body.reasoning.effort`, остальные —
  плоский `reasoning_effort`. `extra_body` (JSON-объект) добавляет
  провайдерские поля (например `chat_template_kwargs` для llama.cpp) и
  объединяется с reasoning-настройкой. UI — `/model`.
- **`pipeline.max_think_iterations`** читается на каждом запуске (по умолчанию 7);
  константа `MAX_THINK_ITERATIONS = 7` — fallback.
- **`persona.parameters.*`** хранятся и редактируются, но в system prompt
  **не инжектятся**. Текст персоны собирается из `core/llm/prompts/*/*.md`.
- **`proactive.command`** — одноразовая команда от Observatory к bot-процессу;
  bot сбрасывает `run_now`, выполняет и пишет `proactive.last_run`.
- **`sleep.start_hour/end_hour`** и **`sleep.start_minute/end_minute`** задают
  ежедневное расписание в местном времени Милы. Если любой час равен `null`,
  автосон выключен. `forced_awake = true` запрещает и ручной сон.
- **`needs.manual`** хранит уровни потребностей, сохранённые через Observatory.
  Число от 0 до 1 задаёт уровень, `null` включает автоматический расчёт.
- **`diary.save_processed`** больше не управляет резервным копированием: дневник
  всегда сохраняется в `logs/diary_logs/` перед очисткой.

### Синхронизация между контейнерами

`bot` и `observatory` — разные процессы со своими in-memory копиями. Мост — JSON-файл:

- каждый `get()`/`get_all()`/`set()`/`update()` вызывает `_maybe_auto_reload()` и
  перечитывает файл при изменении `mtime`;
- писатели используют общую файловую блокировку при чтении и обновлении. Новый JSON
  сохраняется во временный файл рядом с конфигом и атомарно заменяет его;
- значения в памяти публикуются после замены. При ошибке записи API возвращает HTTP 500,
  а предыдущие значения и метаданные сохраняются;
- `get_all()` содержит секреты, для API используется `get_public_copy()` с маскировкой.

### API для работы с конфигом

| Метод | Описание |
|-------|----------|
| `runtime_config.get(key)` | Dot-notation: `"llm.model"`, `"tools.search_memory"` |
| `runtime_config.set(key, value)` | Установить значение |
| `runtime_config.update(updates, prefix)` | Глубокий merge |
| `runtime_config.get_all()` | Полный конфиг (с секретами) |
| `runtime_config.get_public_copy()` | Копия с маскированными ключами |
| `runtime_config.reload()` | Перезагрузить с диска |

### Эндпоинты API

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/config` | Полный runtime config (секреты маскированы) |
| PUT | `/api/config` | Merge; значения-маски с `...` игнорируются |
| POST | `/api/config/reload` | Перезагрузка с диска |
| GET | `/api/runtime-state` | Config + путь/наличие файла в `_live` |

### Маскировка секретов

`Mila_observatory/auth.py`:

- `mask_secret("sk-or-v1-abcdef...wxyz")` → `sk-or-v1...wxyz`;
- `should_keep_existing(value)` — `True`, если в строке есть `...`;
- `strip_masked_secrets(updates)` выкидывает такие значения перед записью;
- `mask_secrets_inplace()` оставлен как защита на случай старых данных, но
  API-ключи в runtime config больше не хранятся (только `.env`).

В тестах `MILA_LOAD_DOTENV=0` отключает и поиск файла через python-dotenv, и источник `env_file` у Settings. Тестовый процесс использует временные пути и синтетические настройки.

## Файл `.env`

```ini
API_ID=12345
API_HASH=abc123
PHONE_NUMBER=+79001234567

LLM_API_BASE=http://127.0.0.1:1234
LLM_API_KEY=sk-...
MAIN_LLM_MODEL=llama3
# опционально: отдельный ключ для ночного LLM (иначе LLM_API_KEY)
# NIGHT_LLM_API_KEY=

EMBED_API_BASE=http://127.0.0.1:11434
EMBED_API_KEY=
EMBED_MODEL=nomic-embed-text

# Observatory (порт/хост — только из .env; по умолчанию 127.0.0.1:8080)
OBSERVATORY_USERNAME=admin
OBSERVATORY_PASSWORD=
# Docker:
# OBSERVATORY_PORT=8080
# OBSERVATORY_PUBLISH_HOST=127.0.0.1
# OBSERVATORY_BIND_HOST=0.0.0.0
# Прямой запуск без Docker:
# OBSERVATORY_HOST=127.0.0.1

# Presence
DIALOG_IDLE_TIMEOUT_SECONDS=300
DIALOG_IDLE_CHECK_INTERVAL_SECONDS=30
```

Полный список — `.env.example`. `NIGHT_LLM_API_KEY` — единственная рабочая
переменная из `NIGHT_LLM_*` (ключ ночного LLM, fallback на `LLM_API_KEY`);
остальные `NIGHT_LLM_*` в `.env.example` носят справочный характер: рабочие
ночные настройки живут в `runtime_config.json` (`night_llm.*`).

## Где применяется runtime config

| Модуль | Что читает |
|--------|------------|
| `Mila_observatory/llm_manager.py` | `llm.*`, `night_llm.*` |
| `core/pipeline.py` | `llm.tool_choice` (переопределяет в auto), `pipeline.max_think_iterations` |
| `core/tools/executor.py` | `tools.*`, `proactive.default_peek_limit/max_chats`, `presence_state` |
| `core/llm/persona.py` | `persona.custom_text` (полностью заменяет статику) |
| `core/proactive.py` | `proactive.*` |
| `core/sleep/manager.py` | `sleep.*` |
| `core/sleep/processes.py` | `night_llm.*` |
| `core/presence.py` | только `config.py` (`DIALOG_IDLE_*`) |
| `Mila_observatory/server.py` | ничего из runtime: хост/порт только из `.env` (`OBSERVATORY_HOST`/`OBSERVATORY_PORT`); в Docker `OBSERVATORY_HOST` задаёт compose из `OBSERVATORY_BIND_HOST` |

## Доступ к группам

Общий режим `groups.mode` и настройка конкретного чата применяются вместе.
Если хотя бы один выключен, обработка прекращается до сохранения данных.
`shadow` ограничивает даже активную группу теневой оценкой. Для участия
оба режима должны быть `active`. Список тем точный, `"0"` обозначает группу
без форума. Разрешение на сетевые вызовы модели требует одновременно
`groups.external` и указания назначения в `providers` группы. Инициатива
изначально выключена. Mute разрешает только локальную ленту и состав.

Общие настройки публикуются через отдельный метод RuntimeConfig. Разрешения
группы находятся в `group_access` в основной БД. Изменение любой из двух
версий отзывает старые операции даже при повторном включении того же режима.
Ошибочная или недоступная конфигурация закрывает путь к группе.
