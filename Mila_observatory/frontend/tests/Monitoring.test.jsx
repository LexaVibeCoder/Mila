import React from 'react';
import { act, create } from 'react-test-renderer';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import Dashboard from '../src/pages/Dashboard';
import PipelineViewer from '../src/pages/PipelineViewer';
import * as api from '../src/api/client';

vi.mock('../src/api/client');
let view;
afterEach(() => {
  act(() => view?.unmount());
  vi.resetAllMocks();
  vi.useRealTimers();
});

const dashboard = {
  status: { status: 'online', presence: null, uptime: 0, messages_total: 0, memories_total: 0 },
  recent_events: [], recent_turns: [{ filename: 'pipeline_1.json', kind: 'message', timestamp: '',
    success: false, duration_seconds: 0 }],
  turn_latency: { p50_seconds: 0, p95_seconds: 0, count: 1 },
};
const tree = () => JSON.stringify(view.toJSON());

it('keeps the last overview through a failed poll and recovers on the next one', async () => {
  vi.useFakeTimers();
  api.getDashboard.mockResolvedValueOnce(dashboard).mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValue(dashboard);
  api.getSleepStatus.mockRejectedValue(new Error('offline'));
  await act(async () => { view = create(<MemoryRouter><Dashboard /></MemoryRouter>); });
  expect(tree()).toContain('Состояние неизвестно');
  expect(tree()).toContain('/pipeline?log=pipeline_1.json');
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(tree()).toContain('Связь прервана');
  expect(tree()).toContain('/pipeline?log=pipeline_1.json');
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(tree()).toContain('Сервер доступен');
  expect(tree()).not.toContain('Связь прервана');
});

it('shows only the current result filter when earlier requests finish late', async () => {
  let finish;
  api.getPipelineChats.mockResolvedValue({ items: [] });
  api.getPipelineLogs.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
    .mockResolvedValueOnce({ items: [], total: 0 });
  await act(async () => { view = create(<MemoryRouter><PipelineViewer /></MemoryRouter>); });
  await act(async () => {
    view.root.findByProps({ 'aria-label': 'Результат хода' }).props.onChange({ target: { value: 'error' } });
  });
  expect(api.getPipelineLogs).toHaveBeenLastCalledWith(1, 20, false, undefined);
  await act(async () => { finish({ items: [{ filename: 'old', user_message: 'alpha', success: true }], total: 1 }); });
  expect(tree()).toContain('По выбранным фильтрам ходов нет');
  expect(tree()).not.toContain('alpha');
});

it('explains an unavailable linked log and removes its query on dismissal', async () => {
  api.getPipelineChats.mockResolvedValue({ items: [] });
  api.getPipelineLogs.mockResolvedValue({ items: [], total: 0 });
  api.getPipelineLog.mockRejectedValue(new Error('404'));
  await act(async () => {
    view = create(<MemoryRouter initialEntries={['/pipeline?log=pipeline_1.json']}><PipelineViewer /></MemoryRouter>);
  });
  expect(api.getPipelineLog).toHaveBeenCalledWith('pipeline_1.json');
  expect(tree()).toContain('Не удалось открыть лог');
  await act(async () => { view.root.findByType('dialog').props.onCancel({ preventDefault() {} }); });
  expect(view.root.findAllByType('dialog')).toHaveLength(0);
});

it('shows reflection progress and links to sleep even with an older presence state', async () => {
  api.getDashboard.mockResolvedValue({
    ...dashboard, status: { ...dashboard.status, presence: { state: 'rest' } },
  });
  api.getSleepStatus.mockResolvedValue({
    state: 'sleeping', current_stage: 'reflection', processes: { a: 'completed', b: 'running' },
  });
  await act(async () => { view = create(<MemoryRouter><Dashboard /></MemoryRouter>); });
  expect(tree()).toContain('Рефлексирует');
  expect(tree()).toContain('Завершено задач: 1 из 2');
  expect(view.root.findAllByType('a').map(a => a.props.href)).toContain('/sleep');
});
