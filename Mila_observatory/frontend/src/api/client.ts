const API_BASE = '/api';

export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...options?.headers },
    ...options,
  });
  if (!res.ok) {
    const body = await res.text();
    let message = `API Error ${res.status}: ${body}`;
    try {
      const { detail } = JSON.parse(body);
      if (typeof detail === 'string') message = detail;
    } catch {
      // The server can return a plain-text error.
    }
    throw new Error(message);
  }
  return res.json();
}

// ─── Dashboard ──────────────────────────────────────────────

export interface PresenceInfo {
  state: string;
  focus_chat_id: string | null;
  focus_user_name: string | null;
  note: string;
  updated_at: string | null;
}

export interface StatusData {
  status: string;
  uptime: number | null;
  model: string;
  messages_total: number;
  memories_total: number;
  last_activity: string | null;
  sleep_mode: boolean;
  runtime_config_version: number;
  presence: PresenceInfo | null;
}

export interface EventItem {
  timestamp: string;
  type: string;
  description: string;
}

export interface DashboardData {
  status: StatusData;
  recent_events: EventItem[];
  recent_turns: {
    filename: string;
    timestamp: string;
    kind: string;
    success: boolean;
    duration_seconds: number | null;
  }[];
  turn_latency: { count: number; p50_seconds: number | null; p95_seconds: number | null };
}

export const getDashboard = () => request<DashboardData>('/dashboard');
export const getStatus = () => request<StatusData>('/status');
export const getPresence = () => request<PresenceInfo>('/presence');
export const getEvents = (limit = 10) => request<EventItem[]>(`/events?limit=${limit}`);

// ─── Model ──────────────────────────────────────────────────

export interface MediaAnalyzer extends Record<string, unknown> {
  id: string;
  model: string;
  kinds: string[];
}

export interface ModelConnection {
  model: string;
  api_base: string;
}

export interface SavedModel extends ModelConnection {
  id: string;
}

export type ModelKind = 'main' | 'night' | 'media' | 'decision';

export interface ModelData {
  main: Record<string, unknown>;
  night: Record<string, unknown>;
  media: { analyzers: MediaAnalyzer[] };
  decision: Record<string, unknown>;
  saved_models: SavedModel[];
}

export interface TestQueryResult {
  success: boolean;
  response: string;
  error?: string;
  timing: string;
  model: string;
  client_type: string;
}

export const getModelConfig = () => request<ModelData>('/model');
export const updateModelSettings = (kind: ModelKind, params: Record<string, unknown>) =>
  request<ModelData>(`/model/${kind}`, { method: 'PUT', body: JSON.stringify(params) });
export const saveModelConnection = (id: string | undefined, params: ModelConnection) =>
  request<ModelData>(id ? `/model/saved/${id}` : '/model/saved', {
    method: id ? 'PUT' : 'POST', body: JSON.stringify(params),
  });
export const deleteSavedModel = (id: string) =>
  request<ModelData>(`/model/saved/${id}`, { method: 'DELETE' });
export const saveMediaAnalyzer = (id: string | undefined, params: Record<string, unknown>) =>
  request<ModelData>(id ? `/model/media/${id}` : '/model/media', {
    method: id ? 'PUT' : 'POST', body: JSON.stringify(params),
  });
export const testModel = (prompt: string, clientType = 'main', temperature?: number, maxTokens?: number) =>
  request<TestQueryResult>('/model/test', {
    method: 'POST',
    body: JSON.stringify({ prompt, client_type: clientType, temperature, max_tokens: maxTokens }),
  });

// ─── Memory ─────────────────────────────────────────────────

export interface MemoryItem {
  mem_id: string;
  user_id: string;
  content: string;
  type: string;
  tag: string | null;
  importance: number;
  confidence: number;
  source_chat_id: string | null;
  source_message_id: string | null;
  created_at: string | null;
  last_accessed_at: string | null;
  faiss_id?: number | null;
  indexed?: boolean;
}

export interface MemoryList {
  items: MemoryItem[];
  total: number;
  page: number;
  limit: number;
}

export interface MemoryUserGroup {
  user_id: string;
  display_name: string;
  count: number;
}

export interface MemoryReviewStatus {
  status: 'idle' | 'running' | 'completed' | 'failed';
  reviewed: number;
  removed: number;
  shortened: number;
  skipped: number;
  pending_index: number;
  error: string | null;
}

export const getMemories = (query?: string, page = 1, limit = 50, category?: string, userId?: string) => {
  const params = new URLSearchParams({ page: String(page), limit: String(limit) });
  if (query) params.set('query', query);
  if (category) params.set('category', category);
  if (userId !== undefined) params.set('user_id', userId);
  return request<MemoryList>(`/memory?${params}`);
};

export const getMemoryUsers = () => request<MemoryUserGroup[]>('/memory/users');
export const getMemoryReview = () => request<MemoryReviewStatus>('/memory/review');
export const startMemoryReview = () => request<MemoryReviewStatus>('/memory/review', { method: 'POST' });
export const getMemory = (id: string) => request<MemoryItem>(`/memory/${id}`);
export const updateMemory = (id: string, data: Record<string, unknown>) =>
  request<MemoryItem>(`/memory/${id}`, { method: 'PUT', body: JSON.stringify(data) });
export const deleteMemory = (id: string) =>
  request<{ success: boolean }>(`/memory/${id}`, { method: 'DELETE' });
export const createMemory = (data: { content: string; user_id?: string; type?: string; tag?: string; importance?: number }) =>
  request<MemoryItem>('/memory', { method: 'POST', body: JSON.stringify(data) });
export const rebuildFaiss = () =>
  request<{ success: boolean; message: string; count: number }>('/memory/rebuild-faiss', { method: 'POST' });

// ─── Tools ──────────────────────────────────────────────────

export interface ToolItem {
  name: string;
  enabled: boolean;
  description: string;
}

export const getTools = () => request<{ tools: ToolItem[] }>('/tools');
export const updateTool = (name: string, enabled: boolean) =>
  request<ToolItem>(`/tools/${name}`, { method: 'PUT', body: JSON.stringify({ enabled }) });

// ─── Persona ────────────────────────────────────────────────

export interface PersonaData {
  custom_text: string;
  parameters: Record<string, number>;
  using_custom: boolean;
}

export const getPersona = () => request<PersonaData>('/persona');
export const updatePersona = (data: { custom_text?: string; parameters?: Record<string, number> }) =>
  request<PersonaData>('/persona', { method: 'PUT', body: JSON.stringify(data) });
export const resetPersona = () => request<PersonaData>('/persona/reset', { method: 'POST' });

// ─── Pipeline ───────────────────────────────────────────────

export interface PipelineGroupInfo {
  topic: string;
  mode: 'active' | 'shadow';
  kind: 'notification' | 'dialog' | 'legacy';
  status: 'success' | 'error' | 'unconfirmed';
  decision: string | null;
  outcome: string;
  restricted?: boolean;
  steps?: { at: string; stage: string; reason: string }[];
}

export interface PipelineLogItem {
  group?: PipelineGroupInfo | null;
  filename: string;
  timestamp: string;
  user_message: string;
  chat_id: string;
  display_name: string;
  user_id: string;
  success: boolean;
  error?: string;
  timing?: Record<string, string>;
  actions_count: number;
  iterations: number;
}

export interface PipelineLogList {
  items: PipelineLogItem[];
  total: number;
  page: number;
  limit: number;
}

export interface PipelineChatItem {
  group?: PipelineGroupInfo | null;
  chat_id: string;
  display_name: string;
  user_id: string;
  count: number;
  last_timestamp: string;
  last_message: string;
}

export interface PipelineChats {
  items: PipelineChatItem[];
  total: number;
}

export interface PipelineMessage {
  role: string;
  // Plain text for text-only turns; OpenAI content blocks
  // ([{type:'text',...},{type:'image_url',...},...]) for multimodal ones.
  // The backend sanitizes these to short labels, but the type stays loose
  // so the UI never crashes on unserializable shapes (React error #31).
  content: unknown;
}

export interface PipelineRawResponse {
  iteration: number;
  thoughts: string;
  generated_content?: string;
  reasoning?: unknown;
  tool_calls: { id?: string | null; name: string; arguments: string }[];
  finish_reason?: string;
}

export interface PipelineIteration {
  iteration: number;
  history_size?: number;
  system_prompt?: string | null;
  model?: string | null;
  state: string;
  active_chat_id: string;
  duration_ms?: number;
  max_tokens: number;
  temperature: number;
  reasoning_effort?: string | null;
  tool_choice: string;
  tools: string[];
  action_count: number;
  provider?: Record<string, unknown>;
  response?: PipelineRawResponse;
  prelude_delivery?: { status?: string; ok?: boolean; texts?: string[]; error?: string | null };
  system_prompt_diff?: string;
  context_delta?: { removed_count: number; added_messages: PipelineMessage[] };
}

export interface PipelineLogDetail {
  group?: PipelineGroupInfo | null;
  display_name?: string;
  timestamp: string;
  turn_id?: string | null;
  user_id: string;
  chat_id: string;
  user_message: string;
  trigger?: { kind: 'message' | 'notification' | 'proactive'; text: string } | null;
  proactive?: {
    action: string;
    idle_seconds?: number;
    forced?: boolean;
    dry_run?: boolean;
    probabilities?: Record<string, number>;
    needs?: Record<string, unknown>;
    chat_count?: number;
    summary?: string;
    outcome?: string | null;
    delivery?: { target: string; sent: number; ok: boolean; error?: string | null };
  };
  system_prompt: string;
  llm_messages: PipelineMessage[];
  thoughts: string;
  reply_text?: string;
  reply_texts?: string[];
  reply_via?: string;
  reply_chat_id?: string;
  silence_reason?: string;
  actions: Record<string, unknown>[];
  raw_llm_responses: PipelineRawResponse[];
  llm_iterations?: PipelineIteration[];
  success: boolean;
  error?: string | null;
  error_code?: string | null;
  timing?: Record<string, unknown>;
  traceback?: string | null;
}

export const getPipelineLogs = (page = 1, limit = 20, successOnly?: boolean, chatId?: string) => {
  const params = new URLSearchParams({ page: String(page), limit: String(limit) });
  if (successOnly !== undefined) params.set('success_only', String(successOnly));
  if (chatId) params.set('chat_id', chatId);
  return request<PipelineLogList>(`/pipeline/logs?${params}`);
};

export interface PipelineActivity {
  as_of: string;
  entries: string[];
}

export const getPipelineActivity = () =>
  request<PipelineActivity>('/pipeline/activity', { cache: 'no-store' });

export const getPipelineChats = () =>
  request<PipelineChats>('/pipeline/chats');

export const getPipelineLog = (filename: string) =>
  request<{ filename: string; data: PipelineLogDetail }>(`/pipeline/logs/${filename}`);

// ─── Users ──────────────────────────────────────────────────

export interface UserItem {
  user_id: string;
  display_name: string;
  user_name: string | null;
  preferred_name: string | null;
  relationship_type: string;
  sentiment: number;
  closeness: string;
  closeness_label: string;
  appearance_description: string | null;
  memories_count: number;
  messages_count: number;
  chats_count: number;
  last_activity: string | null;
}

export interface UserChatInfo {
  chat_id: string;
  chat_name: string;
  messages_count: number;
  last_time: string | null;
}

export interface UserMessageItem {
  chunk_id: string;
  chat_id: string;
  chat_name: string;
  content: string;
  kind: string;
  time_start: string | null;
}

export interface UserMessageList {
  items: UserMessageItem[];
  total: number;
  page: number;
  limit: number;
}

export interface UserDetail extends UserItem {
  chats: UserChatInfo[];
  recent_memories: MemoryItem[];
  recent_messages: UserMessageItem[];
  saved_portrait: SavedPortrait | null;
}

export interface UserUpdate {
  user_name?: string;
  preferred_name?: string;
  relationship_type?: string;
  sentiment?: number;
  appearance_description?: string;
}

export const getUsers = (search?: string, sort = 'last_activity') => {
  const params = new URLSearchParams({ sort });
  if (search) params.set('search', search);
  return request<{ items: UserItem[]; total: number }>(`/users?${params}`);
};

export const getUser = (userId: string) =>
  request<UserDetail>(`/users/${encodeURIComponent(userId)}`);

export const deleteUser = (userId: string) =>
  request<{ success: boolean }>(`/users/${encodeURIComponent(userId)}`, {
    method: 'DELETE',
  });

export const updateUser = (userId: string, data: UserUpdate) =>
  request<UserDetail>(`/users/${encodeURIComponent(userId)}`, {
    method: 'PUT',
    body: JSON.stringify(data),
  });

export const getUserMemories = (userId: string, search?: string, page = 1, limit = 20) => {
  const params = new URLSearchParams({ page: String(page), limit: String(limit) });
  if (search) params.set('search', search);
  return request<MemoryList>(`/users/${encodeURIComponent(userId)}/memories?${params}`);
};

export const createUserMemory = (userId: string, data: { content: string; type?: string; tag?: string; importance?: number }) =>
  request<MemoryItem>(`/users/${encodeURIComponent(userId)}/memories`, {
    method: 'POST',
    body: JSON.stringify(data),
  });

export const getUserMessages = (userId: string, page = 1, limit = 20) =>
  request<UserMessageList>(`/users/${encodeURIComponent(userId)}/messages?page=${page}&limit=${limit}`);

export interface AttitudePoint {
  sentiment: number;
  relationship_type: string;
  changed_by: string;
  created_at: string | null;
}

export const getAttitudeHistory = (userId: string) =>
  request<{ items: AttitudePoint[]; total: number }>(
    `/users/${encodeURIComponent(userId)}/attitude-history`
  );

export interface SavedPortrait {
  portrait: string;
  card: string;
  items: string[];
  updated_at: string;
  revision: string;
}

export const generatePortrait = (userId: string) =>
  request<SavedPortrait>(`/users/${encodeURIComponent(userId)}/portrait`, { method: 'POST' });

export const editPortrait = (userId: string, items: string[], revision: string | null) =>
  request<SavedPortrait>(`/users/${encodeURIComponent(userId)}/portrait`, {
    method: 'PUT',
    body: JSON.stringify({ items, revision }),
  });

// ─── Config ─────────────────────────────────────────────────

export const getConfig = () => request<{ config: Record<string, unknown> }>('/config');
export const updateConfig = (updates: Record<string, unknown>) =>
  request<{ config: Record<string, unknown> }>('/config', {
    method: 'PUT',
    body: JSON.stringify({ updates }),
  });
export const reloadConfig = () =>
  request<{ success: boolean; message: string }>('/config/reload', { method: 'POST' });
export const getRuntimeState = () => request<{ config: Record<string, unknown> }>('/runtime-state');

// ─── Sleep ────────────────────────────────────────────────────

export interface SleepStatus {
  state: string;
  session_id: string | null;
  current_stage: string;
  progress_pct: number;
  started_at: string | null;
  scheduled_end_at: string | null;
  completed_at: string | null;
  triggered_by: string;
  error_message: string | null;
  queue_count: number;
  elapsed_seconds: number | null;
  remaining_seconds: number | null;
  in_progress: boolean;
  processes: Record<string, string>;
  wake_requested: boolean;
}

export interface SleepResponse {
  success: boolean;
  message: string;
  session_id: string | null;
  duration_minutes: number | null;
}

export const getSleepStatus = () => request<SleepStatus>('/sleep/status');
export const startSleep = (duration_minutes?: number) =>
  request<SleepResponse>('/sleep/start', {
    method: 'POST',
    body: JSON.stringify({ duration_minutes, triggered_by: 'manual' }),
  });
export const wakeUp = (session_id: string, mode: 'keep' | 'rollback') =>
  request<SleepResponse>('/sleep/wake', {
    method: 'POST',
    body: JSON.stringify({ session_id, mode }),
  });
export const rescheduleWake = (session_id: string, scheduled_end_at: string | null) =>
  request<SleepStatus>('/sleep/deadline', {
    method: 'PUT',
    body: JSON.stringify({ session_id, scheduled_end_at }),
  });
export const getQueueCount = () => request<{ count: number }>('/sleep/queue-count');
export const updateSleepConfig = (data: SleepConfigData) =>
  request<{ success: boolean; message: string }>('/sleep/config', {
    method: 'POST',
    body: JSON.stringify(data),
  });

// ─── Sleep Estimate ─────────────────────────────────────────

export interface SleepEstimate {
  diary_entries: number;
  active_dialogs: number;
  total_messages: number;
  estimated_minutes: number;
  breakdown: {
    diary_analysis_sec: number;
    dialog_summarization_sec: number;
    fact_extraction_sec: number;
    overhead_sec: number;
    total_sec: number;
  };
}

export interface SleepConfigData {
  start_hour: number | null;
  start_minute: number;
  end_hour: number | null;
  end_minute: number;
  forced_awake: boolean;
  save_processed: boolean;
}

export const getSleepEstimate = () => request<SleepEstimate>('/sleep/estimate');
export const getSleepConfig = () => request<SleepConfigData>('/sleep/config');

// ─── State Agent ────────────────────────────────────────────

export interface StateAgentModelInfo {
  loaded: boolean;
  error: string | null;
  model_path: string;
  num_features: number;
  actions: string[];
}

export interface StateAgentNeeds {
  seconds_since_last_msg: number;
  current_hour: number;
  fatigue: number;
  need_social: number;
  boredom: number;
  in_active_dialog: boolean;
  timestamp: string;
}

export interface StateAgentInference {
  action: string;
  probabilities: Record<string, number>;
  inference_time_ms: number;
  model_loaded: boolean;
  fallback: boolean;
}

export interface StateAgentStatus {
  model: StateAgentModelInfo;
  needs: StateAgentNeeds;
  inference: StateAgentInference | null;
  manual_needs: Partial<Record<NeedName, number>>;
}

export type NeedName = 'fatigue' | 'need_social' | 'boredom';
export type ManualNeedsUpdate = Partial<Record<NeedName, number | null>>;

export interface NeedsOverride {
  fatigue?: number;
  need_social?: number;
  boredom?: number;
  seconds_since_last_msg?: number;
  current_hour?: number;
  in_active_dialog?: boolean;
}

export const getStateAgentStatus = () => request<StateAgentStatus>('/state-agent');
export const runStateAgent = () => request<StateAgentInference>('/state-agent/run', { method: 'POST' });
export const overrideNeeds = (data: NeedsOverride) =>
  request<StateAgentStatus>('/state-agent/needs', { method: 'POST', body: JSON.stringify(data) });
export const updateManualNeeds = (data: ManualNeedsUpdate) =>
  request<StateAgentStatus>('/state-agent/needs', { method: 'PUT', body: JSON.stringify(data) });

export interface ProactiveTriggerRequest {
  dry_run: boolean;
  force_action: string | null;
  needs_override?: NeedsOverride | null;
}

export interface ProactiveLastRun {
  at: string;
  action: string;
  probabilities: Record<string, number>;
  forced: boolean;
  dry_run: boolean;
  idle_seconds: number;
  result: string;
}

export interface ProactiveTriggerState {
  pending: boolean;
  command: Record<string, unknown> | null;
  last_run: ProactiveLastRun | null;
}

export const triggerProactive = (data: ProactiveTriggerRequest) =>
  request<ProactiveTriggerState>('/state-agent/trigger', { method: 'POST', body: JSON.stringify(data) });
export const getTriggerState = () => request<ProactiveTriggerState>('/state-agent/trigger');

// ─── Test Chat (sandbox) ────────────────────────────────────

export interface TestChatSession {
  session_id: string;
  title: string;
  chat_id: string;
  user_name: string;
  user_id: string;
  alias: string;
  state: 'dialog' | 'rest' | 'working' | string;
  created_at: string | null;
  updated_at: string | null;
  message_count: number;
  preview: string;
}

export interface TestChatMessage {
  id: number;
  role: 'user' | 'assistant' | string;
  kind: 'text' | 'bubble' | 'silence' | 'error' | string;
  content: string;
  created_at: string | null;
  debug: Record<string, unknown> | null;
}

export interface TestChatSessionDetail {
  has_earlier: boolean;
  session: TestChatSession;
  messages: TestChatMessage[];
}

export interface TestChatSendResult {
  session_id: string;
  session: TestChatSession | null;
  messages: TestChatMessage[];
  debug: Record<string, unknown> | null;
}

export interface TestChatMeta {
  default_user_name: string;
  default_state: string;
  states: string[];
  tools: string[];
  model: string;
}

export interface TestChatDiaryEntry {
  id: number;
  entry_number: number;
  content: string;
  category: 'day_entries' | 'reflection_entries' | string;
  created_at: string | null;
  updated_at: string | null;
}

export const getTestChatMeta = () => request<TestChatMeta>('/test-chat/meta');
export const getTestChatSessions = () => request<TestChatSession[]>('/test-chat/sessions');
export const createTestChatSession = (data?: { title?: string; user_name?: string; state?: string }) =>
  request<TestChatSession>('/test-chat/sessions', {
    method: 'POST',
    body: JSON.stringify({
      title: data?.title || null,
      user_name: data?.user_name || null,
      state: data?.state || 'dialog',
    }),
  });
export const getTestChatSession = (sessionId: string, beforeId?: number) =>
  request<TestChatSessionDetail>(`/test-chat/sessions/${encodeURIComponent(sessionId)}${beforeId === undefined ? '' : `?before_id=${beforeId}`}`);
export const updateTestChatSession = (
  sessionId: string,
  data: { title?: string; user_name?: string; state?: string },
) =>
  request<TestChatSession>(`/test-chat/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'PUT',
    body: JSON.stringify(data),
  });
export const deleteTestChatSession = (sessionId: string) =>
  request<{ success: boolean }>(`/test-chat/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
  });
export const clearTestChatSession = (sessionId: string) =>
  request<{ success: boolean; deleted: number }>(
    `/test-chat/sessions/${encodeURIComponent(sessionId)}/messages`,
    { method: 'DELETE' },
  );
export const sendTestChatMessage = (sessionId: string, text: string) =>
  request<TestChatSendResult>(
    `/test-chat/sessions/${encodeURIComponent(sessionId)}/messages`,
    { method: 'POST', body: JSON.stringify({ text }) },
  );

export const getTestChatDiary = (sessionId: string) =>
  request<TestChatDiaryEntry[]>(
    `/test-chat/sessions/${encodeURIComponent(sessionId)}/diary`,
  );
export const createTestChatDiaryEntry = (
  sessionId: string,
  data: { content: string; category?: string },
) =>
  request<TestChatDiaryEntry>(
    `/test-chat/sessions/${encodeURIComponent(sessionId)}/diary`,
    { method: 'POST', body: JSON.stringify(data) },
  );
export const updateTestChatDiaryEntry = (
  sessionId: string,
  entryId: number,
  data: { content: string; category?: string },
) =>
  request<TestChatDiaryEntry>(
    `/test-chat/sessions/${encodeURIComponent(sessionId)}/diary/${entryId}`,
    { method: 'PUT', body: JSON.stringify(data) },
  );
export const deleteTestChatDiaryEntry = (sessionId: string, entryId: number) =>
  request<{ success: boolean }>(
    `/test-chat/sessions/${encodeURIComponent(sessionId)}/diary/${entryId}`,
    { method: 'DELETE' },
  );

// ChatGPT plan. OAuth credentials stay on the server.
export interface ChatGPTAccount {
  id: string;
  email: string;
  connected: boolean;
  enabled: boolean;
  reason: '' | 'limit' | 'unavailable';
  retry_at: number;
}

export interface ChatGPTStatus {
  active: string;
  accounts: ChatGPTAccount[];
  pending: boolean;
  error: string;
}

export interface ChatGPTModel {
  slug: string;
  display_name: string;
}

export const getChatGPTStatus = () => request<ChatGPTStatus>('/chatgpt');
export const getChatGPTModels = () => request<ChatGPTModel[]>('/chatgpt/models');
export const startChatGPTLogin = (account: string) =>
  request<{ url: string }>('/chatgpt/login', { method: 'POST', body: JSON.stringify({ account }) });
export const changeChatGPTAccount = (action: 'logout' | 'cancel' | 'select' | 'resume', account: string) =>
  request<ChatGPTStatus>(`/chatgpt/${action}`, { method: 'POST', body: JSON.stringify({ account }) });
export const completeChatGPTLogin = (url: string) =>
  request<ChatGPTStatus>('/chatgpt/complete', { method: 'POST', body: JSON.stringify({ url }) });
