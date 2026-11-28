import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { DashboardData, getDashboard, getSleepStatus, SleepStatus, StatusData } from '../api/client';
import './dashboard.css';

const number = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 });
const kinds: Record<string, string> = {
  message: 'Сообщение', notification: 'Уведомление', proactive: 'Проактивный ход',
};
const eventLabels: Record<string, string> = {
  sleep: 'Начало сна', wake: 'Пробуждение', config: 'Расписание сна',
  config_update: 'Конфигурация', config_reload: 'Конфигурация', model_change: 'Модели',
  test_query: 'Проверка модели', tool_change: 'Инструменты', persona_reset: 'Персона',
  persona_update: 'Персона', faiss_rebuild: 'Индекс памяти', user_update: 'Профиль',
  portrait: 'Портрет', proactive_trigger: 'Проактивность', memory_update: 'Память',
  memory_delete: 'Память', memory_create: 'Память', test_chat_create: 'Новый тестовый чат',
  test_chat_update: 'Тестовый чат', test_chat_delete: 'Удаление тестового чата',
  test_chat_clear: 'Очистка чата', test_chat_message: 'Тестовый чат',
};

function presenceText(status: StatusData, sleep: SleepStatus | null) {
  const presence = status.presence;
  const phases: Record<string, string> = {
    rolling_back: 'Откатывает изменения', committing: 'Сохраняет результаты',
    reflection: 'Рефлексирует', dormant: 'Спит',
  };
  if (sleep?.state === 'sleep_error') return ['Ошибка сна', sleep.error_message];
  if (sleep && phases[sleep.current_stage]) {
    const tasks = Object.values(sleep.processes ?? {});
    let detail = '';
    if (sleep.wake_requested) detail = 'Запрошено пробуждение';
    else if (sleep.current_stage === 'reflection' && tasks.length) {
      detail = `Завершено задач: ${tasks.filter(task => task === 'completed').length} из ${tasks.length}`;
    } else if (sleep.current_stage === 'dormant') {
      detail = sleep.remaining_seconds == null ? 'Рефлексия завершена' :
        `До пробуждения ≈ ${Math.ceil(sleep.remaining_seconds / 60)} мин`;
    }
    return [phases[sleep.current_stage], detail];
  }
  if (!sleep && (status.sleep_mode || presence?.state === 'sleep')) return ['Сон', 'Фаза сна недоступна'];
  if (presence?.state === 'dialog') {
    const focus = presence.focus_user_name || presence.focus_chat_id;
    return ['В диалоге', focus ? `Собеседник · ${focus}` : presence.note];
  }
  if (presence?.state === 'working') return ['Занята', presence.note];
  if (presence?.state === 'rest' || (sleep?.state === 'awake' && presence?.state === 'sleep')) {
    return ['Отдыхает', presence.state === 'rest' ? presence.note : ''];
  }
  return ['Состояние неизвестно', ''];
}

// API timestamps already use Mila’s timezone. Keep that offset on remote clients.
function Stamp({ iso }: { iso: string }) {
  if (!iso) return <>—</>;
  if (!/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(iso)) return <>{iso}</>;
  return <time dateTime={iso} title={iso}>
    {iso.slice(8, 10)}.{iso.slice(5, 7)} · {iso.slice(11, 19)}
  </time>;
}

function uptime(seconds: number | null) {
  if (seconds == null) return '—';
  if (seconds < 60) return '< 1 мин';
  if (seconds < 3600) return `${Math.floor(seconds / 60)} мин`;
  return `${Math.floor(seconds / 3600)} ч ${Math.floor(seconds % 3600 / 60)} мин`;
}

export default function Dashboard() {
  const [data, setData] = useState<DashboardData | null>(null);
  const [sleep, setSleep] = useState<SleepStatus | null>(null);
  const [error, setError] = useState('');
  const [updated, setUpdated] = useState<Date | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      setLoading(true);
      try {
        const [dashboard, sleepStatus] = await Promise.all([getDashboard(), getSleepStatus().catch(() => null)]);
        if (!active) return;
        setData(dashboard);
        setSleep(sleepStatus);
        setUpdated(new Date());
        setError('');
      } catch (e) {
        if (active) setError(e instanceof Error ? e.message : 'Ошибка соединения');
      } finally {
        if (active) {
          setLoading(false);
          timer = setTimeout(poll, 5000);
        }
      }
    }
    poll();
    return () => { active = false; clearTimeout(timer); };
  }, [refresh]);

  const status = data?.status;
  const [state, detail] = status ? presenceText(status, sleep) : ['', ''];
  const showSleep = (sleep && sleep.state !== 'awake') || status?.sleep_mode || (!sleep && status?.presence?.state === 'sleep');
  const turns = data?.recent_turns ?? [];
  const latency = data?.turn_latency;

  return (
    <div className="overview">
      <header className="overview-header">
        <h1>Обзор</h1>
        <div className="sync">
          {updated && <span>Обновлено в {updated.toLocaleTimeString('ru-RU')}</span>}
          <button className="btn-subtle" disabled={loading} onClick={() => setRefresh(n => n + 1)}>
            <span aria-hidden="true">↻</span> Обновить
          </button>
        </div>
      </header>
      {error && <div className="notice" role="alert">
        {data ? 'Не удалось обновить обзор. Показаны последние полученные данные.' : 'Не удалось загрузить обзор.'}
        <details><summary>Подробности</summary>{error}</details>
      </div>}
      {!data && !error && <p className="muted" role="status">Загружаем состояние Милы…</p>}
      {data && status && latency && <>
        <section className="presence-card">
          <div className="presence-top">
            <div className="presence-copy">
              <p className="eyebrow">Состояние Милы</p>
              <h2>{state}</h2>
              {detail && <p className="presence-detail">{detail}</p>}
              <div className="presence-actions">
                <Link className="text-link" to="/state-agent">
                  Изменить потребности <span aria-hidden="true">→</span>
                </Link>
                <Link className="text-link" to="/sleep">
                  {showSleep ? 'Подробности сна' : 'Управление сном'} <span aria-hidden="true">→</span>
                </Link>
              </div>
            </div>
            <div className="signal-map" aria-hidden="true">
              <div className="signal-rings"><img src="/icons/android-chrome-192x192.png" alt="" /></div>
            </div>
          </div>
          <div className="presence-footer">
            <span className="server-state"><i className={error ? 'stale' : status.status === 'online' ? 'online' : ''} />
              {error ? 'Связь прервана' : status.status === 'online' ? 'Сервер доступен' : 'Сервер недоступен'}</span>
            <span>Аптайм <b>{uptime(status.uptime)}</b></span>
            <Link to="/model">Модель <b>{status.model || '—'}</b> <span aria-hidden="true">↗</span></Link>
            <Link to="/config">Конфигурация <b>v{status.runtime_config_version}</b></Link>
          </div>
        </section>

        <div className="metric-grid">
          <section className="metric">
            <h2>Сообщения</h2><strong>{number.format(status.messages_total)}</strong>
            <p>Фрагментов в базе</p>
          </section>
          <Link className="metric" to="/memory">
            <h2>Память <span aria-hidden="true">↗</span></h2><strong>{number.format(status.memories_total)}</strong>
            <p>Сохранено воспоминаний</p>
          </Link>
          <section className="metric">
            <h2>Длительность хода</h2><strong>{latency.p50_seconds == null ? '—' : number.format(latency.p50_seconds)}
              {latency.p50_seconds != null && <small> с</small>}</strong>
            <p>{latency.p95_seconds == null ? 'Пока нет замеров' :
              `Медиана · p95 ${number.format(latency.p95_seconds)} с · замеров: ${latency.count}`}</p>
          </section>
        </div>

        <div className="activity-grid">
          <section className="activity-card">
            <header><h2>Последние ходы</h2><Link className="text-link" to="/pipeline">Весь журнал <span aria-hidden="true">→</span></Link></header>
            {turns.length ? <ul className="turns">{turns.map(turn => (
              <li key={turn.filename}>
                <Link to={'/pipeline?' + new URLSearchParams({ log: turn.filename })}>
                  <span className={'turn-marker ' + (turn.success ? 'ok' : 'failed')} aria-hidden="true">{turn.success ? '✓' : '!'}</span>
                  <span className="turn-summary"><b>{kinds[turn.kind] || 'Ход пайплайна'}</b><Stamp iso={turn.timestamp} /></span>
                  <span className="turn-result">{turn.success ? 'Успешно' : 'Ошибка'}<small>{turn.duration_seconds != null && `${number.format(turn.duration_seconds)} с`}</small></span>
                  <span aria-hidden="true" className="chevron">›</span>
                </Link>
              </li>
            ))}</ul> : <p className="empty-note">Здесь появятся завершённые ходы Милы.</p>}
          </section>
          <section className="activity-card">
            <header><h2>События панели</h2></header>
            {data.recent_events.length ? <ol className="event-feed">{data.recent_events.slice().reverse().map((ev, i) => (
              <li key={ev.timestamp + ev.type + i}>
                <div><b>{eventLabels[ev.type] || ev.type}</b><Stamp iso={ev.timestamp} /></div>
                <p>{ev.description}</p>
              </li>
            ))}</ol> : <p className="empty-note">С начала работы сервера событий ещё не было.</p>}
          </section>
        </div>
      </>}
    </div>
  );
}
