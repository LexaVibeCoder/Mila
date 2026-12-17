import React from 'react';
import { act, create } from 'react-test-renderer';
import { afterEach, expect, it, vi } from 'vitest';
import Groups from '../src/pages/groups/Groups';
import * as api from '../src/api/groups';
import { deleteUser } from '../src/api/client';

vi.mock('../src/api/groups');
vi.mock('../src/api/client');
let view;
afterEach(() => {
  act(() => view?.unmount());
  vi.resetAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const names = ['liquid', 'main', 'night', 'embeddings', 'reranker', 'media'];
const template = {
  mode: 'off', providers: [], topics: ['0'], initiative: false, sends_per_minute: 10, mute_until: 0,
  archive_days: 30, diagnostic_days: 7, journal_details: false,
  limits: { usd: null, ...Object.fromEntries(names.map(key => [key, 10])) },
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
async function mount(data = overview) {
  vi.useFakeTimers();
  api.overview.mockResolvedValue(data);
  await act(async () => { view = create(<Groups />); });
}

it('distinguishes effective access from configuration and stops only the selected group', async () => {
  await mount();
  expect(button('Подробнее').props['aria-expanded']).toBe(false);
  expect(view.root.findByProps({ id: 'gp-details' }).props.hidden).toBe(true);
  expect(view.root.findByProps({ id: 'gp-defaults' }).props.hidden).toBe(true);
  expect(tree()).toContain('Мила не отвечает и не отмечает сообщения прочитанными.');
  expect(api.decisions).not.toHaveBeenCalled();
  expect(api.memory).not.toHaveBeenCalled();
  act(() => button('Подробнее').props.onClick());
  act(() => button('Общие настройки').props.onClick());
  expect(view.root.findByProps({ id: 'gp-details' }).props.hidden).toBe(false);
  expect(view.root.findByProps({ id: 'gp-defaults' }).props.hidden).toBe(false);
  expect(tree()).toContain('test-topic');
  expect(tree()).toContain('fields-night');
  expect(field('Режим группы').props.value).toBe('active');
  expect(view.root.findByProps({ className: 'gp-row gp-status' })
    .findByProps({ className: 'gp-mode shadow' }).children.join('')).toBe('Наблюдение');
  await act(async () => button('Остановить группу').props.onClick());
  expect(api.stop).toHaveBeenCalledWith('-10');
  expect(api.setDefaults).not.toHaveBeenCalled();
  expect(tree()).toContain('История сохранена');
});

it.each([
  [{ mode: 'off' }, {}, 'Группа отключена.'],
  [{ muted: true, boundary: 7 }, {}, 'Участники попросили Милу не вмешиваться.'],
  [{ muted: true }, {}, 'Все разрешённые темы на паузе.'],
  [{ providers: [] }, {}, 'Для ответов нужен доступ к основной модели.'],
  [{}, { sends_per_minute: 0 }, 'Ответы заблокированы нулевым лимитом.'],
  [{}, {}, 'По настройкам Мила может отвечать. Доступных тем: 1.'],
])('shows the saved access restriction on the compact screen: %s %s', async (topic, overrides, hint) => {
  const group = overview.groups[0];
  await mount({ ...overview, defaults: { ...overview.defaults, mode: 'active' }, groups: [{
    ...group, options: { ...group.options, mode: topic.mode ?? 'active', ...overrides },
    topics: [{ ...group.topics[0], mode: 'active', ...topic }],
  }] });
  expect(view.root.findByProps({ className: 'gp-row gp-status' }).findByType('p').children.join('')).toBe(hint);
  expect(button('Подробнее').props['aria-expanded']).toBe(false);
  expect(api.setGroup).not.toHaveBeenCalled();
});

it('keeps emergency stop independent of the collapsed global settings', async () => {
  await mount();
  await act(async () => button('Остановить все группы').props.onClick());
  expect(api.setDefaults).toHaveBeenCalledWith('v1', { ...overview.defaults, mode: 'off' });
  expect(api.stop).not.toHaveBeenCalled();
});

it('keeps the selected group and its stop action when polling changes the list order', async () => {
  await mount();
  act(() => button('Подробнее').props.onClick());
  act(() => field('Разрешённые темы').props.onChange({ target: { value: '3, 5' } }));
  const group = overview.groups[0];
  api.overview.mockResolvedValue({ ...overview, groups: [{ ...group, id: '-1', name: 'group-b' }, group] });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(field('Выбранная группа').props.value).toBe('-10');
  expect(field('Разрешённые темы').props.value).toBe('3, 5');
  await act(async () => button('Остановить группу').props.onClick());
  expect(api.stop).toHaveBeenCalledWith('-10');
});

it('preserves edits during polling and saves the original version with normalized topic IDs', async () => {
  await mount();
  act(() => button('Подробнее').props.onClick());
  act(() => field('Разрешённые темы').props.onChange({ target: { value: '3, 4, 4' } }));
  act(() => button('Свернуть').props.onClick());
  act(() => button('Подробнее').props.onClick());
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(field('Разрешённые темы').props.value).toBe('3, 4, 4');
  await act(async () => view.root.findAllByType('form')[1].props.onSubmit({ preventDefault() {} }));
  expect(api.setGroup).toHaveBeenCalledWith('-10', 3, { ...overview.groups[0].options, topics: ['3', '4'] });
});

it('saves prompt logging only for the selected group on explicit opt-in', async () => {
  await mount();
  act(() => button('Подробнее').props.onClick());
  const toggle = view.root.findByProps({ 'aria-describedby': 'gp-journal-note' });
  expect(toggle.props.checked).toBe(false);
  act(() => toggle.props.onChange({ target: { checked: true } }));
  expect(api.setGroup).not.toHaveBeenCalled();
  await act(async () => view.root.findAllByType('form')[1].props.onSubmit({ preventDefault() {} }));
  expect(api.setGroup).toHaveBeenCalledWith('-10', 3, { ...overview.groups[0].options, journal_details: true });
  expect(api.setDefaults).not.toHaveBeenCalled();
});

it('confirms clearing the stored prompt before saving the opt-out', async () => {
  const group = overview.groups[0];
  await mount({ ...overview, groups: [{ ...group, options: { ...group.options, journal_details: true } }] });
  act(() => button('Подробнее').props.onClick());
  const toggle = view.root.findByProps({ 'aria-describedby': 'gp-journal-note' });
  expect(toggle.props.checked).toBe(true);
  act(() => toggle.props.onChange({ target: { checked: false } }));
  vi.stubGlobal('window', { confirm: vi.fn().mockReturnValueOnce(false).mockReturnValue(true) });
  const submit = () => view.root.findAllByType('form')[1].props.onSubmit({ preventDefault() {} });
  await act(async () => submit());
  expect(api.setGroup).not.toHaveBeenCalled();
  await act(async () => submit());
  expect(api.setGroup).toHaveBeenCalledWith('-10', 3, group.options);
});

it('warns about the full scope of a global edit but keeps emergency stop immediate', async () => {
  const group = overview.groups[0];
  await mount({ ...overview, groups: [{ ...group, options: { ...group.options, journal_details: true } }] });
  const confirm = vi.fn().mockReturnValue(false);
  vi.stubGlobal('window', { confirm });
  act(() => button('Общие настройки').props.onClick());
  act(() => field('Режим для всех групп').props.onChange({ target: { value: 'active' } }));
  await act(async () => view.root.findByProps({ id: 'gp-defaults' }).props.onSubmit({ preventDefault() {} }));
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining('всех групп'));
  expect(api.setDefaults).not.toHaveBeenCalled();
  await act(async () => button('Остановить все группы').props.onClick());
  expect(confirm).toHaveBeenCalledTimes(1);
  expect(api.setDefaults).toHaveBeenCalledWith('v1', { ...overview.defaults, mode: 'off' });
});

it('starts a new group disabled and rejects an invalid topic list', async () => {
  await mount();
  act(() => button('+ Новая группа').props.onClick());
  expect(field('Режим группы').props.value).toBe('off');
  expect(view.root.findByProps({ 'aria-describedby': 'gp-journal-note' }).props.checked).toBe(false);
  act(() => field('Разрешённые темы').props.onChange({ target: { value: '-1' } }));
  expect(button('Добавить группу').props.disabled).toBe(true);
  expect(api.setGroup).not.toHaveBeenCalled();
});

it('uses separate labels for missing decisions, errors and bypass, and never prices unknown calls as free', async () => {
  await mount();
  act(() => button('Подробнее').props.onClick());
  api.metrics.mockResolvedValue({
    incoming: 20, since: 10, stale: 0, stale_rate: 0, storage: {}, backlog: {},
    queue: { waiting: 0, running: 0, notifications: 0 },
    models: [{ provider: 'liquid', model: 'model-a', known_usd: null, calls: 1, priced: 0, per_100: 5 }],
    today: { day: '2026-01-01', known_usd: null, unknown: 1, limit_usd: null,
      budgets: Object.fromEntries(names.map(key => [key, { used: 1, limit: 1, reason: 'budget_exhausted' }])) },
  });
  api.decisions.mockResolvedValue({ next: null, items: ['none', 'error', 'bypassed'].map((liquid, i) => ({
    id: 'id-' + i, liquid, mode: 'active', topic: '3', version: 'v1',
    steps: [{ at: 10, stage: 'route', reason: i === 2 ? 'focused' : 'background' }],
  })) });
  await act(async () => button('Решения и нагрузка').props.onClick());
  for (const expected of ['Цена неизвестна', 'лимит исчерпан', 'Нет решения Liquid', 'Ошибка Liquid',
    'Активная беседа · без Liquid']) expect(tree()).toContain(expected);
  expect(tree()).not.toContain('$0');
  await act(async () => field('Период наблюдения').props.onChange({ target: { value: '168' } }));
  expect(api.metrics).toHaveBeenLastCalledWith('-10', 168);
  expect(api.decisions).toHaveBeenLastCalledWith('-10', 168, undefined);
});

const memory = {
  topic: '3', classification: 'unknown', assessment: null,
  roster: { known: 1, expected: null, complete: false, members: [
    { user_id: '101', public_name: 'member-a', role: 'member', observed_via: 'message', last_seen: 10 },
  ] },
  preview: { type: 'ordinary', group: 'group-a', topic: 'topic-3', initiative: false,
    people: { u1: { name: 'member-a', role: 'member', details: ['permitted-line'] } }, summaries: ['preview-1'] },
  card: { id: '101', tone: 'unknown', items: [
    { id: 'f1', kind: 'fact', manual: false, version: 1, body: 'card-only-line', sources: [
      { message: '7', at: 10, text: 'evidence-1', version: 2, scope: 'topic' },
    ] },
  ] },
  agreements: [{ id: 'p1', body: 'plan-1', sources: [], kind: 'agreement' }],
  episodes: [{ id: 'ep-1', started: 10, ended: 20, version: 1, gap: true, items: [] }],
};

it('renders the remote preview separately from the operator card and labels incomplete rosters', async () => {
  await mount();
  act(() => button('Подробнее').props.onClick());
  api.memory.mockResolvedValue(memory);
  await act(async () => button('Память').props.onClick());
  expect(api.memory).toHaveBeenCalledWith('-10', '3', 0, 0, undefined);
  for (const line of ['Частичный состав', 'Неизвестно', 'Ночной оценки пока нет', 'card-only-line',
    'plan-1', 'evidence-1', 'есть пропуски']) expect(tree()).toContain(line);
  const preview = JSON.stringify(view.root.findByProps({ className: 'gp-card gp-preview' })
    .findAllByType('div').flatMap(node => node.children.filter(child => typeof child === 'string')));
  expect(preview).toContain('permitted-line');
  expect(preview).not.toContain('card-only-line');
  api.memory.mockResolvedValue({ ...memory, preview: null, card: null });
  await act(async () => button('Обновить память').props.onClick());
  expect(tree()).not.toContain('permitted-line');
  expect(tree()).not.toContain('card-only-line');
});

it('separates topic correction, group clearing and peer erasure with explicit confirmations', async () => {
  await mount();
  act(() => button('Подробнее').props.onClick());
  api.memory.mockResolvedValue({ ...memory, roster: { ...memory.roster, members: [
    { ...memory.roster.members[0], member_kind: 'user' },
  ] } });
  await act(async () => button('Память').props.onClick());
  act(() => button('Исправить факт').props.onClick());
  act(() => view.root.findByType('textarea').props.onChange({ target: { value: 'manual-1' } }));
  await act(async () => view.root.findAllByType('form').find(form =>
    form.findAllByType('textarea').length).props.onSubmit({ preventDefault() {} }));
  expect(api.correctFact).toHaveBeenCalledWith('-10', '3', memory.card.items[0], 'manual-1');
  expect(api.memory).toHaveBeenCalledTimes(2);
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValue(true);
  vi.stubGlobal('window', { confirm });
  await act(async () => button('Очистить группу').props.onClick());
  expect(api.clearGroup).not.toHaveBeenCalled();
  await act(async () => button('Очистить группу').props.onClick());
  expect(api.clearGroup).toHaveBeenCalledWith('-10');
  expect(deleteUser).not.toHaveBeenCalled();
  await act(async () => button('Забыть человека').props.onClick());
  expect(deleteUser).toHaveBeenCalledWith('101');
  expect(api.clearGroup).toHaveBeenCalledTimes(1);
  expect(api.stop).not.toHaveBeenCalled();
});
