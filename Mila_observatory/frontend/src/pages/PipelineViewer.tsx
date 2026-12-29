import React, { useEffect, useState } from 'react';
import Modal from '../components/Modal';
import { stages, reasons } from './groups/decisionLabels';
import { useSearchParams } from 'react-router-dom';
import {
  getPipelineLogs,
  getPipelineLog,
  getPipelineChats,
  getPipelineActivity,
  PipelineActivity,
  PipelineLogItem,
  PipelineGroupInfo,
  PipelineChatItem,
  PipelineLogDetail,
  PipelineMessage,
  PipelineRawResponse,
} from '../api/client';

const styles: Record<string, React.CSSProperties> = {
  page: { maxWidth: '1200px' },
  title: { fontSize: '24px', fontWeight: 700, marginBottom: '16px', color: 'var(--text-primary)' },
  chatList: { background: 'var(--bg-card)', border: '1px solid var(--border)', borderRadius: '12px', padding: '12px', maxHeight: '70vh', overflow: 'auto' },
  chatListTitle: { fontSize: '12px', color: 'var(--text-secondary)', textTransform: 'uppercase', letterSpacing: '1px', marginBottom: '8px' },
  chatItem: { display: 'block', width: '100%', textAlign: 'left', padding: '8px 10px', borderRadius: '8px', border: '1px solid transparent', background: 'transparent', color: 'var(--text-primary)', cursor: 'pointer', fontSize: '13px', marginBottom: '4px' },
  chatItemActive: { background: 'var(--bg-hover)', borderColor: 'var(--border)', color: 'var(--accent)' },
  chatMeta: { fontSize: '11px', color: 'var(--text-secondary)', marginTop: '2px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' as const },
  btn: { padding: '8px 16px', background: 'var(--accent-fill)', color: '#fff', border: 'none', borderRadius: '6px', cursor: 'pointer', fontSize: '13px', fontWeight: 600 },
  btnSecondary: { padding: '8px 16px', background: 'var(--bg-hover)', color: 'var(--text-primary)', border: '1px solid var(--border)', borderRadius: '6px', cursor: 'pointer', fontSize: '13px' },
  table: { width: '100%', borderCollapse: 'collapse' },
  th: { textAlign: 'left', padding: '10px 12px', borderBottom: '1px solid var(--border)', color: 'var(--text-secondary)', fontSize: '12px', textTransform: 'uppercase', letterSpacing: '1px' },
  td: { padding: '10px 12px', borderBottom: '1px solid var(--border)', fontSize: '13px', verticalAlign: 'middle' },
  badge: { display: 'inline-block', padding: '2px 6px', borderRadius: '4px', fontSize: '11px' },
  badgeSuccess: { background: 'rgba(0,184,148,0.2)', color: 'var(--success)' },
  badgeError: { background: 'rgba(225,112,85,0.2)', color: 'var(--error)' },
  sectionTitle: { fontSize: '13px', fontWeight: 700, color: 'var(--accent)', textTransform: 'uppercase', letterSpacing: '1px', margin: '20px 0 8px' },
  pre: { background: 'var(--bg-secondary)', borderRadius: '8px', padding: '12px', fontSize: '12px', fontFamily: 'monospace', whiteSpace: 'pre-wrap', wordBreak: 'break-word', overflow: 'auto', maxHeight: '300px', color: 'var(--text-primary)', margin: 0 },
  meta: { fontSize: '12px', color: 'var(--text-secondary)' },
  details: { margin: '8px 0', fontSize: '13px' },
  msgCard: { background: 'var(--bg-secondary)', borderRadius: '8px', padding: '10px 12px', marginBottom: '8px', border: '1px solid var(--border)' },
  msgBody: { fontSize: '13px', whiteSpace: 'pre-wrap', wordBreak: 'break-word', color: 'var(--text-primary)', marginTop: '6px' },
  roleBadge: { display: 'inline-block', padding: '2px 8px', borderRadius: '4px', fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.5px' },
  pagination: { display: 'flex', gap: '8px', alignItems: 'center', marginTop: '16px' },
};

function roleStyle(role: string): React.CSSProperties {
  const r = (role || '').toLowerCase();
  if (r === 'user') return { background: 'rgba(116,185,255,0.2)', color: '#74b9ff' };
  if (r === 'assistant') return { background: 'rgba(0,184,148,0.2)', color: 'var(--success)' };
  if (r === 'system') return { background: 'rgba(178,190,195,0.2)', color: 'var(--text-secondary)' };
  if (r === 'tool') return { background: 'rgba(253,203,110,0.2)', color: '#fdcb6e' };
  return { background: 'var(--bg-hover)', color: 'var(--text-primary)' };
}

function formatTime(iso: string): string {
  if (!iso) return '-';
  // "2024-01-01T12:34:56.789" -> "01-01 12:34:56"
  const d = iso.slice(0, 10);
  const t = iso.slice(11, 19);
  if (d && t) return `${d.slice(5)} ${t}`;
  return iso;
}

function shortChat(chatId: string): string {
  if (!chatId) return '—';
  if (chatId === '(unknown)') return '(unknown)';
  return chatId.length > 18 ? `${chatId.slice(0, 8)}…${chatId.slice(-6)}` : chatId;
}

function chatLabel(displayName: string | undefined, chatId: string): string {
  if (displayName) return displayName;
  return shortChat(chatId);
}

function groupLabel(group: PipelineGroupInfo) {
  const title = { dialog: 'Беседа', notification: 'Уведомление', legacy: 'Событие' }[group.kind];
  const topic = group.topic === '0' ? '' : ' · Тема ' + group.topic;
  return title + topic + (group.mode === 'shadow' ? ' · Наблюдение' : '');
}

function groupSummary(group: PipelineGroupInfo) {
  const codes = [...new Set([group.decision, group.outcome])].filter((v): v is string => !!v);
  return groupLabel(group) + ' · ' + codes.map(code => reasons[code] || code).join(' → ');
}

function resultBadge(log: PipelineLogItem | PipelineLogDetail) {
  if (log.group?.status === 'unconfirmed') {
    return <span style={{ ...styles.badge, background: 'var(--bg-hover)' }}>Без подтверждения</span>;
  }
  return <span style={{ ...styles.badge, ...(log.success ? styles.badgeSuccess : styles.badgeError) }}>
    {log.success ? 'Успешно' : 'Ошибка'}
  </span>;
}

// Reasoning is normally a string; some gateways return structured details.
function renderReasoning(value: unknown): string {
  if (typeof value === 'string') return value;
  if (value === null || value === undefined) return '';
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

// Multimodal messages arrive as OpenAI content blocks
// ([{type:'text',text},{type:'image_url',...},{type:'input_audio',...}]).
// No preview needed — short labels only. Never return an object
// (React error #31: objects are not valid as a child).
function renderMessageContent(content: unknown): string {
  if (content === null || content === undefined) return '—';
  if (typeof content === 'string') return content || '—';
  const parts = Array.isArray(content) ? content : [content];
  const out: string[] = [];
  for (const p of parts) {
    if (typeof p === 'string') { out.push(p); continue; }
    if (typeof p !== 'object' || p === null) continue;
    const t = (p as Record<string, unknown>).type;
    if (t === 'text') out.push(String((p as Record<string, unknown>).text ?? ''));
    else if (t === 'image_url') out.push('[фото]');
    else if (t === 'input_audio') out.push('[голосовое сообщение]');
    else if (typeof t === 'string' && t) out.push(`[${t}]`);
  }
  const s = out.filter(Boolean).join('\n');
  return s || '—';
}

function MessageCards({ messages, offset = 0 }: { messages: PipelineMessage[]; offset?: number }) {
  return <>{messages.map((message, i) => (
    <div key={i} style={styles.msgCard}>
      <span style={{ ...styles.roleBadge, ...roleStyle(message.role) }}>{message.role}</span>
      <span style={{ ...styles.meta, marginLeft: '8px' }}>#{offset + i + 1}</span>
      <div style={styles.msgBody}>{renderMessageContent(message.content)}</div>
    </div>
  ))}</>;
}

function RawResponse({ response }: { response?: PipelineRawResponse }) {
  if (!response) return <p style={styles.meta}>Ответ LLM отсутствует.</p>;
  const reasoning = renderReasoning(response.reasoning);
  return (
    <>
      <p style={styles.meta}>Ответ LLM · {response.finish_reason || 'причина завершения не указана'}</p>
      <pre style={styles.pre}>{response.generated_content || response.thoughts || 'Пустой текст ответа'}</pre>
      {reasoning && (
        <details style={styles.details}>
          <summary>Reasoning</summary>
          <pre style={styles.pre}>{reasoning}</pre>
        </details>
      )}
      {(response.tool_calls || []).map((call, i) => (
        <div key={i} style={styles.details}>
          <div style={{ ...styles.roleBadge, ...roleStyle('tool') }}>
            {call.name}{call.id && ` · ${call.id}`}
          </div>
          <pre style={styles.pre}>{call.arguments || '—'}</pre>
        </div>
      ))}
    </>
  );
}

function ActionResults({ actions }: { actions: PipelineLogDetail['actions'] }) {
  return <>{actions.map(({ decision_review, ...action }, i) => (
    <div key={i}>
      <details style={styles.details}>
        <summary>{String(action.type ?? action.action_type ?? 'Действие')} · {String(action.status ?? '—')}</summary>
        <pre style={styles.pre}>{JSON.stringify(action, null, 2)}</pre>
      </details>
      {!!decision_review && (
        <details style={{ ...styles.details, marginLeft: '16px' }}>
          <summary>Проверка дневника decision-моделью</summary>
          <pre style={styles.pre}>{JSON.stringify(decision_review, null, 2)}</pre>
        </details>
      )}
    </div>
  ))}</>;
}

export default function PipelineViewer() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [logs, setLogs] = useState<PipelineLogItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [chats, setChats] = useState<PipelineChatItem[]>([]);
  const activeChat = searchParams.get('chat') || '';
  const [selected, setSelected] = useState<{ filename: string; data: PipelineLogDetail } | null>(null);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState('');
  const [chatError, setChatError] = useState(false);
  const [detailError, setDetailError] = useState('');
  const [result, setResult] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [activityOpen, setActivityOpen] = useState(false);
  const [activity, setActivity] = useState<PipelineActivity | null>(null);
  const [activityError, setActivityError] = useState('');
  const [activityLoading, setActivityLoading] = useState(false);
  const filename = searchParams.get('log');
  const limit = 20;

  useEffect(() => {
    if (!activityOpen) return;
    let active = true;
    setActivity(null);
    setActivityError('');
    setActivityLoading(true);
    getPipelineActivity()
      .then(data => { if (active) setActivity(data); })
      .catch(() => { if (active) setActivityError('Журнал недоступен. Откройте панель локально или войдите как администратор.'); })
      .finally(() => { if (active) setActivityLoading(false); });
    return () => { active = false; };
  }, [activityOpen, refresh]);

  useEffect(() => {
    let active = true;
    getPipelineChats().then(r => {
      if (active) { setChats(r.items); setChatError(false); }
    }).catch(() => { if (active) setChatError(true); });
    return () => { active = false; };
  }, [refresh]);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setListError('');
    getPipelineLogs(page, limit, result ? result === 'success' : undefined, activeChat || undefined)
      .then(r => {
        if (active) { setLogs(r.items); setTotal(r.total); }
      }).catch(e => { if (active) setListError(String(e)); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [page, activeChat, result, refresh]);

  useEffect(() => {
    let active = true;
    setSelected(null);
    setDetailError('');
    if (filename) {
      getPipelineLog(filename).then(r => { if (active) setSelected(r); })
        .catch(e => { if (active) setDetailError(String(e)); });
    }
    return () => { active = false; };
  }, [filename]);

  function handleSelectChat(id: string) {
    const params = new URLSearchParams(searchParams);
    if (id) params.set('chat', id);
    else params.delete('chat');
    setSearchParams(params, { replace: true });
    setPage(1);
  }

  function showLog(log: string | null) {
    const params = new URLSearchParams(searchParams);
    if (log) params.set('log', log);
    else params.delete('log');
    setSearchParams(params, { replace: true });
  }

  const totalPages = Math.ceil(total / limit);
  const activeChatInfo = chats.find(c => c.chat_id === activeChat);

  const renderDetail = () => {
    if (!selected) return null;
    const d = selected.data || ({} as PipelineLogDetail);
    const messages = Array.isArray(d.llm_messages) ? d.llm_messages : [];
    const actions = Array.isArray(d.actions) ? d.actions : [];
    const rawResponses = Array.isArray(d.raw_llm_responses) ? d.raw_llm_responses : [];
    const requests = d.llm_iterations || [];
    const initialRequest = requests[0];
    const legacyLog = !d.turn_id && !initialRequest && rawResponses.length > 0;
    const hasModelTurn = (!d.group && !d.proactive) || !!initialRequest || rawResponses.length > 0;
    const recentStart = Math.max(0, messages.length - 5);
    const triggerLabels = { message: 'Сообщение', notification: 'Уведомление', proactive: 'Проактивность' };
    let actionOffset = 0;
    let contextSize = messages.length;
    const detailName = d.display_name ||
      logs.find(l => l.filename === selected.filename)?.display_name ||
      chats.find(c => c.chat_id === d.chat_id)?.display_name ||
      '';
    return (
      <>
          <div style={{ ...styles.meta, marginTop: '4px' }}>
            {d.timestamp || ''} · {d.group && 'Группа · '}{chatLabel(detailName, d.chat_id)}
            {!d.group && <> · user <code>{d.user_id || '—'}</code></>}
            {' · '}{resultBadge(d)}
          </div>
          {d.group && <>
            <h3>{groupSummary(d.group)}</h3>
            {d.group.mode === 'shadow' && <p>Наблюдение: решение не исполнялось в Telegram.</p>}
            {d.group.kind === 'legacy' && <p>Старое событие: границы групповых ходов не сохранялись.</p>}
            {d.group.steps && <details style={styles.details} open={!hasModelTurn}>
              <summary>Этапы хода</summary>
              <ol>{d.group.steps.map((step, i) => <li key={i}>
                <span style={styles.meta}>{formatTime(step.at)} · </span>
                {stages[step.stage] || step.stage}: {reasons[step.reason] || step.reason}
              </li>)}</ol>
            </details>}
            {d.group.restricted && <p style={styles.meta}>Для просмотра промпта и контекста откройте
              Обсерваторию локально или настройте пароль панели.</p>}
            {hasModelTurn && <p style={styles.meta}>
              Показана сохранённая копия (часть данных скрыта). Глобальный журнал действий и служебные записи
              не сохраняются в групповой диагностике; это не полный запрос модели.
              Актуальный глобальный журнал можно открыть в разделе над списком ходов.
            </p>}
            {!hasModelTurn && !d.group.restricted && <p style={styles.meta}>Промпт и контекст для этого события отсутствуют или уже недоступны.</p>}
            {hasModelTurn && !rawResponses.length && <p style={styles.meta}>Показан подготовленный запрос.
              Ответ модели не получен.</p>}
          </>}
          {hasModelTurn && <p style={styles.meta}>
            {d.turn_id && <>Ход <code>{d.turn_id}</code> · </>}
            {d.timing?.total != null && <>{String(d.timing.total)} · </>}
            Итерации {String(d.timing?.iterations ?? rawResponses.length)}
            {d.timing?.max_iterations != null && ' / ' + String(d.timing.max_iterations)}
          </p>}
          {initialRequest && (
            <p style={styles.meta}>
              {initialRequest.model || '—'} · {initialRequest.state} · контекст чата <code>{initialRequest.active_chat_id}</code>
            </p>
          )}
          {d.error && !d.group && (
            <pre style={{ ...styles.pre, color: 'var(--error)' }}>
              {d.error_code && `${d.error_code} · `}{d.error}
            </pre>
          )}
          {legacyLog && <p style={styles.meta}>Этот лог записан в старом формате. Изменения контекста по итерациям в нём отсутствуют.</p>}

          {d.proactive && (
            <>
              <div style={styles.sectionTitle}>Проактивное решение</div>
              <p style={styles.meta}>
                {d.proactive.action}
                {d.proactive.forced && ' · запуск из Observatory'}
                {d.proactive.dry_run && ' · симуляция'}
                {d.proactive.idle_seconds != null && ` · тишина ${d.proactive.idle_seconds} с`}
                {d.timing?.proactive_total_ms != null && ` · ${d.timing.proactive_total_ms} мс`}
              </p>
              {(d.proactive.outcome || d.proactive.summary) && (
                <p style={styles.meta}>{d.proactive.outcome || d.proactive.summary}</p>
              )}
              {d.proactive.delivery && (
                <p style={styles.meta}>
                  Доставка в чат <code>{d.proactive.delivery.target}</code> · отправлено {d.proactive.delivery.sent}
                  {d.proactive.delivery.error && ` · ${d.proactive.delivery.error}`}
                </p>
              )}
              <details style={styles.details}>
                <summary>Сведения о проактивном ходе</summary>
                <pre style={styles.pre}>{JSON.stringify(d.proactive, null, 2)}</pre>
              </details>
            </>
          )}

          {hasModelTurn && (
            <>
              <div style={styles.sectionTitle}>
                Системный промпт{initialRequest ? ' · итерация 1' : legacyLog ? ' · последняя итерация' : ''}
              </div>
              <details style={styles.details}>
                <summary>{d.group ? 'Сохранённая копия промпта' : 'Полный промпт'} ({(d.system_prompt || '').length} симв.)</summary>
                <pre style={styles.pre}>{d.system_prompt || '—'}</pre>
              </details>

              <div style={styles.sectionTitle}>Последние сообщения в контексте</div>
              {recentStart > 0 && (
                <details style={styles.details}>
                  <summary>Более ранний контекст ({recentStart})</summary>
                  <MessageCards messages={messages.slice(0, recentStart)} />
                </details>
              )}
              {messages.length ? <MessageCards messages={messages.slice(recentStart)} offset={recentStart} />
                : <p style={styles.meta}>В логе нет сообщений контекста.</p>}

              <div style={styles.sectionTitle}>
                Инициатор запроса{d.trigger && ` · ${triggerLabels[d.trigger.kind]}`}
              </div>
              <pre style={styles.pre}>{d.trigger?.text || d.user_message || '—'}</pre>

              <div style={styles.sectionTitle}>Итерации LLM</div>
              {requests.map(request => {
                const actionsForRequest = actions.slice(actionOffset, actionOffset + request.action_count);
                actionOffset += request.action_count;
                const delta = request.context_delta;
                const addedAt = contextSize - (delta?.removed_count ?? 0);
                if (delta) contextSize = addedAt + delta.added_messages.length;
                return (
                  <div key={request.iteration} style={styles.msgCard}>
                    <strong>Итерация {request.iteration}</strong>
                    <div style={styles.meta}>
                      {request.iteration > 1 && <>
                        {request.model || '—'} · {request.state} · чат <code>{request.active_chat_id}</code>{' · '}
                      </>}
                      {request.duration_ms != null && `${request.duration_ms} мс`}
                      {' · Сообщений в контексте: '}{request.history_size ?? contextSize}
                    </div>
                    {delta && (
                      <>
                        <p style={styles.meta}>
                          Контекст к этой итерации · добавлено {delta.added_messages.length} · удалено {delta.removed_count}
                        </p>
                        <MessageCards messages={delta.added_messages} offset={addedAt} />
                      </>
                    )}
                    {request.iteration > 1 && request.system_prompt != null && (
                      <details style={styles.details}>
                        <summary>Полный системный промпт</summary>
                        <pre style={styles.pre}>{request.system_prompt}</pre>
                      </details>
                    )}
                    {request.system_prompt_diff && (
                      <details style={styles.details}>
                        <summary>Изменения системного промпта</summary>
                        <pre style={styles.pre}>{request.system_prompt_diff}</pre>
                      </details>
                    )}
                    <details style={styles.details}>
                      <summary>Параметры запроса и сведения провайдера</summary>
                      <pre style={styles.pre}>{JSON.stringify({
                        max_tokens: request.max_tokens,
                        temperature: request.temperature,
                        reasoning_effort: request.reasoning_effort,
                        tool_choice: request.tool_choice,
                        tools: request.tools,
                        provider: request.provider,
                      }, null, 2)}</pre>
                    </details>
                    <RawResponse response={request.response} />
                    {request.prelude_delivery && (() => {
                      const receipt = request.prelude_delivery;
                      const count = receipt.texts?.length || 0;
                      const confirmed = receipt.status === 'confirmed' || receipt.ok === true;
                      const label = confirmed ? `подтверждено (${count})` : count
                        ? `частично подтверждено (${count})` : 'доставка не подтверждена';
                      return <p style={styles.meta}>Перед инструментом · {label}{receipt.error ? ` · ${receipt.error}` : ''}</p>;
                    })()}
                    <ActionResults actions={actionsForRequest} />
                  </div>
                );
              })}
              {!requests.length && rawResponses.map((response, i) => (
                <div key={i} style={styles.msgCard}>
                  <strong>Итерация {response.iteration ?? i + 1}</strong>
                  <RawResponse response={response} />
                </div>
              ))}
              {!requests.length && <ActionResults actions={actions} />}
            </>
          )}

          {(d.reply_text || d.thoughts || d.silence_reason) && (
            <>
              <div style={styles.sectionTitle}>Решение Pipeline</div>
              {d.reply_via && <p style={styles.meta}>{d.reply_via} · чат <code>{d.reply_chat_id || '—'}</code></p>}
              <pre style={styles.pre}>{d.silence_reason || d.reply_text || d.thoughts}</pre>
            </>
          )}

          {d.traceback && (
            <details style={styles.details}>
              <summary>Traceback</summary>
              <pre style={{ ...styles.pre, color: 'var(--error)' }}>{d.traceback}</pre>
            </details>
          )}

      </>
    );
  };

  return (
    <div style={styles.page}>
      <h1 style={styles.title}>Журнал ходов</h1>
      <section style={{ ...styles.chatList, maxHeight: 'none', marginBottom: 16 }}>
        <button className="btn-subtle" aria-expanded={activityOpen}
          onClick={() => {
            setActivity(null);
            setActivityError('');
            setActivityLoading(!activityOpen);
            setActivityOpen(!activityOpen);
          }}>
          {activityOpen ? '▾' : '▸'} Глобальные действия Милы
        </button>
        {activityOpen && <>
          <p style={styles.meta}>Текущий журнал, не историческая копия запроса. Не зависит от выбранного чата.</p>
          {activityLoading && <p style={styles.meta}>Загрузка…</p>}
          {activityError && <p style={styles.meta} role="alert">{activityError}</p>}
          {activity && <>
            <p style={styles.meta}>Актуально: {activity.as_of}</p>
            {activity.entries.length
              ? <pre style={{ ...styles.pre, maxHeight: 240, overflow: 'auto' }}>{activity.entries.join('\n')}</pre>
              : <p style={styles.meta}>Пока нет зафиксированных действий.</p>}
          </>}
        </>}
      </section>
      <div className="pipeline-layout">
        <aside className="chat-filter-desktop" style={styles.chatList}>
          <div style={styles.chatListTitle}>Чаты · {chats.length}</div>
          <button
            style={{ ...styles.chatItem, ...(activeChat === '' ? styles.chatItemActive : {}) }}
            aria-pressed={!activeChat} onClick={() => handleSelectChat('')}
          >
            Все чаты
          </button>
          {chats.map(c => (
            <button
              key={c.chat_id}
              title={c.chat_id}
              style={{ ...styles.chatItem, ...(activeChat === c.chat_id ? styles.chatItemActive : {}) }}
              aria-pressed={activeChat === c.chat_id} onClick={() => handleSelectChat(c.chat_id)}
            >
              {c.group && "Группа · "}{chatLabel(c.display_name, c.chat_id)}
              <div style={styles.chatMeta}>Ходов: {c.count} · {c.group ? groupSummary(c.group) : c.last_message?.slice(0, 40) || ''}</div>
            </button>
          ))}
        </aside>

        <div className="pipeline-main">
          <div className="filters">
            <select className="chat-filter-mobile" aria-label="Чат" value={activeChat} onChange={e => handleSelectChat(e.target.value)}>
              <option value="">Все чаты</option>
              {chats.map(c => <option key={c.chat_id} value={c.chat_id}>{c.group && "Группа · "}{chatLabel(c.display_name, c.chat_id)} ({c.count})</option>)}
            </select>
            <select aria-label="Результат хода" value={result} onChange={e => { setResult(e.target.value); setPage(1); }}>
              <option value="">Все результаты</option>
              <option value="error">Только ошибки</option>
              <option value="success">Только успешные</option>
            </select>
            <button className="btn-subtle" onClick={() => setRefresh(n => n + 1)}>Обновить</button>
            {activeChat && (
              <span style={{ fontSize: '13px', color: 'var(--text-secondary)' }} title={activeChat}>
                {chatLabel(activeChatInfo?.display_name, activeChat)}
                {activeChatInfo?.user_id && <> · user <code>{activeChatInfo.user_id}</code></>}
              </span>
            )}
            {loading && <span style={{ fontSize: '13px', color: 'var(--text-secondary)' }} role="status">Загружаем…</span>}
          </div>

          {chatError && <p className="notice" role="alert">Не удалось загрузить список чатов.</p>}
          {listError && <div className="notice" role="alert">Не удалось загрузить журнал. {listError}</div>}
          {!loading && !listError && logs.length > 0 && <div className="table-scroll log-table"><table style={styles.table}>
            <colgroup>
              <col className="log-time-column" />
              <col className="log-chat-column" />
              <col />
              <col className="log-result-column" />
              <col className="log-actions-column" />
              <col className="log-open-column" />
            </colgroup>
            <thead>
              <tr>
                <th style={styles.th}>Время</th>
                <th style={styles.th}>Чат</th>
                <th style={styles.th}>Сообщение</th>
                <th style={styles.th}>Результат</th>
                <th style={styles.th}>Действия</th>
                <th style={styles.th}>Разбор</th>
              </tr>
            </thead>
            <tbody>
              {logs.map(log => (
                <tr key={log.filename}>
                  <td className="log-time" style={{ ...styles.td, whiteSpace: 'nowrap' }}>{formatTime(log.timestamp)}</td>
                  <td className="log-chat" style={styles.td} title={log.display_name ? `${log.display_name} · ${log.chat_id}` : log.chat_id}>
                    {log.group && "Группа · "}{chatLabel(log.display_name, log.chat_id)}
                  </td>
                  <td className="log-preview" style={styles.td} title={log.group ? groupSummary(log.group) : log.user_message}>
                    <span>{log.group ? groupSummary(log.group) : log.user_message || '—'}</span>
                  </td>
                  <td className="log-result" style={styles.td}>
                    {resultBadge(log)}
                  </td>
                  <td className="log-actions" style={styles.td}><span className="mobile-label">Действий · </span>{log.actions_count}</td>
                  <td className="log-open" style={styles.td}>
                    <button style={{ ...styles.btn, padding: '4px 10px', fontSize: '12px' }} onClick={() => showLog(log.filename)}>Открыть</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table></div>}

          {logs.length === 0 && !loading && !listError && (
            <div style={{ color: 'var(--text-secondary)', fontSize: '13px', marginTop: '12px' }}>{activeChat || result ? 'По выбранным фильтрам ходов нет.' : 'Здесь появятся завершённые ходы Милы.'}</div>
          )}

          {!loading && !listError && totalPages > 1 && (
            <div style={styles.pagination}>
              <button style={styles.btnSecondary} disabled={page <= 1} onClick={() => setPage(page - 1)}>Назад</button>
              <span style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>{page} из {totalPages}</span>
              <button style={styles.btnSecondary} disabled={page >= totalPages} onClick={() => setPage(page + 1)}>Далее</button>
            </div>
          )}
        </div>
      </div>

      {filename && <Modal title={filename.startsWith('group_') ? 'Ход в группе' : filename} onClose={() => showLog(null)}>
        {detailError ? <p className="notice" role="alert">Не удалось открыть лог. {detailError}</p>
          : selected?.filename === filename ? renderDetail() : <p role="status">Загружаем ход…</p>}
      </Modal>}
    </div>
  );
}
