import React, { useEffect, useState } from 'react';
import * as api from '../../api/groups';
import { deleteUser } from '../../api/client';
import type { Controls } from './Policy';
import { formatTime } from './shared';

const kinds: Record<string, string> = {
  ordinary: 'Обычная группа', close_circle: 'Близкий круг', unknown: 'Неизвестно',
  user: 'Человек', bot: 'Бот', self: 'Мила', member: 'Участник', owner: 'Создатель', admin: 'Администратор',
  restricted: 'Ограниченный доступ', roster: 'Синхронизация', update: 'Обновление состава', message: 'Сообщение',
  friend: 'Друг', warm: 'Тёплый знакомый', cold: 'Холодный знакомый', cold_stranger: 'Холодный чужой',
  acquaintance: 'Знакомый', stranger: 'Чужой', fact: 'Факт', portrait: 'Портрет', hint: 'Подсказка',
  plan: 'Обещание', agreement: 'Договорённость', decision: 'Решение', promise: 'Обещание',
  topic: 'Тема', proposal: 'Предложение', rejected: 'Отказ', open: 'Открытый вопрос',
  cancelled: 'Отмена', completed: 'Выполнено', boundary: 'Граница', invitation: 'Приглашение', mila_role: 'Роль Милы',
  public: 'Открытая информация', author: 'Автор и тема', participants: 'Участники',
};
const title = (value?: string) => value ? kinds[value] || value : 'Неизвестно';

function Sources({ items }: { items: api.Evidence[] }) {
  if (!items.length) return <small>В этой теме нет доступного источника.</small>;
  return <details className="gp-sources">
    <summary>Источники · {items.length}</summary>
    {items.map((source, i) => <blockquote key={i}>
      <small>Сообщение {source.message} · версия {source.version} · {title(source.scope)}
        {source.at != null && ' · ' + formatTime(source.at)}</small>
      <p>{source.text || (source.retained ? 'Срок хранения оригинала истёк.' : 'Текст недоступен.')}</p>
      {source.valid_until && <small>Действует до {formatTime(source.valid_until)}</small>}
    </blockquote>)}
  </details>;
}

function Assessment({ info }: { info: api.GroupMemory }) {
  const { assessment: a, roster } = info;
  return <section className="gp-card">
    <div className="gp-row"><h2>{title(info.classification)}</h2>
      <span className={'gp-mode ' + (roster.complete ? 'active' : 'muted')}>
        {roster.complete ? 'Состав подтверждён' : 'Частичный состав'} · {roster.known} из {roster.expected ?? '?'}
      </span>
    </div>
    {!a ? <p>Ночной оценки пока нет.</p> : <>
      <div className="gp-row">
        <strong>Предложено · {title(a.proposal)}</strong>
        <small>Оценка {formatTime(a.evaluated)} · Ночь {a.night} · Подтверждений {a.streak} из 2</small>
      </div>
      {a.stale && <div className="notice">Оценку нужно подтвердить заново. Инициатива ограничена.</div>}
      <div>{a.reason}</div>
      {a.norm && <p>{a.norm.description}{a.norm.restrict && ' · Инициатива ограничена'}</p>}
      <dl className="gp-fields">
        <div><dt>Дней с общением</dt><dd>{a.metrics.active_days ?? '—'}</dd></div>
        <div><dt>Участников в эпизодах</dt><dd>{a.metrics.read_people ?? '—'}</dd></div>
        <div><dt>Пар собеседников</dt><dd>{a.metrics.pairs ?? '—'}</dd></div>
        <div><dt>Дней с участием Милы</dt><dd>{a.metrics.mila_days ?? '—'}</dd></div>
      </dl>
      <p>Подтверждающие эпизоды · {a.evidence.map(id => id.slice(0, 8)).join(', ') || 'нет'}</p>
      <p>Противоречия · {a.contradictions.map(id => id.slice(0, 8)).join(', ') || 'нет'}</p>
    </>}
  </section>;
}

function Preview({ preview }: { preview: api.GroupMemory['preview'] }) {
  return <section className="gp-card gp-preview">
    <h2>Что Мила увидит в этой теме</h2>
    {!preview ? <p>Предпросмотр доступен для подтверждённой темы с активным участием без паузы.</p> : <>
      <p>Память для последних 12 доступных реплик. Состав карточек в ходе зависит от повода и длины беседы.</p>
      <div className="gp-row">
        <b>{preview.group} · {preview.topic || 'Общий чат'}</b>
        <small>{title(preview.type)} · {preview.initiative ? 'Инициатива разрешена' : 'Без инициативы'}</small>
      </div>
      {Object.entries(preview.people).map(([id, person]) => <div className="gp-topic" key={id}>
        <b>{person.name} <small>{title(person.role)} · {title(person.tone)}</small></b>
        {person.details?.map((text, i) => <div key={i}>{text}</div>)}
      </div>)}
      {preview.summaries.map((text, i) => <p key={i}>{text}</p>)}
      {!Object.keys(preview.people).length && !preview.summaries.length && <p>Нет доступных карточек и сводок.</p>}
    </>}
  </section>;
}

function Pager({ offset, more, size, go }: {
  offset: number; more: boolean; size: number; go: (next: number) => void;
}) {
  return offset || more ? <div className="gp-row">
    <button className="btn-subtle" disabled={!offset} onClick={() => go(Math.max(offset - size, 0))}>Назад</button>
    <small>Страница {offset / size + 1}</small>
    <button className="btn-subtle" disabled={!more} onClick={() => go(offset + size)}>Дальше</button>
  </div> : null;
}

function EditFact({ item, apply, busy }: { item: api.CardItem; apply: (text: string) => void; busy: boolean }) {
  const [text, setText] = useState(item.body);
  const [editing, edit] = useState(false);
  if (item.kind !== 'fact' || !item.sources.length) return null;
  return editing ? <form onSubmit={e => { e.preventDefault(); apply(text.trim()); }}>
    <label>Факт для этой темы
      <textarea required maxLength={260} rows={3} value={text} onChange={e => setText(e.target.value)} />
    </label>
    <p>Правка останется в этой теме. Зависящие от прежней версии пункты портрета будут отозваны.</p>
    <div className="gp-row">
      <button className="gp-primary" disabled={busy || !text.trim() || text.trim() === item.body}>Применить правку</button>
      <button type="button" className="btn-subtle" disabled={busy}
        onClick={() => { edit(false); setText(item.body); }}>Отмена</button>
    </div>
  </form> : <button className="btn-subtle" disabled={busy} onClick={() => edit(true)}>Исправить факт</button>;
}

export default function Memory({ group, save, busy }: { group: api.Group } & Pick<Controls, 'save' | 'busy'>) {
  const [topic, choose] = useState(group.focus ?? group.topics.find(t => t.mode === 'active' && !t.muted)?.id
    ?? group.topics[0]?.id ?? '0');
  const [peer, select] = useState<string>();
  const [members, rosterPage] = useState(0);
  const [episodes, episodePage] = useState(0);
  const [revision, reload] = useState(0);
  const [error, fail] = useState(false);
  const [data, set] = useState<api.GroupMemory>();
  const current = group.topics.find(t => t.id === topic);
  const selected = data?.roster.members.find(m => m.user_id === (peer ?? data.roster.members[0]?.user_id));
  const change = (operation: () => Promise<unknown>, message: string, reset = false) => save(async () => {
    await operation();
    if (reset) { select(undefined); rosterPage(0); episodePage(0); }
    reload(n => n + 1);
  }, message);
  useEffect(() => {
    let currentRequest = true;
    set(undefined);
    fail(false);
    api.memory(group.id, topic, members, episodes, peer)
      .then(next => { if (currentRequest) set(next); })
      .catch(() => { if (currentRequest) fail(true); });
    return () => { currentRequest = false; };
  }, [group.id, group.version, topic, members, episodes, peer, revision, current?.mode, current?.muted]);

  return <>
    <div className="gp-row">
      <label>Тема для просмотра
        <select aria-label="Тема для просмотра" value={topic} onChange={e => {
          choose(e.target.value); select(undefined); rosterPage(0); episodePage(0);
        }}>
          {group.topics.map(t => <option key={t.id} value={t.id}>
            {t.name || (t.id === '0' ? 'Общий чат' : 'Тема')} · {t.id}
          </option>)}
        </select>
      </label>
      <button className="btn-subtle" onClick={() => reload(n => n + 1)}>Обновить память</button>
    </div>
    {error ? <p role="alert" className="notice">Не удалось загрузить память группы.</p> :
      !data || data.topic !== topic ? <p>Загрузка памяти…</p> : <>
        <Assessment info={data} />
        <Preview preview={data.preview} />
        <section className="gp-card">
          <h2>Участники и карточки</h2>
          <div className="gp-roster">
            <div>
              {data.roster.members.map(row => <button className="gp-member" key={row.user_id}
                aria-pressed={row.user_id === (peer ?? data.roster.members[0]?.user_id)}
                onClick={() => select(row.user_id)}>
                <b>{row.public_name || title(row.member_kind)} · {row.user_id}</b>
                <small>{title(row.role)} · {title(row.observed_via)} · {formatTime(row.last_seen)}</small>
              </button>)}
              {!data.roster.members.length && <p>Участники пока неизвестны.</p>}
              <Pager offset={members} more={members + 25 < data.roster.known} size={25}
                go={next => { rosterPage(next); select(undefined); }} />
            </div>
            <div>
              {!data.card ? <p>Карточка недоступна для этой аудитории.</p> : <>
                <h3>Знакомство · {title(data.card.tone)}</h3>
                {!data.card.items.length && <p>Нет разрешённых сведений.</p>}
                {data.card.items.map(item => <div className="gp-fact" key={item.id}>
                  <small>{title(item.kind)} · версия {item.version}{item.manual && ' · ручная правка'}</small>
                  <div>{item.body}</div><Sources items={item.sources} />
                  <EditFact item={item} busy={busy} apply={text => change(
                    () => api.correctFact(group.id, topic, item, text), 'Правка применена только в выбранной теме.'
                  )} />
                </div>)}
              </>}
            </div>
          </div>
        </section>
        <section className="gp-card">
          <h2>Актуальные договорённости</h2>
          {!data.agreements.length && <p>Нет доступных договорённостей.</p>}
          {data.agreements.map(item => <div className="gp-topic" key={item.id}>
            <b>{title(item.kind)} {item.owner && ' · ' + item.owner}</b>
            <div>{item.body}</div><Sources items={item.sources} />
          </div>)}
        </section>
        <section className="gp-card">
          <h2>Эпизоды</h2>
          {!data.episodes.length && <p>Нет доступных эпизодов.</p>}
          {data.episodes.map(row => <details key={row.id} className="gp-topic">
            <summary>{formatTime(row.started)} — {formatTime(row.ended)}
              <small> · {row.id.slice(0, 8)} · версия {row.version}{row.gap && ' · есть пропуски'}</small>
            </summary>
            {row.previous && <small>Предыдущий эпизод · {row.previous.slice(0, 8)}</small>}
            {row.items.map((item, i) => <div key={i} className="gp-fact">
              <small>{title(item.kind)} {item.date}</small><div>{item.text}</div><Sources items={item.sources} />
            </div>)}
            {!row.items.length && <p>Нет разрешённых выводов.</p>}
          </details>)}
          <Pager offset={episodes} more={data.more_episodes} size={10} go={episodePage} />
        </section>
        <section className="gp-card gp-actions">
          <h2>Удаление локальных данных</h2>
          <div className="gp-row">
            <div><b>Группа · {group.name || group.id}</b>
              <p>Остановить участие и очистить все темы этой группы. Личные чаты и независимые источники сохранятся.</p>
            </div>
            <button className="gp-stop" disabled={busy} onClick={() => {
              if (window.confirm('Очистить все темы группы ' + group.id + '? Удаление необратимо.'))
                change(() => api.clearGroup(group.id), 'История группы удалена. Группа остановлена.', true);
            }}>Очистить группу</button>
          </div>
          {selected?.member_kind === 'user' && <div className="gp-row">
            <div><b>Собеседник · {selected.public_name || selected.user_id} · {selected.user_id}</b>
              <p>Удалить личную переписку, карточку и связанные данные этого человека во всех группах.
                Чужие реплики могут содержать упоминания о нём.</p>
            </div>
            <button className="gp-stop" disabled={busy} onClick={() => {
              if (window.confirm('Забыть собеседника ' + selected.user_id +
                ' во всех группах и удалить личную историю? Удаление необратимо.'))
                change(() => deleteUser(selected.user_id), 'Карточка и личная история удалены.', true);
            }}>Забыть человека</button>
          </div>}
        </section>
      </>}
  </>;
}
