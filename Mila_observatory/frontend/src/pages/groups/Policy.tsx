import React, { useState } from 'react';
import * as api from '../../api/groups';
import type { Group, Mode, Overview, Provider } from '../../api/groups';

export const modes = { off: 'Выключено', shadow: 'Наблюдение', active: 'Участие' };
export const labels: Record<Provider, string> = {
  liquid: 'Liquid', main: 'Основная модель', night: 'Ночное обучение',
  embeddings: 'Эмбеддинги', reranker: 'Ранжирование', media: 'Медиа',
};
const limits: Record<Provider, number> = {
  liquid: 100000, main: 10000, night: 10000, embeddings: 10000, reranker: 10000, media: 10000,
};
export const providers = Object.keys(labels) as Provider[];
export type Controls = {
  data: Overview;
  busy: boolean;
  save: (op: () => Promise<unknown>, message: string, id?: string) => void;
};

function Switch({ label, value, onChange }: { label: string; value: Mode; onChange: (mode: Mode) => void }) {
  return <label>{label}
    <select value={value} aria-label={label} onChange={e => onChange(e.target.value as Mode)}>
      {Object.entries(modes).map(([key, title]) => <option key={key} value={key}>{title}</option>)}
    </select>
  </label>;
}

function Disclosure({ data, model }: { data: Overview; model: string }) {
  return <div className="gp-disclosure">
    {providers.map(key => <div key={key}>
      <b>{labels[key]}</b> · {key === 'liquid' ? model : data.providers[key].models.join(', ') || 'нет модели'}
      <p>{data.providers[key].data}</p>
    </div>)}
  </div>;
}

export function GlobalPolicy({ data, busy, save }: Controls) {
  const [values, set] = useState(data.defaults);
  const hasDetails = data.groups.some(group => group.options.journal_details);
  const disabled = busy || !values.decision_model.trim() || JSON.stringify(values) === JSON.stringify(data.defaults);
  const [open, toggle] = useState(false);
  return <section className="gp-global">
    <div className="gp-row">
      <div className="gp-buttons">
        <button className="btn-subtle" aria-expanded={open} aria-controls="gp-defaults"
          onClick={() => toggle(!open)}>{open ? 'Скрыть общие настройки' : 'Общие настройки'}</button>
        <small>Для всех <span className={'gp-mode ' + data.defaults.mode}>{modes[data.defaults.mode]}</span></small>
      </div>
      {data.defaults.mode !== 'off' && <button className="gp-stop" disabled={busy} onClick={() =>
        save(() => api.setDefaults(data.version, { ...data.defaults, mode: 'off' }), 'Все группы остановлены.')
      }>Остановить все группы</button>}
    </div>
    {hasDetails && <small>Остановка или смена настроек удалит промпты и контекст из журнала затронутых групп.</small>}
    <form id="gp-defaults" className="gp-card" hidden={!open} onSubmit={e => {
      e.preventDefault();
      if (disabled || (hasDetails &&
        !window.confirm('Изменение общего доступа удалит промпты и контекст из журнала всех групп. Продолжить?'))) return;
      save(() => api.setDefaults(data.version, values), 'Общие настройки сохранены.');
    }}>
      <div className="gp-fields">
        <Switch label="Режим для всех групп" value={values.mode} onChange={mode => set({ ...values, mode })} />
        <label>Модель фонового выбора
          <input required maxLength={160} autoComplete="off" value={values.decision_model}
            onChange={e => set({ ...values, decision_model: e.target.value })} />
        </label>
        <label className="gp-check"><input type="checkbox" checked={values.external}
          onChange={e => set({ ...values, external: e.target.checked })} /> Разрешить вызовы моделей</label>
      </div>
      <p>В каждой группе действуют дополнительные ограничения. В режиме наблюдения Мила может передать данные
        моделям, но не отвечает и не отмечает сообщения прочитанными.</p>
      {values.external && values.mode !== 'off' && <Disclosure data={data} model={values.decision_model} />}
      <button className="gp-primary" disabled={disabled}>Применить для всех</button>
    </form>
  </section>;
}

function localTime(seconds: number) {
  if (!seconds) return '';
  const date = new Date(seconds * 1000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

export function GroupPolicy({ data, group, busy, save }: Controls & { group?: Group }) {
  const [id, setId] = useState(group?.id || '');
  const [values, set] = useState(group?.options || data.template);
  const [topics, setTopics] = useState(values.topics.join(', '));
  const topicIds = [...new Set(topics.split(/[\s,]+/).filter(Boolean))];
  const valid = topicIds.length <= 256 &&
    topicIds.every(t => /^(0|[1-9]\d{0,9})$/.test(t) && Number(t) <= 2147483647);
  const options = { ...values, topics: topicIds };
  const duplicate = !group && data.groups.some(item => item.id === id);
  const unchanged = group && JSON.stringify(group.options) === JSON.stringify(options);

  return <form className="gp-card" onSubmit={e => {
    e.preventDefault();
    if (!valid || duplicate || unchanged || busy) return;
    if (group?.options.journal_details &&
      !window.confirm('Изменение настроек удалит промпты и контекст из журнала этой группы. Продолжить?')) return;
    save(() => api.setGroup(id, group?.version || 0, options), 'Настройки группы сохранены.', id);
  }}>
    <h2>{group ? 'Настройки группы' : 'Новая группа'}</h2>
    <div className="gp-fields">
      {!group && <label>ID чата в Telegram
        <input required pattern="-?[1-9][0-9]{0,18}" placeholder="-100…" aria-label="ID чата в Telegram"
          value={id} onChange={e => setId(e.target.value.trim())} />
      </label>}
      <Switch label="Режим группы" value={values.mode} onChange={mode => set({ ...values, mode })} />
      <label>Разрешённые темы
        <input aria-label="Разрешённые темы" value={topics} onChange={e => setTopics(e.target.value)} />
      </label>
      <label>Пауза до · местное время
        <input type="datetime-local" value={localTime(values.mute_until)}
          onChange={e => set({ ...values, mute_until: e.target.value ? Date.parse(e.target.value) / 1000 : 0 })} />
      </label>
    </div>
    {duplicate && <p className="notice">Эта группа уже есть. Выберите её в списке.</p>}
    {!valid && <p role="alert" className="notice">Проверьте ID тем. Допустимо до 256 целых чисел.</p>}
    <p>Для обычной группы укажите 0, для форума перечислите ID тем через запятую. Пустой список закрывает все темы.</p>
    <label className="gp-check"><input type="checkbox" checked={values.initiative}
      onChange={e => set({ ...values, initiative: e.target.checked })} /> Разрешить инициативу в близком кругу</label>
    <details className="gp-fold" onInvalidCapture={e => { e.currentTarget.open = true; }}>
      <summary>Модели и лимиты <small>· {values.providers.map(key => labels[key]).join(', ') || 'Нет разрешений'}</small></summary>
      <div className="gp-details">
        <p>Каждая отметка разрешает обработку указанных данных. Для наблюдения доступны только Liquid и основная модель.
          Ноль запросов блокирует вызовы.</p>
        {providers.map(key => {
          const { models, data: description } = data.providers[key];
          const checked = values.providers.includes(key);
          return <div className="gp-provider" key={key}>
            <div>
              <label className="gp-check">
                <input type="checkbox" checked={checked} onChange={() => set({ ...values, providers: checked
                  ? values.providers.filter(provider => provider !== key) : [...values.providers, key] })} />
                {labels[key]} · {models.join(', ') || 'нет модели'}
              </label>
              <p>{description}</p>
            </div>
            <label>Запросов в день<input type="number" min={0} max={limits[key]} required
              aria-label={labels[key] + ', запросов в день'} value={values.limits[key]}
              onChange={e => set({ ...values, limits: { ...values.limits, [key]: Number(e.target.value) } })} />
            </label>
          </div>;
        })}
        <div className="gp-fields">
          <label>Порог в USD за сутки<input type="number" min={0} max={10000} step="any" placeholder="Без порога"
            value={values.limits.usd ?? ''} onChange={e => set({ ...values, limits: {
              ...values.limits, usd: e.target.value === '' ? null : Number(e.target.value),
            } })} /></label>
          <label>Отправок в минуту<input type="number" required min={0} max={60} value={values.sends_per_minute}
            onChange={e => set({ ...values, sends_per_minute: Number(e.target.value) })} /></label>
          <label>Архив, дней<input type="number" required min={1} max={365} value={values.archive_days}
            onChange={e => set({ ...values, archive_days: Number(e.target.value) })} /></label>
          <label>Диагностика, дней<input type="number" required min={1} max={90} value={values.diagnostic_days}
            onChange={e => set({ ...values, diagnostic_days: Number(e.target.value) })} /></label>
        </div>
        <p>Стоимость становится известна после ответа и может превысить порог на один запрос.
          При заданном пороге неизвестная цена приостанавливает следующие вызовы.</p>
      </div>
    </details>
    <details className="gp-fold">
      <summary>Журнал ходов <small>· {values.journal_details ? 'С текстами' : 'Без текстов'}</small></summary>
      <label className="gp-check">
        <input type="checkbox" checked={values.journal_details ?? false} aria-describedby="gp-journal-note"
          onChange={e => set({ ...values, journal_details: e.target.checked })} />
        Сохранять промпт и контекст в Журнале ходов
      </label>
      <p id="gp-journal-note">Только в режиме участия с доступом к основной модели. Тексты хранятся локально
        на срок диагностики, но не дольше срока архива. Смена настроек группы или общего доступа удалит эти тексты.</p>
    </details>
    <div className="gp-row"><button className="gp-primary" disabled={busy || !valid || duplicate || unchanged}>
      {group ? 'Сохранить настройки' : 'Добавить группу'}
    </button></div>
  </form>;
}
