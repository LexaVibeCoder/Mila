import { request } from './client';

export type Mode = 'off' | 'shadow' | 'active';
export type Provider = 'liquid' | 'main' | 'night' | 'embeddings' | 'reranker' | 'media';

export interface Defaults {
  mode: Mode;
  external: boolean;
  auto_add: boolean;
  decision_model: string;
}

export interface Options {
  mode: Mode;
  topics: string[];
  providers: Provider[];
  initiative: boolean;
  sends_per_minute: number | null;
  mute_until: number;
  limits: Record<Provider | 'usd', number | null>;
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

export interface RemovedGroup {
  id: string;
  name: string | null;
  version: number;
  mode: Mode;
}

export interface Overview {
  defaults: Defaults;
  version: string;
  template: Options;
  providers: Record<Provider, { models: string[]; data: string }>;
  groups: Group[];
  removed_groups?: RemovedGroup[];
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
export const removeGroup = (id: string, version: number) =>
  request<{ version: number }>(path(id) + '?expected_version=' + version, { method: 'DELETE' });
export const restoreGroup = (id: string, expected_version: number) =>
  request<{ version: number }>(path(id) + '/restore', {
    method: 'POST', body: JSON.stringify({ expected_version }),
  });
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
  uncertain: number;
  stale: number;
  stale_rate: number | null;
  models: ModelStats[];
  queue: { waiting: number; running: number; notifications: number };
  today: {
    day: string; known_usd: number | null; unknown: number; limit_usd: number | null;
    budgets: Record<Provider, { limit: number | null; used: number; reason: string | null }>;
  };
  storage: Record<string, { count: number; bytes: number }>;
  backlog: Record<string, number>;
}

export const decisions = (id: string, hours: number, before?: number) =>
  request<Decisions>(path(id) + '/decisions?hours=' + hours + (before ? '&before=' + before : '') + '&limit=20');
export const metrics = (id: string, hours: number) =>
  request<Metrics>(path(id) + '/metrics?hours=' + hours);

export interface Evidence {
  message: string;
  version: number;
  scope: string;
  valid_until: number | null;
  retained: boolean;
  at: number | null;
  text: string | null;
}

export interface Member {
  user_id: string;
  public_name: string | null;
  member_kind: string;
  role: string;
  observed_via: string;
  last_seen: number | null;
}

export interface CardItem {
  id: string;
  body: string;
  kind: string;
  sources: Evidence[];
  version: number;
  manual: boolean;
}

export interface GroupMemory {
  topic: string;
  classification: string;
  assessment: null | {
    evaluated: number; night: string; proposal: string; streak: number; reason: string; stale: boolean;
    metrics: Record<string, number>; norm?: { description: string; restrict: boolean };
    evidence: string[]; contradictions: string[];
  };
  roster: { known: number; expected: number | null; complete: boolean; members: Member[] };
  card: null | { id: string; tone: string; items: CardItem[] };
  agreements: { id: string; owner: string | null; body: string; due: string | null; kind: string; sources: Evidence[] }[];
  episodes: {
    id: string; version: number; started: number; ended: number; gap: boolean; previous: string | null;
    items: { kind: string; text: string; date: string | null; sources: Evidence[] }[];
  }[];
  more_episodes: boolean;
  preview: null | {
    group: string; topic: string; type: string; initiative: boolean; summaries: string[];
    people: Record<string, { name: string; role: string; tone?: string; details?: string[] }>;
  };
}

export function memory(id: string, topic: string, members: number, episodes: number, peer?: string) {
  const query = new URLSearchParams({ topic, member_offset: String(members), episode_offset: String(episodes) });
  if (peer) query.set('peer', peer);
  return request<GroupMemory>(path(id) + '/memory?' + query, { cache: 'no-store' });
}

export const correctFact = (id: string, topic: string, item: CardItem, text: string) =>
  request<{ id: string; version: number }>(path(id) + '/topics/' + encodeURIComponent(topic) +
    '/facts/' + encodeURIComponent(item.id), {
    method: 'PUT', body: JSON.stringify({ expected_version: item.version, text }),
  });
export const clearGroup = (id: string) => request<{ success: boolean }>(path(id) + '/memory', { method: 'DELETE' });
