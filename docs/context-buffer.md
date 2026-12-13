# Контекстный буфер (Context Buffer)

**Файл:** `core/context/buffer.py`

Per-chat SQLite-буфер, хранящий историю сообщений и суммаризаций. Обеспечивает
токен-аварную ротацию контекста.

## Схема

Каждый чат — отдельная таблица в `context_buffer.db` (имя санитизируется:
не-алфанумерик → `_`):

```sql
CREATE TABLE [chat_{chat_id}] (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,           -- у медиа: плейсхолдер ([фото: ...], [голосовое сообщение])
    type TEXT NOT NULL CHECK(type IN ('message', 'summary')),
    source_chunk_id TEXT,            -- ссылка на chunks.chunk_id (TEXT UUID) из mila.db
    token_count INTEGER DEFAULT 0,   -- tiktoken при вставке
    role TEXT NOT NULL DEFAULT '',   -- 'user' | 'assistant' ('' у старых summary)
    kind TEXT DEFAULT 'text',        -- text | photo | voice | ...
    created_at TEXT DEFAULT (datetime('now'))  -- см. «Метки времени» ниже
);
```

Буфер хранит подпись и `source_chunk_id`. `MediaContext.prepare()` использует этот ID, чтобы передать вложение или описание в том же сообщении. Байты живут в кэше файлов и в запросе модели. Суммаризаторы могут добавить сохранённые описания по тому же ID.

Метки времени:

- `push_message()`, `push_summary()` и `compress_messages_into_summary()` пишут
  **UTC** (`datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")`) — как
  `sleep_state`, `memories` и `chunks` (S12);
- при сборке истории `build_dialog_history()` переводит время в локальную зону Милы.
  Для дат в промптах суммаризации используется `format_created_at_local()`;
- записи, созданные до перехода на UTC, хранят локальное время и отдельного
  маркера не имеют: буфер ограничен `MAX_STM_MESSAGES` и суммаризацией, поэтому
  такие строки быстро вытесняются.

## API

| Функция | Описание |
|---------|----------|
| `ensure_chat_table(chat_id)` | Создать таблицу + ALTER-миграции `token_count/role/kind` |
| `push_message(chat_id, content, source_chunk_id, role, kind)` | Добавить сообщение, авто-подсчёт токенов |
| `format_created_at_local(raw)` | UTC из БД → локальная зона для промптов/UI (`""` для пустого) |
| `push_summary(chat_id, summary_text)` | Добавить суммаризацию (`type='summary'`, `role=''`) |
| `get_context(chat_id, limit)` | Последние N записей хронологически (`MAX_STM_MESSAGES` = 30) |
| `get_total_entries(chat_id)` | Общее количество записей |
| `get_total_message_tokens(chat_id)` | Сумма `token_count` только `type='message'` |
| `get_context_within_token_limit(chat_id, max_tokens)` | Сводки и свежие реплики в общем бюджете |
| `peek_oldest_messages_by_tokens(chat_id, target_tokens)` | **Только чтение** старейших ~N токенов (включая `kind`) |
| `compress_messages_into_summary(chat_id, text, ids)` | Summary + удаление сообщений **одной транзакцией**; возвращает `(summary_id, удалено строк)` |
| `delete_entry(chat_id, entry_id)` | Удалить строку по `id` (rollback сводки) |
| `delete_summary_matching(chat_id, text)` | Удалить новейшую сводку с точным текстом (fallback, если `id` неизвестен) |
| `restore_messages(chat_id, rows)` | Вернуть удалённые строки с исходными `id` (`INSERT OR IGNORE`) |
| `delete_messages_by_ids(chat_id, ids)` | Удалить строки по `id` |
| `pop_oldest_messages_by_tokens(chat_id, target_tokens)` | Legacy: peek + delete атомарно |
| `pop_oldest_messages(chat_id, count)` | Legacy: удалить N старейших |
| `get_all_chat_ids()` | Имена таблиц `chat_*` |
| `get_raw_content_for_llm(chat_id, limit)` | Сырой текст: summary + latest messages |

## Сжатие контекста

Вызывается из `queue.py` **перед каждой генерацией**
(`MilaUserbot._compress_context()`):

```python
total = get_total_message_tokens(chat_id)
if total > settings.CONTEXT_MAX_TOKENS:                 # 30000
    oldest = peek_oldest_messages_by_tokens(chat_id, 5000)   # без удаления
    summary = await summarizer.generate(...)                  # 2–3 предложения, Russian only
    summary = add_period_prefix(summary, oldest)              # [YYYY-MM-DD — YYYY-MM-DD]
    compress_messages_into_summary(chat_id, summary, [m["id"] for m in oldest])
```

Порядок важен:

1. Проверяется сумма токенов **только сообщений** (summary в лимит не входят).
2. Старейшие сообщения **сначала читаются**, не удаляются.
3. Перед сжатием `_ensure_summarizer()` получает текущую основную модель
   с выбранным провайдером и резервом из Observatory. Промпт получает те же
   правила, что и ночной суммаризатор (`core/llm/summary_guard.py`):
   `SUMMARY_LANGUAGE_RULES` (Russian only, глоссарий, имена не переводятся) и
   `SUMMARY_STYLE_RULES` — сводка пишется от лица Милы в первом лице,
   нейтрально и фактично (см. пример в константе), без сленга и оценок.
4. Если LLM упал или вернул пустой текст — исходные сообщения **остаются**,
   попытка повторится на следующем сообщении. Плейсхолдера-заглушки больше нет.
5. CJK в сводке: ровно один повторный запрос; если снова китайский текст —
   сводка **не сохраняется**, сообщения остаются на месте.
6. Перед сохранением код сам добавляет префикс периода
   `[YYYY-MM-DD — YYYY-MM-DD] ` (один день — `[YYYY-MM-DD] `) по локальным
   датам суммируемых сообщений: `summary_guard.add_period_prefix()`.
   Модель префикс не пишет; если он всё же есть, второй не добавляется, а без
   разбираемых дат текст остаётся без префикса. В `sleep_dialog_summary_log`
   попадает тот же текст, что и в буфер.
7. Вставка сводки и удаление сообщений идут **одной транзакцией**
   (`compress_messages_into_summary`) и в дневном компрессоре, и в sleep-цикле:
   падение между шагами не оставляет ни дубля сводки, ни потерянных сообщений.
   Счётчик удалённых строк — реальный `rowcount`.

## Построение истории

`MilaUserbot._build_histories()` выбирает записи из буфера в пределах бюджета
токенов и восстанавливает порядок сообщений Telegram. Форматирование выполняет
`build_dialog_history()` из `core/context/history.py`. Тестовый чат Observatory
использует тот же формат, но хранит время сразу в местной зоне.

- У сообщений `user` сохраняется префикс `[YYYY-MM-DD HH:MM:SS]`.
- У `assistant` остаётся только текст. Скопированные ранее префиксы с датой
  и временем в квадратных или круглых скобках удаляются при чтении.
  Пустые реплики пропускаются.
- Когда местная дата меняется, перед первым сообщением нового дня появляется
  одно сообщение `system` «Наступил новый день», даже если пропущено несколько дней.
- Если от последней реплики собеседника до первого ответа Милы прошло **больше
  10 минут**, перед ответом появляется `system` «Прошло N минут» без времени суток.
  Указываются полные минуты. Каждое новое входящее сообщение начинает отсчёт заново.
- В конце истории те же проверки выполняются на момент сборки запроса. Для
  паузы это актуально, пока нет ответа Милы. Отдельный таймер запросов не запускает.

Подсказки вычисляются заново при каждой сборке. После ответа пауза остаётся
на своём месте с длительностью до фактического ответа, пока обе реплики входят
в контекст. В БД и Telegram подсказки не попадают. Сводки передаются как
`system` с собственным периодом и в расчёте пауз не участвуют.

Текст и роли в `user_visible` и `agent_internal` совпадают. Внутренняя история
также содержит `_chunk_id` для привязки медиа. `_resolve_roles_in_histories()`
возвращает готовую историю без изменений.

## Выборка в пределах токен-бюджета

Для истории `get_context_within_token_limit()` использует общий лимит токенов содержимого строк.
Сначала набирает целые сообщения от последнего к более ранним, пока они не займут хотя бы
половину бюджета или не закончится подходящая история. Это сохраняет и последнюю реплику,
которая сама занимает больше половины лимита, если она помещается целиком.

Сводки получают до половины общего бюджета в пределах оставшегося места. Среди них
первыми выбираются самые новые. Слишком длинную сводку выборка пропускает и проверяет
следующую. Свободное место достаётся более ранним сообщениям, пока они помещаются
подряд. В результате сначала идут сводки, затем реплики, каждая группа в хронологическом
порядке. Отбор для запроса оставляет полную историю в БД.

## Настройки (`config.py`)

| Параметр | По умолч. | Описание |
|----------|-----------|----------|
| `CONTEXT_DB_PATH` | `data/context_buffer.db` | Путь к БД |
| `CONTEXT_MAX_TOKENS` | `30000` | Бюджет истории и порог дневного сжатия сообщений |
| `CONTEXT_SUMMARIZE_CHUNK_TOKENS` | `5000` | Сколько сжимать за раз |
| `CONTEXT_MAX_MESSAGES` | `40` | Legacy; fallback-лимит `get_context` |
| `CONTEXT_SUMMARIZE_CHUNK` | `20` | Legacy, не используется |
| `MAX_STM_MESSAGES` | `30` | Лимит `get_context()` по умолчанию |
| `LOCAL_TIMEZONE` | `""` | IANA-зона; пусто = системная |

Старых `CONTEXT_CHUNK_SIZE` / `CONTEXT_POP_CHUNKS` в коде нет.
