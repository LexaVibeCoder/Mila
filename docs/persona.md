# Персона и системный промпт

**Файл:** `core/llm/persona.py`

System prompt собирается из Markdown-фрагментов `core/llm/prompts/` и
runtime-контекста. Текст персоны живёт **только** в `.md`-файлах; Python-код
загружает и склеивает их.

## Структура промптов

```
core/llm/prompts/
├── persona/        # кто Мила есть — статика, всегда включена
│   ├── prefs.md
│   ├── bio.md
│   ├── identity.md
│   ├── closeness.md
│   ├── voice.md
│   ├── banned.md
│   ├── memory.md
│   ├── style.md
│   └── no_roleplay.md
├── diary/
│   └── guide.md    # инструкция дневника (статика)
├── relationship/   # строка отношений под текущего пользователя
│   ├── block.md
│   ├── friend.md
│   ├── acq_warm.md
│   ├── acq_cold.md
│   ├── assessment.md  # вопрос для ночной decision-модели
│   ├── newcomer.md
│   ├── neutral.md
│   └── stranger.md
├── context/        # динамические блоки
│   ├── header.md
│   ├── history_note.md
│   ├── media_note.md
│   ├── needs.md
│   ├── journal_block.md
│   ├── diary_block.md
│   ├── session.md
│   └── session_time.md
└── states/         # ровно один файл под текущий presence
    ├── rest.md
    ├── dialog.md
    └── working.md
```

`_load(name)` принимает путь без расширения (`persona/voice`). Для старых плоских
имён есть `LEGACY_MAP` (`MILA_BIO` → `persona/bio`, `HEADER` → `context/header`
и т.д.).

## Статический префикс

`_STATIC_PERSONA` (порядок важен):

1. `persona/prefs`
2. `persona/bio`
3. `persona/identity`
4. `persona/closeness`
5. `persona/voice`
6. `persona/banned`
7. `persona/memory`
8. `persona/style`
9. `persona/no_roleplay`
10. `diary/guide`

Склеиваются через `\n\n---\n\n`, кэшируются `lru_cache(maxsize=1)`.

Если `runtime_config["persona.custom_text"]` непуст — статический префикс
**полностью заменяется** этим текстом (а не дополняется).

## Порядок сборки

```
build_main_llm_system_prompt(user_id, chat_id, my_user_id, presence, journal_context)
    │
    ├── 1. static_prefix (или custom_text)
    ├── 2. context/history_note      — о двойных сообщениях и паузах
    ├── 3. context/media_note        — как смотреть фото и слушать голосовые
    ├── 4. context/header            — «Ты Мила...», время, чат, имя
    ├── 5. relationship/block        — выбранная строка отношений
    ├── 6. format_state_block()      — где Мила и кто пишет (код, не .md)
    ├── 7. states/{rest|dialog|working}.md — поведение ровно для текущего состояния
    ├── 8. context/needs             — fatigue/social/boredom + подсказки
    ├── 9. context/journal_block      — «что ты делала сегодня» (если не пусто)
    ├── 10. context/diary_block       — только если дневник не пуст
    └── 11. context/session           — только если пауза ≥ 30с
```

Финал: `"\n\n".join(parts).strip()`.

`journal_context` — снимок глобального журнала на начало хода. Пайплайн
передаёт его явно, чтобы события, созданные во время хода, показывались в конце
контекста и не дублировались в system prompt. Если аргумент не передан,
`persona.py` читает текущий журнал сам (legacy-вызовы/тесты). Подробности —
[action-journal.md](action-journal.md).

## Выбор отношений

Имя берётся из `preferred_name`, затем из `user_name`. Промпт и Observatory выбирают уровень близости одной функцией в `core/relationships.py`. При типе связи `auto` действуют следующие правила.

| Sentiment | Дополнительное условие | Шаблон | Уровень |
|-----------|-------------------------|--------|---------|
| выше 0,6 | | `friend` | Друг |
| выше 0,2 и до 0,6 включительно | | `acq_warm` | Тёплый знакомый |
| от −0,2 до 0,2 включительно | меньше 15 входящих | `newcomer` | Чужой |
| от −0,2 до 0,2 включительно | от 15 входящих | `neutral` | Знакомый |
| от −0,6 включительно до −0,2 исключительно | | `acq_cold` | Холодный знакомый |
| ниже −0,6 | | `stranger` | Холодный чужой |

В пороге учитывается вся сохранённая история содержательных входящих сообщений, включая переписку до обновления. Учитываются непустой текст и медиа с подписью. Ответы Милы, молчание и одни только обозначения вложений пропускаются. Тестовый чат в Observatory считает входящие внутри своей сессии.

Ручной выбор в Observatory закрепляет уровень. Типы `friend`, `close_friend`, `family`, `partner` дают «Друг», `colleague` и `acquaintance` дают «Знакомый», `stranger` даёт «Чужой», `blocked` задаёт холодную дистанцию. Числовая оценка продолжает меняться в фоне. Выбор «Авто» сразу возвращает уровень по актуальной оценке и истории.

На старой базе исходный `friend` переходит в `auto`. Если история ручных изменений показывает переход с другого типа обратно в `friend`, дружба остаётся закреплённой. Старые записи истории содержат снимок обоих полей, поэтому одна точка с `friend` могла возникнуть при редактировании только оценки.

Ночное изменение оценки и правила затухания описаны в [разделе о сне](sleep-system.md#отношения).

## Состояния (`states/`)

Модель видит **только один** файл состояния:

- `rest.md` — варианты `enter_dialog`, разовый `send_message`, промолчать или временно заглушить чат через `mute_chat`;
- `dialog.md` — обычный текст, пузыри через пустую строку, пустой ответ для молчания, `enter_rest` для завершения диалога;
- `working.md` — как rest, но с «занята».

Неизвестное состояние падает в `rest`. Блок `format_state_block()` только
описывает локацию и собеседника; правила поведения — в `states/*.md`.

## Динамические блоки

### `context/header.md`

Плейсхолдеры: `{now}`, `{user_name}`, `{chat_alias}`. Старый `{chat_id}` при
сборке также заменяется на алиас, а не на внутренний ID.

### `context/needs.md`

`{needs_summary}` ← `NeedsTracker.get_needs_summary()`:

```
• Fatigue: high (0.82)
• Need for Social Interaction: medium (0.55)
• Boredom: low (0.21)
```

Плюс подсказки при значениях > 0.7. Состояние влияет на тон и длину ответа, но
не перечисляется в самом ответе.

### `context/journal_block.md`

`{journal_context}` ← `core.action_journal.get_journal_context()`: компактная
временная ось за сегодня (состояния, сон, `send_message`) плюс хвост сна/диалога
с прошлой полуночи. Пайплайн передаёт снимок журнала на начало хода. Подробности
— [action-journal.md](action-journal.md).

### `context/diary_block.md`

`{diary_context}` ← `get_today_diary_context()` (до 30 записей, группировка
`day_entries` / `reflection_entries`, у каждой `[ID: N]`).

### `context/session.md` + `session_time.md`

`_get_session_time_info(chat_id, my_user_id)`:

- берёт последние 50 `chunks` чата;
- ищет последнее сообщение самой Милы (`user_id == my_user_id`);
- считает дельту от `now (UTC)`;
- < 30 секунд → блок опускается;
- формат: `"N days H hours M minutes"` / `"H hours M minutes"` / `"M minutes"`.

## Что важно помнить

- **Автобиографическая память (`mila_memory_chunks`) в дневной prompt не
  инжектится.** Её читает/меняет только ночная рефлексия.
- **Поля `persona.custom_prompt` нет.** Реальное — `persona.custom_text`.
- **Слайдеры `persona.parameters` (empathy/humor/formality/creativity) не влияют
  на промпт** — они хранятся и редактируются, но код их не подставляет.
- **`FUNCTION_CALLING.md` больше нет**: протокол вызова тулзов описан в
  `states/*.md` и в definitions инструментов.
- Изменения `.md` подхватываются без рестарта для динамических блоков; статика
  кэширована в процессе (`lru_cache`) — после правки статики нужен рестарт.

## Редактирование через API

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/api/persona` | `custom_text`, `parameters`, `using_custom` |
| PUT | `/api/persona` | Обновление `custom_text` / `parameters.*` |
| POST | `/api/persona/reset` | Сброс `custom_text` в `""` |

```json
PUT /api/persona
{
  "custom_text": "Ты — Мила. ...",
  "parameters": {"empathy": 0.8, "humor": 0.3, "formality": 0.4, "creativity": 0.9}
}
```

Пустой `custom_text` = вернуться к сборке из `.md`-файлов.
