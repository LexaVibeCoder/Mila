import React from 'react';
import { act, create } from 'react-test-renderer';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import * as api from '../src/api/client';
import UserDetail from '../src/pages/UserDetail';
import UsersList from '../src/pages/UsersList';

vi.mock('../src/api/client');
let view;
afterEach(() => {
  act(() => view?.unmount());
  vi.resetAllMocks();
  vi.useRealTimers();
});

it('removes a peer with no chat history and reloads the peer list', async () => {
  vi.useFakeTimers();
  const peer = {
    user_id: 'user-1', display_name: 'Alpha', relationship_type: 'auto', sentiment: 0,
    chats_count: 0, messages_count: 0, memories_count: 1, chats: [], saved_portrait: null,
  };
  api.getUser.mockResolvedValue(peer);
  api.getUserMemories.mockResolvedValue({ items: [], total: 0 });
  api.getUserMessages.mockResolvedValue({ items: [], total: 0 });
  api.getPipelineLogs.mockResolvedValue({ items: [] });
  api.getAttitudeHistory.mockResolvedValue({ items: [] });
  api.deleteUser.mockResolvedValue({ success: true });
  api.getUsers.mockResolvedValue({ items: [{ ...peer, user_id: 'user-2', display_name: 'Beta' }], total: 1 });

  await act(async () => {
    view = create(
      <MemoryRouter initialEntries={['/users/user-1']}>
        <Routes>
          <Route path="/users/:user_id" element={<UserDetail />} />
          <Route path="/users" element={<UsersList />} />
        </Routes>
      </MemoryRouter>,
    );
  });
  const deleteLabel = 'Удалить собеседника';
  const findDelete = root => root.findAllByType('button').find(button => button.children.includes(deleteLabel));
  act(() => findDelete(view.root).props.onClick());
  expect(api.deleteUser).not.toHaveBeenCalled();

  await act(async () => { await findDelete(view.root.findByType('dialog')).props.onClick(); });
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(api.deleteUser.mock.calls).toEqual([['user-1']]);
  expect(api.getUsers).toHaveBeenCalled();
  expect(JSON.stringify(view.toJSON())).toContain('Собеседник удалён.');
  expect(view.root.findAllByType('a').map(link => link.props.href)).toEqual(['/users/user-2']);
});
