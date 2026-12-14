# Система памяти (Memory System)

В личном диалоге Мила может искать по двум общим коллекциям: извлечённым
фактам о людях и исходным сообщениям из разных чатов. Факты сохраняют
владельца, сообщения — автора и чат. Краткосрочный контекст по-прежнему
собирается для активного диалога. Автобиографические записи
(`mila_memory_chunks`) использует ночная рефлексия.

## 1. Векторная память (FAISS)

**Файл:** `core/memory/vector.py`

```python
VectorMemory(index_path: str, dim: int)
```

- FAISS `IndexFlatL2` + `IndexIDMap`;
- размерность `EMBED_DIM` (по умолчанию **384**);
- **два индекса** с независимыми пространствами id:
  - `FAISS_TEXT_PATH` (`data/faiss_text.index`) — факты `memories`;
  - `FAISS_CHUNK_PATH` (`data/faiss_chunks.index`) — `chunks` (архив личной переписки);
- `data/faiss_image.index` зарезервирован, не используется.
- Раздельные файлы нужны, чтобы `chunks.faiss_id` не мог совпасть с
  `memories.faiss_id` и выдать чужой факт в `search_memory`.

### Операции

| Метод | Описание |
|-------|----------|
| `load_or_create()` | Загружает индекс или создаёт новый |
| `refresh_if_changed()` | Перечитывает файл, если его изменил другой процесс (по mtime/size) |
| `add(vectors, ids)` | `add_with_ids`; при `persist=True` перечитывает файл под `flock` и сразу пишет |
| `add_new(vectors, min_id=0)` | Выдаёт уникальные id под межпроцессным lock и возвращает их |
| `remove_ids(ids)` | Удаляет векторы и сохраняет индекс |
| `search(query_vector, k=5)` | `refresh_if_changed()` + `(distances[0], indices[0])` |
| `save()` | Атомарная запись через `.tmp` + `os.replace` (в т.ч. пустого индекса) |
| `replace_index(index)` | Полная замена (rebuild) |
| `rebuild_from_active(active_ids, all_vectors)` | Перестроение индекса |

### MemoryIndexer — единый путь записи

**Файл:** `core/memory/indexer.py`

Все создания памяти и чанков идут через `MemoryIndexer`:

```
SQLite INSERT → embedding → VectorMemory.add_new() → UPDATE faiss_id
```

- `await indexer.add_memory(...)` возвращает `(mem_id, indexed)`. Для одного
  пользователя текст сравнивается через Unicode `casefold()` с заменой серий
  пробельных символов одним пробелом и удалением пробелов по краям. Повтор
  возвращает исходный факт с его текстом, типом, тегами, важностью и источником.
  Проверка и вставка проходят в одной транзакции SQLite. Если в старой БД уже
  несколько совпадений, возвращается первое по `rowid`. При сбое эмбеддинга
  новый факт остаётся в очереди с `faiss_id=NULL`.
- `indexer.add_chunk(...)` возвращает ID сохранённого чанка. Для пустого или
  пробельного текста с `kind='text'` возвращает `None` и пропускает запись.
  Явное молчание (`kind='silence'`) и медиа без подписи сохраняются в истории.
  Фоновая индексация обрабатывает содержательные чанки, кроме `silence`.
- `faiss_id IS NULL` — это **очередь переиндексации**; её разбирает
  `reindex_pending()`;
- `ensure_index_ready()` при старте пересобирает отсутствующий/пустой индекс из
  SQLite, дочищает осиротевшие векторы и индексирует очередь;
- `health()` сравнивает `index.ntotal`, число индексируемых строк и строк с
  `faiss_id` (см. `GET /api/memory/health`).

Бот запускает `_memory_maintenance_loop()`: один раз `ensure_index_ready()`,
затем каждые `MEMORY_REINDEX_INTERVAL_SEC` секунд — `reindex_pending()`.

### Отказоустойчивость и два писателя

- повреждённый индекс при загрузке **не роняет процесс**: файл
  переименовывается в `*.corrupt-<timestamp>`, создаётся новый;
- любое изменение (`add`, `add_new`, `remove_ids`, `save`) идёт под
  межпроцессным `flock` (`*.lock`) и перечитывает актуальный файл — bot и
  Observatory не теряют записи друг друга;
- пересборка получает эмбеддинги без удержания блокировки, затем проверяет
  снимок SQLite и версию файла под блокировкой; при изменении повторяет
  построение. Запись вектора и его `faiss_id` также согласована этой блокировкой;
- запись атомарная: падение посреди записи оставляет старый индекс целым;
- `search()` сам вызывает `refresh_if_changed()`, поэтому память, созданная в
  Observatory, находится ботом без перезапуска;
- `UNIQUE INDEX` на `memories.faiss_id`/`chunks.faiss_id` — страховка от
  коллизий id (M6).

### Периодическое сохранение

`MilaUserbot.periodic_save()` — каждые `FAISS_SAVE_INTERVAL_MIN` минут (10).
При `stop()` индекс сохраняется ещё раз.

## 2. SQLite Memories

**Файл:** `core/db.py`, таблица `memories` (TEXT UUID).

```sql
CREATE TABLE memories (
    mem_id TEXT PRIMARY KEY,          -- uuid4
    user_id TEXT NOT NULL,
    faiss_id INTEGER,                 -- связь с FAISS (может быть NULL)
    type TEXT DEFAULT 'fact',
    tag TEXT,                         -- JSON (поле tag, не tags)
    content TEXT,
    importance REAL DEFAULT 0.5,
    confidence_source TEXT DEFAULT 'llm_extraction',
    confidence_verified INTEGER DEFAULT 0,
    last_accessed_at TEXT,
    time TEXT DEFAULT (datetime('now')),
    source_chat_id TEXT,
    source_message_id TEXT
);
```

### Основные операции

| Функция | Описание |
|---------|----------|
| `add_memory(...)` | Возвращает ID нового или существующего факта. Для индексации используй `MemoryIndexer.add_memory()` |
| `search_memories_by_ids(mem_ids)` | Загрузка по `mem_id` |
| `search_memories_by_faiss_ids(faiss_ids, user_id=None, shared=False)` | Загрузка по FAISS ID с данными об источнике |
| `update_memory_access(mem_ids)` | Обновление `last_accessed_at` |

При [ручной ревизии](observatory.md#память) ночная модель проверяет факты
пользователя пакетами и сравнивает их между пакетами. Правки записываются
после получения всех ответов модели. Если память пользователя изменилась
за время проверки, правки его фактов пропускаются. При удалении или сокращении
старый вектор отвязывается от записи. Сокращения переиндексируются, а при
недоступных эмбеддингах попадают в обычную очередь повторной индексации.

### Общая память фактов

В живых чатах `search_memory` находит факты всех собеседников, включая
сохранённые ранее записи с `NULL user_id`. У каждого результата есть
`user_id`, `source_chat_id` и `source_message_id`, если они сохранились в
памяти. Поиск также подставляет доступное имя пользователя, имя и алиас чата.
В контекст модели попадают содержание факта и доступные сведения об источнике.
Observatory Test Chat читает факты своего синтетического пользователя.
Записи `test-user` и `test-user:<slug>` исключены из поиска в живых чатах.

### Портреты собеседников

В SQLite хранится один актуальный портрет на пользователя. Он обновляется [во сне](sleep-system.md#портреты-собеседников) или [на странице собеседника](observatory.md) в Observatory. Краткая карточка берётся из первого актуального пункта того же портрета. После истечения срока или изменения факта, на который ссылается первый пункт, карточкой становится следующий подходящий пункт. Отдельного запроса к модели для карточки нет. Поиск `search_memory(query, source="portraits")` возвращает до трёх полных портретов по имени, алиасу, идентификатору или словам по теме. Поиск работает по сохранённым текстам SQLite, без обращения к эмбеддингам.

### SQLite fallback

Если embeddings/FAISS недоступны или не дали ни одного кандидата, поиск
переходит на `search_memories_like` с той же областью поиска. SQLite
ищет слова запроса через `content LIKE`, сортирует по
`importance DESC, time DESC` и возвращает до пяти строк. Ответ помечается
`source="sqlite_fallback"`, `fallback=true`; в лог пишется
`[ToolExecutor] Search fallback=true`. Это не заменяет семантический поиск, но
не даёт Миле «забыть» факт из-за лежащего embedding-сервера. Reranker тоже
опционален: если модель не установлена, результаты остаются в порядке FAISS.

### Дедупликация в рамках хода

Модель нередко вызывает `search_memory` несколько раз за одну итерацию с
пересекающимися запросами. `_run_stream()` создаёт один набор `seen_memories`
на ход и передаёт его в каждый `ToolExecutor`. Факт считается повтором при
совпадении `mem_id` или нормализованного `content` у одного пользователя. Повторные строки не
попадают ни в `results`, ни в `context_addon`; если новых фактов нет,
инжектится `[No new facts: everything found is already shown above]`. На
следующем ходу набор пустой, поэтому факт можно найти заново.

### Интеграция с FAISS

```mermaid
sequenceDiagram
    participant LLM
    participant ToolExecutor
    participant EmbeddingClient
    participant VectorMemory
    participant SQLite
    participant Reranker

    LLM->>ToolExecutor: search_memory(query)
    ToolExecutor->>EmbeddingClient: embed(query)
    EmbeddingClient-->>ToolExecutor: vector
    ToolExecutor->>VectorMemory: search(vector, k=10)
    VectorMemory-->>ToolExecutor: [faiss_id, ...]
    ToolExecutor->>SQLite: Факты по FAISS ID в доступной области
    SQLite-->>ToolExecutor: [{content, mem_id, user_id, source_chat_id, ...}]
    ToolExecutor->>Reranker: rerank(query, documents)
    Reranker-->>ToolExecutor: filtered+ranked (порог 0.6)
    ToolExecutor-->>LLM: context_addon (топ-5) → повторный вызов
```

### Архив сообщений

`search_memory(query, source="messages")` ищет по всем личным диалогам Милы.
Единица поиска — сообщение. Каждая подтверждённая исходящая реплика, в том
числе отправленная с другого клиента аккаунта, получает свою запись.
Входящие сохраняются и во время сна. Для вложения индексируется подпись и
текстовое обозначение типа. Служебное молчание и исходящие уведомления в
«Избранном» исключены.

Оригинал хранится в `chunks.content`, вектор — в `FAISS_CHUNK_PATH`.
Таблица `message_archive` связывает чанк с ролью автора и парой
`(chat_id, telegram_message_id)`. Поэтому подтверждение доставки и обновление
TDLib могут прийти в любом порядке. Вектор создаётся асинхронно; очередь
переживает перезапуск. Когда векторный поиск недоступен, архив ищет по словам
в SQLite. Поиск возвращает в модель до пяти выдержек длиной до 1000 символов
с указанием источника. Полный текст остаётся в SQLite.

Старые исходные чанки доступны через тот же индекс как `legacy_chunk`.
Если известен ID аккаунта Милы, роль автора восстанавливается по нему.
При запуске бот также проверяет сохранившиеся сообщения рабочего буфера:
оригиналы без соответствующей записи в `chunks` добавляются как
`legacy_context`. Повторный запуск пропускает уже перенесённые записи.
Саммари не позволяют восстановить утраченный оригинал. Загрузка прошлой
переписки с серверов Telegram в эту процедуру не входит.

## 3. Автобиографическая память Милы

**Файл:** `core/memory/eternal.py`

Таблица создаётся лениво `_ensure_table()`:

```sql
CREATE TABLE mila_memory_chunks (
    chunk_id TEXT PRIMARY KEY,        -- uuid4
    title TEXT NOT NULL,
    content_md TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    version INTEGER DEFAULT 1,        -- +1 при update
    is_active INTEGER DEFAULT 1,      -- мягкое удаление
    importance REAL DEFAULT 0.5
);
```

### API

| Функция | Описание |
|---------|----------|
| `add_chunk(title, content_md, importance)` | Добавить → `chunk_id` |
| `update_chunk(chunk_id, title?, content_md?, importance?)` | Версия +1 |
| `deactivate_chunk(chunk_id)` | Мягкое удаление |
| `get_all_active_chunks()` | Все активные чанки |
| `get_chunk(chunk_id)` | Один чанк |
| `get_chunks_metadata()` | Метаданные без content |
| `get_all_chunks_markdown()` | Полный Markdown-документ |
| `get_chunk_count()` | Количество активных |

### Использование

`persona.py` **не** инжектит чанки в дневной prompt. Их читает и меняет ночная
рефлексия (`process_diary_analysis`) через staging + commit/rollback
(см. [sleep-system.md](sleep-system.md)).

## 4. EmbeddingClient

**Файл:** `core/llm/embeddings.py`

- **Ollama**: POST `/api/embed` (порт 11434 или `ollama` в hostname);
- **OpenAI-compatible**: `AsyncOpenAI.embeddings.create()`;
- порядок попыток зависит от URL; при ошибке — fallback на второй режим;
- OpenAI-путь делает до 3 попыток с backoff 1с/2с;
- `embed([text])` возвращает `np.ndarray`.

## 5. RerankerClient

**Файл:** `core/llm/reranker.py`

- BGE-Reranker-v2-m3 через `sentence_transformers.CrossEncoder`;
- используется, когда `search_memory` ищет факты и FAISS вернул кандидатов
  из доступной области памяти;
- загружается при первом переранжировании и переиспользуется в рамках процесса;
- выгружается через пять минут после завершения последнего переранжирования
  и снова загружается с диска при следующем обращении;
- при выгрузке сборщик мусора освобождает веса, удерживаемые циклическими
  ссылками, затем освобождается доступный кэш PyTorch на CUDA. Файл весов
  остаётся на диске, а файловый кэш Linux освобождается ядром по мере надобности;
- порог `RERANKER_THRESHOLD = 0.6`;
- путь `models/rerankers/BGE-Reranker-v2-m3`;
- установка: `python install_reranker.py`;
- если модели нет, поиск памяти использует порядок FAISS.

## 6. Медиа и память контекста

Архив хранит оригинальную подпись, Telegram ID и описание медиа. Текстовый поиск по сообщениям может найти сохранённое описание и вернуть ID для `inspect_media`.

Новые файлы кэшируются в `MEDIA_DIR/context` на 7 дней. После очистки кэша инструмент может заново скачать вложение по Telegram ID. Если оригинал уже недоступен, сохранённое описание остаётся в архиве. Квоты и ночная суммаризация работают независимо от срока хранения кэша.

Для старых файлов из `chunks.media_path` действует прежний карантин сна с восстановлением при rollback.

## Настройки (`config.py`)

| Параметр | По умолч. | Описание |
|----------|-----------|----------|
| `EMBED_API_BASE` | обязателен | |
| `EMBED_API_KEY` | обязателен | |
| `EMBED_MODEL` | обязателен | |
| `EMBED_DIM` | `384` | Должна совпадать с моделью |
| `FAISS_TEXT_PATH` | `data/faiss_text.index` | Индекс `memories` (поиск) |
| `FAISS_CHUNK_PATH` | `data/faiss_chunks.index` | Индекс `chunks` |
| `FAISS_IMAGE_PATH` | `data/faiss_image.index` | Резерв |
| `FAISS_SAVE_INTERVAL_MIN` | `10` | Автосохранение |
| `MEMORY_REINDEX_INTERVAL_SEC` | `120` | Период доразбора очереди `faiss_id IS NULL` |
| `MEMORY_REINDEX_BATCH` | `200` | Лимит строк за один проход reindex |
| `RERANKER_MODEL_PATH` | `models/rerankers/BGE-Reranker-v2-m3` | |
| `RERANKER_THRESHOLD` | `0.6` | Порог |
| `MEDIA_DIR` | `data/media` | Файлы для истории |
| `MAX_MEDIA_MB` | `20` | Лимит скачивания |

Старых `FAISS_INDEX_PATH = data/faiss.index` и размерности 768 в коде нет.

### Граница приватного архива

Поиск сообщений, SQL-резерв, выборки ночных личных диалогов и фоновый
анализ медиа читают представление `private_chunks`. В него входят только
записи с явной связью с приватным чатом. Тот же фильтр действует при записи
одного вектора, пересборке FAISS, восстановлении и проверке найденных ID.
Даже старый вектор группового сообщения не даёт доступа к его тексту.

### Аудитория и подтверждения

Групповые факты используют общую таблицу memories, сохраняя разрешения в memory_evidence. Один вывод может иметь несколько независимых подтверждений. Внутри одного подтверждения нужны все указанные оригиналы и их версии. Изменение формулировки факта требует нового подтверждения. Срок и отзыв проверяются при выдаче. У сводок, обещаний и пунктов портрета действует тот же механизм. Старая личная память не получает публичных прав при миграции.

Аудиторию создаёт приложение. В теме проверяются действующая политика, принадлежность участника и поколение состава. Подтверждённое вступление закрывает перенос прежних персональных подробностей на новый состав. Область author позволяет продолжить собственный открытый рассказ с его автором в личке. Для планов отдельно проверяется участие. Чувствительное свидетельство не даёт права упоминания, а общие участники двух групп не делают их одной аудиторией.
