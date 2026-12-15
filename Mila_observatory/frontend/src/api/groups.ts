import { request } from './client';

export type Mode = 'off' | 'shadow' | 'active';
export type Provider = 'liquid' | 'main' | 'night' | 'embeddings' | 'reranker' | 'media';

export interface Defaults {
  mode: Mode;
  external: boolean;
  decision_model: string;
}

export interface Options {
  mode: Mode;
  topics: string[];
  providers: Provider[];
  initiative: boolean;
  sends_per_minute: number;
  mute_until: number;
  limits: Record<Provider, number> & { usd: number | null };
  archive_days: number;
  diagnostic_days: number;
}

export interface Topic {
  id: string;
  name: string;
  mode: Mode;
  muted: boolean;
  boundary: number | null;
  providers: Provider[];
  initiative: boolean;
  notifications: number;
  waiting: number;
  running: number;
}

export interface Group {
  id: string;
  name: string | null;
  kind: string | null;
  version: number;
  options: Options;
  topics: Topic[];
  focus: string | null;
  last_contact: number | null;
  last_exit: { topic_id: string; ended: number; exit_reason: string } | null;
}

export interface Overview {
  defaults: Defaults;
  version: string;
  template: Options;
  providers: Record<Provider, { models: string[]; data: string }>;
  groups: Group[];
}

const path = (id: string) => '/groups/' + encodeURIComponent(id);
export const overview = () => request<Overview>('/groups');
export const setDefaults = (expected_version: string, options: Defaults) =>
  request<{ version: string }>('/groups/defaults', {
    method: 'PUT', body: JSON.stringify({ expected_version, options }),
  });
export const setGroup = (id: string, expected_version: number, options: Options) =>
  request<{ version: number }>(path(id), {
    method: 'PUT', body: JSON.stringify({ expected_version, options }),
  });
export const stop = (id: string) => request(path(id) + '/stop', { method: 'POST' });
export const resume = (id: string, topic: string, expected_version: number) =>
  request(path(id) + '/topics/' + encodeURIComponent(topic) + '/resume', {
    method: 'POST', body: JSON.stringify({ expected_version }),
  });

export interface Trace {
  id: string;
  mode: Mode;
  topic: string;
  version: string;
  liquid: 'none' | 'bypassed' | 'direct' | 'decided' | 'error';
  steps: { at: number; stage: string; reason: string }[];
}
export interface Decisions { since: number; next: number | null; items: Trace[] }
export interface ModelStats {
  provider: Provider;
  model: string | null;
  calls: number;
  input_tokens: number | null;
  output_tokens: number | null;
  token_reports: number;
  known_usd: number | null;
  priced: number;
  per_100: number | null;
  failed: number;
  pending: number;
  queue_p50: number | null;
  queue_p95: number | null;
  model_p50: number | null;
  model_p95: number | null;
}
export interface Metrics {
  since: number;
  until: number;
  incoming: number;
  stale: number;
  stale_rate: number | null;
  models: ModelStats[];
  queue: { waiting: number; running: number; notifications: number };
  today: {
    day: string; known_usd: number | null; unknown: number; limit_usd: number | null;
    budgets: Record<Provider, { limit: number; used: number; reason: string | null }>;
  };
  storage: Record<string, { count: number; bytes: number }>;
  backlog: Record<string, number>;
}

export const decisions = (id: string, hours: number, before?: number) =>
  request<Decisions>(path(id) + '/decisions?hours=' + hours + (before ? '&before=' + before : '') + '&limit=20');
export const metrics = (id: string, hours: number) =>
  request<Metrics>(path(id) + '/metrics?hours=' + hours);
