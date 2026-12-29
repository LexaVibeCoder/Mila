import React from 'react';
import { act, create } from 'react-test-renderer';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import Dashboard from '../src/pages/Dashboard';
import PipelineViewer from '../src/pages/PipelineViewer';
import SleepControl from '../src/pages/SleepControl';
import StateAgentControl from '../src/pages/StateAgentControl';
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

it('saves schedule minutes and reschedules the active sleep session separately', async () => {
  const active = {
    state: 'sleeping', current_stage: 'dormant', session_id: 'session-1',
    scheduled_end_at: '2030-01-02T07:10:00+05:00',
  };
  api.getSleepStatus.mockResolvedValue(active);
  api.getSleepConfig.mockResolvedValue({ start_hour: 22, end_hour: 7, start_minute: 45, end_minute: 10 });
  api.getSleepEstimate.mockResolvedValue(null);
  api.updateSleepConfig.mockResolvedValue({ success: true });
  api.rescheduleWake.mockResolvedValue(active);
  await act(async () => { view = create(<SleepControl />); });

  expect(view.root.findByProps({ id: 'sleep-start-time' }).props.value).toBe('22:45');
  act(() => view.root.findByProps({ id: 'sleep-end-time' }).props.onChange({ target: { value: '00:30' } }));
  await act(async () => { await view.root.findAllByType('form')[1].props.onSubmit({ preventDefault() {} }); });
  expect(api.updateSleepConfig).toHaveBeenCalledWith(expect.objectContaining({ end_hour: 0, end_minute: 30 }));

  expect(view.root.findByProps({ id: 'wake-time' }).props.value).toBe('2030-01-02T07:10');
  act(() => view.root.findByProps({ id: 'wake-time' }).props.onChange({ target: { value: '2030-01-02T08:15' } }));
  await act(async () => { await view.root.findAllByType('form')[0].props.onSubmit({ preventDefault() {} }); });
  expect(api.rescheduleWake).toHaveBeenCalledWith('session-1', '2030-01-02T08:15');
});

it('edits individual live needs and restores their automatic values', async () => {
  const initial = {
    model: { actions: [], num_features: 6 },
    needs: { fatigue: 0.4, need_social: 0.2, boredom: 0.6, timestamp: '', current_hour: 10, seconds_since_last_msg: 600 },
    manual_needs: {},
  };
  api.getStateAgentStatus.mockResolvedValue(initial);
  api.getTriggerState.mockResolvedValue(null);
  api.updateManualNeeds.mockResolvedValueOnce({ ...initial, needs: { ...initial.needs, fatigue: 0 }, manual_needs: { fatigue: 0 } })
    .mockResolvedValueOnce(initial);
  await act(async () => { view = create(<StateAgentControl />); });

  const edit = () => view.root.findAllByType('button').find(button => button.props.children === 'Изменить потребности').props.onClick();
  act(edit);
  act(() => view.root.findByProps({ id: 'live-fatigue' }).props.onChange({ target: { value: '0' } }));
  await act(async () => view.root.findByType('form').props.onSubmit({ preventDefault() {} }));
  expect(api.updateManualNeeds).toHaveBeenLastCalledWith({ fatigue: 0 });
  expect(tree()).toContain('Потребности сохранены');
  expect(tree()).toContain('Вручную');

  act(edit);
  act(() => view.root.findByProps({ 'aria-label': 'Вернуть авто для поля «Усталость»' }).props.onClick());
  await act(async () => view.root.findByType('form').props.onSubmit({ preventDefault() {} }));
  expect(api.updateManualNeeds).toHaveBeenLastCalledWith({ fatigue: null });
  expect(tree()).not.toContain('Вручную');
});

it('opens a group turn in the common journal with its prompt and context', async () => {
  const turn = {
    filename: 'group_abc', display_name: 'Alpha', chat_id: '-10', success: true, actions_count: 0,
    group: { kind: 'dialog', topic: '3', status: 'success', mode: 'active', decision: 'silence', outcome: 'silence' },
  };
  api.getPipelineChats.mockResolvedValue({ items: [{ ...turn, count: 1 }] });
  api.getPipelineLogs.mockResolvedValue({ items: [turn], total: 1 });
  api.getPipelineLog.mockResolvedValue({ filename: turn.filename, data: {
    ...turn, system_prompt: 'group example prompt', llm_messages: [{ role: 'user', content: 'group example context' }],
    llm_iterations: [{ iteration: 1, model: 'test-model', action_count: 0, tools: ['reply_in_group'] }],
    raw_llm_responses: [{ thoughts: '', tool_calls: [] }],
  } });
  await act(async () => { view = create(<MemoryRouter><PipelineViewer /></MemoryRouter>); });
  expect(tree()).toContain('Беседа · Тема 3 · молчание');
  await act(async () => {
    view.root.findByProps({ 'aria-label': 'Чат' }).props.onChange({ target: { value: '-10' } });
  });
  expect(api.getPipelineLogs).toHaveBeenLastCalledWith(1, 20, undefined, '-10');
  await act(async () => view.root.findAllByType('button').find(b => b.props.children === 'Открыть').props.onClick());
  expect(api.getPipelineLog).toHaveBeenCalledWith(turn.filename);
  for (const text of ['Ход в группе', 'group example prompt', 'group example context', 'test-model', 'reply_in_group']) {
    expect(tree()).toContain(text);
  }
});

it('distinguishes confirmed pre-tool speech from an unconfirmed draft in the journal', async () => {
  api.getPipelineChats.mockResolvedValue({ items: [] });
  api.getPipelineLogs.mockResolvedValue({ items: [], total: 0 });
  api.getPipelineLog.mockResolvedValue({ filename: 'group_prelude', data: {
    chat_id: '-10', success: true, system_prompt: 'example', llm_messages: [], actions: [],
    group: { kind: 'dialog', topic: '3', status: 'success', mode: 'active' },
    llm_iterations: [
      { iteration: 1, tools: [], action_count: 0,
        response: { thoughts: '', generated_content: 'пример-подтверждено', tool_calls: [] },
        prelude_delivery: { status: 'confirmed', texts: ['пример-подтверждено'] } },
      { iteration: 2, tools: [], action_count: 0,
        response: { thoughts: '', generated_content: 'пример-ожидает', tool_calls: [] },
        prelude_delivery: { status: 'pending', texts: [] } },
    ],
  } });
  await act(async () => {
    view = create(<MemoryRouter initialEntries={['/pipeline?log=group_prelude']}><PipelineViewer /></MemoryRouter>);
  });
  expect(tree()).toContain('подтверждено (1)');
  expect(tree()).toContain('доставка не подтверждена');
  expect(tree().match(/пример-подтверждено/g)).toHaveLength(1);
  expect(tree().match(/пример-ожидает/g)).toHaveLength(1);
});

it('does not imply execution or invent model data in an observation', async () => {
  const group = { kind: 'legacy', topic: '0', mode: 'shadow', status: 'success', outcome: 'send_message',
    steps: [{ at: '2026-01-01T10:00:00Z', stage: 'choice', reason: 'send_message' }] };
  api.getPipelineChats.mockResolvedValue({ items: [] });
  api.getPipelineLogs.mockResolvedValue({ items: [], total: 0 });
  api.getPipelineLog.mockResolvedValue({ filename: 'group_xyz', data: { group, chat_id: '-10', success: true } });
  await act(async () => {
    view = create(<MemoryRouter initialEntries={['/pipeline?log=group_xyz']}><PipelineViewer /></MemoryRouter>);
  });
  expect(tree()).toContain('решение не исполнялось');
  expect(tree()).toContain('Промпт и контекст для этого события отсутствуют');
  expect(tree()).not.toContain('включите запись в настройках группы');
  expect(tree()).not.toContain('Итерации LLM');
});

it('opens the common journal directly filtered to the selected group', async () => {
  api.getPipelineChats.mockResolvedValue({ items: [{ chat_id: '-10', display_name: 'Alpha', count: 3 }] });
  api.getPipelineLogs.mockResolvedValue({ items: [], total: 0 });
  await act(async () => {
    view = create(<MemoryRouter initialEntries={['/pipeline?chat=-10']}><PipelineViewer /></MemoryRouter>);
  });
  expect(api.getPipelineLogs).toHaveBeenCalledWith(1, 20, undefined, '-10');
  expect(view.root.findByProps({ 'aria-label': 'Чат' }).props.value).toBe('-10');
  await act(async () => {
    view.root.findByProps({ 'aria-label': 'Чат' }).props.onChange({ target: { value: '' } });
  });
  expect(api.getPipelineLogs).toHaveBeenLastCalledWith(1, 20, undefined, undefined);
});
