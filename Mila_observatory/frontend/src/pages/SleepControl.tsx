import React, { useEffect, useState, useCallback, useRef } from 'react';
import {
  getSleepStatus,
  startSleep,
  wakeUp,
  rescheduleWake,
  updateSleepConfig,
  getSleepEstimate,
  getSleepConfig,
  SleepStatus,
  SleepEstimate,
} from '../api/client';

// ─── Styles ───────────────────────────────────────────────────

const styles: Record<string, React.CSSProperties> = {
  page: { maxWidth: '900px' },
  title: { fontSize: '24px', fontWeight: 700, marginBottom: '24px', color: 'var(--text-primary)' },
  grid: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))', gap: '16px', marginBottom: '24px' },
  card: { background: 'var(--bg-card)', borderRadius: '12px', padding: '20px', border: '1px solid var(--border)' },
  cardTitle: { fontSize: '12px', color: 'var(--text-secondary)', textTransform: 'uppercase' as const, letterSpacing: '1px', marginBottom: '8px' },
  cardValue: { fontSize: '28px', fontWeight: 700, color: 'var(--text-primary)' },
  row: { display: 'flex', gap: '12px', alignItems: 'center', flexWrap: 'wrap' as const },
  btn: {
    padding: '10px 24px', borderRadius: '8px', border: 'none', fontSize: '14px',
    fontWeight: 600, cursor: 'pointer', transition: 'all 0.2s',
  },
  btnPrimary: { background: 'var(--accent-fill)', color: '#fff' },
  btnDanger: { background: '#a34248', color: '#fff' },
  btnOutline: { background: 'transparent', color: 'var(--accent)', border: '1px solid var(--accent)' },
  btnDisabled: { background: 'var(--border)', color: 'var(--text-secondary)', cursor: 'not-allowed' },
  section: {
    background: 'var(--bg-card)', borderRadius: '12px', padding: '20px',
    border: '1px solid var(--border)', marginBottom: '16px',
  },
  sectionTitle: { fontSize: '16px', fontWeight: 600, marginBottom: '16px', color: 'var(--text-primary)' },
  label: { fontSize: '13px', color: 'var(--text-secondary)', marginBottom: '4px' },
  input: {
    width: '100%', padding: '8px 12px', borderRadius: '6px', border: '1px solid var(--border)',
    background: 'var(--bg-primary)', color: 'var(--text-primary)', fontSize: '14px',
    marginBottom: '12px', boxSizing: 'border-box' as const,
  },
  select: {
    width: '100%', padding: '8px 12px', borderRadius: '6px', border: '1px solid var(--border)',
    background: 'var(--bg-primary)', color: 'var(--text-primary)', fontSize: '14px',
    marginBottom: '12px',
  },
  inputRow: { display: 'flex', gap: '12px', alignItems: 'flex-end', marginBottom: '12px' },
  hint: { fontSize: '12px', color: 'var(--text-secondary)', marginTop: '4px', fontStyle: 'italic' },
  badge: {
    display: 'inline-block', padding: '4px 12px', borderRadius: '12px',
    fontSize: '12px', fontWeight: 600,
  },
  badgeActive: { background: 'rgba(0,184,148,0.2)', color: 'var(--success)' },
  badgeWarning: { background: 'rgba(255,159,67,0.2)', color: 'var(--warning)' },
  badgeDanger: { background: 'rgba(214,48,49,0.2)', color: 'var(--error)' },
  divider: { height: '1px', background: 'var(--border)', margin: '16px 0' },
  estimateGrid: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))', gap: '12px', marginBottom: '16px' },
  estimateCard: {
    background: 'var(--bg-primary)', borderRadius: '8px', padding: '12px',
    border: '1px solid var(--border)', textAlign: 'center' as const,
  },
  estimateValue: { fontSize: '22px', fontWeight: 700, color: 'var(--accent)' },
  estimateLabel: { fontSize: '11px', color: 'var(--text-secondary)', marginTop: '4px' },
};

// ─── Constants ─────────────────────────────────────────────────

const PROCESS_LABELS: Record<string, string> = {
  diary_analysis: 'Анализ дневника',
  dialog_summarization: 'Суммаризация диалогов',
  user_fact_extraction: 'Извлечение фактов',
  relationships: 'Оценка отношений',
  user_portraits: 'Обновление портретов',
  group_reflection: 'Обработка групповых бесед',
};

const PROCESS_STATUS: Record<string, string> = {
  pending: 'Ожидает запуска',
  running: 'Обрабатывается',
  verifying: 'Проверка результата',
  completed: 'Завершено',
  failed: 'Ошибка',
  cancelled: 'Прервано',
};

const DURATION_PRESETS = [
  { label: 'Auto (based on data)', value: -1 },
  { label: '5 минут', value: 5 },
  { label: '15 минут', value: 15 },
  { label: '30 минут', value: 30 },
  { label: '1 час', value: 60 },
  { label: '2 часа', value: 120 },
  { label: 'Indefinite', value: 0 },
];

function scheduleTime(hour: number | null, minute: number) {
  return hour == null ? '' : `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`;
}

// ─── Component ─────────────────────────────────────────────────

export default function SleepControl() {
  const [status, setStatus] = useState<SleepStatus | null>(null);
  const [statusError, setStatusError] = useState(false);
  const statusRequest = useRef(0);
  const [estimate, setEstimate] = useState<SleepEstimate | null>(null);
  const [error, setError] = useState('');
  const [successMsg, setSuccessMsg] = useState('');
  const [loading, setLoading] = useState(false);
  const [savingConfig, setSavingConfig] = useState(false);
  const [configReady, setConfigReady] = useState(false);
  const [configError, setConfigError] = useState(false);

  // Form state
  const [durationMode, setDurationMode] = useState<string>('auto');
  const [customDuration, setCustomDuration] = useState('30');
  const [saveDiary, setSaveDiary] = useState(false);
  const [startTime, setStartTime] = useState('');
  const [endTime, setEndTime] = useState('');
  const [forcedAwake, setForcedAwake] = useState(false);
  const [wakeDraft, setWakeDraft] = useState<{ sessionId: string; value: string } | null>(null);

  // ─── Data Fetching ───────────────────────────────────────

  const fetchStatus = useCallback(async () => {
    const requestId = ++statusRequest.current;
    try {
      const nextStatus = await getSleepStatus();
      if (requestId === statusRequest.current) {
        setStatus(nextStatus);
        setStatusError(false);
      }
    } catch {
      if (requestId === statusRequest.current) setStatusError(true);
    }
  }, []);

  const fetchEstimate = useCallback(async () => {
    try {
      const e = await getSleepEstimate();
      setEstimate(e);
    } catch {
      // silent
    }
  }, []);

  const fetchConfig = useCallback(async () => {
    try {
      const c = await getSleepConfig();
      setSaveDiary(c.save_processed);
      setStartTime(scheduleTime(c.start_hour, c.start_minute ?? 0));
      setEndTime(scheduleTime(c.end_hour, c.end_minute ?? 0));
      setForcedAwake(c.forced_awake);
      setConfigReady(true);
      setConfigError(false);
    } catch {
      setConfigError(true);
    }
  }, []);

  useEffect(() => {
    fetchStatus();
    fetchEstimate();
    fetchConfig();
    const interval = setInterval(fetchStatus, 3000);
    return () => {
      clearInterval(interval);
      statusRequest.current += 1;
    };
  }, [fetchStatus, fetchEstimate, fetchConfig]);

  // ─── Handlers ────────────────────────────────────────────

  const showSuccess = (msg: string) => {
    setSuccessMsg(msg);
    setTimeout(() => setSuccessMsg(''), 4000);
  };

  const handleStartSleep = async (durationMinutes?: number) => {
    try {
      setError('');
      setLoading(true);
      const result = await startSleep(durationMinutes);
      if (!result.success) {
        setError(result.message);
      } else {
        showSuccess('Сон начался');
      }
      await fetchStatus();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Не удалось начать сон');
    } finally {
      setLoading(false);
    }
  };

  const handleStartWithAutoDuration = async () => {
    if (!estimate || estimate.estimated_minutes <= 0) {
      await handleStartSleep(undefined); // indefinite
    } else {
      // Add 20% buffer to the estimate
      const buffered = Math.ceil(estimate.estimated_minutes * 1.2);
      await handleStartSleep(buffered);
    }
  };

  const handleStartWithCustomDuration = async () => {
    await handleStartSleep(customDuration ? Number(customDuration) : undefined);
  };

  const handleWakeUp = async (sessionId: string, mode: 'keep' | 'rollback') => {
    try {
      setError('');
      setLoading(true);
      const result = await wakeUp(sessionId, mode);
      if (!result.success) setError(result.message);
      else showSuccess(result.message);
      await fetchStatus();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Не удалось разбудить Милу');
    } finally {
      setLoading(false);
    }
  };

  const handleRescheduleWake = async (sessionId: string, deadline: string | null) => {
    try {
      setError('');
      setSuccessMsg('');
      setLoading(true);
      await rescheduleWake(sessionId, deadline);
      setWakeDraft(null);
      showSuccess(deadline ? 'Время пробуждения обновлено' : 'Мила будет спать до ручного пробуждения');
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Не удалось изменить время пробуждения');
    } finally {
      await fetchStatus();
      setLoading(false);
    }
  };

  const handleSaveConfig = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    try {
      setError('');
      setSuccessMsg('');
      setSavingConfig(true);
      const [startHour, startMinute] = startTime.split(':').map(Number);
      const [endHour, endMinute] = endTime.split(':').map(Number);
      await updateSleepConfig({
        save_processed: saveDiary,
        start_hour: startTime ? startHour : null,
        start_minute: startTime ? startMinute : 0,
        end_hour: endTime ? endHour : null,
        end_minute: endTime ? endMinute : 0,
        forced_awake: forcedAwake,
      });
      showSuccess('Настройки сохранены');
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Не удалось сохранить настройки');
    } finally {
      setSavingConfig(false);
    }
  };

  // ─── Derived State ───────────────────────────────────────

  if (statusError) return <div role="status">Не удалось обновить состояние сна. Повторяем запрос…</div>;
  if (!status) return <div role="status">Загрузка состояния сна…</div>;

  const isAwake = status.state === 'awake';
  const isError = status.state === 'sleep_error';
  const isReflecting = status.current_stage === 'reflection';
  const isDormant = status.current_stage === 'dormant';
  const isCommitting = status.current_stage === 'committing';
  const isRollingBack = status.current_stage === 'rolling_back';
  const minutes = Number(customDuration);
  const invalidDuration = durationMode === 'custom' && customDuration !== '' &&
    (!Number.isInteger(minutes) || minutes < 1 || minutes > 1440);
  const canStartSleep = isAwake && !loading && !invalidDuration;
  const canWakeUp = !loading && !status.wake_requested;
  const sessionId = status.session_id;
  const savedWakeTime = status.scheduled_end_at?.slice(0, 16) ?? '';
  const wakeTime = wakeDraft && wakeDraft.sessionId === sessionId ? wakeDraft.value : savedWakeTime;

  const elapsedStr = status.elapsed_seconds != null
    ? `${Math.floor(status.elapsed_seconds / 60)} мин ${Math.floor(status.elapsed_seconds % 60)} с`
    : '—';
  const remaining = status.remaining_seconds;
  const endLabel = remaining == null
    ? 'До ручного пробуждения'
    : remaining === 0
    ? 'Плановое время сна истекло'
    : `До планового пробуждения ${Math.floor(remaining / 60)} мин ${Math.floor(remaining % 60)} с`;

  const stateBadge = isReflecting
    ? { style: styles.badgeActive, text: 'Рефлексия' }
    : isDormant
    ? { style: styles.badgeActive, text: 'Спит' }
    : isCommitting
    ? { style: styles.badgeWarning, text: 'Сохраняет результаты' }
    : isRollingBack
    ? { style: styles.badgeWarning, text: 'Откатывает изменения' }
    : isError
    ? { style: styles.badgeDanger, text: 'Ошибка сна' }
    : { style: styles.badgeActive, text: 'Бодрствует' };

  // ─── Render ──────────────────────────────────────────────

  return (
    <div style={styles.page}>
      <h1 style={styles.title}>Сон</h1>

      {/* Messages */}
      {error && (
        <div role="alert" style={{ color: 'var(--error)', marginBottom: '16px', fontSize: '13px', padding: '10px 16px', background: 'rgba(214,48,49,0.1)', borderRadius: '8px' }}>
          {error}
        </div>
      )}
      {successMsg && (
        <div role="status" style={{ color: 'var(--success)', marginBottom: '16px', fontSize: '13px', padding: '10px 16px', background: 'rgba(0,184,148,0.1)', borderRadius: '8px' }}>
          {successMsg}
        </div>
      )}

      {/* ── Status Cards ─────────────────────────────────── */}
      <div style={styles.grid}>
        <div style={styles.card}>
          <div style={styles.cardTitle}>Состояние</div>
          <span style={{ ...styles.badge, ...stateBadge.style }}>{stateBadge.text}</span>
          {isDormant && <div style={styles.hint}>Рефлексия завершена</div>}
          {status.wake_requested && <div style={styles.hint}>Пробуждение запрошено</div>}
          {isError && <div style={styles.hint}>{status.error_message}</div>}
        </div>

        {isReflecting && (
          <div style={styles.card}>
            <div style={styles.cardTitle}>Задачи рефлексии</div>
            {Object.entries(status.processes).map(([name, phase]) => (
              <div key={name} style={{ ...styles.row, justifyContent: 'space-between', marginBottom: '6px' }}>
                <span>{PROCESS_LABELS[name] ?? name}</span>
                <strong>{PROCESS_STATUS[phase] ?? phase}</strong>
              </div>
            ))}
            {Object.keys(status.processes).length === 0 && (
              <div style={styles.hint}>Детали задач недоступны для этого сеанса</div>
            )}
          </div>
        )}

        {status.elapsed_seconds != null && (
          <div style={styles.card}>
            <div style={styles.cardTitle}>Время с начала сна</div>
            <div style={{ ...styles.cardValue, fontSize: '20px' }}>{elapsedStr}</div>
            {(isReflecting || isDormant) && (
              <div style={styles.hint}>
                {endLabel}
              </div>
            )}
          </div>
        )}
      </div>

      {/* ── Sleep Controls ────────────────────────────────── */}
      {(isAwake || isReflecting || isDormant) && <div style={styles.section}>
        <h2 style={styles.sectionTitle}>Управление сном</h2>

        {isAwake && (
          <>
            {/* Duration mode selector */}
            <div style={{ marginBottom: '16px' }}>
              <div style={styles.label}>Длительность сна</div>
              <div style={{ ...styles.row, gap: '8px' }}>
                <button
                  style={{
                    ...styles.btn,
                    ...(durationMode === 'auto' ? styles.btnPrimary : styles.btnOutline),
                    fontSize: '13px', padding: '6px 16px',
                  }}
                  onClick={() => setDurationMode('auto')}
                >
                  Рассчитать автоматически
                </button>
                <button
                  style={{
                    ...styles.btn,
                    ...(durationMode === 'custom' ? styles.btnPrimary : styles.btnOutline),
                    fontSize: '13px', padding: '6px 16px',
                  }}
                  onClick={() => setDurationMode('custom')}
                >
                  Задать вручную
                </button>
              </div>
            </div>

            {/* Auto duration — shows estimate */}
            {durationMode === 'auto' && estimate && (
              <div style={{ marginBottom: '16px' }}>
                <div style={styles.estimateGrid}>
                  <div style={styles.estimateCard}>
                    <div style={styles.estimateValue}>{estimate.diary_entries}</div>
                    <div style={styles.estimateLabel}>Записей в дневнике</div>
                  </div>
                  <div style={styles.estimateCard}>
                    <div style={styles.estimateValue}>{estimate.active_dialogs}</div>
                    <div style={styles.estimateLabel}>Активных диалогов</div>
                  </div>
                  <div style={styles.estimateCard}>
                    <div style={styles.estimateValue}>{estimate.total_messages}</div>
                    <div style={styles.estimateLabel}>Сообщений</div>
                  </div>
                  <div style={styles.estimateCard}>
                    <div style={styles.estimateValue}>{estimate.estimated_minutes} мин</div>
                    <div style={styles.estimateLabel}>Расчётное время</div>
                  </div>
                </div>
                <div style={styles.hint}>
                  Дневник {estimate.breakdown.diary_analysis_sec} с +
                  диалоги {estimate.breakdown.dialog_summarization_sec} с +
                  факты {estimate.breakdown.fact_extraction_sec} с +
                  прочее {estimate.breakdown.overhead_sec} с
                </div>
              </div>
            )}

            {/* Custom duration */}
            {durationMode === 'custom' && (
              <div style={{ marginBottom: '16px' }}>
                <div style={styles.label}>Длительность</div>
                <div style={{ ...styles.row, gap: '8px', marginBottom: '12px' }}>
                  {DURATION_PRESETS.filter(p => p.value > 0).map(preset => (
                    <button
                      key={preset.value}
                      style={{
                        ...styles.btn,
                        ...(customDuration === String(preset.value) ? styles.btnPrimary : styles.btnOutline),
                        fontSize: '13px', padding: '6px 14px',
                      }}
                      onClick={() => setCustomDuration(String(preset.value))}
                    >
                      {preset.label}
                    </button>
                  ))}
                </div>
                <div style={styles.inputRow}>
                  <input
                    style={{ ...styles.input, width: '160px', marginBottom: 0 }}
                    type="number"
                    min="1"
                    max="1440"
                    value={customDuration}
                    onChange={e => setCustomDuration(e.target.value)}
                    aria-label="Длительность в минутах" placeholder="Минуты"
                  />
                  <span style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>минут</span>
                </div>
              </div>
            )}

            {/* Start button */}
            <div style={styles.row}>
              <button
                style={{ ...styles.btn, ...styles.btnPrimary, ...(!canStartSleep ? styles.btnDisabled : {}) }}
                disabled={!canStartSleep}
                onClick={() => {
                  if (durationMode === 'auto') {
                    handleStartWithAutoDuration();
                  } else {
                    handleStartWithCustomDuration();
                  }
                }}
              >
                {loading ? 'Запуск…' : 'Уложить спать'}
              </button>
              <span style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>
                {durationMode === 'auto'
                  ? estimate && estimate.estimated_minutes > 0
                    ? `Около ${Math.ceil(estimate.estimated_minutes * 1.2)} мин с запасом 20%`
                    : 'До ручного пробуждения'
                  : customDuration
                    ? `Длительность · ${customDuration} мин`
                    : 'До ручного пробуждения'}
              </span>
            </div>
          </>
        )}

        {(isReflecting || isDormant) && sessionId && (
          <>
            <form onSubmit={event => { event.preventDefault(); handleRescheduleWake(sessionId, wakeTime); }}>
              <label htmlFor="wake-time" style={styles.label}>Плановое пробуждение</label>
              <div style={{ ...styles.hint, marginBottom: '8px' }}>По местному времени Милы</div>
              <div style={{ ...styles.row, marginBottom: '16px' }}>
                <input id="wake-time" type="datetime-local" required value={wakeTime} disabled={!canWakeUp}
                  style={{ ...styles.input, width: 'auto', maxWidth: '100%', marginBottom: 0 }}
                  onChange={event => setWakeDraft({ sessionId, value: event.target.value })} />
                <button style={{ ...styles.btn, ...styles.btnOutline }} disabled={!canWakeUp || !wakeTime || wakeTime === savedWakeTime}>
                  Сохранить время
                </button>
                {status.scheduled_end_at && <button type="button" style={{ ...styles.btn, ...styles.btnOutline }}
                  disabled={!canWakeUp} onClick={() => handleRescheduleWake(sessionId, null)}>
                  Спать до ручного пробуждения
                </button>}
              </div>
            </form>
            <div style={styles.row}>
              <button
                style={{
                  ...styles.btn,
                  ...(isDormant ? styles.btnPrimary : styles.btnDanger),
                  ...(!canWakeUp ? styles.btnDisabled : {}),
                }}
                disabled={!canWakeUp}
                onClick={() => handleWakeUp(sessionId, isDormant ? 'keep' : 'rollback')}
              >
                {isDormant ? 'Разбудить и сохранить результаты' : 'Прервать рефлексию и откатить изменения'}
              </button>
            </div>
          </>
        )}
      </div>}

      {/* ── Session Info ──────────────────────────────────── */}
      {status.session_id && (
        <div style={styles.section}>
          <h2 style={styles.sectionTitle}>Сеанс сна</h2>
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '8px', fontSize: '13px' }}>
            <div style={{ color: 'var(--text-secondary)' }}>ID сеанса</div>
            <div><code style={{ color: 'var(--accent)', fontSize: '12px' }}>{status.session_id}</code></div>

            <div style={{ color: 'var(--text-secondary)' }}>Инициатор</div>
            <div style={{ color: 'var(--text-primary)' }}><strong>{status.triggered_by}</strong></div>

            <div style={{ color: 'var(--text-secondary)' }}>Сообщений в очереди</div>
            <div style={{ color: 'var(--text-primary)' }}><strong>{status.queue_count}</strong></div>

            {status.started_at && (
              <>
                <div style={{ color: 'var(--text-secondary)' }}>Начало</div>
                <div style={{ color: 'var(--text-primary)' }}>{status.started_at.slice(0, 19).replace('T', ' ')}</div>
              </>
            )}

            {status.scheduled_end_at && (
              <>
                <div style={{ color: 'var(--text-secondary)' }}>Плановое пробуждение</div>
                <div style={{ color: 'var(--text-primary)' }}>{status.scheduled_end_at.slice(0, 19).replace('T', ' ')}</div>
              </>
            )}
          </div>
        </div>
      )}

      {/* ── Configuration ─────────────────────────────────── */}
      <form style={styles.section} onSubmit={handleSaveConfig}>
        <h2 style={styles.sectionTitle}>Настройки сна</h2>

        {configError && <div role="alert" style={styles.row}>
          Не удалось загрузить настройки сна
          <button type="button" className="btn-subtle" onClick={fetchConfig}>Повторить</button>
        </div>}

        <fieldset disabled={!configReady || savingConfig} style={{ border: 0, padding: 0, minWidth: 0 }}>

          {/* Forced awake toggle */}
          <label className="check-label">
            <input type="checkbox" checked={forcedAwake} onChange={event => setForcedAwake(event.target.checked)} />
            Отключить сон по расписанию и вручную
          </label>

          <div style={styles.divider} />

          {/* Auto-sleep schedule */}
          <div style={{ marginBottom: '16px' }}>
            <div style={{ ...styles.label, fontWeight: 600 }}>Расписание</div>
            <div style={styles.hint}>По местному времени Милы. Пустое поле или одинаковое время в двух полях отключают расписание.</div>
          </div>

          <div style={styles.inputRow}>
            <div style={{ flex: 1, minWidth: 0 }}>
              <label htmlFor="sleep-start-time" style={styles.label}>Начало сна</label>
              <input
                id="sleep-start-time"
                style={styles.input}
                type="time"
                value={startTime}
                onChange={e => setStartTime(e.target.value)}
              />
            </div>
            <div style={{ flex: 1, minWidth: 0 }}>
              <label htmlFor="sleep-end-time" style={styles.label}>Пробуждение</label>
              <input
                id="sleep-end-time"
                style={styles.input}
                type="time"
                value={endTime}
                onChange={e => setEndTime(e.target.value)}
              />
            </div>
          </div>

          <div style={styles.divider} />

          {/* Diary saving */}
          <div style={{ marginBottom: '16px' }}>
            <label htmlFor="sleep-save-diary" style={styles.label}>Копия дневника в логах</label>
            <select
              id="sleep-save-diary"
              style={styles.select}
              value={saveDiary ? 'true' : 'false'}
              onChange={e => setSaveDiary(e.target.value === 'true')}
            >
              <option value="false">Очищать дневник после сна</option>
              <option value="true">Сохранять копию перед очисткой</option>
            </select>
          </div>

          <button
            style={{ ...styles.btn, ...styles.btnPrimary }}
          >
            {savingConfig ? 'Сохранение…' : 'Сохранить настройки'}
          </button>
        </fieldset>
      </form>
    </div>
  );
}
