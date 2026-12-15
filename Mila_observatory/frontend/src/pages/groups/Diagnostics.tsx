import React, { useEffect, useState } from 'react';
import * as api from '../../api/groups';
import { labels, modes, providers } from './Policy';
import { formatBytes, formatTime, money } from './shared';

const stages: Record<string, string> = {
  event: 'Событие', route: 'Маршрут', liquid: 'Liquid', community: 'Группа', notification: 'Уведомление',
  choice: 'Решение Милы', focus: 'Фокус', turn: 'Ход', delivery: 'Доставка', read: 'Прочтение',
  night: 'Ночь', memory: 'Память', recovery: 'Восстановление',
};
const reasons: Record<string, string> = {
  incoming: 'входящее сообщение', own: 'исходящее', service: 'служебное', excluded: 'исключено',
  boundary: 'просьба не вмешиваться', close_circle: 'близкий круг', morning: 'утренний обзор',
  mention: 'упоминание', reply_to_self: 'ответ Миле', background: 'фон', focused: 'активная беседа',
  queued: 'в очереди', shown: 'показано', merged: 'объединено', coalesced: 'объединено по ветке',
  expired: 'истёк срок', superseded: 'заменено', cancelled: 'отмена', duplicate: 'повтор', album: 'альбом',
  capacity: 'очередь заполнена', focus_changed: 'сменился фокус', covered: 'уже в беседе',
  silence: 'молчание', silence_pause: 'пауза после молчания', muted: 'пауза', blocked: 'блокировка',
  sleep: 'сон', ignore: 'пропустить', look: 'закладка', reply: 'пригласить Милу', requeue: 'снова в очереди',
  enter_dialog: 'войти в диалог', send_message: 'разовая отправка', reply_in_group: 'адресный ответ',
  plain_text: 'обычный текст', enter_rest: 'выйти', stay_in_group: 'остаться', rebuild: 'пересборка',
  grant_denied: 'право отозвано', access_denied: 'доступ закрыт', forbidden_tool: 'действие недоступно',
  wrong_target: 'чужой адресат', conflicting_actions: 'несовместимые действия',
  invalid_arguments: 'ошибка аргументов', invalid_response: 'неверный формат', incomplete: 'неполный ответ',
  unsafe_format: 'служебные данные в ответе',
  unknown_ref: 'адресат не найден', missing_key: 'нет ключа', unsupported_provider: 'провайдер не поддерживается',
  rate_limited: 'лимит частоты', http_error: 'ошибка HTTP', timeout: 'таймаут', provider_error: 'ошибка провайдера',
  budget_exhausted: 'лимит исчерпан', budget_pending: 'ожидание цены', price_unknown: 'цена неизвестна',
  provider_pause: 'пауза провайдера', internal_error: 'внутренняя ошибка', error: 'ошибка',
  published: 'статус передан', internal: 'только локально', confirmed: 'подтверждено', failed: 'сбой',
  partial: 'частично', pending: 'ожидается', unknown: 'исход неизвестен', restart: 'перезапуск', restored: 'восстановлено',
};
const liquid = {
  none: 'Нет решения Liquid', bypassed: 'Активная беседа · без Liquid',
  direct: 'Прямой повод · без Liquid', decided: 'Есть решение Liquid', error: 'Ошибка Liquid',
};
const backlog: Record<string, string> = {
  messages: 'Сообщения без сводки', facts: 'Эпизоды для фактов', plans: 'Эпизоды для договорённостей',
  portraits: 'Эпизоды для портретов', exchanges: 'Прямые обмены', index: 'Задания индекса',
};
const storage: Record<string, string> = {
  inbox: 'Временная лента', archive: 'Архив', facts: 'Факты', items: 'Сводки и карточки', vectors: 'Векторы',
};

function Activity({ stats }: { stats: api.Metrics }) {
  const { today, queue } = stats;
  const costs = stats.models.map(row => row.known_usd).filter((v): v is number => v !== null);
  return <section className="gp-card">
    <div className="gp-row"><h2>Нагрузка</h2><small>С {formatTime(stats.since)}</small></div>
    <dl className="gp-fields">
      <div><dt>Входящие</dt><dd>{stats.incoming}</dd></div>
      <div><dt>Потеря актуальности</dt><dd>{stats.stale_rate == null ? '—' :
        (100 * stats.stale_rate).toFixed(1) + '% · ' + stats.stale + ' из ' + stats.incoming}</dd></div>
      <div><dt>Учтённая стоимость</dt><dd>{!stats.models.length ? 'Нет вызовов' :
        money(costs.length ? costs.reduce((sum, n) => sum + n, 0) : null)}</dd></div>
      <div><dt>Очередь сейчас</dt><dd>{queue.waiting} ждут · {queue.running} в работе
        <small>Уведомлений {queue.notifications}</small></dd></div>
    </dl>
    {stats.models.length > 0 && <div className="table-scroll">
      <table><thead><tr><th>Модель</th><th>Вызовы<br/>на 100</th><th>Токены<br/>вход / выход</th>
        <th>Стоимость</th><th>Очередь<br/>p50 / p95</th><th>Модель<br/>p50 / p95</th><th>Сбои</th></tr></thead>
        <tbody>{stats.models.map(row => <tr key={row.provider + row.model}>
          <td>{labels[row.provider]}<small>{row.model || 'Нет данных'}</small></td>
          <td>{row.per_100?.toFixed(1) ?? '—'}<small>Всего {row.calls}</small></td>
          <td>{row.input_tokens ?? '—'} / {row.output_tokens ?? '—'}<small>Полных отчётов {row.token_reports}</small></td>
          <td>{money(row.known_usd)}<small>Цен {row.priced} из {row.calls}</small></td>
          <td>{row.queue_p50 ?? '—'} / {row.queue_p95 ?? '—'}</td>
          <td>{row.model_p50 ?? '—'} / {row.model_p95 ?? '—'}</td>
          <td>{row.failed}<small>В работе {row.pending}</small></td>
        </tr>)}</tbody>
      </table>
    </div>}
    <p>Задержка в миллисекундах. Токены и расходы учтены по доступным отчётам моделей.</p>
    {stats.uncertain > 0 && <p className="notice">Отправок без подтверждения · {stats.uncertain}.
      Автоматической досылки нет.</p>}
    <h3>Суточный бюджет · {today.day}</h3>
    <p>{today.known_usd == null ? 'Нет подтверждённых расходов' : money(today.known_usd)}
      {today.limit_usd != null && ' из ' + money(today.limit_usd)}
      {today.unknown > 0 && ' · Без цены ' + today.unknown}</p>
    <div className="gp-fields">{providers.map(key => {
      const budget = today.budgets[key];
      return <div key={key} className="gp-usage">
        <span>{labels[key]} <b>{budget.used} / {budget.limit}</b></span>
        <progress max={budget.limit || 1} value={Math.min(budget.limit, budget.used)} aria-label={labels[key]} />
        {budget.reason && <strong>{reasons[budget.reason] || budget.reason}</strong>}
      </div>;
    })}</div>
    <details><summary>Хранение и остаток обработки</summary>
      <div className="gp-fields"><dl>{Object.entries(stats.storage).map(([key, value]) =>
        <div key={key}><dt>{storage[key]}</dt><dd>{formatBytes(value.bytes)} · {value.count} записей</dd></div>)}</dl>
        <dl>{Object.entries(stats.backlog).map(([key, n]) =>
          <div key={key}><dt>{backlog[key]}</dt><dd>{n}</dd></div>)}</dl></div>
      <p>Объём полезных данных без служебных страниц SQLite. Общие факты могут учитываться в нескольких группах.</p>
    </details>
  </section>;
}

function Log({ records, nextPage, reset, first }: {
  records: api.Decisions; nextPage: (id: number) => void; reset: () => void; first: boolean;
}) {
  return <section className="gp-card">
    <div className="gp-row"><h2>Журнал решений</h2>
      {!first && <button className="btn-subtle" onClick={reset}>К последним</button>}
    </div>
    {!records.items.length && <p>За этот период событий нет.</p>}
    {records.items.map(row => <article key={row.id} className="gp-trace">
      <div className="gp-row">
        <b>{liquid[row.liquid]}</b><small>{formatTime(row.steps[0]?.at)} · Тема {row.topic} · {modes[row.mode]}</small>
      </div>
      <ol>{row.steps.map((step, i) => <li key={i} title={formatTime(step.at)}>
        <small>{stages[step.stage] || step.stage}</small>
        {reasons[step.reason] || step.reason}
      </li>)}</ol>
      <small>Событие {row.id.slice(0, 10)} · Версия {row.version}</small>
    </article>)}
    {records.next !== null && <button className="btn-subtle" onClick={() => nextPage(records.next!)}>Более ранние</button>}
  </section>;
}

export default function Diagnostics({ chat }: { chat: string }) {
  const [hours, period] = useState(24);
  const [before, page] = useState<number>();
  const [result, set] = useState<[api.Metrics, api.Decisions]>();
  const [error, fail] = useState(false);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    let current = true;
    fail(false);
    set(undefined);
    Promise.all([api.metrics(chat, hours), api.decisions(chat, hours, before)])
      .then(next => { if (current) set(next); })
      .catch(() => { if (current) fail(true); });
    return () => { current = false; };
  }, [chat, hours, before, attempt]);
  return <>
    <div className="gp-row">
      <label>Период наблюдения
        <select aria-label="Период наблюдения" value={hours} onChange={e => {
          page(undefined); period(Number(e.target.value));
        }}>
          {[[1, 'Час'], [24, 'Сутки'], [168, 'Неделя'], [720, '30 дней'], [2160, '90 дней']].map(([n, title]) =>
            <option key={n} value={n}>{title}</option>)}
        </select>
      </label>
      <button className="btn-subtle" onClick={() => retry(n => n + 1)}>Обновить отчёт</button>
    </div>
    {error ? <p className="notice" role="alert">Не удалось загрузить отчёт.</p> : !result ? <p>Загрузка отчёта…</p> :
      <><Activity stats={result[0]} /><Log records={result[1]} nextPage={page}
        reset={() => page(undefined)} first={before === undefined} /></>}
  </>;
}
