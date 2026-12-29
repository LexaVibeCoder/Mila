import React from 'react';
import { act, create } from 'react-test-renderer';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import PipelineViewer from '../src/pages/PipelineViewer';
import * as api from '../src/api/client';

vi.mock('../src/api/client');
let view;
const tree = () => JSON.stringify(view.toJSON());

afterEach(() => {
  act(() => view?.unmount());
  vi.resetAllMocks();
});

function emptyLogs() {
  api.getPipelineChats.mockResolvedValue({ items: [{ chat_id: '-10', display_name: 'Alpha', count: 1 }] });
  api.getPipelineLogs.mockResolvedValue({ items: [], total: 0 });
}

it('opens one current global journal, independent of the selected chat', async () => {
  emptyLogs();
  api.getPipelineActivity.mockResolvedValue({
    as_of: '2026-01-01T12:00:00+05:00',
    entries: ['[01.01 10:00] Я открыла группу. Алиас: "alpha".',
              '[01.01 10:01] Я отправила сообщения в личный чат. Алиас: "beta".'],
  });
  await act(async () => {
    view = create(<MemoryRouter initialEntries={['/pipeline?chat=-10']}><PipelineViewer /></MemoryRouter>);
  });
  expect(api.getPipelineActivity).not.toHaveBeenCalled();
  await act(async () => view.root.findByProps({ 'aria-expanded': false }).props.onClick());
  expect(tree()).toContain('Текущий журнал, не историческая копия запроса');
  expect(tree()).toContain('Я открыла группу');
  expect(tree()).toContain('Я отправила сообщения в личный чат');
  expect(api.getPipelineActivity).toHaveBeenCalledTimes(1);
  await act(async () => view.root.findByProps({ 'aria-label': 'Чат' }).props.onChange({ target: { value: '' } }));
  expect(api.getPipelineActivity).toHaveBeenCalledTimes(1);
  await act(async () => view.root.findByProps({ 'aria-expanded': true }).props.onClick());
  expect(tree()).not.toContain('Я открыла группу');
});

it('shows a clean error when global journal access is denied', async () => {
  emptyLogs();
  api.getPipelineActivity.mockRejectedValue(new Error('synthetic forbidden'));
  await act(async () => {
    view = create(<MemoryRouter><PipelineViewer /></MemoryRouter>);
  });
  await act(async () => view.root.findByProps({ 'aria-expanded': false }).props.onClick());
  expect(tree()).toContain('Журнал недоступен');
  expect(tree()).not.toContain('synthetic forbidden');
});

it('explicitly calls the saved group prompt a redacted copy', async () => {
  emptyLogs();
  api.getPipelineLog.mockResolvedValue({ filename: 'group_test', data: {
    group: { kind: 'dialog', topic: '0', mode: 'active', status: 'success', outcome: 'confirmed' },
    chat_id: '-10', success: true, system_prompt: 'group example prompt',
    llm_messages: [{ role: 'user', content: 'group example context' }],
    llm_iterations: [{ iteration: 1, model: 'test-model', action_count: 0, tools: [] }],
    raw_llm_responses: [{ thoughts: '', tool_calls: [] }],
  } });
  await act(async () => {
    view = create(<MemoryRouter initialEntries={['/pipeline?log=group_test']}><PipelineViewer /></MemoryRouter>);
  });
  expect(tree()).toContain('сохранённая копия (часть данных скрыта)');
  expect(tree()).toContain('Сохранённая копия промпта');
  expect(tree()).not.toContain('Полный промпт');
  expect(tree()).toContain('group example prompt');
});
