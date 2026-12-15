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
