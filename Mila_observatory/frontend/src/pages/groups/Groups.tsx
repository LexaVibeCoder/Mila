import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import * as api from '../../api/groups';
import { GlobalPolicy, GroupPolicy, labels, modes, type Controls } from './Policy';
import Diagnostics from './Diagnostics';
import Memory from './Memory';
import { formatTime } from './shared';
import './groups.css';

const exits: Record<string, string> = {
  disabled: 'группа отключена', idle: 'завершение по таймауту', silent_timeout: 'без прямого обмена',
  switched: 'переход в другую беседу', policy_changed: 'изменение доступа', sleep: 'сон',
  boundary: 'просьба не вмешиваться', restart: 'перезапуск', access_denied: 'нет доступа',
  muted: 'пауза', enter_rest: 'возврат к отдыху', review_timeout: 'истекло время участия',
  removed: 'группа удалена из списка',
};

function groupStatus(group: api.Group, defaults: api.Defaults): { mode: api.Mode | 'muted'; hint: string } {
  // Saved group settings can be more permissive than the actual topic policies.
  const enabled = group.topics.filter(t => t.mode !== 'off');
  const available = enabled.filter(t => !t.muted && t.boundary === null);
  if (!enabled.length) return { mode: 'off', hint: defaults.mode === 'off' ? 'Общий доступ выключен.'
    : group.options.mode === 'off' ? 'Группа отключена.' : 'Нет разрешённых тем.' };
  if (!available.length) return { mode: 'muted', hint: enabled.every(t => t.boundary !== null)
    ? 'Участники попросили Милу не вмешиваться.' : 'Все разрешённые темы на паузе.' };
  const active = available.filter(t => t.mode === 'active');
  if (!active.length) return { mode: 'shadow', hint: 'Мила не отвечает и не отмечает сообщения прочитанными.' };
  if (!defaults.external) return { mode: 'active', hint: 'Вызовы моделей запрещены в общих настройках.' };
  const responding = active.filter(t => t.providers.includes('main'));
  if (!responding.length)
    return { mode: 'active', hint: 'Для ответов нужен доступ к основной модели.' };
  const { limits, sends_per_minute } = group.options;
  if (limits.main === 0 || limits.usd === 0 || sends_per_minute === 0)
    return { mode: 'active', hint: 'Ответы заблокированы нулевым лимитом.' };
  return { mode: 'active', hint: 'Мила сама решает, когда включиться в беседу.' };
}

type Selected = Controls & { group: api.Group };

function Status({ data, group, busy, save, expanded, toggle }: Selected & { expanded: boolean; toggle: () => void }) {
  const { mode, hint } = groupStatus(group, data.defaults);
  const current = group.topics.find(topic => topic.id === group.focus);
  return <div id="gp-group-status" className="gp-row gp-status">
    <div>
      <h2>Сейчас <span className={'gp-mode ' + mode}>{mode === 'muted' ? 'Пауза' : modes[mode]}</span></h2>
      <p>{hint}</p>
      {current ? <small>В беседе: {current.name || (current.id === '0' ? 'Общий чат' : 'Тема ' + current.id)}</small>
        : group.last_contact != null && <small>Последний разговор: {formatTime(group.last_contact)}</small>}
    </div>
    <div className="gp-buttons">
      <button className="gp-primary" aria-expanded={expanded} aria-controls="gp-details"
        onClick={toggle}>{expanded ? 'Свернуть' : 'Настройки и детали'}</button>
      <Link className="btn-subtle gp-journal-link" to={'/pipeline?chat=' + encodeURIComponent(group.id)}>Журнал ходов</Link>
      <button className="gp-stop" disabled={busy || group.options.mode === 'off'}
        title="Отменить очередь и будущие действия, сохранив историю беседы"
        onClick={() => save(() => api.stop(group.id), 'Группа остановлена. История сохранена.')}>
        Остановить группу
      </button>
      <button className="gp-stop" disabled={busy}
        title="Убрать из списка и остановить участие, сохранив историю и журнал"
        onClick={() => {
          if (window.confirm(`Удалить «${group.name || group.id}» из списка? Мила перестанет участвовать в группе, но не выйдет из Telegram. История и журнал сохранятся, а группа вернётся только после ручного восстановления.`))
            save(() => api.removeGroup(group.id, group.version), 'Группа удалена из списка. История сохранена.', '');
        }}>Удалить группу</button>
    </div>
  </div>;
}

function Topics({ group, busy, save }: Selected) {
  const last = group.last_exit;
  return <details className="gp-card gp-fold">
    <summary>Активность и права по темам · {group.topics.length}</summary>
    <dl className="gp-fields">
      <div><dt>Прямой обмен</dt><dd>{formatTime(group.last_contact)}</dd></div>
      <div><dt>Последний выход</dt><dd>{last
        ? <>{exits[last.exit_reason] || last.exit_reason}<small>{formatTime(last.ended)}</small></> : 'Нет данных'}</dd></div>
    </dl>
    <h3>Действующие разрешения</h3>
    {!group.topics.length && <p>Нет разрешённых тем.</p>}
    {group.topics.map(topic => <div key={topic.id} className="gp-topic">
      <div className="gp-row">
        <b>{topic.name || (topic.id === '0' ? 'Общий чат' : 'Тема')} · {topic.id}</b>
        <span className={'gp-mode ' + (topic.muted ? 'muted' : topic.mode)}>
          {topic.boundary !== null ? 'По просьбе участников' : topic.muted ? 'Пауза' : modes[topic.mode]}
        </span>
      </div>
      <p>{topic.providers.map(p => labels[p]).join(' · ') || 'Без вызовов моделей'}
        {topic.initiative && ' · Инициатива разрешена'}</p>
      <p>Уведомлений {topic.notifications} · В очереди Liquid {topic.waiting} · Выполняется {topic.running}</p>
      {topic.boundary !== null && <button disabled={busy} className="btn-subtle" onClick={() => {
        if (window.confirm('Участники попросили не вмешиваться. Снять ограничение этой темы?'))
          save(() => api.resume(group.id, topic.id, group.version), 'Ограничение снято.');
      }}>Снять ограничение темы</button>}
    </div>)}
  </details>;
}

export default function Groups() {
  const [data, setData] = useState<api.Overview>();
  const [selected, select] = useState<string>();
  const [panel, show] = useState("settings");
  const [expanded, expand] = useState(false);
  const [busy, setBusy] = useState(false);
  const [offline, setOffline] = useState(false);
  const [notice, setNotice] = useState('');
  const serial = useRef(0);
  const refresh = useCallback(async () => {
    const ticket = ++serial.current;
    try {
      const next = await api.overview();
      if (serial.current !== ticket) return;
      // Polling must not move the stop button or an open form to a different group.
      select(id => id === undefined ? next.groups[0]?.id ?? '' : id);
      setData(next);
      setOffline(false);
    } catch {
      if (serial.current === ticket) setOffline(true);
    }
  }, []);
  useEffect(() => {
    void refresh();
    const timer = setInterval(refresh, 5000);
    return () => { clearInterval(timer); serial.current++; };
  }, [refresh]);

  const choose = (id: string) => {
    select(id);
    show("settings");
    expand(false);
    setNotice('');
  };

  const save: Controls['save'] = async (op, message, id) => {
    setBusy(true);
    setNotice('');
    try {
      await op();
      if (id !== undefined) choose(id);
      setNotice(message);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : 'Не удалось сохранить настройки.');
    } finally {
      await refresh();
      setBusy(false);
    }
  };

  const group = data?.groups.find(item => item.id === selected);
  const controls = data && { data, save, busy };
  return <div className="groups">
    <header className="gp-row"><h1>Группы</h1>
      <button className="btn-subtle" onClick={refresh}>Обновить</button>
    </header>
    {offline && <p className="notice" role="alert">Связь прервана. Данные могут быть устаревшими.</p>}
    {notice && <p className="gp-feedback" role="status">{notice}</p>}
    {!data && !offline && <p>Загрузка…</p>}
    {data && controls && <>
      <section className="gp-card">
        <div className="gp-row gp-chooser">
          <label>Выбранная группа
            <select aria-label="Выбранная группа" value={group?.id ?? ''} disabled={busy}
              onChange={e => choose(e.target.value)}>
              <option value="">Добавить вручную</option>
              {data.groups.map(row => <option key={row.id} value={row.id}>
                {row.name || 'Группа · ' + row.id}
              </option>)}
            </select>
          </label>
          {group && <button className="btn-subtle" disabled={busy} onClick={() => choose('')}>+ Добавить группу</button>}
        </div>
        {group ? <Status {...controls} group={group} expanded={expanded} toggle={() => expand(!expanded)} />
          : <p>{data.groups.length ? 'Добавьте группу по её ID или выберите существующую.' : 'Пока нет добавленных групп.'}</p>}
      </section>
      <div className="gp-details" id="gp-details" hidden={!!group && !expanded}>
        {group && <nav className="gp-tabs" aria-label="Вкладки группы">
          <button aria-pressed={panel === "settings"} onClick={() => show("settings")}>Настройки</button>
          <button aria-pressed={panel === "diagnostics"} onClick={() => show("diagnostics")}>Решения и нагрузка</button>
          <button aria-pressed={panel === "memory"} onClick={() => show("memory")}>Память</button>
        </nav>}
        {group && expanded && panel === "diagnostics" && <Diagnostics key={group.id} chat={group.id} />}
        {group && expanded && panel === "memory" && <Memory key={group.id} group={group} busy={busy} save={save} />}
        <div className="gp-details" hidden={!!group && panel !== "settings"}>
          <GroupPolicy key={(group?.id || "new") + "-" + group?.version} {...controls} group={group} />
          {group && <Topics key={group.id} {...controls} group={group} />}
        </div>
      </div>
      {!group && !!data.removed_groups?.length && <details className="gp-card gp-fold">
        <summary>Удалённые группы · {data.removed_groups.length}</summary>
        <p>Они не добавляются автоматически. История и настройки сохранены.</p>
        {data.removed_groups.map(row => <div key={row.id} className="gp-topic">
          <div className="gp-row"><b>{row.name || 'Группа · ' + row.id}</b><small>{row.id}</small></div>
          <div className="gp-buttons">
            <button className="btn-subtle" disabled={busy} onClick={() => {
              if (window.confirm(`Вернуть «${row.name || row.id}» с прежними настройками? Режим: ${modes[row.mode] || modes.off}.`))
                save(() => api.restoreGroup(row.id, row.version), 'Группа восстановлена.', row.id);
            }}>Восстановить группу</button>
            <Link className="btn-subtle gp-journal-link" to={'/pipeline?chat=' + encodeURIComponent(row.id)}>Журнал ходов</Link>
          </div>
        </div>)}
      </details>}
      <GlobalPolicy key={data.version} {...controls} />
    </>}
  </div>;
}
