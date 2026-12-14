# Сообщения: уведомления, presence и typing (Messaging Layer)

Покрывает модули: `core/events.py`, `core/presence.py`, `core/media.py`,
`core/queue.py`, `core/bot.py`, `core/tg_adapter.py`, `core/tg_auth.py`.

## Обзор

```
Telegram (TDLib update) → bot.py → queue.py MessageCoordinate (per-chat worker)
    → pipeline → queue (reply bubbles) → tg_adapter (send_text/send_typing)
```

Каждое входящее личное сообщение — это **уведомление** (`core/events.py: Notification`),
а не приказ ответить. Мила видит состояние presence, последние сообщения и само
уведомление, после чего решает: войти в диалог и ответить, отправить одну
короткую отписку, сменить состояние или промолчать.

Фото, голосовые, видео, кружки, аудиофайлы, GIF, стикеры и документы можно передавать в разговор как вложения или описания медиа-модели.

## MilaUserbot (`core/bot.py`)

- Клиент `pytdbot.Client` (`user_bot=True`, `files_directory=TD_FILES_DIRECTORY`,
  шифрование `TD_DATABASE_ENCRYPTION_KEY`, `td_verbosity=TD_VERBOSITY`).
- `register_auth_handlers(app, phone_hint)` — интерактивный логин.
- `get_private_chat()` проверяет тип диалога. Входящие сообщения направляются
  в `messages.handle()`. Подтверждённые исходящие в личных диалогах
  записываются в [архив сообщений](memory.md#архив-сообщений) без запуска
  ответного хода. Это включает отправку с другого клиента аккаунта.
- Хендлер печати: `on_updateChatAction` (fallback `add_handler("updateChatAction")`)
  → `messages.handle_typing_update()`, свои экшены игнорируются по `my_id`.
- `start()`: `recover_from_crash()` → `backfill_archive()` → `app.start(wait_login=False)` → ожидание
  `AuthorizationStateReady` до 300с → `getMe()` → `ThinkPipeline(user_id="system",
  chat_id="system", my_user_id)` → `periodic_save()` (FAISS) → heartbeat-файл →
  `start_auto_sleep_scheduler()` → `start_auto_rest_scheduler()` →
  `start_proactive_scheduler()`.
- `_compress_context()` / `_build_histories()` — сжатие и сборка истории из
  контекстного буфера (см. [context-buffer.md](context-buffer.md)).
- `_resolve_roles_in_histories()` — pass-through (роли уже в буфере).
- `stop()` отменяет периодические задачи, per-chat воркеры, планировщики и
  сохраняет FAISS. Heartbeat (`data/bot_heartbeat`) обновляется каждые 30с для
  Docker healthcheck.

## MessageCoordinate (`core/queue.py`)

Per-chat воркер: один `asyncio.Task` на чат. `handle()` сохраняет входящее и
будит воркера. Генерация и доставка обычных и проактивных ходов проходят под
одним `turn_lock`: глобальная Мила обрабатывает один ход за раз, а новые
сообщения продолжают сохраняться в свои очереди.

### handle(): уведомление → сохранение

```
normalize_event → ensure_user/chat
→ add_chunk(kind, telegram_message_id) → register_media(file_id, album_id)
→ push_message(chat_id, placeholder, kind)  [role="user"]
→ спит? queue_incoming_message() и выход
→ добавить текст и ID свежих вложений в батч
→ event.set() → ensure worker task
```

Каноническое сообщение, метаданные медиа и буфер сохраняются до генерации. Скачивание происходит при подготовке вложения к просмотру или анализу. Подпись привязана к ID сообщения Telegram.

Во время сна сообщение **сначала** пишется в `chunks` + `context_buffer`, затем
кладётся в `sleep_message_queue`; ответа нет. Это позволяет ночным суммаризаторам
увидеть его, а после пробуждения — обработать.

### Воркер: wake-on-every → typing-wait → generate

```
loop:
  1. _debounce(): следующий тик для обычных сообщений, 0,8 с тишины для сбора фотоальбома
  2. typing-wait (если ENABLE_TYPING_WAIT):
     печатает → ждать сообщения / конца печати + grace / max wait;
     пришло сообщение → continue
  3. _generate_for_chat(): генерация; restart=True → continue
  4. _pending пуст → конец сессии батча
```

### Typing-поддержка (TDLib updateChatAction)

Состояние: `_typing_last[chat_id] = monotonic()` на каждый typing-like экшен;
`ChatActionCancel` снимает. `is_user_typing()` — свежесть
`TYPING_FRESHNESS_SECONDS` (6.0с).

- `_wait_typing()`: fast path (не печатает → 0 задержки) → цикл по
  `TYPING_POLL_INTERVAL` (0.5с) до `TYPING_WAIT_MAX_SECONDS` (8.0с);
  сообщение пришло → выход; печать кончилась → grace
  `TYPING_GRACE_SECONDS` (2.0с). Лимит общий для накопленного батча, включая
  ожидание печати в фокусном чате и перезапуски генерации. После исчерпания
  лимита печать пропускается до окончания батча. Новое сообщение по-прежнему прерывает ход.
- `_should_abort_for_typing()` = `ENABLE_TYPING_WAIT && TYPING_ABORT_GENERATION &&
  is_user_typing()`.
- Проверяются отправитель обрабатываемого уведомления и текущий фокус диалога:
  их новое сообщение или печать прерывает ход. Сообщение другого чата остаётся
  в очереди и не прерывает текущий ответ. При обработке уведомления B новое
  сообщение B склеивается с ним, даже если фокус пока в A.
- При прерывании недоставленный текст и медиа возвращаются в начало очереди.
  Если глобальное состояние изменилось извне, устаревший ответ блокируется и
  ход пересобирается. Проверки повторяются после задержки typing перед отправкой.

### _generate_for_chat()

1. Hard gate: если Мила спит → батч сбрасывается (сообщения уже сохранены).
2. Pre-check interruption (typing/message → restart).
3. Drain `_pending` → `batch_text` (`"\n".join`); пусто → выход.
4. Забрать `_batch_media` (фото/аудио текущего батча + event_lines); для
   текстового хода всё равно передаётся `{"chat_id": chat_id}` — пайплайн
   подтянет медиа из истории.
5. `bot._compress_context(chat_id)`.
6. **Needs pre-filter**: `fatigue > 0.85` и ночь (22–7ч) → auto-silence без LLM
   (`add_chunk(content="")` + `apply_action_effect("silence")`).
7. Без typing-индикатора во время решения — осознанно: уведомление не приказ.
8. `_build_histories` → снимок `TurnContext(turn_id, chat_id, user_id,
   presence)` → `process_message_stream(..., turn=ctx)`:
   - `thought` — обновляет `full_response`;
   - `action` — лог действия (отправка не здесь);
   - `reply` — `_send_bubbles(texts, ctx, via)`:
     pre-send interruption-check → проверка сна → **единый шлюз**
     `core.delivery.deliver_messages` (`send_typing` → пауза 0.3–1.0с →
     `send_text`; после каждого пузыря `add_chunk` + `push_message(
     role="assistant")` в тот же чат; для `via="send_message_brush_off"` —
     ещё и строка в глобальный `action_journal`);
   - `silence` — флаг, отправки нет;
   - `search_result` — лог;
   - `error` — лог.

   Обычный ответ идёт в фокус глобального диалога, а разовая записка
   `send_message` — по выбранному алиасу. Уведомление не меняет фокус.
   Событие `reply` не несёт `chat_id`; при отсутствии валидной цели доставка
   блокируется (fail closed).
9. При прерывании до доставки очередь восстанавливает батч и повторяет ход.
   Намеренное молчание, включая ночную усталость и уход в сон, сохраняется
   в `chunks` с `kind='silence'`. В остальных случаях ход без ответа
   пропускается. Контекстный буфер получает только доставленные ответы.

### Политика отправки

- В `rest`/`working` полноценный ответ возможен только после `enter_dialog`;
  текст без тула игнорируется пайплайном.
- `send_message` в rest/working — одна короткая отписка, не диалог.
- В `dialog` ответ — обычный текст, пузыри разделяются пустой строкой
  (или `\n` перед timestamp-меткой); пауза и typing между пузырями.
- **Получатель обычного текста — текущий `presence.focus_chat_id`**, а не
  `TurnContext.chat_id` (чат уведомления). `enter_dialog` с обязательной причиной
  переключает глобальный фокус; `send_message` позволяет дать разовую отмашку
  другому чату без переключения.
- Генерацию прерывают изменения в фокусном чате и в чате уведомления, но не
  сообщения остальных чатов.

### Мут чатов

`mute_chat` сохраняет срок в таблице `chat_mutes` в `mila.db`. Если цель совпала
с фокусом текущего диалога, в той же транзакции Мила переходит в `rest`.
Входящие сообщения и вложения продолжают сохраняться обычным способом. Очередь
сбрасывает уже накопленные уведомления этого чата, а новые сообщения во время
мута не запускают LLM. По истечении срока следующее сообщение снова создаёт
уведомление. Сообщения, пришедшие за время мута, доступны в истории чата.
Мут действует внутри Милы. Настройки уведомлений Telegram остаются прежними.

## Presence (`core/presence.py`)

Одна строка `presence_state id=1` в `mila.db`, переживает рестарты:

- `rest` — дефолт; видит уведомления доступных чатов, решает сама;
- `dialog` — фокус на одном чате (`focus_chat_id` + `focus_user_name`);
- `working` — «свои дела»; в v1 видимость как у rest;
- `sleep` — намерение; реальный цикл принадлежит sleep manager.

Переключаются тулами (`enter_dialog/enter_rest/enter_working/start_sleep`).
`format_state_block()` добавляет в system prompt «где ты» и кто пишет (имена,
не id); поведение лежит в `prompts/states/{rest,dialog,working}.md`.

**Auto-rest**: watcher (`start_auto_rest_scheduler`, тик
`DIALOG_IDLE_CHECK_INTERVAL_SECONDS`) вызывает `check_dialog_idle()`. Если Мила в
`dialog` и в focus-чате нет сообщений дольше
`DIALOG_IDLE_TIMEOUT_SECONDS` (300с), она возвращается в `rest` — но только если
собеседник не печатает в этот момент.

Sleep manager синхронизирует presence: старт сна → `sleep`, пробуждение/commit/
rollback → `rest`.

Telegram-статус включается только в `dialog` и выключается при выходе, в том
числе по таймауту. При входе Telegram отмечает накопленные сообщения в
активном чате прочитанными, а новые сообщения в нём отмечаются по мере
поступления. После успешной отмашки `send_message` сообщения в её чате тоже
помечаются прочитанными без явного включения статуса. Telegram может кратко
показывать аккаунт онлайн собеседнику после прочтения или отправки сообщения.

## tg_adapter (`core/tg_adapter.py`) + events/media

Вся pytdbot-специфика в одном месте, остальной код работает с plain-типами:

- `NormalizedMessage{chat_id, user_id, text, message_id, sender_name, chat_name}`
  — legacy для текста.
- `Notification` (`core/events.py`): `{kind, chat_id, user_id, text/caption,
  message_id, sender_name, chat_name, file_id, album_id, thumbnail_file_id, extra_hint}` +
  `placeholder_text()` / `llm_event_line()`.
- `classify_message_content()` — case-insensitive разбор
  (`messageText/messagePhoto/messageVoiceNote/...`), работает и с объектами
  pytdbot, и с dict-`@type`; фото выбирает biggest size, войс достаёт `file_id`,
  стикер — emoji + set name.
- `normalize_event()` — строит Notification для любого приватного сообщения,
  никогда не дропает и не бросает.
- `download_media_file()` использует `downloadFile(synchronous=True)` с ограничением `MAX_MEDIA_MB`. Фото, видео и аудио в виде документов распознаются по MIME или имени файла.
- `is_text_message()` — только `MessageText` (совместимость, в hot path не
  используется).
- `get_private_chat()` — только `ChatTypePrivate`; группы игнорируются.
- `resolve_sender_name/resolve_chat_name`, `normalize_message`, `send_text`,
  `send_typing`, `parse_chat_action_update`, `is_typing_like_action`,
  `is_cancel_action`.

### Медиа

`core/media.py` готовит блоки `image_url`, `input_audio`, `video_url` и `file`. Для аудио Telegram используется WAV или MP3. Визуальный анализатор может получить кадры, если его API отклоняет видео. Звуковая дорожка анализируется отдельно в этом режиме и при настроенном отдельном аудиоанализаторе. Для TGS-стикера используется миниатюра Telegram, когда она доступна. Поддержка документов, включая PDF, зависит от API настроенной модели. [Форматы вложений в Chat Completions](https://openrouter.ai/blog/insights/every-modality-one-api/)

`core/media_context.py` хранит ссылку на оригинал и текст анализа в `media_assets`. Нативные блоки собираются на один ход. Порядок, квоты и повторное открытие описаны в [pipeline.md](pipeline.md#медиа).

## tg_auth (`core/tg_auth.py`) и create_session

- `register_auth_handlers(client, phone_hint, use_qr=False)`:
  `WaitPhoneNumber` (hint из `PHONE_NUMBER` или ввод) → `WaitCode` →
  `WaitPassword` (2FA) → `Ready`. Дополнительно обрабатываются
  `WaitEmailAddress` / `WaitEmailCode` / `WaitRegistration` /
  `WaitPremiumPurchase` / `WaitOtherDeviceConfirmation`; неизвестные состояния
  печатаются как `[auth] Состояние ...`.
- Ввод читается с fd 0 в daemon-потоке (не блокирует выход по таймауту).
  В Docker без TTY — предупреждение `_warn_no_tty()` (используйте
  `docker attach mila-bot`).
- Неверный пароль 2FA можно ввести повторно (до 5 попыток), неверный код — до
  3 попыток; пустой ввод повторяет запрос (попытку не расходует), Ctrl+C —
  выход; после исчерпания попыток скрипт просит перезапуск. Пароль 2FA
  вводится скрыто (`getpass`).
- `create_session.py` — one-shot: клиент TDLib → ожидание
  `AuthorizationStateReady` 300с → `getMe()` → печать пути `TD_FILES_DIRECTORY`.
  Поддерживает `--qr`. Обёртки: `start/create_session.sh` (временный venv,
  python3.11/uv, отказ от root) и `start/create_session.bat`.

### Код не приходит

- Способ доставки и длина кода печатаются из `code_info`.
  `authenticationCodeTypeTelegramMessage` — код приходит сообщением в сервисный
  чат **«Telegram» (777000)** в уже авторизованном приложении, а не по SMS.
  Если `next_type` пуст, резервной доставки (SMS/звонок) Telegram не предлагает.
- Таймаут 300с **не отправляет новый код**: TDLib восстанавливает `WaitCode` из
  `data/tdlib`. Повторный запуск покажет предупреждение «новый код НЕ
  отправлялся» — нужно ввести уже полученный код либо удалить `data/tdlib` и
  запросить код заново.
- Слишком частые запросы кода Telegram временно блокирует; после нескольких
  неудачных попыток нужно подождать несколько часов.
- `resend` работает только если `next_type` не пуст. Иначе Telegram отвечает
  `Authentication code can't be resend`.
- Альтернатива без кода — QR-вход:
  `rm -rf data/tdlib && ./start/create_session.sh --qr` (или
  `python create_session.py --qr`), затем отсканировать QR (рисуется в терминале
  через `qrcode`, рядом печатается ссылка `tg://login?token=...`) либо открыть
  ссылку на телефоне, где аккаунт уже авторизован. Ссылка обновляется
  автоматически — сканируйте последний QR.

## Настройки (`config.py`)

| Параметр | По умолч. | Описание |
|----------|-----------|----------|
| `MESSAGE_DEBOUNCE_SECONDS` | `2.0` | Legacy: игнорируется (wake-on-every) |
| `ENABLE_TYPING_WAIT` | `true` | Мастер-выключатель typing-логики |
| `TYPING_WAIT_MAX_SECONDS` | `8.0` | Верхняя граница ожидания печати |
| `TYPING_FRESHNESS_SECONDS` | `6.0` | Сколько typing-событие считается свежим |
| `TYPING_POLL_INTERVAL` | `0.5` | Шаг опроса |
| `TYPING_GRACE_SECONDS` | `2.0` | Ожидание сообщения после конца печати |
| `TYPING_ABORT_GENERATION` | `true` | Отменять генерацию/отправку при печати |
| `DIALOG_IDLE_TIMEOUT_SECONDS` | `300.0` | Тишина в диалоге → rest |
| `DIALOG_IDLE_CHECK_INTERVAL_SECONDS` | `30.0` | Период проверки auto-rest |
| `MAX_MEDIA_MB` | `20` | Лимит скачивания медиа |
| `MEDIA_DIR` | `data/media` | Персистентное хранение для истории |

## Получение групповых сообщений

До первого запроса TDLib контроллер резервирует ID и версию разрешённого
события в памяти. После проверки типа и темы он записывает событие в
ограниченную ленту до уточнения личности отправителя. Подтверждённая правка
или удаление отменяет старую версию. Вытеснение из локального кэша TDLib
не считается удалением. Из структурированных упоминаний исключаются цитаты,
смещения текста измеряются в UTF-16.

Боты, сообщения от имени чата, служебные события, посты канала и собственные
реплики не вызывают самостоятельного ответа. Нет автоматического скачивания
вложений. В теневом режиме используется отдельная БД в памяти процесса.
При остановке бота групповые задачи отменяются и эта БД закрывается.

### Загрузка состава

После авторизации Мила проверяет настройки каждые 20 секунд. Для активных
групп бот запрашивает до 25 участников за проход и фиксирует страницу
вместе с позицией следующей. Ограничение обхода — 10 000 позиций, после
завершения следующий обход запланирован через 6 часов. Ошибки оставляют
позицию на повтор. Скрытый состав, пропуски и расхождение количества
с Telegram означают частичную выборку. Отсутствие на странице не считается
выходом. Изменения роли и выход обрабатываются по `updateChatMember`.
При потере собственного членства доступ отзывается.

### Повод для уведомления

Вне текущей беседы прямой повод обходит Liquid. Нужна сущность упоминания
ID или активного username, либо ответ на подтверждённое сообщение самой Милы
в этой теме. Если родителя нет в ленте, возможен один запрос `getMessage`
с тайм-аутом 2 секунды. Чужая тема, удаление, цитата, пересылка и совпадение
имени в тексте не дают приоритета. Актуальность источника и доступа
проверяется повторно. При сне и mute обычные уведомления отключены.

### Закладки look

Закладка удерживает ссылки на начало цепочки ответов и несколько соседних
реплик, включая пропущенные фоновым фильтром. Явная связь важнее близости
во времени. В одной беседе остаются до трёх окон по восемь строк. Срок
в два часа считается от первой закладки и не продлевается при объединении.
Удаление опорной реплики закрывает окно, правка отражается при следующем
чтении. Закладка не вызывает основную модель, не ставит отметку прочтения
и не создаёт постоянного воспоминания.
