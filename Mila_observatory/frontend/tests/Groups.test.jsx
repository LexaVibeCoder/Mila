import React from 'react';
import { MemoryRouter } from 'react-router-dom';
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
  mode: 'active', providers: ['liquid', 'main'], topics: ['0'], initiative: true, sends_per_minute: null, mute_until: 0,
  archive_days: 30, diagnostic_days: 7,
  limits: { usd: null, ...Object.fromEntries(names.map(key => [key, null])) },
};
const overview = {
  template, defaults: { mode: 'shadow', external: true, auto_add: false, decision_model: 'model-1' }, version: 'v1',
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
const submitGroup = () => view.root.findAllByType('form').find(form =>
  form.props.id !== 'gp-defaults').props.onSubmit({ preventDefault() {} });
async function mount(data = overview) {
  vi.useFakeTimers();
  api.overview.mockResolvedValue(data);
  await act(async () => { view = create(<MemoryRouter><Groups /></MemoryRouter>); });
}

it('distinguishes effective access from configuration and stops only the selected group', async () => {
  await mount();
  expect(button('Настройки и детали').props['aria-expanded']).toBe(false);
  expect(view.root.findByProps({ id: 'gp-details' }).props.hidden).toBe(true);
  expect(view.root.findByProps({ id: 'gp-defaults' }).props.hidden).toBe(true);
  expect(tree()).toContain('Мила не отвечает и не отмечает сообщения прочитанными.');
  expect(api.decisions).not.toHaveBeenCalled();
  expect(api.memory).not.toHaveBeenCalled();
  act(() => button('Настройки и детали').props.onClick());
  act(() => button('Общие настройки').props.onClick());
  expect(view.root.findByProps({ id: 'gp-details' }).props.hidden).toBe(false);
  expect(view.root.findByProps({ id: 'gp-defaults' }).props.hidden).toBe(false);
  expect(tree()).toContain('test-topic');
  expect(tree()).toContain('fields-night');
  expect(tree()).toContain('/pipeline?chat=-10');
  expect(tree()).not.toContain('Сохранять промпт и контекст в Журнале ходов');
  expect(field('Режим группы').props.value).toBe('active');
  expect(view.root.findByProps({ id: 'gp-group-status' })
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
  [{}, {}, 'Мила сама решает, когда включиться в беседу.'],
])('shows the saved access restriction on the compact screen: %s %s', async (topic, overrides, hint) => {
  const group = overview.groups[0];
  await mount({ ...overview, defaults: { ...overview.defaults, mode: 'active' }, groups: [{
    ...group, options: { ...group.options, mode: topic.mode ?? 'active', ...overrides },
    topics: [{ ...group.topics[0], mode: 'active', ...topic }],
  }] });
  expect(view.root.findByProps({ id: 'gp-group-status' }).findByType('p').children.join('')).toBe(hint);
  expect(button('Настройки и детали').props['aria-expanded']).toBe(false);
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
  act(() => button('Настройки и детали').props.onClick());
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
  act(() => button('Настройки и детали').props.onClick());
  act(() => field('Разрешённые темы').props.onChange({ target: { value: '3, 4, 4' } }));
  act(() => button('Свернуть').props.onClick());
  act(() => button('Настройки и детали').props.onClick());
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(field('Разрешённые темы').props.value).toBe('3, 4, 4');
  await act(async () => submitGroup());
  expect(api.setGroup).toHaveBeenCalledWith('-10', 3, { ...overview.groups[0].options, topics: ['3', '4'] });
});

it('records every group turn without a journal toggle or destructive policy warning', async () => {
  await mount();
  act(() => button('Настройки и детали').props.onClick());
  expect(tree()).toContain('Ходы сохраняются в Журнале ходов автоматически.');
  expect(tree()).not.toContain('Сохранять промпт и контекст');
  act(() => field('Режим группы').props.onChange({ target: { value: 'off' } }));
  const confirm = vi.fn().mockReturnValue(false);
  vi.stubGlobal('window', { confirm });
  await act(async () => submitGroup());
  expect(api.setGroup).toHaveBeenCalledWith('-10', 3, { ...overview.groups[0].options, mode: 'off' });
  expect(confirm).not.toHaveBeenCalled();
  act(() => button('Общие настройки').props.onClick());
  act(() => field('Режим для всех групп').props.onChange({ target: { value: 'active' } }));
  await act(async () => view.root.findByProps({ id: 'gp-defaults' }).props.onSubmit({ preventDefault() {} }));
  expect(api.setDefaults).toHaveBeenLastCalledWith('v1', { ...overview.defaults, mode: 'active' });
  expect(confirm).not.toHaveBeenCalled();
});

it('switches automatic addition independently of group selection and preserves all other defaults', async () => {
  await mount();
  expect(field('Режим добавления').props.value).toBe('manual');
  expect(api.setDefaults).not.toHaveBeenCalled();
  await act(async () => field('Режим добавления').props.onChange({ target: { value: 'auto' } }));
  expect(api.setDefaults).toHaveBeenCalledWith('v1', { ...overview.defaults, auto_add: true });
  expect(field('Выбранная группа').props.value).toBe('-10');
  expect(api.setGroup).not.toHaveBeenCalled();
  api.overview.mockResolvedValue({ ...overview, version: 'v2', defaults: {
    ...overview.defaults, auto_add: true,
  } });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(field('Режим добавления').props.value).toBe('auto');
  expect(tree()).toContain('При новом сообщении в ещё не добавленной группе Мила добавит её сама.');
  await act(async () => field('Режим добавления').props.onChange({ target: { value: 'manual' } }));
  expect(api.setDefaults).toHaveBeenLastCalledWith('v2', { ...overview.defaults, auto_add: false });
});

it('does not silently discard unsaved global changes when automatic addition is edited', async () => {
  await mount();
  act(() => button('Общие настройки').props.onClick());
  act(() => field('Режим для всех групп').props.onChange({ target: { value: 'active' } }));
  expect(field('Режим добавления').props.disabled).toBe(true);
  act(() => button('Отменить изменения').props.onClick());
  expect(field('Режим добавления').props.disabled).toBe(false);
  expect(api.setDefaults).not.toHaveBeenCalled();
});

it('starts a new group with participation and no limits, requiring only an id', async () => {
  await mount();
  act(() => button('+ Добавить группу').props.onClick());
  expect(field('Режим группы').props.value).toBe('active');
  expect(field('Основная модель, запросов в день').props.value).toBe('');
  expect(field('Отправок в минуту').props.value).toBe('');
  expect(tree()).toContain('Без ограничений');
  expect(button('Добавить группу').props.disabled).toBe(true);
  act(() => field('ID чата в Telegram').props.onChange({ target: { value: '-1001' } }));
  expect(button('Добавить группу').props.disabled).toBe(false);
  act(() => field('Разрешённые темы').props.onChange({ target: { value: '-1' } }));
  expect(button('Добавить группу').props.disabled).toBe(true);
  expect(api.setGroup).not.toHaveBeenCalled();
  act(() => field('Разрешённые темы').props.onChange({ target: { value: '0' } }));
  await act(async () => submitGroup());
  expect(api.setGroup).toHaveBeenCalledWith('-1001', 0, template);
});

it('supports explicit zero, a partial limit, and removing existing limits', async () => {
  const group = overview.groups[0];
  const options = { ...group.options, sends_per_minute: 3, limits: { ...group.options.limits, main: 5 } };
  await mount({ ...overview, groups: [{ ...group, options }] });
  act(() => button('Настройки и детали').props.onClick());
  expect(field('Основная модель, запросов в день').props.value).toBe(5);
  act(() => field('Основная модель, запросов в день').props.onChange({ target: { value: '0' } }));
  act(() => field('Отправок в минуту').props.onChange({ target: { value: '' } }));
  act(() => field('Порог в USD за сутки').props.onChange({ target: { value: '0.25' } }));
  await act(async () => submitGroup());
  expect(api.setGroup).toHaveBeenCalledWith('-10', 3, {
    ...options, sends_per_minute: null, limits: { ...options.limits, main: 0, usd: 0.25 },
  });
});

it('uses separate labels for missing decisions, errors and bypass, and never prices unknown calls as free', async () => {
  await mount();
  act(() => button('Настройки и детали').props.onClick());
  api.metrics.mockResolvedValue({
    incoming: 20, since: 10, stale: 0, stale_rate: 0, storage: {}, backlog: {},
    queue: { waiting: 0, running: 0, notifications: 0 },
    models: [{ provider: 'liquid', model: 'model-a', known_usd: null, calls: 1, priced: 0, per_100: 5 }],
    today: { day: '2026-01-01', known_usd: null, unknown: 1, limit_usd: null,
      budgets: Object.fromEntries(names.map(key => [key, { used: 1, limit: key === 'main' ? null : 1, reason: key === 'main' ? null : 'budget_exhausted' }])) },
  });
  api.decisions.mockResolvedValue({ next: null, items: ['none', 'error', 'bypassed'].map((liquid, i) => ({
    id: 'id-' + i, liquid, mode: 'active', topic: '3', version: 'v1',
    steps: [{ at: 10, stage: 'route', reason: i === 2 ? 'focused' : 'background' }],
  })) });
  await act(async () => button('Решения и нагрузка').props.onClick());
  for (const expected of ['Цена неизвестна', 'лимит исчерпан', 'Нет решения Liquid', 'Ошибка Liquid',
    'Активная беседа · без Liquid']) expect(tree()).toContain(expected);
  expect(tree()).not.toContain('$0');
  expect(tree()).toContain('1 · Без лимита');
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
  act(() => button('Настройки и детали').props.onClick());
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
  act(() => button('Настройки и детали').props.onClick());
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

it('removes only the selected entry after confirmation, without clearing history', async () => {
  await mount();
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValue(true);
  vi.stubGlobal('window', { confirm });
  await act(async () => button('Удалить группу').props.onClick());
  expect(api.removeGroup).not.toHaveBeenCalled();
  api.removeGroup.mockImplementation(async () => {
    api.overview.mockResolvedValue({ ...overview, groups: [], removed_groups: [{
      id: '-10', name: 'group-a', version: 4, mode: 'active',
    }] });
    return { version: 4 };
  });
  await act(async () => button('Удалить группу').props.onClick());
  expect(confirm).toHaveBeenLastCalledWith(expect.stringContaining('не выйдет из Telegram'));
  expect(api.removeGroup).toHaveBeenCalledTimes(1);
  expect(api.removeGroup).toHaveBeenCalledWith('-10', 3);
  expect(api.clearGroup).not.toHaveBeenCalled();
  expect(api.stop).not.toHaveBeenCalled();
  expect(field('Выбранная группа').props.value).toBe('');
  expect(field('Выбранная группа').findAllByType('option').map(node => node.props.value)).toEqual(['']);
  expect(tree()).toContain('Группа удалена из списка. История сохранена.');
  expect(tree()).toContain('Удалённые группы · ');
});

it('a stale removal never silently changes the selected group or targets a new group', async () => {
  await mount();
  vi.stubGlobal('window', { confirm: vi.fn().mockReturnValue(true) });
  const group = overview.groups[0];
  api.overview.mockResolvedValue({ ...overview, groups: [{ ...group, id: '-1', name: 'group-b' }, group] });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  api.removeGroup.mockRejectedValue(new Error('Настройки группы изменились. Обновите список.'));
  await act(async () => button('Удалить группу').props.onClick());
  expect(api.removeGroup).toHaveBeenCalledTimes(1);
  expect(api.removeGroup).toHaveBeenCalledWith('-10', 3);
  expect(field('Выбранная группа').props.value).toBe('-10');
  expect(tree()).toContain('Настройки группы изменились.');
});

it('removed entries do not silently re-add through the manual form; restoration is explicit and versioned', async () => {
  const removed = { id: '-10', name: 'group-a', version: 4, mode: 'active' };
  await mount({ ...overview, groups: [], removed_groups: [removed] });
  act(() => field('ID чата в Telegram').props.onChange({ target: { value: '-10' } }));
  expect(button('Добавить группу').props.disabled).toBe(true);
  expect(tree()).toContain('Эта группа была удалена.');
  await act(async () => submitGroup());
  expect(api.setGroup).not.toHaveBeenCalled();
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValue(true);
  vi.stubGlobal('window', { confirm });
  await act(async () => button('Восстановить группу').props.onClick());
  expect(api.restoreGroup).not.toHaveBeenCalled();
  api.restoreGroup.mockImplementation(async () => {
    api.overview.mockResolvedValue({ ...overview, groups: [{ ...overview.groups[0], version: 5 }], removed_groups: [] });
    return { version: 5 };
  });
  await act(async () => button('Восстановить группу').props.onClick());
  expect(confirm).toHaveBeenLastCalledWith(expect.stringContaining('прежними настройками'));
  expect(api.restoreGroup).toHaveBeenCalledTimes(1);
  expect(api.restoreGroup).toHaveBeenCalledWith('-10', 4);
  expect(field('Выбранная группа').props.value).toBe('-10');
  expect(tree()).toContain('Группа восстановлена.');
});
