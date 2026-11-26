import React, { useEffect, useState } from 'react';
import { getModelConfig, updateMainModel, updateNightModel, testModel, ModelData, TestQueryResult } from '../api/client';

const styles: Record<string, React.CSSProperties> = {
  page: { maxWidth: '900px' },
  title: { fontSize: '24px', fontWeight: 700, marginBottom: '24px', color: 'var(--text-primary)' },
  section: { background: 'var(--bg-card)', borderRadius: '12px', padding: '20px', border: '1px solid var(--border)', marginBottom: '16px' },
  sectionTitle: { fontSize: '16px', fontWeight: 600, marginBottom: '16px', color: 'var(--text-primary)' },
  field: { marginBottom: '12px' },
  label: { display: 'block', fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '4px' },
  input: { width: '100%', padding: '8px 12px', background: 'var(--bg-secondary)', border: '1px solid var(--border)', borderRadius: '6px', color: 'var(--text-primary)', fontSize: '14px' },
  textarea: { width: '100%', padding: '8px 12px', background: 'var(--bg-secondary)', border: '1px solid var(--border)', borderRadius: '6px', color: 'var(--text-primary)', fontSize: '14px', minHeight: '80px', fontFamily: 'monospace' },
  btn: { padding: '8px 16px', background: 'var(--accent-fill)', color: '#fff', border: 'none', borderRadius: '6px', cursor: 'pointer', fontSize: '13px', fontWeight: 600 },
  btnSecondary: { padding: '8px 16px', background: 'var(--bg-hover)', color: 'var(--text-primary)', border: '1px solid var(--border)', borderRadius: '6px', cursor: 'pointer', fontSize: '13px' },
  resultBox: { background: 'var(--bg-secondary)', borderRadius: '8px', padding: '12px', marginTop: '12px', fontSize: '13px', fontFamily: 'monospace', whiteSpace: 'pre-wrap', maxHeight: '300px', overflow: 'auto' },
  row: { display: 'flex', gap: '12px', alignItems: 'center', marginBottom: '12px' },
  toggleHint: { fontSize: '12px', color: 'var(--text-secondary)' },
};

export default function ModelControl() {
  const [config, setConfig] = useState<ModelData | null>(null);
  const [mainForm, setMainForm] = useState<Record<string, string>>({});
  const [nightForm, setNightForm] = useState<Record<string, string>>({});
  const [testPrompt, setTestPrompt] = useState('Say hello and introduce yourself briefly.');
  const [testResult, setTestResult] = useState<TestQueryResult | null>(null);
  const [testLoading, setTestLoading] = useState(false);
  const [msg, setMsg] = useState('');

  useEffect(() => {
    getModelConfig().then(d => {
      setConfig(d);
      const m = (d.main || {}) as Record<string, unknown>;
      const n = (d.night || {}) as Record<string, unknown>;
      setMainForm({
        model: String(m.model || ''),
        api_base: String(m.api_base || ''),
        temperature: String(m.temperature ?? ''),
        max_tokens: String(m.max_tokens ?? ''),
        tool_choice: String(m.tool_choice || 'auto'),
        reasoning_effort: String(m.reasoning_effort ?? 'none'),
        extra_body: JSON.stringify(m.extra_body ?? {}, null, 2),
      });
      setNightForm({
        model: String(n.model || ''),
        api_base: String(n.api_base || ''),
        temperature: String(n.temperature ?? ''),
        max_tokens: String(n.max_tokens ?? ''),
        tool_choice: String(n.tool_choice || 'required'),
        reasoning_effort: String(n.reasoning_effort ?? 'none'),
        extra_body: JSON.stringify(n.extra_body ?? {}, null, 2),
      });
    }).catch(e => setMsg(`Ошибка: ${String(e)}`));
  }, []);

  const parseExtraBody = (raw: string): Record<string, unknown> | null => {
    if (!raw.trim()) return {};
    try {
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        setMsg('Ошибка: extra_body должен быть объектом JSON');
        return null;
      }
      return parsed as Record<string, unknown>;
    } catch (e: unknown) {
      setMsg(`Ошибка в JSON extra_body: ${e instanceof Error ? e.message : e}`);
      return null;
    }
  };

  const saveMain = async () => {
    const extraBody = parseExtraBody(mainForm.extra_body || '');
    if (extraBody === null) return;
    try {
      const params: Record<string, unknown> = {};
      if (mainForm.model) params.model = mainForm.model;
      if (mainForm.api_base) params.api_base = mainForm.api_base;
      if (mainForm.temperature) params.temperature = parseFloat(mainForm.temperature);
      if (mainForm.max_tokens) params.max_tokens = parseInt(mainForm.max_tokens);
      if (mainForm.tool_choice) params.tool_choice = mainForm.tool_choice;
      if (mainForm.reasoning_effort) params.reasoning_effort = mainForm.reasoning_effort;
      params.extra_body = extraBody;
      await updateMainModel(params);
      setMsg('Дневная модель обновлена');
    } catch (e: unknown) { setMsg(`Ошибка: ${e instanceof Error ? e.message : e}`); }
  };

  const saveNight = async () => {
    const extraBody = parseExtraBody(nightForm.extra_body || '');
    if (extraBody === null) return;
    try {
      const params: Record<string, unknown> = {};
      if (nightForm.model) params.model = nightForm.model;
      if (nightForm.api_base) params.api_base = nightForm.api_base;
      if (nightForm.temperature) params.temperature = parseFloat(nightForm.temperature);
      if (nightForm.max_tokens) params.max_tokens = parseInt(nightForm.max_tokens);
      if (nightForm.tool_choice) params.tool_choice = nightForm.tool_choice;
      if (nightForm.reasoning_effort) params.reasoning_effort = nightForm.reasoning_effort;
      params.extra_body = extraBody;
      await updateNightModel(params);
      setMsg('Ночная модель обновлена');
    } catch (e: unknown) { setMsg(`Ошибка: ${e instanceof Error ? e.message : e}`); }
  };

  const runTest = async () => {
    setTestLoading(true);
    setTestResult(null);
    try {
      const r = await testModel(testPrompt, 'main');
      setTestResult(r);
    } catch (e: unknown) { setMsg(`Ошибка: ${e instanceof Error ? e.message : e}`); }
    setTestLoading(false);
  };

  const renderToolChoice = (value: string, night: boolean, onChange: (choice: string) => void) => (
    <label style={styles.label}>Вызов инструментов
      <select style={styles.input} value={value} onChange={event => onChange(event.target.value)}>
        <option value="auto">auto · модель решает</option>
        <option value="none">none · отключён</option>
        {(night || value === 'required') && <option value="required">
          {night ? 'required · обязательный вызов' : 'required · дневной пайплайн использует auto'}
        </option>}
      </select>
    </label>
  );

  const renderReasoning = (
    id: string,
    effort: string,
    extraBody: string,
    onEffortChange: (v: string) => void,
    onExtraBodyChange: (v: string) => void,
  ) => (
    <>
      <div style={styles.field}>
        <label htmlFor={id + "-effort"} style={styles.label}>Глубина рассуждений (reasoning_effort)</label>
        <select id={id + "-effort"}
          style={styles.input}
          value={effort || 'none'}
          onChange={e => onEffortChange(e.target.value)}
        >
          <option value="none">none — не размышлять</option>
          <option value="minimal">minimal</option>
          <option value="low">low</option>
          <option value="medium">medium</option>
          <option value="high">high</option>
          <option value="xhigh">xhigh</option>
          <option value="max">max</option>
        </select>
        <div style={styles.toggleHint}>
          OpenRouter: effort уйдёт в extra_body.reasoning.effort. Остальные
          (OpenAI/LM Studio/Ollama) — в reasoning_effort. Учтите, что
          reasoning-токены входят в max_tokens.
        </div>
      </div>
      <div style={styles.field}>
        <label htmlFor={id + "-extra"} style={styles.label}>Extra Body (JSON, опционально)</label>
        <textarea id={id + "-extra"}
          style={styles.textarea}
          value={extraBody}
          onChange={e => onExtraBodyChange(e.target.value)}
          placeholder='{"chat_template_kwargs": {"enable_thinking": true}}'
        />
        <div style={styles.toggleHint}>
          Нестандартные поля провайдера (например chat_template_kwargs для
          llama.cpp). Объединяются с reasoning-настройкой.
        </div>
      </div>
    </>
  );

  return (
    <div style={styles.page}>
      <h1 style={styles.title}>Модели</h1>
      {msg && <div role="status" style={{ color: msg.startsWith('Ошибка') ? 'var(--error)' : 'var(--success)', marginBottom: '12px', fontSize: '13px' }}>{msg}</div>}

      <div style={styles.section}>
        <h2 style={styles.sectionTitle}>Дневная модель</h2>
        <div style={styles.field}>
          <label htmlFor="main-model" style={styles.label}>Модель</label>
          <input id="main-model" style={styles.input} value={mainForm.model || ''} onChange={e => setMainForm({...mainForm, model: e.target.value})} />
        </div>
        <div style={styles.field}>
          <label htmlFor="main-api_base" style={styles.label}>Адрес API</label>
          <input id="main-api_base" style={styles.input} value={mainForm.api_base || ''} onChange={e => setMainForm({...mainForm, api_base: e.target.value})} />
        </div>
        <div style={{ ...styles.row, gap: '12px' }}>
          <div style={{ flex: 1 }}>
            <label htmlFor="main-temperature" style={styles.label}>Температура</label>
            <input id="main-temperature" style={styles.input} type="number" step="0.1" min="0" max="2" value={mainForm.temperature || ''} onChange={e => setMainForm({...mainForm, temperature: e.target.value})} />
          </div>
          <div style={{ flex: 1 }}>
            <label htmlFor="main-max_tokens" style={styles.label}>Лимит токенов</label>
            <input id="main-max_tokens" style={styles.input} type="number" step="100" min="100" max="32000" value={mainForm.max_tokens || ''} onChange={e => setMainForm({...mainForm, max_tokens: e.target.value})} />
          </div>
        </div>
        {renderToolChoice(mainForm.tool_choice || 'auto', false, v => setMainForm({...mainForm, tool_choice: v}))}
        {renderReasoning(
          'main',
          mainForm.reasoning_effort || 'none',
          mainForm.extra_body || '{}',
          v => setMainForm({...mainForm, reasoning_effort: v}),
          v => setMainForm({...mainForm, extra_body: v}),
        )}
        <button style={styles.btn} disabled={!config} onClick={saveMain}>Сохранить изменения</button>
      </div>

      <div style={styles.section}>
        <h2 style={styles.sectionTitle}>Ночная модель</h2>
        <div style={styles.field}>
          <label htmlFor="night-model" style={styles.label}>Модель</label>
          <input id="night-model" style={styles.input} value={nightForm.model || ''} onChange={e => setNightForm({...nightForm, model: e.target.value})} />
        </div>
        <div style={styles.field}>
          <label htmlFor="night-api_base" style={styles.label}>Адрес API</label>
          <input id="night-api_base" style={styles.input} value={nightForm.api_base || ''} onChange={e => setNightForm({...nightForm, api_base: e.target.value})} />
        </div>
        <div style={{ ...styles.row, gap: '12px' }}>
          <div style={{ flex: 1 }}>
            <label htmlFor="night-temperature" style={styles.label}>Температура</label>
            <input id="night-temperature" style={styles.input} type="number" step="0.1" min="0" max="2" value={nightForm.temperature || ''} onChange={e => setNightForm({...nightForm, temperature: e.target.value})} />
          </div>
          <div style={{ flex: 1 }}>
            <label htmlFor="night-max_tokens" style={styles.label}>Лимит токенов</label>
            <input id="night-max_tokens" style={styles.input} type="number" step="100" min="100" max="32000" value={nightForm.max_tokens || ''} onChange={e => setNightForm({...nightForm, max_tokens: e.target.value})} />
          </div>
        </div>
        {renderToolChoice(nightForm.tool_choice || 'required', true, v => setNightForm({...nightForm, tool_choice: v}))}
        {renderReasoning(
          'night',
          nightForm.reasoning_effort || 'none',
          nightForm.extra_body || '{}',
          v => setNightForm({...nightForm, reasoning_effort: v}),
          v => setNightForm({...nightForm, extra_body: v}),
        )}
        <button style={styles.btn} disabled={!config} onClick={saveNight}>Сохранить изменения</button>
      </div>

      <div style={styles.section}>
        <h2 style={styles.sectionTitle}>Проверка дневной модели</h2>
        <div style={styles.field}>
          <label htmlFor="test-prompt" style={styles.label}>Тестовый запрос</label>
          <textarea id="test-prompt" style={styles.textarea} value={testPrompt} onChange={e => setTestPrompt(e.target.value)} />
        </div>
        <button style={styles.btn} onClick={runTest} disabled={testLoading || !testPrompt.trim()}>
          {testLoading ? 'Отправка…' : 'Отправить запрос'}
        </button>
        {testResult && (
          <div style={styles.resultBox}>
            <div style={{ color: 'var(--text-secondary)', marginBottom: '8px' }}>
              {testResult.model} · {testResult.timing} · {testResult.success ? 'Успешно' : 'Ошибка'}
            </div>
            {testResult.success ? testResult.response : <span style={{ color: 'var(--error)' }}>{testResult.error}</span>}
          </div>
        )}
      </div>
    </div>
  );
}