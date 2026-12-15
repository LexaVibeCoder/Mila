import React from 'react';
import { act, create } from 'react-test-renderer';
import { afterEach, expect, it, vi } from 'vitest';
import Groups from '../src/pages/groups/Groups';
import * as api from '../src/api/groups';

vi.mock('../src/api/groups');
let view;
afterEach(() => {
  act(() => view?.unmount());
  vi.resetAllMocks();
  vi.useRealTimers();
});

const names = ['liquid', 'main', 'night', 'embeddings', 'reranker', 'media'];
const template = {
  mode: 'off', providers: [], topics: ['0'], initiative: false, sends_per_minute: 10, mute_until: 0,
  archive_days: 30, diagnostic_days: 7, limits: { usd: null, ...Object.fromEntries(names.map(key => [key, 10])) },
};
const overview = {
  template, defaults: { mode: 'shadow', external: true, decision_model: 'model-1' }, version: 'v1',
  providers: Object.fromEntries(names.map(key => [key, { models: ['model-' + key], data: 'fields-' + key }])),
  groups: [{
    name: 'group-a', id: '-10', version: 3, options: { ...template, mode: 'active', topics: ['3'] },
    last_exit: { topic_id: '3', ended: 1200, exit_reason: 'sleep' }, last_contact: 1100, focus: null,
    topics: [{ id: '3', name: 'test-topic', mode: 'shadow', muted: false, boundary: null,
      providers: ['main'], initiative: false, notifications: 2, waiting: 3, running: 1 }],
  }],
};
const tree = () => JSON.stringify(view.toJSON());
const button = text => view.root.findAllByType('button').find(node => node.children.join('') === text);
const field = label => view.root.findByProps({ 'aria-label': label });
async function mount() {
  vi.useFakeTimers();
  api.overview.mockResolvedValue(overview);
  await act(async () => { view = create(<Groups />); });
}

it('distinguishes effective access from configuration and stops only the selected group', async () => {
  await mount();
  expect(tree()).toContain('test-topic');
  expect(tree()).toContain('fields-night');
  expect(field('Режим группы').props.value).toBe('active');
  expect(view.root.findAllByProps({ className: 'gp-mode shadow' })).toHaveLength(2);
  await act(async () => button('Остановить группу').props.onClick());
  expect(api.stop).toHaveBeenCalledWith('-10');
  expect(api.setDefaults).not.toHaveBeenCalled();
  expect(tree()).toContain('История сохранена');
});

it('preserves edits during polling and saves the original version with normalized topic IDs', async () => {
  await mount();
  act(() => field('Разрешённые темы').props.onChange({ target: { value: '3, 4, 4' } }));
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(field('Разрешённые темы').props.value).toBe('3, 4, 4');
  await act(async () => view.root.findAllByType('form')[1].props.onSubmit({ preventDefault() {} }));
  expect(api.setGroup).toHaveBeenCalledWith('-10', 3, { ...overview.groups[0].options, topics: ['3', '4'] });
});

it('starts a new group disabled and rejects an invalid topic list', async () => {
  await mount();
  act(() => button('+ Новая группа').props.onClick());
  expect(field('Режим группы').props.value).toBe('off');
  act(() => field('Разрешённые темы').props.onChange({ target: { value: '-1' } }));
  expect(button('Добавить группу').props.disabled).toBe(true);
  expect(api.setGroup).not.toHaveBeenCalled();
});
