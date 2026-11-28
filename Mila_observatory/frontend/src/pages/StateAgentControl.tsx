import React, { useEffect, useState, useCallback, useRef } from 'react';
import {
  getStateAgentStatus,
  runStateAgent,
  overrideNeeds,
  updateManualNeeds,
  triggerProactive,
  getTriggerState,
  StateAgentStatus,
  StateAgentInference,
  ManualNeedsUpdate,
  NeedName,
  ProactiveTriggerState,
} from '../api/client';

const styles: Record<string, any> = {
  page: { maxWidth: '900px' },
  title: { fontSize: '24px', fontWeight: 700, marginBottom: '24px', color: 'var(--text-primary)' },
  section: {
    background: 'var(--bg-card)', borderRadius: '12px', padding: '20px',
    border: '1px solid var(--border)', marginBottom: '16px',
  },
  sectionTitle: { fontSize: '16px', fontWeight: 600, marginBottom: '16px', color: 'var(--text-primary)' },
  label: { fontSize: '13px', color: 'var(--text-secondary)', marginBottom: '4px' },
  grid: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '16px', marginBottom: '16px' },
  card: { background: 'var(--bg-primary)', borderRadius: '8px', padding: '16px', border: '1px solid var(--border)' },
  cardTitle: { fontSize: '12px', color: 'var(--text-secondary)', textTransform: 'uppercase' as const, letterSpacing: '1px', marginBottom: '8px' },
  cardValue: { fontSize: '22px', fontWeight: 700, color: 'var(--text-primary)' },
  meterBar: {
    width: '100%', height: '8px', background: 'var(--border)', borderRadius: '4px',
    overflow: 'hidden', marginTop: '6px',
  },
  meterFill: (val: number, color: string) => ({
    height: '100%', width: `${val * 100}%`, background: color, borderRadius: '4px',
    transition: 'width 0.5s ease',
  }),
  row: { display: 'flex', gap: '12px', alignItems: 'center', flexWrap: 'wrap' as const },
  btn: {
    padding: '10px 24px', borderRadius: '8px', border: 'none', fontSize: '14px',
    fontWeight: 600, cursor: 'pointer', transition: 'all 0.2s',
  },
  btnPrimary: { background: 'var(--accent-fill)', color: '#fff' },
  btnOutline: { background: 'transparent', color: 'var(--accent)', border: '1px solid var(--accent)' },
  btnDisabled: { background: 'var(--border)', color: 'var(--text-secondary)', cursor: 'not-allowed' },
  badge: {
    display: 'inline-block', padding: '4px 12px', borderRadius: '12px',
    fontSize: '12px', fontWeight: 600,
  },
  badgeActive: { background: 'rgba(0,184,148,0.2)', color: 'var(--success)' },
  badgeWarning: { background: 'rgba(255,159,67,0.2)', color: 'var(--warning)' },
  badgeDanger: { background: 'rgba(214,48,49,0.2)', color: 'var(--error)' },
  divider: { height: '1px', background: 'var(--border)', margin: '16px 0' },
  sliderRow: { marginBottom: '12px' },
  sliderHeader: { display: 'flex', justifyContent: 'space-between', marginBottom: '4px' },
  slider: {
    width: '100%', height: '6px', borderRadius: '3px',
    background: 'var(--border)', outline: 'none',
    WebkitAppearance: 'none' as const, appearance: 'none' as const,
    cursor: 'pointer',
  },
  probRow: { display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '6px' },
  probLabel: { width: '100px', fontSize: '13px', color: 'var(--text-secondary)' },
  probBar: {
    flex: 1, height: '8px', background: 'var(--border)', borderRadius: '4px', overflow: 'hidden',
  },
  probFill: (val: number) => ({
    height: '100%', width: `${val * 100}%`, background: 'var(--accent-fill)', borderRadius: '4px',
    transition: 'width 0.5s ease',
  }),
  probValue: { width: '50px', textAlign: 'right' as const, fontSize: '13px', color: 'var(--text-primary)', fontWeight: 600 },
  actionBadge: {
    display: 'inline-flex', alignItems: 'center', gap: '6px',
    padding: '8px 20px', borderRadius: '8px', fontSize: '16px', fontWeight: 700,
  },
};

const ACTION_INFO: Record<string, { label: string; color: string; bg: string }> = {
  wait: { label: 'Подождать', color: 'var(--text-secondary)', bg: 'rgba(255,255,255,0.05)' },
  sleep: { label: 'Уснуть', color: 'var(--warning)', bg: 'rgba(255,159,67,0.15)' },
  write_to_user: { label: 'Написать', color: 'var(--success)', bg: 'rgba(0,184,148,0.15)' },
  plan_day: { label: 'Спланировать день', color: 'var(--accent)', bg: 'rgba(0,123,255,0.15)' },
};

const NEED_COLORS: Record<string, string> = {
  fatigue: '#ff6b6b',
  need_social: '#48dbfb',
  boredom: '#ff9ff3',
};

const NEED_LABELS: Record<NeedName, string> = {
  fatigue: 'Усталость',
  need_social: 'Потребность в общении',
  boredom: 'Скука',
};
const NEED_FIELDS = Object.keys(NEED_LABELS) as NeedName[];

function CurrentNeeds({ status, onSaved }: {
  status: StateAgentStatus;
  onSaved: (next: StateAgentStatus) => void;
}) {
  const [draft, setDraft] = useState<ManualNeedsUpdate | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);

  const save = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!draft || saving || Object.keys(draft).length === 0) return;
    setSaving(true);
    setError('');
    try {
      onSaved(await updateManualNeeds(draft));
      setDraft(null);
      setSaved(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Не удалось сохранить потребности');
    } finally {
      setSaving(false);
    }
  };

  return <form style={{ marginTop: '8px' }} onSubmit={save}>
    {draft && <p style={{ ...styles.label, marginBottom: '12px' }}>
      Ручное значение действует, пока вы не вернёте автоматический расчёт.
    </p>}
    {NEED_FIELDS.map(name => {
      const savedManually = status.manual_needs?.[name] != null;
      const manuallySet = draft?.[name] === undefined ? savedManually : draft[name] !== null;
      const value = draft?.[name] ?? status.needs[name];
      return <div key={name} style={styles.sliderRow}>
        <div style={{ ...styles.row, justifyContent: 'space-between', gap: '6px 12px', marginBottom: '4px' }}>
          {draft ? <label htmlFor={`live-${name}`} style={styles.label}>{NEED_LABELS[name]}</label> :
            <span style={styles.label}>{NEED_LABELS[name]}</span>}
          <div style={{ ...styles.row, gap: '8px' }}>
            <span style={styles.label}>{draft?.[name] === null ? 'Авто после сохранения' : manuallySet ? 'Вручную' : 'Авто'}</span>
            {draft?.[name] !== null && <strong style={{ fontSize: '13px', color: NEED_COLORS[name] }}>{Math.round(value * 100)}%</strong>}
            {draft && manuallySet && <button type="button" className="btn-subtle" disabled={saving}
              aria-label={`Вернуть авто для поля «${NEED_LABELS[name]}»`}
              onClick={() => setDraft({ ...draft, [name]: null })}>Вернуть авто</button>}
          </div>
        </div>
        {draft ? <input id={`live-${name}`} type="range" min="0" max="1" step="0.01" value={value}
          disabled={saving} style={{ width: '100%', accentColor: NEED_COLORS[name] }}
          onChange={event => setDraft({ ...draft, [name]: Number(event.target.value) })} /> :
          <div style={styles.meterBar}><div style={styles.meterFill(value, NEED_COLORS[name])} /></div>}
      </div>;
    })}
    {error && <p className="notice" role="alert">{error}</p>}
    {saved && <p role="status" style={styles.label}>Потребности сохранены</p>}
    {draft ? <div style={styles.row}>
      <button style={{ ...styles.btn, ...styles.btnPrimary }} disabled={saving || Object.keys(draft).length === 0}>
        {saving ? 'Сохранение…' : 'Сохранить потребности'}
      </button>
      <button type="button" className="btn-subtle" disabled={saving} onClick={() => { setDraft(null); setError(''); }}>Отмена</button>
    </div> : <button type="button" className="btn-subtle" onClick={() => { setDraft({}); setSaved(false); }}>
      Изменить потребности
    </button>}
  </form>;
}

function formatTime(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  return `${h}h ${m}m`;
}

export default function StateAgentControl() {
  const [status, setStatus] = useState<StateAgentStatus | null>(null);
  const [error, setError] = useState('');
  const [statusError, setStatusError] = useState(false);
  const [successMsg, setSuccessMsg] = useState('');
  const [loading, setLoading] = useState(false);
  const [preview, setPreview] = useState<StateAgentInference | null>(null);
  const statusRequest = useRef(0);

  const [overrideFatigue, setOverrideFatigue] = useState<number | null>(null);
  const [overrideSocial, setOverrideSocial] = useState<number | null>(null);
  const [overrideBoredom, setOverrideBoredom] = useState<number | null>(null);
  const [overrideSeconds, setOverrideSeconds] = useState<string>('');
  const [overrideHour, setOverrideHour] = useState<string>('');
  const [overrideDialog, setOverrideDialog] = useState<boolean | null>(null);
  const [useOverrides, setUseOverrides] = useState(false);

  const [forceAction, setForceAction] = useState<string>('auto');
  const [triggerState, setTriggerState] = useState<ProactiveTriggerState | null>(null);
  const [triggerLoading, setTriggerLoading] = useState(false);

  const fetchStatus = useCallback(async () => {
    const request = ++statusRequest.current;
    try {
      const s = await getStateAgentStatus();
      if (request === statusRequest.current) {
        setStatus(s);
        setStatusError(false);
      }
    } catch {
      if (request === statusRequest.current) setStatusError(true);
    }
  }, []);

  const fetchTrigger = useCallback(async () => {
    try {
      const t = await getTriggerState();
      setTriggerState(t);
    } catch {
      // silent
    }
  }, []);

  useEffect(() => {
    fetchStatus();
    fetchTrigger();
    const interval = setInterval(() => { fetchStatus(); fetchTrigger(); }, 5000);
    return () => { clearInterval(interval); statusRequest.current += 1; };
  }, [fetchStatus, fetchTrigger]);

  const showSuccess = (msg: string) => {
    setSuccessMsg(msg);
    setTimeout(() => setSuccessMsg(''), 4000);
  };

  const buildOverrideData = (): Record<string, unknown> | null => {
    if (!useOverrides) return null;
    const data: Record<string, unknown> = {};
    if (overrideFatigue !== null) data.fatigue = overrideFatigue;
    if (overrideSocial !== null) data.need_social = overrideSocial;
    if (overrideBoredom !== null) data.boredom = overrideBoredom;
    if (overrideSeconds) data.seconds_since_last_msg = parseFloat(overrideSeconds);
    if (overrideHour) data.current_hour = parseInt(overrideHour);
    if (overrideDialog !== null) data.in_active_dialog = overrideDialog;
    return data;
  };

  const handleTrigger = async (dryRun: boolean) => {
    try {
      setError('');
      setTriggerLoading(true);
      const t = await triggerProactive({
        dry_run: dryRun,
        force_action: forceAction === 'auto' ? null : forceAction,
        needs_override: buildOverrideData(),
      });
      setTriggerState(t);
      showSuccess(dryRun ? 'Симуляция поставлена в очередь' : 'Действие поставлено в очередь');
      await fetchTrigger();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to trigger');
    } finally {
      setTriggerLoading(false);
    }
  };

  const handleRunInference = async () => {
    try {
      setError('');
      setLoading(true);
      if (useOverrides) {
        const data = buildOverrideData() || {};
        const result = await overrideNeeds(data);
        setPreview(result.inference);
      } else {
        const result = await runStateAgent();
        setStatus(prev => prev ? { ...prev, inference: result } : prev);
        await fetchStatus();
      }
      showSuccess('Прогноз рассчитан');
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to run inference');
    } finally {
      setLoading(false);
    }
  };

  const isModelLoaded = status?.model?.loaded;
  const needs = status?.needs;
  const shownPreview = useOverrides ? preview : null;
  const inference = shownPreview ?? status?.inference;

  return (
    <div style={styles.page}>
      <h1 style={styles.title}>Потребности</h1>

      {statusError && <p className="notice" role="alert">Не удалось обновить состояние агента.</p>}
      {/* Messages */}
      {error && (
        <div style={{ color: 'var(--error)', marginBottom: '16px', fontSize: '13px', padding: '10px 16px', background: 'rgba(214,48,49,0.1)', borderRadius: '8px' }}>
          {error}
        </div>
      )}
      {successMsg && (
        <div style={{ color: 'var(--success)', marginBottom: '16px', fontSize: '13px', padding: '10px 16px', background: 'rgba(0,184,148,0.1)', borderRadius: '8px' }}>
          {successMsg}
        </div>
      )}

      {/* ── Model Info ─────────────────────────────────────── */}
      <div style={styles.section}>
        <h2 style={styles.sectionTitle}>Модель State Agent</h2>
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '8px', fontSize: '13px' }}>
          <div style={{ color: 'var(--text-secondary)' }}>Состояние</div>
          <div>
            <span style={{ ...styles.badge, ...(isModelLoaded ? styles.badgeActive : styles.badgeDanger) }}>
              {!status ? 'Нет данных' : isModelLoaded ? 'Загружена' : 'Не загружена'}
            </span>
          </div>
          <div style={{ color: 'var(--text-secondary)' }}>Действия</div>
          <div style={{ color: 'var(--text-primary)' }}>{(status?.model?.actions || []).join(', ')}</div>
          <div style={{ color: 'var(--text-secondary)' }}>Входных признаков</div>
          <div style={{ color: 'var(--text-primary)' }}>{status?.model?.num_features ?? '-'}</div>
          {status?.model?.error && (
            <>
              <div style={{ color: 'var(--text-secondary)' }}>Ошибка</div>
              <div style={{ color: 'var(--error)', fontSize: '12px' }}>{status.model.error}</div>
            </>
          )}
        </div>
      </div>

      {/* ── Current Needs ──────────────────────────────────── */}
      {status && needs && (
        <div style={styles.section}>
          <h2 style={styles.sectionTitle}>Текущее состояние</h2>
          <div style={styles.grid}>
            {/* Seconds since last msg */}
            <div style={styles.card}>
              <div style={styles.cardTitle}>С последнего сообщения</div>
              <div style={{ ...styles.cardValue, fontSize: '18px' }}>{formatTime(needs.seconds_since_last_msg)}</div>
              <div style={styles.label}>{needs.in_active_dialog ? 'Есть активный диалог' : 'Нет активного диалога'}</div>
            </div>

            {/* Current hour */}
            <div style={styles.card}>
              <div style={styles.cardTitle}>Местное время</div>
              <div style={styles.cardValue}>{needs.current_hour}:00</div>
              <div style={styles.label}>{needs.current_hour >= 6 && needs.current_hour < 12 ? 'Утро' : needs.current_hour >= 12 && needs.current_hour < 18 ? 'День' : needs.current_hour >= 18 && needs.current_hour < 22 ? 'Вечер' : 'Ночь'}</div>
            </div>

            {/* Timestamp */}
            <div style={styles.card}>
              <div style={styles.cardTitle}>Последнее обновление</div>
              <div style={{ ...styles.cardValue, fontSize: '14px' }}>{needs.timestamp.slice(11, 19)}</div>
              <div style={styles.label}>{needs.timestamp.slice(0, 10)}</div>
            </div>
          </div>

          <CurrentNeeds status={status} onSaved={next => {
            statusRequest.current += 1;
            setStatus(next);
            setStatusError(false);
            setPreview(null);
          }} />
        </div>
      )}

      {/* ── Inference Result ────────────────────────────────── */}
      {inference && (
        <div style={styles.section}>
          <h2 style={styles.sectionTitle}>{shownPreview ? 'Прогноз с ручными параметрами' : 'Прогноз действия'}</h2>

          {/* Action badge */}
          <div style={{ textAlign: 'center', marginBottom: '20px' }}>
            <div style={{
              ...styles.actionBadge,
              color: ACTION_INFO[inference.action]?.color ?? 'var(--text-primary)',
              background: ACTION_INFO[inference.action]?.bg ?? 'var(--bg-primary)',
              border: `1px solid ${ACTION_INFO[inference.action]?.color ?? 'var(--border)'}`,
            }}>
              {ACTION_INFO[inference.action]?.label ?? inference.action}
            </div>
            {inference.fallback && (
              <div style={{ fontSize: '12px', color: 'var(--warning)', marginTop: '8px' }}>
                Используются резервные правила. Модель недоступна.
              </div>
            )}
            {inference.model_loaded && (
              <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginTop: '8px' }}>
                Время расчёта · {inference.inference_time_ms} мс
              </div>
            )}
          </div>

          {/* Probability bars */}
          <div style={{ marginTop: '8px' }}>
            <div style={styles.label}>Вероятности</div>
            {Object.entries(inference.probabilities).map(([action, prob]) => (
              <div key={action} style={styles.probRow}>
                <span style={styles.probLabel}>{ACTION_INFO[action]?.label ?? action}</span>
                <div style={styles.probBar}>
                  <div style={styles.probFill(prob)}></div>
                </div>
                <span style={styles.probValue}>{(prob * 100).toFixed(1)}%</span>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* ── Trigger & Simulate (real bot run, no 27-min wait) ── */}
      <div style={styles.section}>
        <h2 style={styles.sectionTitle}>Проактивный ход</h2>
        <div style={{ fontSize: '13px', color: 'var(--text-secondary)', marginBottom: '12px' }}>
          Запускает настоящий проактивный проход в боте (тот же код, что срабатывает после 27 мин тишины).
          Idle/кулдаун не проверяются, защита от сна и чужого диалога — действует.
          {useOverrides ? ' Для расчёта используются ручные значения.' : ' Для расчёта используются данные бота.'}
        </div>

        <div style={{ ...styles.row, marginBottom: '12px' }}>
          <span style={styles.label}>Форсировать действие:</span>
          <select
            value={forceAction}
            onChange={e => setForceAction(e.target.value)}
            style={{
              padding: '8px 12px', borderRadius: '6px', border: '1px solid var(--border)',
              background: 'var(--bg-primary)', color: 'var(--text-primary)', fontSize: '14px',
            }}
          >
            <option value="auto">Модель решает</option>
            <option value="write_to_user">✍️ write_to_user</option>
            <option value="sleep">💤 sleep</option>
            <option value="wait">⏳ wait</option>
            <option value="plan_day">📋 plan_day</option>
          </select>
        </div>

        <div style={styles.row}>
          <button
            style={{ ...styles.btn, ...styles.btnPrimary, ...(triggerLoading ? styles.btnDisabled : {}) }}
            disabled={triggerLoading}
            onClick={() => handleTrigger(false)}
          >
            {triggerLoading ? 'Постановка в очередь…' : 'Запустить в боте'}
          </button>
          <button
            style={{ ...styles.btn, ...styles.btnOutline, ...(triggerLoading ? styles.btnDisabled : {}) }}
            disabled={triggerLoading}
            onClick={() => handleTrigger(true)}
          >
            Симулировать
          </button>
          <span style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>
            Симуляция покажет, какое действие выберет Мила.
          </span>
        </div>
        <div style={{ fontSize: '12px', color: 'var(--warning)', marginTop: '8px' }}>
          При запуске в боте write_to_user отправляет сообщение, а sleep запускает сон.
        </div>

        <div style={styles.divider}></div>

        {/* Trigger status */}
        {triggerState?.pending && (
          <div style={{ fontSize: '13px', color: 'var(--accent)', marginBottom: '8px' }}>
            ⏳ Команда в очереди — бот подхватит в течение ~10с...
          </div>
        )}
        {triggerState?.last_run ? (
          <div style={{ fontSize: '13px' }}>
            <div style={{ ...styles.row, marginBottom: '8px' }}>
              <span style={{
                ...styles.badge,
                ...(triggerState.last_run.dry_run ? styles.badgeWarning : styles.badgeActive),
              }}>
                {triggerState.last_run.dry_run ? 'Симуляция' : 'Запуск в боте'}
              </span>
              <span style={{
                ...styles.actionBadge, fontSize: '14px', padding: '4px 14px',
                color: ACTION_INFO[triggerState.last_run.action]?.color ?? 'var(--text-primary)',
                background: ACTION_INFO[triggerState.last_run.action]?.bg ?? 'var(--bg-primary)',
              }}>
                {ACTION_INFO[triggerState.last_run.action]?.label ?? triggerState.last_run.action}
              </span>
              <span style={{ color: 'var(--text-secondary)', fontSize: '12px' }}>
                {triggerState.last_run.at.slice(0, 19).replace('T', ' ')}
                {' · '}Пауза {formatTime(triggerState.last_run.idle_seconds)}
                {triggerState.last_run.forced ? ' · вручную' : ' · по расписанию'}
              </span>
            </div>
            <div style={{ color: 'var(--text-primary)' }}>{triggerState.last_run.result}</div>
          </div>
        ) : (
          !triggerState?.pending && (
            <div style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>
              Запусков пока не было.
            </div>
          )
        )}
      </div>

      {/* ── Controls ────────────────────────────────────────── */}
      <div style={styles.section}>
        <h2 style={styles.sectionTitle}>Параметры прогноза</h2>

        {/* Use overrides toggle */}
        <label className="check-label">
          <input type="checkbox" checked={useOverrides} onChange={e => setUseOverrides(e.target.checked)} />
          Задать значения вручную
        </label>

        {useOverrides && (
          <React.Fragment>
            <div style={styles.divider}></div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 240px), 1fr))', gap: '16px' }}>
              {/* Fatigue slider */}
              <div style={styles.sliderRow}>
                <div style={styles.sliderHeader}>
                  <span style={{ color: NEED_COLORS.fatigue, fontWeight: 600 }}>Усталость</span>
                  <span style={{ color: 'var(--text-primary)' }}>{(overrideFatigue ?? needs?.fatigue ?? 0.5) * 100}%</span>
                </div>
                <input
                  aria-label="Усталость" type="range" min="0" max="1" step="0.01"
                  value={overrideFatigue ?? needs?.fatigue ?? 0.5}
                  onChange={e => setOverrideFatigue(parseFloat(e.target.value))}
                  style={{
                    ...styles.slider,
                    accentColor: NEED_COLORS.fatigue,
                  }}
                />
              </div>

              {/* Need Social slider */}
              <div style={styles.sliderRow}>
                <div style={styles.sliderHeader}>
                  <span style={{ color: NEED_COLORS.need_social, fontWeight: 600 }}>Потребность в общении</span>
                  <span style={{ color: 'var(--text-primary)' }}>{(overrideSocial ?? needs?.need_social ?? 0.5) * 100}%</span>
                </div>
                <input
                  aria-label="Потребность в общении" type="range" min="0" max="1" step="0.01"
                  value={overrideSocial ?? needs?.need_social ?? 0.5}
                  onChange={e => setOverrideSocial(parseFloat(e.target.value))}
                  style={{
                    ...styles.slider,
                    accentColor: NEED_COLORS.need_social,
                  }}
                />
              </div>

              {/* Boredom slider */}
              <div style={styles.sliderRow}>
                <div style={styles.sliderHeader}>
                  <span style={{ color: NEED_COLORS.boredom, fontWeight: 600 }}>Скука</span>
                  <span style={{ color: 'var(--text-primary)' }}>{(overrideBoredom ?? needs?.boredom ?? 0.5) * 100}%</span>
                </div>
                <input
                  aria-label="Скука" type="range" min="0" max="1" step="0.01"
                  value={overrideBoredom ?? needs?.boredom ?? 0.5}
                  onChange={e => setOverrideBoredom(parseFloat(e.target.value))}
                  style={{
                    ...styles.slider,
                    accentColor: NEED_COLORS.boredom,
                  }}
                />
              </div>

              {/* Seconds since last msg */}
              <div>
                <div style={styles.label}>Секунд с последнего сообщения</div>
                <input
                  style={{
                    width: '100%', padding: '8px 12px', borderRadius: '6px',
                    border: '1px solid var(--border)', background: 'var(--bg-primary)',
                    color: 'var(--text-primary)', fontSize: '14px',
                    boxSizing: 'border-box' as const,
                  }}
                  type="number" min="0"
                  value={overrideSeconds || String(needs?.seconds_since_last_msg?.toFixed(0) ?? '0')}
                  onChange={e => setOverrideSeconds(e.target.value)}
                  placeholder="Seconds"
                />
              </div>

              {/* Hour override */}
              <div>
                <div style={styles.label}>Текущий час (0–23)</div>
                <input
                  style={{
                    width: '100%', padding: '8px 12px', borderRadius: '6px',
                    border: '1px solid var(--border)', background: 'var(--bg-primary)',
                    color: 'var(--text-primary)', fontSize: '14px',
                    boxSizing: 'border-box' as const,
                  }}
                  type="number" min="0" max="23"
                  value={overrideHour || String(needs?.current_hour ?? '')}
                  onChange={e => setOverrideHour(e.target.value)}
                  placeholder="Hour"
                />
              </div>

              {/* Active dialog toggle */}
              <div>
                <div style={styles.label}>Активный диалог</div>
                <div style={{ display: 'flex', gap: '8px', marginTop: '4px' }}>
                  <button
                    style={{
                      ...styles.btn, padding: '6px 16px', fontSize: '13px',
                      ...(overrideDialog === true || (overrideDialog === null && needs?.in_active_dialog) ? styles.btnPrimary : styles.btnOutline),
                    }}
                    onClick={() => setOverrideDialog(true)}
                  >Да</button>
                  <button
                    style={{
                      ...styles.btn, padding: '6px 16px', fontSize: '13px',
                      ...(overrideDialog === false || (overrideDialog === null && !needs?.in_active_dialog) ? styles.btnPrimary : styles.btnOutline),
                    }}
                    onClick={() => setOverrideDialog(false)}
                  >Нет</button>
                  {overrideDialog !== null && (
                    <button
                      style={{ ...styles.btn, padding: '6px 16px', fontSize: '13px', ...styles.btnOutline }}
                      onClick={() => setOverrideDialog(null)}
                    >Авто</button>
                  )}
                </div>
              </div>
            </div>
          </React.Fragment>
        )}

        <div style={styles.divider}></div>

        {/* Run button */}
        <div style={styles.row}>
          <button
            style={{ ...styles.btn, ...styles.btnPrimary, ...(loading ? styles.btnDisabled : {}) }}
            disabled={loading}
            onClick={handleRunInference}
          >
            {loading ? 'Выполняется…' : 'Рассчитать прогноз'}
          </button>
          <button
            style={{ ...styles.btn, ...styles.btnOutline }}
            onClick={fetchStatus}
          >
            Обновить
          </button>
          <span style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>
            {useOverrides ? 'Используются ручные значения' : 'Используются данные бота'}
          </span>
        </div>
      </div>

      {!needs && !statusError && (
        <div style={{ color: 'var(--text-secondary)', padding: '40px', textAlign: 'center' }}>
          Загружаем состояние Милы…
        </div>
      )}
    </div>
  );
}
