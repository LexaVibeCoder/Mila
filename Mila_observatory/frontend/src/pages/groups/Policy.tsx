import React, { useState } from 'react';
import * as api from '../../api/groups';
import type { Group, Mode, Overview, Options, Provider } from '../../api/groups';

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
  return <details>
    <summary>Какие данные получают модели</summary>
    <div className="gp-disclosure">
      {providers.map(key => <div key={key}>
        <b>{labels[key]}</b> · {key === 'liquid' ? model : data.providers[key].models.join(', ') || 'нет модели'}
        <p>{data.providers[key].data}</p>
      </div>)}
    </div>
  </details>;
}

export function GlobalPolicy({ data, busy, save }: Controls) {
  const [values, set] = useState(data.defaults);
  const changed = JSON.stringify(values) !== JSON.stringify(data.defaults);
  const disabled = busy || !values.decision_model.trim() || !changed;
  const [open, toggle] = useState(false);
  return <section className="gp-card gp-global">
    <div className="gp-row">
      <div>
        <h2>Добавление групп</h2>
        <p>{data.defaults.auto_add
          ? 'При новом сообщении в ещё не добавленной группе Мила добавит её сама. Удалённые группы не добавляются снова. Участие зависит от общего доступа.'
          : 'Мила работает только с добавленными группами.'}</p>
        <small>Мила не вступает в новые чаты. В форуме автоматически добавляется только первая открытая тема.</small>
      </div>
      <label className="gp-add-mode">Режим добавления
        <select value={data.defaults.auto_add ? 'auto' : 'manual'} disabled={busy || changed}
          aria-label="Режим добавления" onChange={e => {
            const auto_add = e.target.value === 'auto';
            save(() => api.setDefaults(data.version, { ...data.defaults, auto_add }),
              auto_add ? 'Автоматическое добавление включено.' : 'Автоматическое добавление выключено.');
          }}>
          <option value="manual">Вручную</option>
          <option value="auto">Автоматически</option>
        </select>
      </label>
    </div>
    <div className="gp-row gp-status">
      <div className="gp-buttons">
        <small>Для всех групп <span className={'gp-mode ' + data.defaults.mode}>{modes[data.defaults.mode]}</span></small>
        <button className="btn-subtle" aria-expanded={open} aria-controls="gp-defaults"
          onClick={() => toggle(!open)}>{open ? 'Скрыть общие настройки' : 'Общие настройки'}</button>
      </div>
      {data.defaults.mode !== 'off' && <button className="gp-stop" disabled={busy} onClick={() =>
        save(() => api.setDefaults(data.version, { ...data.defaults, mode: 'off' }), 'Все группы остановлены.')
      }>Остановить все группы</button>}
    </div>
    {(data.defaults.mode !== 'active' || !data.defaults.external) &&
      <p>Чтобы Мила могла общаться в разрешённых группах, включите «Участие» и разрешите обращения к моделям в общих настройках.</p>}
    <form id="gp-defaults" hidden={!open} onSubmit={e => {
      e.preventDefault();
      if (disabled) return;
      save(() => api.setDefaults(data.version, values), 'Общие настройки сохранены.');
    }}>
      <div className="gp-fields">
        <Switch label="Режим для всех групп" value={values.mode} onChange={mode => set({ ...values, mode })} />
        <label className="gp-check"><input type="checkbox" checked={values.external}
          onChange={e => set({ ...values, external: e.target.checked })} /> Разрешить вызовы моделей</label>
      </div>
      <p>Это верхняя граница доступа: выключенная или поставленная на паузу группа не возобновится сама.
        В режиме наблюдения Мила может передавать данные моделям, но не отвечает.</p>
      <details className="gp-fold" onInvalidCapture={e => { e.currentTarget.open = true; }}>
        <summary>Модель фонового выбора</summary>
        <label>Модель фонового выбора
          <input required maxLength={160} autoComplete="off" value={values.decision_model}
            onChange={e => set({ ...values, decision_model: e.target.value })} />
        </label>
      </details>
      {values.external && values.mode !== 'off' && <Disclosure data={data} model={values.decision_model} />}
      <div className="gp-buttons">
        <button className="gp-primary" disabled={disabled}>Применить для всех</button>
        {changed && <button type="button" className="btn-subtle" disabled={busy}
          onClick={() => set(data.defaults)}>Отменить изменения</button>}
      </div>
    </form>
  </section>;
}

function localTime(seconds: number) {
  if (!seconds) return '';
  const date = new Date(seconds * 1000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function LimitInput({ label, value, max, onChange, decimal = false }: {
  label: string; value: number | null; max: number; onChange: (value: number | null) => void; decimal?: boolean;
}) {
  return <label>{label}
    <input type="number" min={0} max={max} step={decimal ? 'any' : 1} placeholder="Без лимита"
      aria-label={label} value={value ?? ''}
      onChange={e => onChange(e.target.value === '' ? null : Number(e.target.value))} />
  </label>;
}

function LimitSettings({ values, set }: { values: Options; set: (options: Options) => void }) {
  const configured = [...Object.values(values.limits), values.sends_per_minute].filter(value => value != null).length;
  return <details className="gp-fold" onInvalidCapture={e => { e.currentTarget.open = true; }}>
    <summary>Лимиты <small>· {configured ? 'Задано: ' + configured : 'Без ограничений'}</small></summary>
    <div className="gp-details">
      <p>Необязательные ограничения. Оставьте поле пустым, чтобы снять лимит. Ноль полностью запрещает соответствующее действие.</p>
      <div className="gp-fields">
        {providers.map(key => <LimitInput key={key} label={labels[key] + ', запросов в день'}
          max={limits[key]} value={values.limits[key]} onChange={value => set({
            ...values, limits: { ...values.limits, [key]: value },
          })} />)}
        <LimitInput label="Порог в USD за сутки" decimal max={10000} value={values.limits.usd}
          onChange={usd => set({ ...values, limits: { ...values.limits, usd } })} />
        <LimitInput label="Отправок в минуту" max={60} value={values.sends_per_minute}
          onChange={sends_per_minute => set({ ...values, sends_per_minute })} />
      </div>
      {values.limits.usd != null && <p>Стоимость становится известна после ответа и может превысить порог на один запрос.
        При заданном пороге неизвестная цена приостанавливает следующие вызовы.</p>}
    </div>
  </details>;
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
  const removed = !group && data.removed_groups?.some(item => item.id === id);
  const validId = group || /^-?[1-9][0-9]{0,18}$/.test(id);
  const unchanged = group && JSON.stringify(group.options) === JSON.stringify(options);
  const invalid = !validId || !valid || duplicate || removed || unchanged || busy;

  const modeControl = <Switch label="Режим группы" value={values.mode}
    onChange={mode => set({ ...values, mode })} />;
  return <form className="gp-card" onSubmit={e => {
    e.preventDefault();
    if (invalid) return;
    save(() => api.setGroup(id, group?.version || 0, options), group
      ? 'Настройки группы сохранены.' : 'Группа добавлена.', id);
  }}>
    <h2>{group ? 'Настройки группы' : 'Добавить группу вручную'}</h2>
    {!group ? <>
      <label>ID чата в Telegram
        <input required pattern="-?[1-9][0-9]{0,18}" placeholder="-100…" aria-label="ID чата в Telegram"
          value={id} onChange={e => setId(e.target.value.trim())} />
      </label>
      <p>По умолчанию Мила сможет участвовать в этой беседе, если общий доступ разрешён.</p>
    </> : <>
      {modeControl}
      <p>В режиме участия Мила сама решает, когда ответить, вступить в разговор или уместно начать новую тему.
        Наблюдение не отправляет сообщения, выключение останавливает работу с группой.</p>
    </>}
    {duplicate && <p className="notice">Эта группа уже есть. Выберите её в списке.</p>}
    {removed && <p className="notice">Эта группа была удалена. Восстановите её в разделе «Удалённые группы» ниже.</p>}
    {!valid && <p role="alert" className="notice">Проверьте ID тем. Допустимо до 256 целых чисел.</p>}
    <details className="gp-fold" onInvalidCapture={e => { e.currentTarget.open = true; }}>
      <summary>Дополнительные настройки</summary>
      <div className="gp-details">
        <div className="gp-fields">
          {!group && modeControl}
          <label>Разрешённые темы
            <input aria-label="Разрешённые темы" value={topics} onChange={e => setTopics(e.target.value)} />
          </label>
          <label>Пауза до · местное время
            <input type="datetime-local" value={localTime(values.mute_until)}
              onChange={e => set({ ...values, mute_until: e.target.value ? Date.parse(e.target.value) / 1000 : 0 })} />
          </label>
        </div>
        <p>Для обычной группы укажите 0, для форума перечислите ID тем через запятую. Пустой список закрывает все темы.</p>
        <label className="gp-check"><input type="checkbox" checked={values.initiative}
          onChange={e => set({ ...values, initiative: e.target.checked })} /> Разрешить Миле самой начинать разговор</label>
        <details className="gp-fold">
          <summary>Доступ к моделям <small>· {values.providers.map(key => labels[key]).join(', ') || 'Нет разрешений'}</small></summary>
          <div className="gp-details">
            <p>Каждая отметка разрешает обработку указанных данных. Для наблюдения доступны только Liquid и основная модель.</p>
            {providers.map(key => {
              const { models, data: description } = data.providers[key];
              const checked = values.providers.includes(key);
              return <div key={key} className="gp-topic">
                <label className="gp-check">
                  <input type="checkbox" checked={checked} onChange={() => set({ ...values, providers: checked
                    ? values.providers.filter(provider => provider !== key) : [...values.providers, key] })} />
                  {labels[key]} · {models.join(', ') || 'нет модели'}
                </label>
                <p>{description}</p>
              </div>;
            })}
          </div>
        </details>
        <div className="gp-fields">
          <label>Архив, дней<input type="number" required min={1} max={365} value={values.archive_days}
            onChange={e => set({ ...values, archive_days: Number(e.target.value) })} /></label>
          <label>Диагностика, дней<input type="number" required min={1} max={90} value={values.diagnostic_days}
            onChange={e => set({ ...values, diagnostic_days: Number(e.target.value) })} /></label>
        </div>
      </div>
    </details>
    <LimitSettings values={values} set={set} />
    <p>Ходы сохраняются в Журнале ходов автоматически.</p>
    <div className="gp-row"><button className="gp-primary" disabled={!!invalid}>
      {group ? 'Сохранить настройки' : 'Добавить группу'}
    </button></div>
  </form>;
}
