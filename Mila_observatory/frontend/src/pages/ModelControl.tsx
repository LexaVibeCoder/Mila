import { FormEvent, useEffect, useState } from 'react';
import { getModelConfig, updateModelSettings, saveMediaAnalyzer, testModel, MediaAnalyzer, ModelData, TestQueryResult } from '../api/client';
import Modal from '../components/Modal';
import './model-control.css';

type ModelKind = keyof ModelData;

const MODELS: { kind: ModelKind; title: string; purpose: string }[] = [
  { kind: 'main', title: 'Основная модель', purpose: 'Диалоги, инструменты и нативное медиа' },
  { kind: 'media', title: 'Медиа-модель', purpose: 'Описания вложений и ответы на вопросы о них' },
  { kind: 'night', title: 'Ночная модель', purpose: 'Дневник, суммаризация и извлечение фактов' },
  { kind: 'decision', title: 'Decision-модель', purpose: 'Ночная оценка отношений и поиск повторов в фактах' },
];

const MEDIA_GROUPS = [
  { title: 'Изображения и анимация', options: [
    { name: 'photo', label: 'Фото', input: 'Изображение' },
    { name: 'animation', label: 'GIF', input: 'Видео' },
    { name: 'sticker', label: 'Стикеры', input: 'Изображение или видео' },
  ] },
  { title: 'Видео', options: [
    { name: 'video', label: 'Видео', input: 'Видео' },
    { name: 'video_note', label: 'Кружки', input: 'Видео' },
  ] },
  { title: 'Звук', options: [
    { name: 'voice', label: 'Голосовые', input: 'Аудио' },
    { name: 'audio', label: 'Аудиофайлы', input: 'Аудио' },
  ] },
  { title: 'Файлы', options: [
    { name: 'document', label: 'Документы', input: 'Файл, например PDF' },
  ] },
];
const MEDIA_OPTIONS = MEDIA_GROUPS.flatMap(group => group.options);
const REASONING_LEVELS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'];

type Field = { name: string; label: string; type?: string; step?: string; min?: string; max?: string };
const CONNECTION: Field[] = [{ name: 'model', label: 'Модель' }, { name: 'api_base', label: 'Адрес API' }];
const GENERATION: Field[] = [
  { name: 'temperature', label: 'Температура', type: 'number', step: 'any', min: '0', max: '2' },
  { name: 'max_tokens', label: 'Лимит токенов', type: 'number', min: '1' },
];

function ModelSettings({ kind, values, onSave, analyzer, assigned = new Set<string>() }: {
  kind: ModelKind; values: Record<string, unknown>; onSave: (data: ModelData) => void;
  analyzer?: MediaAnalyzer; assigned?: Set<string>;
}) {
  const generation = kind !== 'decision';
  const isAnalyzer = kind === 'media';
  const [fields, setFields] = useState<Record<string, string>>(() => ({
    ...Object.fromEntries(Object.entries(values).map(([name, value]) => [name, String(value ?? '')])),
    extra_body: JSON.stringify(values.extra_body ?? {}, null, 2),
  }));
  const [nativeMedia, setNativeMedia] = useState<Record<string, boolean>>(
    () => isAnalyzer ? Object.fromEntries((analyzer?.kinds ?? []).map(name => [name, true]))
      : (values.native_media ?? {}) as Record<string, boolean>,
  );
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  function update(name: string, value: string) {
    setFields(previous => ({ ...previous, [name]: value }));
  }

  function field({ name, label, ...attributes }: Field) {
    return (
      <label className="model-field" key={name}>
        <span>{label}</span>
        <input {...attributes} required={isAnalyzer && name === 'model'} value={fields[name] ?? ''} onChange={event => update(name, event.target.value)} />
      </label>
    );
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError('');
    const params: Record<string, unknown> = {};
    try {
      for (const { name } of CONNECTION) {
        if (isAnalyzer || !generation || fields[name]?.trim()) params[name] = (fields[name] ?? '').trim();
      }
      if (generation) {
        for (const { name } of GENERATION) {
          if (fields[name]) params[name] = Number(fields[name]);
        }
        if (!isAnalyzer) params.tool_choice = fields.tool_choice || (kind === 'night' ? 'required' : 'auto');
        params.reasoning_effort = fields.reasoning_effort || (isAnalyzer ? null : 'none');
        const extra = JSON.parse(fields.extra_body || '{}');
        if (!extra || typeof extra !== 'object' || Array.isArray(extra)) {
          throw new Error('Дополнительные параметры должны быть объектом JSON.');
        }
        params.extra_body = extra;
      }
      if (kind === 'main') params.native_media = nativeMedia;
      if (isAnalyzer) params.kinds = MEDIA_OPTIONS.filter(({ name }) => nativeMedia[name]).map(({ name }) => name);
      setSaving(true);
      onSave(await (isAnalyzer ? saveMediaAnalyzer(analyzer?.id, params) : updateModelSettings(kind, params)));
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : String(exception));
    } finally {
      setSaving(false);
    }
  }

  return (
    <form className="model-form" onSubmit={save}>
      {CONNECTION.map(field)}
      {isAnalyzer && <p className="model-hint">Ключ берётся из окружения. Пустой адрес использует адрес основной модели из окружения.</p>}
      {kind === 'decision' && <p className="model-hint">Базовый адрес OpenRouter Decisions API. Путь /decisions добавляется автоматически. Ключ берётся из окружения.</p>}
      {generation && (
        <>
          <div className="model-field-grid">{GENERATION.map(field)}</div>
          {!isAnalyzer && <label className="model-field">
            <span>Вызов инструментов</span>
            <select value={fields.tool_choice || (kind === 'night' ? 'required' : 'auto')}
              onChange={event => update('tool_choice', event.target.value)}>
              <option value="auto">auto · модель решает</option>
              <option value="none">none · отключён</option>
              {(kind === 'night' || fields.tool_choice === 'required') &&
                <option value="required">{kind === 'night' ? 'required · обязательный вызов' : 'required · используется auto'}</option>}
            </select>
          </label>}
          <label className="model-field">
            <span>Глубина рассуждений (reasoning_effort)</span>
            <select value={fields.reasoning_effort || (isAnalyzer ? '' : 'none')} onChange={event => update('reasoning_effort', event.target.value)}>
              {isAnalyzer && <option value="">По умолчанию у провайдера</option>}
              {REASONING_LEVELS.map(level => <option key={level}>{level}</option>)}
            </select>
          </label>
          <label className="model-field">
            <span>Дополнительные параметры запроса (JSON)</span>
            <textarea spellCheck={false} value={fields.extra_body} onChange={event => update('extra_body', event.target.value)} />
          </label>
        </>
      )}
      {(kind === 'main' || isAnalyzer) && (
        <fieldset>
          <legend>{isAnalyzer ? 'Типы медиа для анализа' : 'Нативное медиа'}</legend>
          <p className="model-hint">{isAnalyzer
            ? 'Каждый тип можно назначить одной модели. Уже назначенные типы недоступны.'
            : 'Под каждым типом указан формат данных, который должна понимать основная модель.'}</p>
          {MEDIA_GROUPS.map(({ title, options }) => (
            <div className="model-media-group" key={title}>
              <h3>{title}</h3>
              <div className="model-media-grid">
                {options.map(({ name, label, input }) => (
                  <label className="model-media-option" key={name}>
                    <span>{label}<small>{assigned.has(name) ? `${input} · занято` : input}</small></span>
                    <input type="checkbox" role="switch" checked={nativeMedia[name] ?? false}
                      disabled={assigned.has(name)}
                      onChange={event => {
                        const enabled = event.target.checked;
                        setNativeMedia(previous => ({ ...previous, [name]: enabled }));
                      }} />
                  </label>
                ))}
              </div>
            </div>
          ))}
        </fieldset>
      )}
      {error && <p role="alert" className="model-error">{error}</p>}
      <button className="model-primary" type="submit" disabled={saving || (isAnalyzer && !analyzer && !Object.values(nativeMedia).some(Boolean))}>{saving ? 'Сохраняем…' : 'Сохранить изменения'}</button>
    </form>
  );
}

function MediaSettings({ analyzers, onSave }: { analyzers: MediaAnalyzer[]; onSave: (data: ModelData) => void }) {
  const [editing, setEditing] = useState<MediaAnalyzer | 'new' | null>(null);
  const analyzer = editing && editing !== 'new' ? editing : undefined;
  const assigned = new Set(analyzers.filter(row => row.id !== analyzer?.id).flatMap(row => row.kinds));
  if (editing) {
    return <>
      <button className="btn-subtle" type="button" onClick={() => setEditing(null)}>К списку моделей</button>
      <ModelSettings kind="media" values={analyzer ?? { temperature: 0.7, max_tokens: 8192 }}
        analyzer={analyzer} assigned={assigned} onSave={data => {
          setEditing(null);
          onSave(data);
        }} />
    </>;
  }
  const full = MEDIA_OPTIONS.every(({ name }) => assigned.has(name));
  return <div className="model-form">
    {analyzers.map(row => (
      <button type="button" className="model-card" key={row.id} onClick={() => setEditing(row)}>
        <strong>{row.model}</strong>
        <span>{MEDIA_OPTIONS.filter(({ name }) => row.kinds.includes(name)).map(({ label }) => label).join(', ') || 'Типы ещё не назначены'}</span>
      </button>
    ))}
    <button type="button" className="model-primary" disabled={full} onClick={() => setEditing('new')}>Добавить модель</button>
    {full && <p className="model-hint">Все типы распределены. Снимите назначение одного из типов, чтобы добавить модель.</p>}
  </div>;
}

export default function ModelControl() {
  const [config, setConfig] = useState<ModelData | null>(null);
  const [selected, setSelected] = useState<ModelKind | null>(null);
  const [testPrompt, setTestPrompt] = useState('Say hello and introduce yourself briefly.');
  const [testResult, setTestResult] = useState<TestQueryResult | null>(null);
  const [testLoading, setTestLoading] = useState(false);
  const [message, setMessage] = useState('');
  const selectedModel = MODELS.find(item => item.kind === selected);

  useEffect(() => {
    getModelConfig().then(setConfig).catch(error => setMessage(`Ошибка: ${String(error)}`));
  }, []);

  async function runTest(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setTestLoading(true);
    setTestResult(null);
    setMessage('');
    try {
      setTestResult(await testModel(testPrompt, 'main'));
    } catch (error) {
      setMessage(`Ошибка: ${String(error)}`);
    } finally {
      setTestLoading(false);
    }
  }

  return (
    <div className="models-page">
      <h1>Модели</h1>
      {message && <p role="status">{message}</p>}
      <div className="model-cards">
        {MODELS.map(({ kind, title, purpose }) => {
          const settings = config?.[kind];
          const names = kind === 'media' ? config?.media.analyzers.map(row => row.model)
            : settings && [config?.[kind].model].filter(Boolean);
          return (
            <button type="button" className="model-card" key={kind} disabled={!settings}
              aria-haspopup="dialog" onClick={() => { setMessage(''); setSelected(kind); }}>
              <strong>{title}</strong>
              <span>{purpose}</span>
              <span className="model-card-id">{names?.length ? [...new Set(names)].join(' · ') : settings ? 'Модель не задана' : 'Загрузка…'}</span>
            </button>
          );
        })}
      </div>
      <section className="model-playground">
        <h2>Проверка основной модели</h2>
        <form className="model-form" onSubmit={runTest}>
          <label className="model-field">
            <span>Тестовый запрос</span>
            <textarea value={testPrompt} onChange={event => setTestPrompt(event.target.value)} />
          </label>
          <button className="model-primary" type="submit" disabled={testLoading || !testPrompt.trim()}>
            {testLoading ? 'Отправка…' : 'Отправить запрос'}
          </button>
        </form>
        {testResult && <div className="model-result">
          <p className="model-hint">{testResult.model} · {testResult.timing}</p>
          <div role="status" className={testResult.success ? undefined : 'model-error'}>
            {testResult.success ? testResult.response : testResult.error}
          </div>
        </div>}
      </section>
      {selected && selectedModel && config && (
        <Modal title={selectedModel.title} onClose={() => setSelected(null)}>
          {selected === 'media' ? (
            <MediaSettings analyzers={config.media.analyzers} onSave={data => {
              setConfig(data);
              setMessage('Настройки сохранены.');
            }} />
          ) : <ModelSettings key={selected} kind={selected} values={config[selected]} onSave={data => {
            setConfig(data);
            setSelected(current => current === selected ? null : current);
            setMessage('Настройки сохранены.');
          }} />}
        </Modal>
      )}
    </div>
  );
}
