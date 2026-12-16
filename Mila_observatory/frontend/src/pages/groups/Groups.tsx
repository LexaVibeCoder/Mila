import React, { useCallback, useEffect, useRef, useState } from 'react';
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
};


function Status({ group, busy, save }: Controls & { group: api.Group }) {
  const current = group.topics.find(topic => topic.id === group.focus);
  const last = group.last_exit;
  return <section className="gp-card">
    <div className="gp-row">
      <h2>{group.name || 'Название пока неизвестно'} <small>{group.id}</small></h2>
      <button className="gp-stop" disabled={busy || group.options.mode === 'off'}
        onClick={() => save(() => api.stop(group.id), 'Группа остановлена. История сохранена.')}>
        Остановить группу
      </button>
    </div>
    <dl className="gp-fields">
      <div><dt>Сейчас читает</dt><dd>{current ? current.name || 'Тема ' + current.id : 'Вне группы'}</dd></div>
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
    <p>Остановка отменяет очередь и будущие действия. Память и уже отправленные сообщения сохраняются.</p>
  </section>;
}

export default function Groups() {
  const [data, setData] = useState<api.Overview>();
  const [selected, select] = useState<string>();
  const [panel, show] = useState("settings");
  const [busy, setBusy] = useState(false);
  const [offline, setOffline] = useState(false);
  const [notice, setNotice] = useState('');
  const serial = useRef(0);
  const refresh = useCallback(async () => {
    const ticket = ++serial.current;
    try {
      const next = await api.overview();
      if (serial.current !== ticket) return;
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

  const save: Controls['save'] = async (op, message, id) => {
    setBusy(true);
    setNotice('');
    try {
      await op();
      if (id) select(id);
      setNotice(message);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : 'Не удалось сохранить настройки.');
    } finally {
      await refresh();
      setBusy(false);
    }
  };

  const group = data?.groups.find(item => item.id === (selected ?? data.groups[0]?.id));
  const controls = data && { data, save, busy };
  return <div className="groups">
    <header className="gp-row"><h1>Группы</h1>
      <button className="btn-subtle" onClick={refresh}>Обновить</button>
    </header>
    {offline && <p className="notice" role="alert">Связь прервана. Данные могут быть устаревшими.</p>}
    {notice && <p className="gp-feedback" role="status">{notice}</p>}
    {!data && !offline && <p>Загрузка…</p>}
    {data && controls && <>
      <GlobalPolicy key={data.version} {...controls} />
      <div className="gp-row gp-chooser">
        <label>Выбранная группа
          <select aria-label="Выбранная группа" value={group?.id ?? ''} disabled={busy}
            onChange={e => { select(e.target.value); setNotice(''); }}>
            <option value="">Новая группа</option>
            {data.groups.map(row => <option key={row.id} value={row.id}>
              {row.name || 'Группа'} · {row.id} · {modes[row.options.mode]}
            </option>)}
          </select>
        </label>
        <button className="btn-subtle" disabled={busy || !group}
          onClick={() => { select(''); setNotice(''); }}>+ Новая группа</button>
      </div>
      {group && <Status {...controls} group={group} />}
      {group && <nav className="gp-tabs" aria-label="Вкладки группы">
        <button aria-pressed={panel === "settings"} onClick={() => show("settings")}>Доступ</button>
        <button aria-pressed={panel === "diagnostics"} onClick={() => show("diagnostics")}>Решения и нагрузка</button>
        <button aria-pressed={panel === "memory"} onClick={() => show("memory")}>Память</button>
      </nav>}
      {group && panel === "diagnostics" && <Diagnostics key={group.id} chat={group.id} />}
      {group && panel === "memory" && <Memory key={group.id} group={group} busy={busy} save={save} />}
      <div hidden={!!group && panel !== "settings"}>
        <GroupPolicy key={(group?.id || "new") + "-" + group?.version} {...controls} group={group} />
      </div>
    </>}
  </div>;
}
