# LLM Клиент

**Файл:** `core/llm/client.py`

OpenAI-совместимая обёртка: горячая реконфигурация, ретраи с backoff,
fallback при отказе от нативного аудио. Базовый URL нормализуется
`normalize_api_base()` (достройка `/v1`).

## Класс LLMClient

```python
LLMClient(
    model=None,
    api_base=None,
    api_key=None,
    max_tokens=None,
    temperature=None,
    top_p=None,
    frequency_penalty=None,
    presence_penalty=None,
    timeout=90.0,
    reasoning_effort=None,   # "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"
    extra_body=None,         # dict провайдерских полей
)
```

`None`-параметры берутся из `config.py`: `LLM_API_BASE`, `LLM_API_KEY`,
`MAIN_LLM_MODEL`, `MAIN_LLM_MAX_TOKENS` (2048), `MAIN_LLM_TEMPERATURE` (0.7).
`api_key` можно передать только из `.env`-значений (ночной LLM использует
`get_night_llm_api_key()`); runtime config ключи не хранит.
`top_p/frequency_penalty/presence_penalty` по умолчанию `None` — не отправляются,
пока не заданы. Внутри создаётся `openai.AsyncOpenAI`.

### `generate(...)`

```python
result = await client.generate(
    messages=[{"role": "user", "content": "Привет"}],
    tools=tool_definitions,          # optional
    tool_choice="auto",
    system_prompt=system_prompt,     # optional
    max_tokens=None,
    temperature=None,
    max_retries=3,
    retry_delay=2.0,
)
```

- `system_prompt` препендится как `{"role": "system", ...}`;
- `tools`/`tool_choice` отправляются только если передан `tools`;
- `reasoning_effort`/`extra_body` добавляются, если заданы (см. ниже);
- возвращает:

```python
{
    "role": "assistant",
    "thoughts": "...",           # message.content (поле называется thoughts, не content)
    "tool_calls": [...] | None,
    "finish_reason": "tool_calls" | "stop" | "length",
    "reasoning": "..." | "",      # message.reasoning / reasoning_content, best-effort
}
```

### Think effort / reasoning

`reasoning_effort` — строка (`none`, `minimal`, `low`, `medium`, `high`,
`xhigh`, `max`); пустое/`None` — обычно параметр не отправляется.

- **OpenRouter** (хост `api_base` — `openrouter.ai`): SDK не принимает
  `reasoning_effort` верхнего уровня, поэтому значение уходит как
  `extra_body={"reasoning": {"effort": ...}}`; существующий `extra_body`
  мержится.
- **OpenAI / LM Studio / Ollama / llama.cpp**: плоский `reasoning_effort`.
  Для нестандартных полей (например
  `{"chat_template_kwargs": {"enable_thinking": true}}`) используйте
  `extra_body`.
- `reasoning_effort="none"` отправляется явно: это важно для моделей, которые
  размышляют по умолчанию (gpt-5.x), но может не поддерживаться некоторыми
  не-reasoning моделями.
- **Muse Ember 1.1** (`meta/muse-ember-1.1` на `openrouter.ai`): reasoning
  обязателен. Для `none` (или отсутствующего значения без явного бюджета)
  клиент отправляет `reasoning={"effort": "minimal", "enabled": true}`.
  Явно выбранный ненулевой уровень сохраняется; настройка остальных моделей
  не меняется. Нормализация применяется и в изолированных групповых запросах,
  без передачи дополнительных параметров личного клиента. Рассуждение может
  расходовать токены ответа; полностью отключить его у этой модели нельзя.
- Ответное reasoning возвращается в ключе `reasoning`, но в историю
  пайплайна не добавляется.

### Ретраи

- до `max_retries` попыток (по умолчанию 3);
- задержка `retry_delay * 2^(attempt-1)` + jitter 0–0.5с (2с, 4с);
- если провайдер вернул `Retry-After` для 429/5xx/timeout — задержка берётся
  из заголовка (клиппится `1..60с`) + jitter;
- пустой `choices` ретраится;
- **пустой контент без tool_calls — валидный ответ** (молчание или tool-only
  ход) и не ретраится;
- при исчерпании попыток бросает последнюю ошибку.

### Fallback без аудио

Если запрос содержит `input_audio` и провайдер его отверг, клиент один раз
повторяет запрос без аудио-партов. Текстовая история и плейсхолдеры сохраняются;
вместо чистого аудио-парта ставится
`[голосовое сообщение (аудио не поддерживается моделью)]`.

### Подписка ChatGPT

Значение `provider="api"` сохраняет Chat Completions. При `provider="chatgpt"`
клиент использует [официальный вход для локальных приложений](https://developers.openai.com/siwc/token-sharing-open-source)
и [Responses API](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference).
Клиент отправляет OAuth-токен только в фиксированный API OpenAI. Значения
`api_base` и ключи обычного API не участвуют в запросе к подписке.

- `core/llm/chatgpt_auth.py` управляет регистрациями, проверкой подписи RS256,
  издателя, получателя, времени и nonce, разрешением `chatgpt.tokens.use.direct`,
  продлением и отзывом сессии. Отдельная файловая блокировка защищает ротацию
  refresh-токена между процессами. Файловые операции и синхронные запросы
  авторизации выполняются в рабочем потоке.
- `core/llm/chatgpt.py` передаёт историю заново, заменяет системную роль на
  `developer` и группирует функции в пространстве имён `mila`. При `store=false`
  и `stream=true` результат собирается до события `response.completed`.
  Частичные вызовы инструментов не исполняются. В личке и группах
  промежуточный текст (`phase=commentary`) не попадает в ответ и не мешает
  распознать отдельный вызов инструмента. Формат результата `generate()`
  остаётся общим для обоих провайдеров.
- [Ограничения подписки](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
  исключают произвольный `extra_body`, температуру, штрафы, `top_p` и лимит
  выходных токенов. Для ChatGPT настройка `none` означает пропуск `reasoning.effort`.
  Другие выбранные уровни отправляются явно, их поддержка зависит от модели.
- При исчерпании лимита, временных сетевых ошибках или недоступности OpenAI
  Мила сразу повторяет запрос через настроенный для роли резерв `fallback_id`.
  Если резерв не задан, вызывающий код получает ошибку. Пауза общая для
  аккаунта. При числовом `Retry-After` она длится указанное число секунд,
  иначе 15 минут для лимита подписки или 60 секунд для временного сбоя.
  Это интервал повторной попытки, точное время сброса подписки неизвестно.
  Первый запрос после паузы снова идёт в ChatGPT. Ошибки входа, запреты
  доступа и ошибки параметров не включают резерв.
- Резерв использует Chat Completions. При совпадении базового адреса с API роли
  используется её обычный ключ, при совпадении с `LLM_API_BASE` используется
  `LLM_API_KEY`. Для других адресов нужен сервер без ключа. Диагностика
  содержит `fallback_model` и `fallback_reason`. Дневное сжатие контекста
  следует текущему выбору основной модели. Ночная проверка фактов использует
  тот же источник и резерв, что и ночная генерация.

**Группы.** При разрешении внешних запросов и доступе к основной модели
(`main`) уведомления, диалог и дневной анализ используют выбранный источник
`llm.provider`. Для ChatGPT нужен вход с разрешением на подписку, а не ключ
обычного API. В группах нет автоматической отправки в резерв: передаётся
только разрешённый контекст, без истории лички и произвольного `extra_body`.
При отказе или сбое модели ответ не публикуется. Учитываются вызовы и
полученные данные о токенах. Если провайдер не сообщил цену, она остаётся
неизвестной: при включённом денежном пороге следующие вызовы блокируются.
Эта настройка не подключает ChatGPT к Liquid, ночной обработке или
анализаторам вложений в группах.

### Внешний интерфейс генерации

Метода `generate_stream()` в текущем коде **нет**. `ThinkPipeline` использует
только `generate()`. Старые упоминания стриминга токенов устарели.

### Реконфигурация

```python
client.reconfigure(
    model="new-model",
    api_base="http://new-url/v1",
    temperature=0.5,
    max_tokens=2048,
    timeout=120.0,
    reasoning_effort="medium",
    extra_body={"chat_template_kwargs": {"enable_thinking": True}},
)
```

Меняет только переданные (`not None`) параметры. Смена `api_base` пересоздаёт
`AsyncOpenAI` с ключом из `.env` (`settings.LLM_API_KEY`); API-ключ через
`reconfigure()` не меняется.

## LLMManager

**Файл:** `Mila_observatory/llm_manager.py`

Синглтон для управления клиентами через Observatory API.

```python
get_main_client() -> LLMClient       # применяет runtime overrides
get_main_params() -> dict            # без api_key
get_night_params() -> dict           # только runtime night_llm, без api_key
configure_main(params)               # runtime + reconfigure клиента
configure_night(params)              # только runtime (подхват без рестарта)
test_query(prompt, client_type="main", params=None) -> dict
```

Допустимые поля: `model/api_base/temperature/max_tokens/top_p/
frequency_penalty/presence_penalty/tool_choice/reasoning_effort/extra_body`.
`tool_choice` хранится в runtime, но в `LLMClient` не пробрасывается (его
читает пайплайн). `reasoning_effort/extra_body` хранятся в runtime и
пробрасываются в клиент.
`api_key` через API не передаётся и не меняется: ключи только из `.env`.

### Runtime overrides

При каждом `get_main_client()`:

1. читаются `llm.{model,api_base,temperature,max_tokens,top_p,
   frequency_penalty,presence_penalty,reasoning_effort,extra_body}`;
2. не-`None` значения применяются через `reconfigure()`;
3. `None` → остаётся значение из `config.py`.

`configure_main()` дополнительно вызывает `reconfigure()` с переданными полями,
кроме `tool_choice`.

### Маскировка ключей

- ответы API содержат `abcd1234...wxyz`, а не полный ключ;
- `configure_*` пропускает значения с `...` (`should_keep_existing`), чтобы
  замаскированный ключ из GET не затёр реальный;
- `get_main_params()`/`get_night_params()` маскируют ключ на выходе.

### test_query (playground)

Всегда идёт через **main-клиент** (`client_type` возвращается в ответе),
`max_retries=1`, дефолт `max_tokens=500`:

```python
{"success": True, "response": thoughts, "timing": "1.23s", "model": ..., "client_type": ...}
# или {"success": False, "error": ..., "timing": ..., "model": ..., "client_type": ...}
```

## Интеграция с пайплайном

```
ThinkPipeline
    ├── system_prompt собирается заново каждую итерацию
    ├── tool_choice = "auto" (runtime "required" переопределяется)
    ├── LLMClient.generate(...) без response_format
    ├── tool_calls → direct actions
    ├── ответ без tools в dialog → текст, пузыри через пустую строку
    └── действия → NeedsTracker.apply_action_effect()
```

## Дневной суммаризатор

`MilaUserbot._ensure_summarizer()` лениво создаёт обычный `LLMClient` на
`MAIN_LLM_MODEL / LLM_API_BASE / LLM_API_KEY`. Используется для сжатия
контекста: `temperature=0.3`, `max_tokens=300`, промпт «Summarize ... 2-3
sentences, only facts».

## Обработка ошибок

- до трёх попыток с экспоненциальной задержкой и поддержкой `Retry-After`;
- пустой `choices` ретраится; пустой контент без tools — валиден;
- при отказе от аудио — один текстовый ретрай;
- Pipeline сохраняет код ошибки и сведения о попытках в `logs/pipeline_*.json`.
  В сведениях видны статус HTTP, ID запроса, длительность, задержка перед
  повтором и признак снятия аудио. При успешном ответе добавляются ID ответа,
  модель провайдера и расход токенов, если провайдер их передал.

При окончательном сбое запроса дневного сжатия, реорганизации дневника или
ночной генерации и проверки бот отправляет в «Избранное» название операции
и безопасную причину. Если операция сама повторяет вызов, уведомление
ставится в очередь после последней неудачной попытки.

Общая таблица `pending_llm_alerts` в SQLite принимает ошибки обоих процессов,
включая сон, запущенный из Observatory. Бот проверяет её каждые 10 секунд.
Если Telegram недоступен, запись остаётся до следующей попытки. При остановке
между отправкой и удалением строки возможна повторная доставка.

## Конфигурация

**Статичная** (`config.py`):

```python
LLM_API_BASE = "http://..."
LLM_API_KEY = "..."
MAIN_LLM_MODEL = "model-name"
MAIN_LLM_TEMPERATURE = 0.7
MAIN_LLM_MAX_TOKENS = 2048
```

**Динамическая** (`runtime_config.json`, сидируется из статичной):

```json
{
  "llm": {
    "model": "override-model",
    "api_base": "http://override-url/v1",
    "temperature": 0.5,
    "max_tokens": 2048,
    "tool_choice": "auto",
    "reasoning_effort": "none",
    "extra_body": {}
  },
  "night_llm": {
    "model": "...",
    "temperature": 0.3,
    "max_tokens": 4096,
    "tool_choice": "required",
    "reasoning_effort": "none",
    "extra_body": {}
  }
}
```

Ключи (`LLM_API_KEY`, опциональный `NIGHT_LLM_API_KEY`) живут только в `.env`.

### Фоновая оценка группы

Один вопрос `action` через Decisions допускает только `ignore`, `look`, `reply`.
Общее подключение `decision_llm` используется с отдельной моделью
`groups.decision_model` (изначально `liquid/d1.3-ultra`). Ночная модель
отношений не меняется. На вход идут открытые интересы, уровень знакомства
без приватного профиля, локальные псевдонимы, оценка компании и событие.
До пяти предыдущих реплик и до двух опор ограничены моментом поступления
и порядком сообщений. Лимит данных — 1 200 токенов. Без загруженного словаря
используется консервативная оценка по байтам UTF-8 без загрузки из сети.

### Расход и сбои групповых вызовов

Число запросов резервируется в короткой транзакции до вызова. Лимиты
опциональны и действуют на все темы группы за локальные сутки; без квоты
вызовы всё равно учитываются. Ответ 429 приостанавливает
этот вид вызовов с учётом Retry-After. Отсутствие ключа, тайм-аут, неверный
формат, исчерпание бюджета и отказ в доступе учитываются отдельно от ignore.
Сбой Liquid не переключает провайдера и не мешает прямым обращениям.

Стоимость берётся из usage. Необязательный порог USD останавливает новые
запросы после достижения суммы. При заданном пороге следующий запрос
ждёт учёта предыдущего, неизвестная цена блокирует дальнейшие вызовы.
Это ограничение по полученным данным, итог одного запроса может пересечь
порог. Для жёсткого финансового ограничения задайте лимит на стороне провайдера.
