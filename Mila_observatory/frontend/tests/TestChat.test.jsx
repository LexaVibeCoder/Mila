import React from 'react';
import { act, create } from 'react-test-renderer';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import TestChat from '../src/pages/TestChat';
import * as api from '../src/api/client';

vi.mock('../src/api/client');

const sessions = ['alpha', 'beta'].map(id => ({
  session_id: id, title: id, user_id: id, user_name: id, alias: id,
  state: 'dialog', message_count: 1,
}));
const message = (id, content) => ({ id, content, role: 'user', kind: 'text' });
let view;
let histories;

beforeEach(() => {
  histories = new Map(sessions.map(s => [s.session_id, [message(1, s.title + ' message')]]));
  api.getTestChatMeta.mockResolvedValue({ states: ['dialog'], default_state: 'dialog', default_user_name: '' });
  api.getTestChatSessions.mockResolvedValue(sessions);
  api.getTestChatSession.mockImplementation(async id => ({
    session: sessions.find(s => s.session_id === id),
    messages: histories.get(id), has_earlier: false,
  }));
  api.getTestChatDiary.mockImplementation(async id => [
    { id: 1, entry_number: 1, content: id + ' diary', category: 'day_entries' },
  ]);
  api.getUserMemories.mockResolvedValue({ items: [] });
});

afterEach(() => {
  act(() => view?.unmount());
  vi.resetAllMocks();
});

const switchTo = index => act(async () => {
  view.root.findAllByProps({ role: 'button' })[index].props.onClick();
});

const panel = () => JSON.stringify(view.root.findByType('section').findAllByType('div')
  .flatMap(node => node.children.filter(child => typeof child === 'string')));

it.each([false, true])('keeps a late reply in its original session (return before reply: %s)', async reopen => {
  let finish;
  api.sendTestChatMessage.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  await act(async () => { view = create(<TestChat />); });
  await act(async () => {
    view.root.findByType('textarea').props.onChange({ target: { value: 'question' } });
  });
  act(() => {
    view.root.findAllByType('button').find(b => b.children.includes('Отправить')).props.onClick();
  });
  await switchTo(1);
  if (reopen) await switchTo(0);

  const reply = { ...message(3, 'alpha reply'), role: 'assistant' };
  const turn = [message(2, 'question'), reply];
  histories.set('alpha', [...histories.get('alpha'), ...turn]);
  await act(async () => { finish({ session: sessions[0], messages: turn }); });

  if (!reopen) {
    expect(panel()).toContain('beta message');
    expect(panel()).not.toContain('alpha reply');
    await act(async () => {
      view.root.findAllByType('button').find(b =>
        b.children.some(text => typeof text === 'string' && text.includes('Тестовый дневник'))).props.onClick();
    });
    expect(panel()).toContain('beta diary');
    expect(panel()).not.toContain('alpha diary');
    await switchTo(0);
  }
  expect(panel()).toContain('alpha reply');
  expect(view.root.findByType('textarea').props.disabled).toBe(false);
});

it('prepends the earlier page and hides the exhausted cursor', async () => {
  api.getTestChatSession.mockResolvedValueOnce({
    session: sessions[0], messages: [message(102, 'recent message')], has_earlier: true,
  }).mockResolvedValueOnce({
    session: sessions[0], messages: [message(101, 'older message')], has_earlier: false,
  });
  await act(async () => { view = create(<TestChat />); });
  const button = () => view.root.findAllByType('button').find(b => b.children.includes('Загрузить раньше'));
  await act(async () => { await button().props.onClick(); });
  expect(api.getTestChatSession).toHaveBeenLastCalledWith('alpha', 102);
  expect(panel()).toMatch(/older message.*recent message/);
  expect(button()).toBeUndefined();
});
