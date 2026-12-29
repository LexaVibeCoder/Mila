# Базы данных

Mila использует два SQLite-файла и FAISS-индекс.

## 1. `mila.db` (основная БД)

**Файл:** `data/mila.db` (`SQLITE_PATH`).

Управляется `core/db.py` (`init_db()`), плюс ленивые таблицы:
`presence_state` (`core/presence.py`), `mila_memory_chunks`
(`core/memory/eternal.py`), таблицы сна (`core/sleep/state.py`),
`user_attitude_history` (`Mila_observatory/api/users.py`).

> Идентификаторы в БД хранятся как **TEXT**, не INTEGER: у сообщений и памяти
> это UUID, у чатов и пользователей Telegram — строковое представление ID.
> `init_db()` идемпотентен; миграции — ad-hoc `ALTER TABLE` и создание таблиц.

`get_conn()` включает:

```sql
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=30000;
PRAGMA foreign_keys=ON;
```

`timeout=30` в `sqlite3.connect` — bot и Observatory не падают на
«database is locked».

### users

```sql
CREATE TABLE users (
    user_id TEXT PRIMARY KEY,
    user_name TEXT,
    preferred_name TEXT,
    relationship_type TEXT DEFAULT 'auto',
    sentiment REAL DEFAULT 0.0,
    appearance_description TEXT
);
```

`id` — это `user_id`; полей `is_bot/language_code/created_at/updated_at` нет.

### bot_identity

```sql
CREATE TABLE bot_identity (
    key TEXT PRIMARY KEY,
    value TEXT
);
```

Служебная key-value таблица. `core/bot.py` после `getMe()` пишет сюда
`telegram_user_id` — id самого аккаунта Милы. По нему Observatory отличает
исходящие сообщения Милы (`chunks.user_id`) от её собеседников и не показывает
карточку Милы в списке пользователей. До первого перезапуска бота
`get_bot_user_id()` использует best-effort fallback по `chunks`.

### chats

```sql
CREATE TABLE chats (
    chat_id TEXT PRIMARY KEY,
    chat_name TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);
```

`chat_name` обновляется при получении нового достоверного имени; временные
заглушки `Unknown` и `Личный чат` не перезаписывают известное имя.

### chat_aliases

```sql
CREATE TABLE chat_aliases (
    alias TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL UNIQUE
);
```

Это постоянное соответствие между понятным LLM алиасом и внутренним ID чата.
Например, `алекс`, `алекс-2`. Алиас создаётся из имени при первом появлении
чата: Unicode-нормализация, строчные буквы, разделители — дефисы; длина основы
до 32 символов. Для пустого имени используется `чат`, для чисто числового —
префикс `чат-`. Занятые имена получают суффиксы `-2`, `-3` и т. д.

Алиас не меняется при переименовании. Таблица намеренно не имеет внешнего ключа:
при удалении чата его алиас остаётся зарезервированным и не достанется другому.
При очередном `init_db()` таблица добавляется в старую БД, отсутствующие алиасы
выдаются существующим чатам по `created_at, chat_id`; сами чаты, сообщения и ID
не изменяются. Каждое назначение атомарно, в отдельной короткой транзакции;
повторный запуск безопасен. Новые чаты получают алиас при сохранении.

### chat_members

```sql
CREATE TABLE chat_members (
    chat_id TEXT,
    user_id TEXT,
    role TEXT DEFAULT 'user',
    PRIMARY KEY (chat_id, user_id),
    FOREIGN KEY(chat_id) REFERENCES chats(chat_id),
    FOREIGN KEY(user_id) REFERENCES users(user_id)
);
```

### chunks (все сообщения)

```sql
CREATE TABLE chunks (
    chunk_id TEXT PRIMARY KEY,      -- uuid4
    chat_id TEXT NOT NULL,
    user_id TEXT,
    content TEXT,                   -- "" у молчаливых ответов; плейсхолдер у медиа
    llm_full_response TEXT,         -- полный thoughts/ответ LLM
    type TEXT DEFAULT 'raw',        -- 'raw' либо восстановленный 'archive_context'
    faiss_id INTEGER,               -- id в faiss_chunks.index (NULL = очередь)
    token_count INTEGER,            -- обычно 0
    time_start TEXT,                -- UTC isoformat
    time_end TEXT,                  -- не заполняется
    kind TEXT DEFAULT 'text',       -- text | photo | voice | silence | ...
    media_path TEXT                 -- путь к файлу в data/media
);
```

`kind`/`media_path` добавляются миграцией `_migrate_multimedia()`.

### message_archive

Метаданные архивной записи ссылаются на `chunks.chunk_id`. Поле `role`
различает реплики собеседника и аккаунта Милы. Уникальность пары
`(chat_id, telegram_message_id)` защищает от повторной доставки обновлений.
Для восстановленных строк рабочего буфера используется отдельная уникальная
пара `(chat_id, context_entry_id)`. Подробнее — [память](memory.md#архив-сообщений).

### memories

```sql
CREATE TABLE memories (
    mem_id TEXT PRIMARY KEY,        -- uuid4
    user_id TEXT NOT NULL,
    faiss_id INTEGER,               -- id в faiss_text.index (NULL = очередь)
    type TEXT DEFAULT 'fact',
    tag TEXT,                       -- JSON (поле tag, не tags)
    content TEXT,
    importance REAL DEFAULT 0.5,
    confidence_source TEXT DEFAULT 'llm_extraction',
    confidence_verified INTEGER DEFAULT 0,
    last_accessed_at TEXT,
    time TEXT DEFAULT (datetime('now')),
    source_chat_id TEXT,
    source_message_id TEXT,
    FOREIGN KEY(user_id) REFERENCES users(user_id)
);
```

В живом диалоге поиск охватывает факты всех собеседников. Поле `user_id` указывает, к кому относится факт (см. [memory.md](memory.md)).

### user_portraits

Одна строка на собеседника. `user_id` — внешний ключ на `users`. `items_json` содержит упорядоченные пункты портрета, сроки актуальности, контрольные суммы исходных фактов и отметки ручных пунктов. `inputs_json` хранит отметки обработанных фактов, сводки, реплик и оценки отношений для следующего сна. `updated_at` показывает время сохранения правки и служит ревизией для проверки параллельных обновлений. Ночная генерация публикуется при коммите сна, изменения из Observatory сохраняются сразу.

### media_assets

Связывает медиа с `chunks.chunk_id`. `message_id` и `file_id` используются для повторного скачивания. `media_key` совпадает у всех элементов фотоальбома и служит ID инструмента. `description` содержит текст анализа, `retired` обозначает переход в текстовый режим, а `retry_at` и `failures` позволяют продолжать фоновые попытки после перезапуска. `local_path` и `cached_at` относятся к семидневному кэшу. Подпись в `chunks.content` сохраняется отдельно.

### media_logs

```sql
CREATE TABLE media_logs (
    media_id TEXT PRIMARY KEY,
    chat_id TEXT,
    user_id TEXT,
    timestamp TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    file_path TEXT,                 -- NULL после detach/удаления файла
    vlm_description TEXT,
    detached_at TEXT,               -- миграция: когда путь был очищен
    FOREIGN KEY(chat_id) REFERENCES chats(chat_id),
    FOREIGN KEY(user_id) REFERENCES users(user_id)
);
```

Таблица сохраняется для совместимости со старым хранилищем фото и голосовых. При ночной
суммаризации `detach_media_by_chunk_ids()` очищает `chunks.media_path` и
`media_logs.file_path`, выставляет `detached_at`, чтобы не оставалось путей к
удалённым файлам. Сами файлы до commit не удаляются, а переносятся в
`data/media/quarantine/{session_id}/`; rollback возвращает их и
`restore_detached_media()` восстанавливает ссылки, commit удаляет quarantine.

Новые значения `media_logs.timestamp` записываются с явным смещением `+00:00`,
в том числе в старых БД. Исторические метки SQLite без смещения означают UTC.

### pending_llm_alerts

В таблице хранятся `id` и `detail` ожидающих доставки фоновых ошибок LLM.
Бот читает очередь по возрастанию ID и удаляет строку после успешной отправки в «Избранное».

### presence_state

```sql
CREATE TABLE presence_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    state TEXT NOT NULL DEFAULT 'rest',  -- rest | dialog | working | sleep
    focus_chat_id TEXT,
    focus_user_name TEXT,
    note TEXT DEFAULT '',
    updated_at TEXT
);
```

Одна строка `id=1`, создаётся лениво. Сон как цикл принадлежит `sleep_state`;
здесь только намерение/локация.

### action_journal (глобальный журнал действий)

Создаётся лениво `core/action_journal.py::_ensure_table()`:

```sql
CREATE TABLE action_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,          -- UTC ISO
    kind TEXT NOT NULL,                -- state | wake | send_message
    state TEXT,                        -- rest | dialog | working | sleep
    prev_state TEXT,
    chat_id TEXT,
    chat_name TEXT,
    chat_alias TEXT,
    prev_chat_id TEXT,
    prev_chat_name TEXT,
    prev_chat_alias TEXT,
    prev_duration_seconds REAL,
    note TEXT DEFAULT '',
    text TEXT DEFAULT '',
    meta TEXT DEFAULT '',              -- JSON: speech, duration_minutes, duration_seconds
    generation INTEGER,               -- уникальный переход
    topic_id TEXT,
    prev_topic_id TEXT,
    message_id TEXT                   -- подтверждённый ID исходящей реплики
);
```

Индекс `idx_action_journal_created` ускоряет выборку «с локальной полуночи».
Журнал содержит подтверждённые состояния и отправки без текста. Старые столбцы имени/заметки не используются в проекции. `private_activity_pending` временно связывает собственный исходящий pending ID с его точным TDLib ACK; `group_sends` и старые `group_visits` используются как канонические источники. В системный блок `<self_activity>` попадает до `JOURNAL_MAX_LINES = 30` строк. Подробности — [action-journal.md](action-journal.md).

### user_attitude_history

Создаётся при инициализации основной базы.

```sql
CREATE TABLE user_attitude_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    sentiment REAL DEFAULT 0.0,
    relationship_type TEXT,
    changed_by TEXT DEFAULT 'manual',
    created_at TEXT DEFAULT (datetime('now'))
);
```

История графика хранит источник изменения в `changed_by`. Значения `manual`, `sleep` и `decay` соответствуют ручной правке, оценке нового диалога и затуханию. Профиль и точка истории записываются вместе.

### Очередь оценки отношений

`relationship_pending(id, chat_id, chunk_id)` содержит ссылки на новые реплики. Триггер начинает наполнять очередь после обновления. В `relationship_progress(user_id, assessed_day, decay_through)` хранятся последняя обработанная ночь и конец учтённого периода затухания. Обе таблицы обновляются при коммите сна.

### mila_memory_chunks (автобиографическая память)

Создаётся лениво `core/memory/eternal.py::_ensure_table()`:

```sql
CREATE TABLE mila_memory_chunks (
    chunk_id TEXT PRIMARY KEY,      -- uuid4
    title TEXT NOT NULL,
    content_md TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    version INTEGER DEFAULT 1,
    is_active INTEGER DEFAULT 1,
    importance REAL DEFAULT 0.5
);
```

### Таблицы сна

Создаются `core/sleep/state.py::_ensure_sleep_tables()`:

```sql
CREATE TABLE sleep_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    state TEXT NOT NULL DEFAULT 'awake',  -- awake|sleeping|committing|sleep_error
    session_id TEXT,
    current_stage TEXT DEFAULT 'idle',
    progress_pct REAL DEFAULT 0.0,
    started_at TEXT,
    scheduled_end_at TEXT,
    completed_at TEXT,
    triggered_by TEXT DEFAULT 'manual',
    error_message TEXT,
    version INTEGER DEFAULT 1
);

CREATE TABLE sleep_message_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    content TEXT NOT NULL,
    received_at TEXT DEFAULT (datetime('now')),
    processed INTEGER DEFAULT 0
);

CREATE TABLE sleep_transaction_staging (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    operation_type TEXT NOT NULL,  -- insert|update|delete
    target_table TEXT NOT NULL,    -- mila_memory_chunks | memories | users | context_buffer.chat_... | diary_entries
    target_id TEXT,
    payload TEXT NOT NULL,         -- JSON с данными операции (для diary_entries — rows снимка дневника)
    created_at TEXT DEFAULT (datetime('now')),
    applied INTEGER DEFAULT 0
);

CREATE TABLE sleep_dialog_summary_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    summary_text TEXT,
    messages_removed INTEGER DEFAULT 0,  -- реальный rowcount удаления, не слова модели
    rolled_back INTEGER DEFAULT 0,       -- 1 после rollback сессии (строка остаётся для диагностики)
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
```

У новых строк журнала сводок `created_at` содержит момент создания в UTC.
Период в `summary_text` состоит из локальных дат исходных сообщений.

## 2. `context_buffer.db` (буфер контекста)

**Файл:** `data/context_buffer.db` (`CONTEXT_DB_PATH`).

Управляется `core/context/buffer.py` и `core/diary/manager.py`.

### Таблицы чатов

Для каждого чата — отдельная таблица (имя санитизируется):

```sql
CREATE TABLE [chat_{chat_id}] (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    type TEXT NOT NULL CHECK(type IN ('message', 'summary')),
    source_chunk_id TEXT,       -- chunks.chunk_id (TEXT) или NULL
    token_count INTEGER DEFAULT 0,
    role TEXT NOT NULL DEFAULT '',  -- 'user' | 'assistant' | ''
    kind TEXT DEFAULT 'text',
    created_at TEXT DEFAULT (datetime('now'))  -- UTC (message и summary), см. context-buffer.md
);
```

### diary_entries

```sql
CREATE TABLE diary_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_number INTEGER NOT NULL,
    content_md TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'day_entries',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
```

### test_chat_sessions / test_chat_messages / test_chat_diary

Изолированное хранилище Observatory Test Chat (`core/test_chat/store.py`).
Намеренно **не** называется `chat_*`, чтобы код буфера/сна не принимал тестовые
диалоги за реальные чаты. Удаление сессии удаляет сообщения и дневник только
этой сессии.

```sql
CREATE TABLE test_chat_sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL UNIQUE,     -- синтетический numeric id
    user_id TEXT NOT NULL,            -- test-user:<slug имени>
    user_name TEXT NOT NULL DEFAULT '',-- имя собеседника в промпте
    state TEXT NOT NULL DEFAULT 'dialog', -- dialog | rest | working
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE test_chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,               -- 'user' | 'assistant'
    kind TEXT NOT NULL DEFAULT 'text',-- text | bubble | silence | error
    content TEXT NOT NULL DEFAULT '',
    debug_json TEXT,                  -- system prompt/tools/timing
    created_at TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES test_chat_sessions(session_id)
);

CREATE TABLE test_chat_diary (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    entry_number INTEGER NOT NULL,
    content_md TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'day_entries',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES test_chat_sessions(session_id)
);
```

`user_id` и алиас (`<slug>` имени) вычисляются в `store.user_id_for_name()` /
`store.alias_for_name()`; смена `user_name` переключает идентичность памяти.

## 3. FAISS индексы

**Файлы:**

- `data/faiss_text.index` (`FAISS_TEXT_PATH`) — `memories`, id = `memories.faiss_id`;
- `data/faiss_chunks.index` (`FAISS_CHUNK_PATH`) — `chunks`, id = `chunks.faiss_id`;
- `faiss_image.index` зарезервирован, не используется.

Раздельные файлы не дают id из `chunks` совпасть с id `memories` (иначе
`search_memory` мог бы вернуть чужой чанк вместо факта).

- бинарный `IndexIDMap(IndexFlatL2)`, размерность `EMBED_DIM` (по умолчанию
  **384**, не 768);
- запись идёт через `core/memory/indexer.py` (`MemoryIndexer`): INSERT →
  embedding → `add_new()` → `UPDATE faiss_id`;
- `faiss_id IS NULL` = очередь переиндексации; её разбирает бот
  (`MEMORY_REINDEX_INTERVAL_SEC`) и `POST /api/memory/rebuild-faiss`;
- `save()` атомарен (`.tmp` + `os.replace`) и выполняется под межпроцессным
  `flock`; пишется и пустой индекс (удаление последней памяти);
- повреждённый индекс при старте переименовывается в `.corrupt-<ts>`;
- `search()` перечитывает файл при изменении mtime/size — бот видит память,
  созданную в Observatory, без перезапуска;
- автосейв каждые `FAISS_SAVE_INTERVAL_MIN` минут и при `bot.stop()`;
- `GET /api/memory/health` сверяет `index.ntotal` с числом индексируемых строк.

### Индексы SQLite

`idx_memories_faiss` гарантирует уникальность каждого заполненного `faiss_id`.
При запуске на старой БД `init_db()` в одной транзакции сбрасывает в `NULL` все
ссылки на вектор, общий для нескольких фактов, и создаёт уникальный индекс
вместо обычного. Факты сохраняются. Очередь переиндексации построит для каждого
свой вектор. Уникальные ссылки сохраняют свои номера.

Для `chunks` создаётся `idx_chunks_faiss`. На старой БД с повторяющимися
идентификаторами чанков допускается обычный индекс.

## Связи

```
memories.faiss_id              ──→ faiss_text.index id
chunks.faiss_id                ──→ faiss_chunks.index id
chunks.chunk_id (TEXT UUID)     ──→ context_buffer.chat_*.source_chunk_id
chunks.media_path               ──→ файл в data/media
memories.user_id                ──→ users.user_id
chunks.chat_id                  ──→ chats.chat_id
chunks.user_id                  ──→ users.user_id
user_attitude_history.user_id   ──→ users.user_id
action_journal.chat_id          ──→ chats.chat_id (алиас вычисляется при чтении, без FK)
sleep_message_queue.session_id  ──→ sleep_state.session_id
sleep_transaction_staging.session_id ──→ sleep_state.session_id
```

У чанков ключ `chunk_id` (TEXT); `chunks.faiss_id` ведёт в отдельный
`faiss_chunks.index`, а `memories.faiss_id` — в `faiss_text.index`.

## Инициализация

```python
from core.db import init_db
init_db()  # users/chats/chat_members/chunks/memories/media_logs
```

Остальное создаётся лениво:

- таблицы чатов — `ensure_chat_table()`;
- `diary_entries` — `_ensure_diary_table()`;
- `mila_memory_chunks` — `_ensure_table()`;
- `presence_state` — `_ensure_table()` при первом обращении;
- `action_journal` — `_ensure_table()` при первом чтении/записи;
- сон — `_ensure_sleep_tables()`;
- `user_attitude_history` — при первом изменении отношения / запросе истории;
- `test_chat_sessions` / `test_chat_messages` / `test_chat_diary` —
  `core/test_chat/store._connect()`.

## Идентичность групп и тем

Старые чаты сохраняют прежний путь обработки (`chats.chat_kind = private`), в том числе
служебные и тестовые. Знак идентификатора не определяет тип. Для разрешённой
группы TDLib подтверждает тип, членство, а в форуме ещё и доступность темы.
Каналы и неизвестные типы пропускаются. Ключ беседы — строковая пара
`(chat_id, topic_id)`. Обычная группа и супергруппа без форума используют
`"0"`, для форума нужен явный `MessageTopicForum`, включая общую тему.

`group_profiles` хранит идентификатор группы Telegram отдельно от ID чата.
`group_topics` различает темы внутри неё. Только событие Telegram о преобразовании
группы связывает новый профиль со старым через `migrated_from`. Совпадение названий
не переносит историю и права доступа. Повторный запуск сохраняет эти связи.

### Область удаления

Карточка пользователя перечисляет только личные чаты, включая прежние
идентификаторы. Сервер заново проверяет эту область при удалении.
`disable_group` отзывает доступ, сохраняя историю. Отдельная операция
`clear_group` проверяет тип, блокировку и состояние сна, удаляет только
выбранную группу и сохраняет задание очистки файлов и векторов на случай сбоя.
Настройки доступа хранятся отдельно, чтобы очистка не включала группу повторно.

### Временная лента

`group_inbox` различает номер поступления `seq` и числовой порядок ID
Telegram при показе. Редактирование меняет версию и номер поступления.
Удаление оставляет только запрет повторного приёма в `group_receipts`.
Этот журнал ограничен 4 000 ключами на группу и сутками.

Пределы ленты — 200 сообщений на тему и 2 000 на группу, срок — 6 часов.
При вытеснении первыми уходят фоновые строки, затем закладки и уведомления.
Идущий ход удерживает свои ссылки до завершения или тайм-аута. Очистка
при старте учитывает сроки и численные пределы. Данные ленты сами по себе
не участвуют в поиске, сжатии и оценке отношений.

### Участник и собеседник

Подтверждённый Telegram user ID соответствует одной записи `users`.
`chat_members` хранит отдельные имя, роль, статус, источник наблюдения
и время для каждой группы. Загруженная с задержкой страница не заменяет
более свежую запись. Личное обращение и закреплённое отношение остаются
в профиле. Участник получает минимальную карточку до решения о внимании,
даже если Мила проигнорирует сообщение. Сама Мила и боты отмечены отдельно.
Отправитель-чат не создаёт пользователя.
