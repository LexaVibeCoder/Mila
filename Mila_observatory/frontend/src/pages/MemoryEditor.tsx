import React, { useEffect, useState } from 'react';
import Modal from '../components/Modal';
import {
  getMemories, deleteMemory, updateMemory, createMemory, rebuildFaiss, MemoryItem,
  getMemoryUsers, getMemoryReview, startMemoryReview, MemoryUserGroup, MemoryReviewStatus,
} from '../api/client';

const styles: Record<string, React.CSSProperties> = {
  page: { maxWidth: '1200px' },
  title: { fontSize: '24px', fontWeight: 700, marginBottom: '24px', color: 'var(--text-primary)' },
  toolbar: { display: 'flex', gap: '12px', marginBottom: '16px', flexWrap: 'wrap' },
  input: { padding: '8px 12px', background: 'var(--bg-secondary)', border: '1px solid var(--border)', borderRadius: '6px', color: 'var(--text-primary)', fontSize: '14px', flex: 1, minWidth: '200px' },
  btn: { padding: '8px 16px', background: 'var(--accent-fill)', color: '#fff', border: 'none', borderRadius: '6px', cursor: 'pointer', fontSize: '13px', fontWeight: 600, whiteSpace: 'nowrap' },
  btnDanger: { padding: '8px 16px', background: '#a34248', color: '#fff', border: 'none', borderRadius: '6px', cursor: 'pointer', fontSize: '13px', fontWeight: 600 },
  btnSecondary: { padding: '8px 16px', background: 'var(--bg-hover)', color: 'var(--text-primary)', border: '1px solid var(--border)', borderRadius: '6px', cursor: 'pointer', fontSize: '13px' },
  table: { width: '100%', borderCollapse: 'collapse' },
  th: { textAlign: 'left', padding: '10px 12px', borderBottom: '1px solid var(--border)', color: 'var(--text-secondary)', fontSize: '12px', textTransform: 'uppercase', letterSpacing: '1px' },
  td: { padding: '10px 12px', borderBottom: '1px solid var(--border)', fontSize: '13px', verticalAlign: 'top' },
  contentCell: { maxWidth: '400px', overflow: 'hidden', textOverflow: 'ellipsis' },
  badge: { display: 'inline-block', padding: '2px 6px', borderRadius: '4px', fontSize: '11px', background: 'rgba(108,92,231,0.2)', color: 'var(--accent)' },
  textarea: { width: '100%', padding: '8px 12px', background: 'var(--bg-secondary)', border: '1px solid var(--border)', borderRadius: '6px', color: 'var(--text-primary)', fontSize: '14px', minHeight: '100px', fontFamily: 'monospace' },
  field: { marginBottom: '12px' },
  label: { display: 'block', fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '4px' },
  pagination: { display: 'flex', gap: '8px', alignItems: 'center', marginTop: '16px' },
};

export default function MemoryEditor() {
  const [items, setItems] = useState<MemoryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [query, setQuery] = useState('');
  const [userId, setUserId] = useState('');
  const [users, setUsers] = useState<MemoryUserGroup[]>([]);
  const [usersError, setUsersError] = useState(false);
  const [review, setReview] = useState<MemoryReviewStatus | null>(null);
  const [startingReview, setStartingReview] = useState(false);
  const [editItem, setEditItem] = useState<MemoryItem | null>(null);
  const [editContent, setEditContent] = useState('');
  const [newContent, setNewContent] = useState('');
  const [msg, setMsg] = useState('');
  const limit = 20;

  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setLoadError('');
    const timer = setTimeout(async () => {
      try {
        const r = await getMemories(query || undefined, page, limit, undefined, userId || undefined);
        if (!active) return;
        setItems(r.items);
        setTotal(r.total);
        if (page > 1 && !r.items.length) setPage(Math.max(1, Math.ceil(r.total / limit)));
      } catch (e) {
        if (active) setLoadError(String(e));
      } finally {
        if (active) setLoading(false);
      }
    }, query ? 250 : 0);
    return () => { active = false; clearTimeout(timer); };
  }, [page, query, userId, revision]);

  useEffect(() => {
    let active = true;
    getMemoryUsers()
      .then(result => {
        if (!active) return;
        setUsers(result);
        setUsersError(false);
      })
      .catch(() => { if (active) setUsersError(true); });
    return () => { active = false; };
  }, [revision]);

  const reviewState = review?.status;
  useEffect(() => {
    if (startingReview || (reviewState && reviewState !== 'running')) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const result = await getMemoryReview();
        if (!active) return;
        setReview(result);
        if (reviewState === 'running' && result.status !== 'running') {
          setRevision(n => n + 1);
        }
        if (reviewState !== result.status) return;
      } catch {
        // A transient connection error should not stop polling a running job.
      }
      if (active) timer = setTimeout(refresh, 2000);
    };
    timer = setTimeout(refresh, reviewState ? 2000 : 0);
    return () => { active = false; clearTimeout(timer); };
  }, [reviewState, startingReview]);

  const handleDelete = async (id: string) => {
    if (!confirm('Удалить это воспоминание?')) return;
    try {
      await deleteMemory(id);
      setMsg('Воспоминание удалено');
      setRevision(n => n + 1);
    } catch (e: unknown) { setMsg(`Ошибка: ${e instanceof Error ? e.message : e}`); }
  };

  const handleEdit = (item: MemoryItem) => {
    setEditItem(item);
    setEditContent(item.content);
    setMsg('');
  };

  const handleSaveEdit = async () => {
    if (!editItem || !editContent.trim() || saving) return;
    setSaving(true);
    try {
      await updateMemory(editItem.mem_id, { content: editContent });
      setEditItem(null);
      setMsg('Изменения сохранены');
      setRevision(n => n + 1);
    } catch (e: unknown) { setMsg(`Ошибка: ${e instanceof Error ? e.message : e}`); } finally { setSaving(false); }
  };

  const handleCreate = async () => {
    if (!newContent.trim() || saving) return;
    setSaving(true);
    try {
      await createMemory({ content: newContent, user_id: userId || undefined });
      setNewContent('');
      setMsg('Воспоминание добавлено');
      setRevision(n => n + 1);
    } catch (e: unknown) { setMsg(`Ошибка: ${e instanceof Error ? e.message : e}`); } finally { setSaving(false); }
  };

  const handleRebuild = async () => {
    if (!confirm('Перестроить поисковый индекс FAISS?')) return;
    try {
      const r = await rebuildFaiss();
      setMsg(`Индекс обновлён. Векторов: ${r.count}`);
    } catch (e: unknown) { setMsg(`Ошибка: ${e instanceof Error ? e.message : e}`); }
  };

  const handleReview = async () => {
    setStartingReview(true);
    setMsg('');
    try {
      setReview(await startMemoryReview());
    } catch (e: unknown) {
      setMsg(`Ошибка: ${e instanceof Error ? e.message : e}`);
    } finally {
      setStartingReview(false);
    }
  };

  const totalPages = Math.ceil(total / limit);
  const userNames = new Map(users.map(user => [user.user_id, user.display_name]));
  const itemsByUser = new Map<string, MemoryItem[]>();
  for (const item of items) {
    const group = itemsByUser.get(item.user_id) ?? [];
    group.push(item);
    itemsByUser.set(item.user_id, group);
  }

  return (
    <div style={styles.page}>
      <h1 style={styles.title}>Память</h1>
      {msg && !editItem && <div role="status" style={{ color: msg.startsWith('Ошибка:') ? 'var(--error)' : 'var(--success)', marginBottom: '12px', fontSize: '13px' }}>{msg}</div>}

      <div style={styles.toolbar}>
        <select style={styles.input} aria-label="Пользователь" value={userId} onChange={e => { setUserId(e.target.value); setPage(1); }}>
          <option value="">Все пользователи</option>
          {userId && !userNames.has(userId) && <option value={userId}>{userId}</option>}
          {users.map(user => <option key={user.user_id} value={user.user_id}>{user.display_name} ({user.count})</option>)}
        </select>
        <input style={styles.input} type="search" aria-label="Поиск по памяти" placeholder="Поиск по тексту воспоминания" value={query} onChange={e => { setQuery(e.target.value); setPage(1); }} />
        <button style={styles.btnSecondary} onClick={handleReview} disabled={startingReview || reviewState === 'running'}>
          {startingReview || reviewState === 'running' ? 'Ревизия идёт…' : 'Запустить ревизию фактов'}
        </button>
        <button style={styles.btnSecondary} onClick={handleRebuild}>Перестроить индекс</button>
      </div>

      <p className="list-status">Ревизия проверяет все факты. Ночная модель может сократить или удалить записи.</p>
      {review?.status === 'completed' && <p className="list-status" role="status">
        Проверено {review.reviewed} · удалено {review.removed} · сокращено {review.shortened}.
        {review.skipped > 0 && ` Пропущено из-за одновременных правок: ${review.skipped}.`}
        {review.pending_index > 0 && ` Ждут индексации: ${review.pending_index}.`}
      </p>}
      {review?.status === 'failed' && <p className="notice" role="alert">{review.error}</p>}
      {usersError && <p className="notice" role="alert">Не удалось загрузить список пользователей. <button className="btn-subtle" onClick={() => setRevision(n => n + 1)}>Повторить</button></p>}

      <div style={{ ...styles.toolbar }}>
        <input style={{ ...styles.input, flex: 1 }} aria-label="Новое воспоминание" placeholder={userId ? `Новое воспоминание · ${userNames.get(userId) ?? userId}` : 'Новое воспоминание · общая память'} value={newContent} onChange={e => setNewContent(e.target.value)} />
        <button style={styles.btn} onClick={handleCreate} disabled={saving || !newContent.trim()}>Добавить</button>
      </div>

      {loadError && <p className="notice" role="alert">Не удалось загрузить память. {loadError} <button className="btn-subtle" onClick={() => setRevision(n => n + 1)}>Повторить</button></p>}
      {loading && <p className="list-status" role="status">Загружаем память…</p>}
      {!loading && !loadError && !items.length && <p className="list-status">
        {query ? 'По этому запросу воспоминаний нет.' : 'Сохранённых воспоминаний пока нет.'}
      </p>}
      {!loading && !loadError && items.length > 0 && <div className="table-scroll"><table style={styles.table}>
        <thead>
          <tr>
            <th style={styles.th}>Содержание</th>
            <th style={styles.th}>Тип</th>
            <th style={styles.th}>Уверенность</th>
            <th style={styles.th}>Дата</th>
            <th style={styles.th}>Действия</th>
          </tr>
        </thead>
        {Array.from(itemsByUser, ([owner, memories]) => <tbody key={owner}>
          {!userId && <tr><th scope="rowgroup" colSpan={5} style={styles.td}>{userNames.get(owner) ?? owner}</th></tr>}
          {memories.map(item => (
            <tr key={item.mem_id}>
              <td style={styles.td}><div style={styles.contentCell}>{item.content}</div></td>
              <td style={styles.td}><span style={styles.badge}>{item.type}</span></td>
              <td style={styles.td}>{(item.confidence * 100).toFixed(0)}%</td>
              <td style={styles.td}>{item.created_at?.slice(0, 10) || '-'}</td>
              <td style={styles.td}>
                <button style={{ ...styles.btn, marginRight: '6px', padding: '4px 10px', fontSize: '12px' }} onClick={() => handleEdit(item)}>Изменить</button>
                <button style={{ ...styles.btnDanger, padding: '4px 10px', fontSize: '12px' }} onClick={() => handleDelete(item.mem_id)}>Удалить</button>
              </td>
            </tr>
          ))}
        </tbody>)}
      </table></div>}

      {!loading && !loadError && totalPages > 1 && (
        <div style={styles.pagination}>
          <button style={styles.btnSecondary} disabled={page <= 1} onClick={() => setPage(page - 1)}>Назад</button>
          <span style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>{page} из {totalPages} · записей: {total}</span>
          <button style={styles.btnSecondary} disabled={page >= totalPages} onClick={() => setPage(page + 1)}>Далее</button>
        </div>
      )}

      {editItem && (
        <Modal title="Редактирование воспоминания" onClose={() => setEditItem(null)}>
          {msg && <p className="notice" role="alert">{msg}</p>}
          <div style={styles.field}>
            <label htmlFor="edit-memory" style={styles.label}>Содержание</label>
            <textarea id="edit-memory" style={styles.textarea} value={editContent} onChange={e => setEditContent(e.target.value)} />
          </div>
          <div style={{ display: 'flex', gap: '8px' }}>
            <button style={styles.btn} onClick={handleSaveEdit} disabled={saving || !editContent.trim()}>Сохранить</button>
            <button style={styles.btnSecondary} onClick={() => setEditItem(null)}>Отмена</button>
          </div>
        </Modal>
      )}
    </div>
  );
}
